"""Compact and legacy-history trusted UI with synthetic source; no preview runtime or provider calls."""
import os
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from playwright.sync_api import expect

from apps.assistant import remote_verify_process, source_review, work
from apps.assistant.models import (
    RemoteVerification,
    ReviewPreparation,
    SourceDisclosureConfirmation,
)
from apps.assistant.tests.review_preparation_fixtures import (
    automatic_reviews,  # noqa: F401
)
from apps.assistant.tests.test_source_review import FILES
from apps.assistant.tests.test_workspace_browser import open_publication_review, ensure_work_overview, workspace_browser  # noqa: F401
from apps.core.models import AuditLog
from apps.studios.models import StudioMembership, StudioRepo


def seed_legacy_history(source, revision, ctx):
    """A valid preexisting confirmation selects the historical exact-file flow."""
    from uuid import uuid4
    from apps.assistant import remote_verification
    from apps.assistant.tests.test_remote_verification import PROOF
    paths = [f['path'] for f in work.read_revision(source, revision, **ctx)['files']]
    check = remote_verification.admit(source, revision, selected_paths=paths,
        slug='fresh', idempotency_key=str(uuid4()), **ctx)
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        remote_verification.run_once(check, **ctx)
    row = source_review.create_review(source, revision, selected_paths=paths, slug='fresh',
        verification=check, audience={'audience': 'private', 'grants': []}, **ctx)
    assert source_review.confirm_disclosure(row, displayed_digest=row.digest, **ctx)['confirmed']
    return row


def _review_summary(response):
    return response.request.method == 'GET' and response.url.rsplit('/', 2)[-2] == 'reviews'


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mobile', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_exact_files_consent_recovery_stale_and_chat_preserved(workspace_browser, assistant_config, mobile, automatic_reviews, tmp_path):
    page, base, old, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    StudioRepo.objects.create(studio=old.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    files = [FILES[0], FILES[1] | {'content': '# Synthetic exact source\n# </pre><img src=x onerror="window.pwned=true">\n'} ,
             {'path': 'reports/fresh/extra_helper.py', 'content': '# <script>window.pwned=true</script> stays plain text\n'}]
    w, r = work.create_work(files=files, **ctx)
    # Historical exact-file renewal; new work uses optional compact inspection.
    seed_legacy_history(w, r, ctx)
    analysis, _ = work.create_work(files=[{'path': 'analysis.py', 'content': '# inline only'}], **ctx)
    artifacts = Path(os.environ.get('TRELLUM_TEST_ARTIFACTS', tmp_path)); artifacts.mkdir(parents=True, exist_ok=True)
    size = 'mobile-390x844' if mobile else 'desktop-1600x900'
    if mobile: page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    page.locator('#assistantInput').fill('Private draft stays in Chat')
    page.screenshot(path=str(artifacts / ('synthetic-chat-shell-' + size + '.png')))
    ensure_work_overview(page)
    expect(page.locator('#privateWorkList li')).to_have_count(2)
    item = page.locator(f'#privateWorkList li[data-work="{w.pk}"]')
    analysis_row = page.locator(f'#privateWorkList li[data-work="{analysis.pk}"]')
    expect(analysis_row).to_be_visible()
    assert analysis_row.get_by_role('button', name='Review publication', exact=True, include_hidden=True).count() == 0
    open_publication_review(page, item)
    expect(page.locator('#publicationReview')).to_be_visible()
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you')
    ensure_work_overview(page, opened=False)
    # Admission, worker completion and status polling are asynchronous. Wait
    # for the real summary response before testing its separate DOM delivery.
    with page.expect_response(_review_summary, timeout=15000) as completed:
        page.locator('#publicationNew').click()
    assert completed.value.status == 200
    summary = completed.value.json()
    operation = ReviewPreparation.objects.filter(work=w).latest('created_at')
    assert operation.state == 'done' and str(operation.review_id) == summary['id']
    assert sorted(f['path'] for f in summary['files']) == sorted(f['path'] for f in files)
    try:
        expect(page.locator('#publicationFiles li')).to_have_count(3)
    except AssertionError as exc:
        # Synthetic metadata distinguishes a rejected admission, stuck worker
        # and delayed browser delivery without including source or credentials.
        states = list(ReviewPreparation.objects.values_list('state', 'review_id'))
        checks = list(RemoteVerification.objects.values_list('state', flat=True))
        raise AssertionError(f'{exc}\nReview status: {page.locator("#publicationStatus").inner_text()}\n'
                             f'Operations: {states}; checks: {checks}') from None
    expect(page.locator('#publicationAcknowledgement')).not_to_be_checked()
    expect(page.locator('#publicationConfirm')).to_be_disabled()
    assert 'secret' not in page.locator('#publicationDestination').inner_text()
    buttons = page.locator('#publicationFiles button')
    for i in range(3):
        buttons.nth(i).click()
        expect(page.locator('#publicationFilePath')).to_have_text(sorted(f['path'] for f in files)[i])
    buttons.nth(1).click()
    expect(page.locator('#publicationSource')).to_contain_text('</pre><img')
    expect(page.locator('#publicationSource img, #publicationSource script, #publicationFiles script')).to_have_count(0)
    assert page.evaluate('window.pwned') is None
    page.locator('#publicationSource').scroll_into_view_if_needed()
    page.screenshot(path=str(artifacts / ('synthetic-exact-source-' + size + '.png')))
    page.locator('#publicationAcknowledgement').check()
    expect(page.locator('#publicationConfirm')).to_be_enabled()
    page.locator('#publicationConfirm').scroll_into_view_if_needed()
    page.screenshot(path=str(artifacts / ('synthetic-explicit-confirmation-' + size + '.png')))
    requests = []
    def lose_ack(route):
        requests.append(route.request.url)
        route.fetch()  # durable server mutation, acknowledgement deliberately lost
        route.abort('failed')
    page.route('**/reviews/*/confirm', lose_ack)
    page.locator('#publicationConfirm').click()
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you', timeout=10000)
    assert len(requests) == 1 and SourceDisclosureConfirmation.objects.count() == 2
    assert AuditLog.objects.filter(metadata__event='source_disclosure_confirmed').count() == 2
    page.unroute('**/reviews/*/confirm')
    page.locator('#publicationStatus').scroll_into_view_if_needed()
    page.screenshot(path=str(artifacts / ('synthetic-confirmed-' + size + '.png')))
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    ensure_work_overview(page)
    page.locator('#privateChatView').click()
    expect(page.locator('#assistantInput')).to_have_value('Private draft stays in Chat')
    page.reload()
    ensure_work_overview(page)
    open_publication_review(page, item)
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you')
    work.append_revision(w, parent_revision=r, files=files, **ctx)
    # The already-open historical controller observes revocation and permits
    # erasure. Reopening an invalid confirmation instead starts compact checks.
    expect(page.locator('#publicationStatus')).to_contain_text('Review stale', timeout=10000)
    expect(page.locator('#publicationConfirm')).to_be_disabled()
    page.locator('#publicationStatus').scroll_into_view_if_needed()
    page.screenshot(path=str(artifacts / ('synthetic-stale-' + size + '.png')))
    page.locator('#publicationCancel').click()
    expect(page.locator('#publicationStatus')).to_contain_text('confirmation erased')
    assert not SourceDisclosureConfirmation.objects.filter(review_id=summary['id']).exists()
    assert SourceDisclosureConfirmation.objects.count() == 1  # Independent history survives.
    assert work.PrivateWork.objects.filter(pk=w.pk).exists()
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_pending_repository_check_keeps_files_private_until_summary_delivery(
    workspace_browser, assistant_config, automatic_reviews,  # noqa: F811 - pytest fixtures
):
    page, base, session, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=session.user, studio=session.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    StudioRepo.objects.create(studio=session.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    work.create_work(files=FILES, studio=session.studio, actor=session.user, session=session)
    page.goto(base + f'/chat?conversation={session.pk}')
    ensure_work_overview(page)
    entered, release = Event(), Event()
    original = remote_verify_process.run
    attempts, polls, writes = [], [], []

    def delayed(*args, **kwargs):
        attempts.append(True)
        entered.set()
        assert release.wait(15)
        return original(*args, **kwargs)

    def still_running(response):
        if '/review-operations/' in response.url and response.request.method == 'GET' and response.status == 200:
            body = response.json()
            if body['remote_state'] == 'running':
                polls.append(body['operation_id'])
                return len(polls) == 3
        return False

    page.on('request', lambda request: writes.append(request) if request.method == 'POST' and request.url.endswith('/review') else None)
    with patch.object(remote_verify_process, 'run', side_effect=delayed):
        try:
            with page.expect_response(still_running, timeout=15000):
                open_publication_review(page)
            assert entered.is_set() and len(attempts) == 1
            assert len(set(polls)) == len(writes) == 1
            operation = ReviewPreparation.objects.get()
            assert operation.state == 'pending' and operation.review_id is None
            expect(page.locator('#compactStatus')).to_contain_text('Checking the report')
            expect(page.locator('#compactFiles li')).to_have_count(0)
            expect(page.locator('#compactPublish')).to_be_disabled()
            with page.expect_response(_review_summary, timeout=15000) as completed:
                release.set()
            assert completed.value.status == 200
            operation.refresh_from_db()
            assert operation.state == 'done' and str(operation.review_id) == completed.value.json()['id']
            expect(page.locator('#compactFiles li')).to_have_count(len(FILES))
            expect(page.locator('#compactPublish')).to_be_disabled()
            assert len(attempts) == len(writes) == 1
            assert turns == [] and errors == []
        finally:
            release.set()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_review_visibility_pause_and_late_file_cannot_cross_chat(workspace_browser, assistant_config):
    from apps.assistant import source_review
    page, base, old, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    StudioRepo.objects.create(studio=old.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    w, r = work.create_work(files=FILES, **ctx)
    source_review.create_review(w, r, selected_paths=[f['path'] for f in FILES],
        slug='fresh', audience={'audience': 'private', 'grants': []}, **ctx)
    page.goto(base + f'/chat?conversation={old.pk}')
    ensure_work_overview(page)
    open_publication_review(page)
    expect(page.locator('#compactFiles li')).to_have_count(2)
    page.locator('#compactTechnical summary').click()
    page.locator('#compactFiles button').first.click()
    expect(page.locator('#compactSource')).to_contain_text('synthetic source')
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true, value:true}); document.dispatchEvent(new Event('visibilitychange'))")
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true, value:false}); document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator('#compactPublication')).to_be_visible()
    expect(page.locator('#compactSource')).to_contain_text('synthetic source')
    held = []
    page.route('**/reviews/*/files/1', lambda route: held.append(route))
    with page.expect_request(lambda request: request.url.endswith('/files/1')):
        page.locator('#compactFiles button').nth(1).click()
    page.locator('#chatNew').click()
    expect(page.locator('#compactPublication')).to_be_hidden()
    assert held
    held.pop().fulfill(json={'path':'reports/fresh/report.yaml','source':'Late private source','diff':'Late source diff','view_token':'old'})
    expect(page.locator('#compactSource')).to_be_empty()
    expect(page.locator('#compactFiles li')).to_have_count(0)
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('lost_response', ['network', 'http500'])
def test_lost_creation_and_cancel_responses_reconcile_without_replaying(workspace_browser, assistant_config, lost_response, automatic_reviews):
    from apps.assistant.models import SourceReview
    page, base, old, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    StudioRepo.objects.create(studio=old.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    w, r = work.create_work(files=FILES, **ctx)
    seed_legacy_history(w, r, ctx)
    page.goto(base + f'/chat?conversation={old.pk}')
    ensure_work_overview(page)
    open_publication_review(page)
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you')
    requests = []
    def lose_ack(route):
        requests.append(route.request.url)
        response = route.fetch()
        assert response.ok
        if lost_response == 'http500':
            route.fulfill(status=500, json={'error': 'Acknowledgement unavailable'})
        else:
            route.abort('failed')
    page.route('**/work/*/review', lose_ack)
    with page.expect_response(_review_summary, timeout=15000):
        page.locator('#publicationNew').click()
    expect(page.locator('#publicationFiles li')).to_have_count(2, timeout=10000)
    assert SourceReview.objects.count() == 2 and len(requests) == 1
    page.unroute('**/work/*/review')
    page.route('**/review-operations/*/cancel', lose_ack)
    page.locator('#publicationCancel').click()
    expect(page.locator('#publicationStatus')).to_contain_text('confirmation erased', timeout=10000)
    expect(page.locator('#publicationFiles li')).to_have_count(0)
    assert SourceReview.objects.count() == 1 and len(requests) == 2
    assert work.PrivateWork.objects.filter(pk=w.pk).exists()
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_renewal_recovery_waits_for_matching_new_review(workspace_browser, assistant_config, automatic_reviews):
    from apps.assistant import source_review
    page, base, old, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    StudioRepo.objects.create(studio=old.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    w, r = work.create_work(files=FILES, **ctx)
    def private_review():
        return source_review.create_review(w, r, selected_paths=[f['path'] for f in FILES],
            slug='fresh', audience={'audience': 'private', 'grants': []}, **ctx)
    previous = seed_legacy_history(w, r, ctx)
    page.goto(base + f'/chat?conversation={old.pk}')
    ensure_work_overview(page)
    open_publication_review(page)
    expect(page.locator('#publicationFiles li')).to_have_count(2)
    unrelated = private_review()  # Another browser's different-audience review.
    reads, writes = [], []
    def delayed_observation(route):
        reads.append(route.request.url)
        if len(reads) <= 2:
            observed = previous if len(reads) == 1 else unrelated
            route.fulfill(json={'work': str(w.pk), 'latest_revision': str(r.pk),
                'latest_review': str(observed.pk), 'review_exists': None, 'operation_ids': []})
        else:
            route.continue_()
    def lose_ack(route):
        writes.append(route.request.url)
        assert route.fetch().ok
        route.abort('failed')
    page.route('**/work/*/review-status?operation=*', delayed_observation)
    page.route('**/work/*/review', lose_ack)
    page.locator('#publicationAudience').select_option('studio')
    expect(page.locator('#publicationDestination')).to_contain_text('Portal audience: studio', timeout=12000)
    assert len(reads) == 3 and len(writes) == 1
    expect(page.locator('#publicationAcknowledgement')).not_to_be_checked()
    expect(page.locator('#publicationConfirm')).to_be_disabled()
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_expired_file_views_can_be_reread_without_reopening(workspace_browser, assistant_config, automatic_reviews):
    from unittest.mock import patch

    from apps.assistant import review_views
    page, base, old, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    StudioRepo.objects.create(studio=old.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    w, r = work.create_work(files=FILES, **ctx)
    seed_legacy_history(w, r, ctx)
    page.goto(base + f'/chat?conversation={old.pk}')
    ensure_work_overview(page)
    open_publication_review(page)
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you')
    with page.expect_response(_review_summary, timeout=15000):
        page.locator('#publicationNew').click()
    buttons = page.locator('#publicationFiles button')
    expect(buttons).to_have_count(2)
    for i in range(2):
        buttons.nth(i).click()
        expect(page.locator('#publicationFilePath')).to_have_text(sorted(f['path'] for f in FILES)[i])
    page.locator('#publicationAcknowledgement').check()
    def expire_at_confirmation(route):
        with patch.object(review_views, 'VIEW_TTL', -1):
            response = route.fetch()
        assert response.status == 403
        route.fulfill(response=response)
    page.route('**/reviews/*/confirm', expire_at_confirmation)
    page.locator('#publicationConfirm').click()
    expect(page.locator('#publicationStatus')).to_contain_text('Review each selected file', timeout=10000)
    expect(buttons).to_have_count(2)
    expect(page.locator('#publicationAcknowledgement')).not_to_be_checked()
    expect(page.locator('#publicationConfirm')).to_be_disabled()
    page.unroute('**/reviews/*/confirm')
    # Short UI receipt lifetime exercises expiry without changing server authority.
    def short_receipt(route):
        response = route.fetch(); payload = response.json()
        payload['view_ttl_seconds'] = 2
        route.fulfill(response=response, json=payload)
    page.route('**/reviews/*/files/0', short_receipt)
    buttons.first.click()
    expect(buttons.first).to_contain_text('Review again', timeout=5000)
    expect(page.locator('#publicationConfirm')).to_be_disabled()
    page.unroute('**/reviews/*/files/0')
    for i in range(2):
        buttons.nth(i).click()
        expect(page.locator('#publicationStatus')).to_contain_text('Exact file displayed.')
        expect(buttons.nth(i)).not_to_contain_text('Review again')
        expect(page.locator('#publicationFilePath')).to_have_text(sorted(f['path'] for f in FILES)[i])
    page.locator('#publicationAcknowledgement').check()
    page.locator('#publicationConfirm').click()
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you')
    assert SourceDisclosureConfirmation.objects.count() == 2
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_status_timeout_recovers_without_reopening(workspace_browser, assistant_config):
    from apps.assistant import source_review
    page, base, old, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    StudioRepo.objects.create(studio=old.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    w, r = work.create_work(files=FILES, **ctx)
    source_review.create_review(w, r, selected_paths=[f['path'] for f in FILES],
        slug='fresh', audience={'audience': 'private', 'grants': []}, **ctx)
    reads, held = [], []
    def stall_first_read(route):
        reads.append(route.request.url)
        if len(reads) == 1:
            held.append(route)  # Let the real bounded fetch reach its deadline.
        else:
            route.continue_()
    page.route('**/work/*/review-status', stall_first_read)
    page.goto(base + f'/chat?conversation={old.pk}')
    ensure_work_overview(page)
    open_publication_review(page)
    expect(page.locator('#compactFiles li')).to_have_count(2, timeout=22000)
    assert len(reads) == 2 and len(held) == 1
    assert turns == [] and errors == []
