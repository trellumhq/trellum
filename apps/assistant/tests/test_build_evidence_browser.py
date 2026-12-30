"""Actual review UI with synthetic SDK responses; no sandbox qualification."""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from playwright.sync_api import expect
from django.db import connections

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant.tests.test_automatic_review_browser import tick
from apps.assistant import private_results
from apps.assistant.candidate_access import read_candidate
from apps.assistant.models import SourceReadGrant
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.test_build_evidence import executed
from apps.assistant.tests.test_private_work import succeeded_query
from apps.assistant.tests.test_workspace_browser import open_publication_review, ensure_work_overview, workspace_browser  # noqa: F401
from apps.datasources.models import DataSource
from apps.studios.models import StudioMembership


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mobile', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_preserved_build_evidence_and_chat_history(workspace_browser, assistant_config, backend, mobile, tmp_path):
    page, base, session, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=session.user, studio=session.studio).update(role='developer')
    assistant_config.actions_enabled = True
    assistant_config.save()
    ready_repo(studio=session.studio, repo_url='https://github.com/owner/repository', auth_method='none')
    context = dict(studio=session.studio, actor=session.user, session=session)
    source = DataSource.objects.create(studio=session.studio, name='Synthetic warehouse',
        type='postgres', config={'host': 'synthetic.invalid'})
    grant = SourceReadGrant.objects.create(studio=session.studio, datasource=source,
        enabled=True, relations=['analytics.sales'])
    grant.users.add(session.user)
    query = succeeded_query(context, grant)
    artifacts = Path(os.environ.get('TRELLUM_TEST_ARTIFACTS', tmp_path))
    artifacts.mkdir(parents=True, exist_ok=True)
    size = 'mobile-390x844' if mobile else 'desktop-1600x900'
    if mobile:
        page.set_viewport_size({'width': 390, 'height': 844})
    for queries, label, name in [
        ((), 'native_preview_source_only', 'source-only'),
        ((query.pk,), 'native_preview_snapshot_assisted', 'snapshot-assisted'),
    ]:
        # The synchronous worker owns its event loop, separate from Playwright.
        def build():
            try:
                return executed(context, backend, queries=queries)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as worker:
            item, revision, candidate = worker.submit(build).result(timeout=30)
        row, revision, item, binding, _ = read_candidate(candidate, **context, max_bytes=2**20)
        private_results.remember(session, private_results.reference(row, revision, item, binding))
        session.save(update_fields=['state'])
        page.goto(base + f'/chat?conversation={session.pk}')
        expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
        page.locator('#assistantInput').fill('Keep this unsent question in Chat')
        ensure_work_overview(page)
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review') and r.status == 202):
            open_publication_review(page, page.locator(f'#privateWorkList li[data-work="{item.pk}"]'))
        ensure_work_overview(page, opened=False)
        expect(page.locator('#compactStatus')).to_contain_text('Checking the report and its destination')
        assert tick()
        expect(page.locator('#compactFiles button')).to_have_count(3, timeout=10000)
        # Evidence is technical metadata; it need not appear on the main form.
        from apps.assistant.models import ReviewPreparation
        operation = ReviewPreparation.objects.filter(work=item).latest('created_at')
        from apps.assistant.tests.test_source_confirmation import url
        response = page.request.get(base.split('/s/')[0] + url(context, review_id=operation.review_id),
            headers={'X-Trellum-Chat-Purpose': 'workspace', 'X-Trellum-Chat-Actor': str(session.user_id)})
        assert response.status == 200
        summary = response.json()
        assert summary['evidence']['build'] == label
        assert summary['evidence']['layout'] == 'preserved_report_directory_v1'
        page.locator('#compactTechnical summary').click()
        page.locator('#compactFiles button').first.click()
        expect(page.locator('#compactSource')).to_contain_text('from .nested.helper import TITLE')
        page.locator('#compactSource').scroll_into_view_if_needed()
        page.screenshot(path=str(artifacts / f'preserved-{name}-{size}.png'))
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        ensure_work_overview(page)
        page.locator('#privateChatView').click()
        expect(page.locator('#assistantInput')).to_have_value('Keep this unsent question in Chat')
    page.locator('#assistantInput').fill('Continue this conversation')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantSend')).to_have_text('Send')
    expect(page.locator('#assistantMessages')).to_contain_text('Synthetic answer from the model boundary.')
    assert turns == ['Continue this conversation'] and errors == []
