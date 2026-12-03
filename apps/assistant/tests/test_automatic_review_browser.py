# ruff: noqa: F811
"""Rendered durable review states; fake fixed-process seam, no provider IO."""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from django.db import connections, transaction
from django.utils import timezone
from playwright.sync_api import expect

from apps.assistant import remote_verify_process, source_review, work
from apps.assistant import review_preparation as prepare
from apps.assistant.models import (
    RemoteVerification,
    ReviewPreparation,
    SourceDisclosureConfirmation,
)
from apps.assistant.tests.test_remote_verification import PROOF
from apps.assistant.tests.test_source_review import FILES
from apps.assistant.tests.test_workspace_browser import open_publication_review, ensure_work_overview, workspace_browser  # noqa: F401
from apps.studios.models import StudioMembership, StudioRepo


def tick():
    def worker():
        try:
            with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
                return prepare.process_next()
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(worker).result(timeout=10)


@pytest.mark.django_db(transaction=True)
def test_review_admission_without_random_uuid(workspace_browser, assistant_config):
    page, base, session, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=session.user, studio=session.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    session.studio.default_report_audience = 'private'
    session.studio.save(update_fields=['default_report_audience'])
    StudioRepo.objects.create(studio=session.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    work.create_work(files=FILES, studio=session.studio, actor=session.user, session=session)
    # getRandomValues remains available in browser contexts without randomUUID.
    page.add_init_script("Object.defineProperty(Crypto.prototype, 'randomUUID', {value: undefined})")
    page.goto(base + f'/chat?conversation={session.pk}')
    ensure_work_overview(page)
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review') and r.status == 202):
        open_publication_review(page)
    expect(page.locator('#compactStatus')).to_contain_text('Checking the report and its destination')
    operation = ReviewPreparation.objects.get()
    assert operation.pk.version == 4
    assert operation.state == 'pending'
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_review_admission_recovers_short_local_contention(workspace_browser, assistant_config):
    page, base, session, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=session.user, studio=session.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    session.studio.default_report_audience = 'private'
    session.studio.save(update_fields=['default_report_audience'])
    StudioRepo.objects.create(studio=session.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    work.create_work(files=FILES, studio=session.studio, actor=session.user, session=session)
    page.goto(base + f'/chat?conversation={session.pk}')
    ensure_work_overview(page)
    held, release, collided = Event(), Event(), Event()
    original_lock = source_review._lock_scope
    requests = []
    page.on('request', lambda request: requests.append(request) if request.method == 'POST' and request.url.endswith('/review') else None)

    def holder():
        try:
            with transaction.atomic():
                work.lock_scope()
                held.set()
                assert release.wait(10)
        finally:
            connections.close_all()

    def observe_collision():
        try:
            original_lock()
        except source_review.ReviewBusy:
            collided.set()
            release.set()
            raise

    with ThreadPoolExecutor(max_workers=1) as pool, patch.object(source_review, '_lock_scope', side_effect=observe_collision):
        future = pool.submit(holder)
        try:
            assert held.wait(5)
            with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review') and r.status == 202):
                open_publication_review(page)
            expect(page.locator('#compactStatus')).to_contain_text('Checking the report and its destination')
        finally:
            release.set()
            future.result(timeout=5)
    assert collided.is_set()
    assert len(requests) == 1
    assert ReviewPreparation.objects.count() == RemoteVerification.objects.count() == 1
    assert tick()
    expect(page.locator('#compactFiles li')).to_have_count(2)
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mobile', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_operation_reconnect_checked_expired_and_audience(workspace_browser, assistant_config, mobile, tmp_path):
    page, base, session, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=session.user, studio=session.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    session.studio.default_report_audience = 'private'
    session.studio.save(update_fields=['default_report_audience'])
    StudioRepo.objects.create(studio=session.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    ctx = {'studio': session.studio, 'actor': session.user, 'session': session}
    source, _revision = work.create_work(files=FILES, **ctx)
    artifacts = Path(os.environ.get('TRELLUM_TEST_ARTIFACTS', tmp_path)); artifacts.mkdir(parents=True, exist_ok=True)
    size = 'mobile-390x844' if mobile else 'desktop-1600x900'
    page.set_viewport_size({'width': 390 if mobile else 1600, 'height': 844 if mobile else 900})
    page.goto(base + f'/chat?conversation={session.pk}')
    page.locator('#assistantInput').fill('Keep this private Chat draft')
    page.screenshot(path=str(artifacts / f'automatic-shell-{size}.png'))
    ensure_work_overview(page)
    writes = []
    def lose_ack(route):
        writes.append(route.request.post_data_json)
        assert route.fetch().status == 202
        route.abort('failed')
    page.route('**/work/*/review', lose_ack)
    open_publication_review(page)
    ensure_work_overview(page, opened=False)
    expect(page.locator('#compactStatus')).to_contain_text('Checking the report', timeout=10000)
    expect(page.locator('#compactPublish')).to_be_disabled()
    with page.expect_response(lambda r: '/review-operations/' in r.url and r.status == 200):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.screenshot(path=str(artifacts / f'automatic-checking-{size}.png'))
    assert len(writes) == 1
    first = ReviewPreparation.objects.get()
    assert str(first.pk) == writes[0]['operation_id']
    assert tick()
    expect(page.locator('#compactFiles button')).to_have_count(2, timeout=10000)
    expect(page.locator('#compactNotice')).to_contain_text('Everyone with repository access', timeout=10000)
    page.locator('#compactTechnical summary').click()
    for i in range(2):
        with page.expect_response(lambda r: r.url.endswith('/files/' + str(i))) as delivered:
            page.locator('#compactFiles button').nth(i).click()
        assert delivered.value.status == 200
        assert delivered.value.json()['path'] == sorted(f['path'] for f in FILES)[i]
        expect(page.locator('#compactSource')).to_have_text(delivered.value.json()['source'])
    assert not SourceDisclosureConfirmation.objects.exists()
    expect(page.locator('#compactApproval')).to_be_disabled()
    page.screenshot(path=str(artifacts / f'automatic-checked-{size}.png'))
    page.locator('#compactBack').click()
    page.reload()
    expect(page.locator('#publicationReviewOpen')).to_be_visible()
    page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactFiles button')).to_have_count(2)
    assert len(writes) == 1
    with page.expect_response(lambda r: '/review-operations/' in r.url and str(first.pk) not in r.url and r.status == 200):
        RemoteVerification.objects.filter(pk=first.verification_id).update(fresh_until=timezone.now())
    # Expiry automatically admits a fresh check and invalidates prior approval.
    expect(page.locator('#compactStatus')).to_contain_text('Checking the report', timeout=10000)
    expect(page.locator('#compactApproval')).not_to_be_checked()
    expect(page.locator('#compactPublish')).to_be_disabled()
    assert len(writes) == 2
    assert tick()
    expect(page.locator('#compactFiles button')).to_have_count(2, timeout=10000)
    expect(page.locator('#compactNotice')).to_contain_text('Everyone with repository access', timeout=10000)
    # Explicit audience change admits fresh work, with new receipts and consent.
    page.unroute('**/work/*/review')
    page.locator('#compactChange').click()
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review') and r.status == 202):
        page.locator('input[name=compactAccess][value=studio]').check()
    expect(page.locator('#compactStatus')).to_contain_text('Checking the report and its destination')
    assert tick()
    expect(page.locator('#compactAccessSummary')).to_have_text('Studio viewers')
    expect(page.locator('#compactFiles button')).to_have_count(2, timeout=10000)
    expect(page.locator('#compactNotice')).to_contain_text('Everyone with repository access', timeout=10000)
    expect(page.locator('#compactSource')).to_be_empty()
    expect(page.locator('#compactApproval')).not_to_be_checked()
    expect(page.locator('#compactPublish')).to_be_disabled()
    # Cancel a newly admitted pending check, rather than a completed summary.
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review') and r.status == 202):
        page.locator('input[name=compactAccess][value=private]').check()
    expect(page.locator('#compactStatus')).to_contain_text('Checking the report and its destination')
    page.locator('#compactCancel').click()
    expect(page.locator('#compactStatus')).to_contain_text('Check cancelled')
    assert not SourceDisclosureConfirmation.objects.exists()
    assert work.PrivateWork.objects.filter(pk=source.pk).exists()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not page.evaluate("Object.values(sessionStorage).some(v => v.includes('synthetic source'))")
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('outcome', ['refused', 'capacity', 'committed'])
def test_rejected_admission_restores_history_only_after_exact_absence(workspace_browser, assistant_config, outcome):
    committed = outcome == 'committed'
    # Historical explicit renewal preserves exact absence reconciliation.
    page, base, session, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=session.user, studio=session.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    session.studio.default_report_audience = 'private'
    session.studio.save(update_fields=['default_report_audience'])
    StudioRepo.objects.create(studio=session.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    from apps.assistant.tests.test_source_confirmation_browser import seed_legacy_history
    ctx = dict(studio=session.studio, actor=session.user, session=session)
    source, revision = work.create_work(files=FILES, **ctx)
    seed_legacy_history(source, revision, ctx)
    page.goto(base + f'/chat?conversation={session.pk}')
    ensure_work_overview(page)
    open_publication_review(page)
    expect(page.locator('#publicationStatus')).to_contain_text('Repository access confirmed by you')
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review') and r.status == 202):
        page.locator('#publicationNew').click()
    expect(page.locator('#publicationStatus')).to_contain_text('Checking repository')
    assert tick()
    expect(page.locator('#publicationFiles li')).to_have_count(2)
    first = ReviewPreparation.objects.get()
    original = prepare.admit
    writes = []
    def refuse(*args, **kwargs):
        writes.append(str(kwargs['identity']))
        if committed:
            original(*args, **kwargs)
        if outcome == 'capacity':
            raise work.WorkLimitReached('Synthetic review refusal')
        raise work.WorkError('Synthetic review refusal')
    with patch.object(prepare, 'admit', side_effect=refuse):
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review')):
            page.locator('#publicationNew').click()
        if committed:
            expect(page.locator('#publicationStatus')).to_contain_text('Checking repository')
        else:
            expect(page.locator('#publicationStatus')).to_contain_text('Synthetic review refusal')
            # Wait for the authorized absence read to settle, not just the 409.
            expect(page.locator('#publicationNew')).to_be_enabled()
    assert len(writes) == 1
    if committed:
        assert tick()
        expect(page.locator('#publicationFiles li')).to_have_count(2)
        expected = ReviewPreparation.objects.get(pk=writes[0])
        assert expected.review_id != first.review_id
    else:
        assert ReviewPreparation.objects.count() == 1
        expected = first
    page.locator('#publicationClose').click()
    # Newly prepared, unconfirmed history resumes in compact mode. Match the
    # exact review response rather than requiring the historical controller.
    def exact_summary(response):
        return response.request.method == 'GET' and response.url.endswith('/reviews/' + str(expected.review_id))
    with page.expect_response(exact_summary) as restored:
        open_publication_review(page)
    assert restored.value.status == 200 and restored.value.json()['id'] == str(expected.review_id)
    expect(page.locator('#compactFiles button')).to_have_count(2)
    page.reload()
    expect(page.locator('#publicationReviewOpen')).to_be_visible()
    with page.expect_response(exact_summary) as reloaded:
        page.locator('#publicationReviewOpen').click()
    assert reloaded.value.status == 200 and reloaded.value.json()['id'] == str(expected.review_id)
    expect(page.locator('#compactFiles button')).to_have_count(2)
    assert ReviewPreparation.objects.count() == (2 if committed else 1)
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_late_summary_cannot_cross_new_audience_or_hidden_view(workspace_browser, assistant_config):
    page, base, session, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=session.user, studio=session.studio).update(role='developer')
    assistant_config.actions_enabled = True; assistant_config.save()
    session.studio.default_report_audience = 'private'
    session.studio.save(update_fields=['default_report_audience'])
    StudioRepo.objects.create(studio=session.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    work.create_work(files=FILES, studio=session.studio, actor=session.user, session=session)
    page.goto(base + f'/chat?conversation={session.pk}')
    ensure_work_overview(page)
    # Force one transport to ignore cancellation so the currency guard sees a
    # genuinely late summary, rather than Chromium cancelling the held route.
    page.evaluate(r"""() => {
        const nativeFetch = window.fetch;
        window.fetch = function(input, options) {
            if (!window.reviewIgnoredAbort && /\/reviews\/[^/]+$/.test(String(input))) {
                window.reviewIgnoredAbort = true;
                options = Object.assign({}, options); delete options.signal;
            }
            return nativeFetch.call(this, input, options);
        };
    }""")
    held = []
    def hold(route):
        if held:
            route.continue_(); return
        held.append(route)
        page.evaluate('window.reviewSummaryHeld = true')
    page.route('**/reviews/*', hold)
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review') and r.status == 202):
        open_publication_review(page)
    expect(page.locator('#compactStatus')).to_contain_text('Checking the report and its destination')
    assert tick()
    with page.expect_request(lambda request: '/reviews/' in request.url):
        # Force a read-only visibility reconnect instead of waiting for the timer.
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator('#compactChange')).to_be_enabled()
    page.wait_for_function('window.reviewSummaryHeld === true')
    assert len(held) >= 1
    responses = [(route, route.fetch()) for route in held]
    page.locator('#compactChange').click()
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review') and r.status == 202):
        page.locator('input[name=compactAccess][value=studio]').check()
    expect(page.locator('#compactStatus')).to_contain_text('Checking the report and its destination')
    assert tick()
    expect(page.locator('#compactAccessSummary')).to_have_text('Studio viewers')
    expect(page.locator('#compactFiles button')).to_have_count(2, timeout=10000)
    expect(page.locator('#compactNotice')).to_contain_text('Everyone with repository access', timeout=10000)
    for route, response in responses:
        route.fulfill(response=response)
    page.unroute('**/reviews/*')
    expect(page.locator('#compactAccessSummary')).to_have_text('Studio viewers')
    expect(page.locator('#compactApproval')).not_to_be_checked()
    # Hidden and closed review surfaces stop polling; late reads cannot repopulate them.
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,value:true}); document.dispatchEvent(new Event('visibilitychange'))")
    page.locator('#compactBack').click()
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,value:false}); document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator('#compactFiles li')).to_have_count(0)
    expect(page.locator('#compactSource')).to_be_empty()
    assert ReviewPreparation.objects.count() == 2 and turns == [] and errors == []
