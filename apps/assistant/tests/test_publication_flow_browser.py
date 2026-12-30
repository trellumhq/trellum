# ruff: noqa: F811, F401
"""Legacy-history browser-to-worker publication with synthetic renderer/GitHub only."""
import copy
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.utils import timezone
from playwright.sync_api import expect

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import private_preview, publisher, publisher_process, publication_operations as flow
from apps.assistant.models import PublicationOperation
from apps.assistant.disclosure_models import PublicationDisclosureIntent
from apps.assistant.tests.private_preview_fixtures import fast_renderer, installed_package, trusted_install
from apps.assistant.tests.test_analysis_controller import backend
from apps.assistant.tests.test_build_evidence import action_authority, executed
from apps.assistant.tests.test_publication_admission import make_review
from apps.assistant.tests.test_publication_git import base as git_base
from apps.assistant.tests.test_publisher import successful
from apps.assistant.tests.test_remote_verification import PROOF
from apps.assistant.tests.test_source_access import source_context
from apps.assistant.tests.test_workspace_browser import workspace_browser
from apps.studios.models import StudioMembership
from trellum.preview import export_preview
from trellum.testing.test_native_preview import synthetic_context


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mobile', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_explicit_publish_lost_responses_and_readonly_recovery(workspace_browser, backend, fast_renderer, monkeypatch, mobile, tmp_path):
    page, base, chat, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    ctx = dict(studio=chat.studio, actor=chat.user, session=chat)
    backend[1].output = export_preview(synthetic_context())
    def controller():
        try:
            return executed(ctx, backend)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        source, revision, candidate = pool.submit(controller).result(timeout=20)
    repo = ready_repo(studio=chat.studio, repo_url='https://github.com/owner/repository.git',
        auth_method='https_token', token='synthetic-token')
    preparation = private_preview.admit(candidate, idempotency_key='publication-browser', **ctx)
    assert private_preview.run_once()
    root, reports = git_base()
    with patch.dict(PROOF, root_tree=root['sha'], reports_tree=reports['sha']):
        review = make_review((ctx, source, revision, candidate, repo, preparation), confirm=True)
    calls, sent, release = [], threading.Event(), threading.Event()
    def transport(value, *, alive):
        assert not connection.in_atomic_block and alive()
        calls.append(copy.deepcopy(value))
        if value['mode'] == 'observe':
            return {'state': 'success', 'proof': {'repository_node': 'R_12', 'repository_number': 12,
                'ref_node': 'REF_12_main', 'qualified_ref': 'refs/heads/main', 'expected_parent': PROOF['base'],
                'root': root, 'reports': reports}}
        if value['mode'] == 'publish':
            sent.set()
            assert release.wait(15)
            raise publisher.Refused()  # Synthetic lost remote mutation response.
        return successful(value['request'])
    monkeypatch.setattr(publisher_process, 'run', transport)
    if mobile: page.set_viewport_size({'width': 390, 'height': 844})
    artifacts = Path(os.environ.get('TRELLUM_TEST_ARTIFACTS', tmp_path)); artifacts.mkdir(parents=True, exist_ok=True)
    size = '390x844' if mobile else '1600x900'
    def capture(state):
        page.locator('#publicationStatus').scroll_into_view_if_needed()
        page.screenshot(path=str(artifacts / f'publication-{state}-{size}.png'))
        assert page.locator('#publicationReview').evaluate('(n) => n.scrollWidth <= n.clientWidth')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Unsent private Chat draft')
    item = page.locator(f'#privateWorkList li[data-work="{source.pk}"]')
    def open_navigation():
        if mobile and page.locator('[data-console-toggle]').get_attribute('aria-expanded') != 'true':
            page.locator('[data-console-toggle]').click()
    def open_review():
        open_navigation()
        if not item.locator('details').evaluate('(n) => n.open'):
            item.locator('details summary').click()
        item.get_by_role('button', name='Review publication', exact=True).click()
    open_review()
    # Exact-file history never grants combined save-and-activate approval.
    assert not PublicationDisclosureIntent.objects.exists()
    expect(page.locator('#publicationFiles li')).to_have_count(3)
    # Legacy history already carries valid exact-file confirmation.
    expect(page.locator('#publicationPublish')).to_be_enabled()
    expect(page.locator('#publicationConfirm')).to_be_hidden()
    assert calls == [] and not PublicationOperation.objects.exists()
    capture('eligible')
    page.locator('#publicationFiles button').first.click()
    expect(page.locator('#publicationSource')).not_to_be_empty()
    selected_source = page.locator('#publicationSource').text_content()
    assert selected_source
    # A completed local rejection is distinct from a lost response. Restore the
    # current review after authorized absence is established, without resending.
    with monkeypatch.context() as rejected:
        def refuse_queue(*args):
            from apps.assistant.work import WorkError
            raise WorkError('Synthetic admission rejection')
        rejected.setattr(flow, 'enqueue', refuse_queue)
        if mobile:
            held = []
            page.route('**/work/*/review-status', lambda route: held.append(route))
            with page.expect_request(lambda request: request.url.endswith('/review-status')):
                page.locator('#publicationPublish').click()
            page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true, value:true}); document.dispatchEvent(new Event('visibilitychange'))")
            page.unroute('**/work/*/review-status')
            assert held
            page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true, value:false}); document.dispatchEvent(new Event('visibilitychange'))")
        else:
            page.locator('#publicationPublish').click()
        expect(page.locator('#publicationStatus')).to_contain_text('Publication was not queued', timeout=10000)
        expect(page.locator('#publicationPublish')).to_be_enabled()
        expect(page.locator('#publicationFiles li')).to_have_count(3)
        expect(page.locator('#publicationSource')).to_have_text(selected_source)
        assert not PublicationOperation.objects.exists() and calls == []
    capture('rejected')
    # The request is admitted by the real route, but its 202 is lost to the browser.
    admissions, missing_reads = [], []
    def lose_admission(route):
        admissions.append(route.request.post_data_json['operation_id'])
        route.fetch()
        route.abort('failed')
    def briefly_unavailable(route):
        # An operation lookup may arrive before admission commits. Its first
        # unavailable response cannot terminate recovery or enable a new write.
        missing_reads.append(route.request.url)
        if len(missing_reads) == 1:
            route.fulfill(status=403, json={'error': 'Private work unavailable.'})
        else:
            route.continue_()
    page.route('**/reviews/*/publish', lose_admission)
    page.route('**/publication-operations/*', briefly_unavailable)
    page.locator('#publicationPublish').click()
    expect(page.locator('#publicationStatus')).to_contain_text('Queued', timeout=10000)
    assert PublicationOperation.objects.count() == 1
    assert not calls
    def tick():
        try:
            return flow.process_next()
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(tick)
        try:
            assert sent.wait(10)
            expect(page.locator('#publicationStatus')).to_contain_text('Publishing', timeout=10000)
            expect(page.locator('#publicationPublish')).to_be_disabled()
            capture('publishing')
        finally:
            release.set()
        future.result(timeout=15)
    expect(page.locator('#publicationStatus')).to_contain_text('unconfirmed', timeout=10000)
    capture('unconfirmed')
    selected = page.locator('#publicationSource').text_content()
    assert selected
    page.locator('#publicationClose').click()
    open_review()
    expect(page.locator('#publicationStatus')).to_contain_text('unconfirmed')
    PublicationOperation.objects.update(next_at=timezone.now())
    tick()
    expect(page.locator('#publicationStatus')).to_have_text('In repository · not live', timeout=10000)
    capture('recovered')
    open_navigation()
    page.locator('#privateChatView').click()
    expect(page.locator('#assistantInput')).to_have_value('Unsent private Chat draft')
    page.reload()
    open_review()
    expect(page.locator('#publicationStatus')).to_have_text('In repository · not live')
    expect(page.locator('#publicationPublish')).to_be_disabled()
    assert [c['mode'] for c in calls] == ['observe', 'observe', 'publish', 'reconcile']
    assert len(admissions) == 1 and len(missing_reads) > 1
    assert turns == [] and errors == []
