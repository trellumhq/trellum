# ruff: noqa: F401,F811
"""Real compact HTTP/service journey; deterministic external build/provider seams."""
import copy
import os
from pathlib import Path

import pytest
from django.db import connection
from playwright.sync_api import expect, sync_playwright

from apps.assistant import native_activation as activation, publication_operations as worker
from apps.assistant import publisher_process, remote_verify_process, review_preparation, private_preview
from apps.assistant.models import SourceDisclosureConfirmation, SourceReview, ReviewPreparation
from apps.assistant.publication_operation_models import PublicationOperation
from apps.assistant.native_activation_models import NativeActivationOperation
from apps.assistant.tests.test_combined_publication import (
    native, backend, ctx, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query,
)
from apps.assistant.tests.test_publication_git import base as git_trees
from apps.assistant.tests.test_publisher import successful
from apps.assistant.tests.test_remote_verification import PROOF
from apps.assistant.tests.test_workspace_browser import open_publication_review
from apps.orgs.models import PermissionGroupGrant
from apps.reports.models import ReportPermissionGrant
from apps.reports.native_models import NativeReportArtifact
from apps.studios.models import StudioRepo


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('phone', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_real_compact_save_activate_and_reload(native, live_server, login, monkeypatch, settings,
                                               make_group, attach_group, member, make_user, phone, tmp_path):
    ctx, source, revision, candidate, repo, preparation = native
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    StudioRepo.objects.filter(pk=repo.pk).update(auth_method='https_token', token='synthetic-token')
    group = make_group('Finance')
    grant = PermissionGroupGrant.objects.create(pk=2**53 + 1, group=group,
        studio=ctx['studio'], role='viewer', viewer_scope='selected')
    attach_group(member, group)
    unrelated = make_user('unrelated-publication@example.test', org=ctx['studio'].org)
    root, reports = git_trees()
    monkeypatch.setitem(PROOF, 'root_tree', root['sha'])
    monkeypatch.setitem(PROOF, 'reports_tree', reports['sha'])
    monkeypatch.setattr(remote_verify_process, 'run', lambda value, **kw: {'state': 'success', 'proof': copy.deepcopy(PROOF)})
    calls = []
    def transport(value, *, alive):
        assert alive() and not connection.in_atomic_block
        calls.append(copy.deepcopy(value))
        if value['mode'] == 'observe':
            return {'state': 'success', 'proof': {'repository_node': 'R_12', 'repository_number': 12,
                'ref_node': 'REF_12_main', 'qualified_ref': 'refs/heads/main', 'expected_parent': PROOF['base'],
                'root': root, 'reports': reports}}
        return successful(value['request'])
    monkeypatch.setattr(publisher_process, 'run', transport)
    client = login(ctx['actor'])
    studio = ctx['studio']; chat = ctx['session']
    base = f'{live_server.url}/s/{studio.org.slug}/{studio.slug}'
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', str(tmp_path))); artifacts.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={'width': 390 if phone else 1600, 'height': 844 if phone else 900})
        context.add_cookies([{'name': name, 'value': cookie.value, 'url': live_server.url} for name, cookie in client.cookies.items()])
        page = context.new_page(); errors = []; posts = []; file_reads = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('request', lambda r: posts.append(r.url) if r.method == 'POST' and r.url.endswith('/publish-report') else None)
        page.on('request', lambda r: file_reads.append(r.url) if '/files/' in r.url else None)
        page.goto(base + f'/chat?conversation={chat.pk}')
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review')):
            open_publication_review(page, page.locator(f'#privateWorkList li[data-work="{source.pk}"]'))
        expect(page.locator('#compactStatus')).to_contain_text('Checking')
        expect(page.locator('#compactStatus')).to_have_attribute('data-state', 'busy')
        private_preview.run_once()
        assert review_preparation.process_next()
        expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.', timeout=15000)
        expect(page.locator('#compactStatus')).to_have_attribute('data-state', 'ready')
        page.locator('#compactChange').click()
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review')) as restricted:
            page.locator('input[name=compactAccess][value=private]').check()
        assert restricted.value.status == 202
        assert private_preview.run_once()
        assert review_preparation.process_next()
        expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.', timeout=15000)
        page.locator('#compactGroups').get_by_role('button', name='Add existing groups', exact=False).first.click()
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review')):
            page.locator('#compactGroups').get_by_role('checkbox', name='Finance', exact=False).check()
        private_preview.run_once()
        assert review_preparation.process_next()
        expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.', timeout=15000)
        page.keyboard.press('Escape'); page.locator('#compactChange').click()
        expect(page.locator('#compactAccessSummary')).to_have_text('Restricted · 1 selected group')
        assert not page.locator('#compactTechnical').evaluate('n => n.open')
        assert page.locator('#compactPublication iframe').count() == 0
        assert file_reads == [] and not SourceDisclosureConfirmation.objects.exists()
        review = SourceReview.objects.get(pk=ReviewPreparation.objects.filter(state='done').latest('created_at').review_id)
        assert [str(v) for v in review.content['audience']['grants']] == [str(grant.pk)]
        size = 'phone' if phone else 'desktop'
        for theme in ('light', 'dark'):
            page.evaluate("theme => { document.documentElement.dataset.theme=theme; document.querySelector('[data-console-shell]').dataset.consoleTheme=theme; }", theme)
            page.locator('#compactHeading').scroll_into_view_if_needed()
            page.screenshot(path=str(artifacts / f'integrated-{size}-{theme}.png'), animations='disabled')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            if phone:
                page.locator('#compactBack').scroll_into_view_if_needed()
                page.screenshot(path=str(artifacts / f'integrated-{size}-footer-{theme}.png'), animations='disabled')
        # Drop only the response after the actual HTTP adapter committed admission.
        def lose_response(route):
            response = route.fetch()
            assert response.status == 202, response.text()
            route.abort('failed')
        page.route('**/reviews/*/publish-report', lose_response)
        page.locator('#compactApproval').check(); page.locator('#compactPublish').click()
        expect(page.locator('#compactStatus')).to_contain_text('Waiting to publish…', timeout=15000)
        expect(page.locator('#compactStatus')).to_have_attribute('data-busy', 'true')
        expect(page.locator('#compactProgress li').nth(0)).to_have_attribute('data-step-state', 'active')
        expect(page.locator('#compactProgress li').nth(1)).to_have_attribute('data-step-state', 'pending')
        expect(page.locator('#compactProgress li').nth(2)).to_have_attribute('data-step-state', 'pending')
        assert PublicationOperation.objects.count() == 1 and len(posts) == 1
        page.evaluate('sessionStorage.clear()'); page.reload()
        # Restored native work opens the report pane; use its visible toolbar.
        expect(page.locator('#publicationReviewOpen')).to_be_visible()
        page.locator('#publicationReviewOpen').click()
        expect(page.locator('#compactStatus')).to_contain_text('Waiting to publish…')
        assert worker.process_next()
        page.locator('#compactBack').click(); page.locator('#publicationReviewOpen').click()
        expect(page.locator('#compactStatus')).to_have_text('Making the report available in the portal…')
        expect(page.locator('#compactProgress li').nth(0)).to_have_attribute('data-step-state', 'done')
        expect(page.locator('#compactProgress li').nth(1)).to_have_attribute('data-step-state', 'done')
        expect(page.locator('#compactProgress li').nth(2)).to_have_attribute('data-step-state', 'active')
        assert not NativeReportArtifact.objects.exists()
        assert NativeActivationOperation.objects.count() == 1
        activation.process_next()
        page.locator('#compactBack').click(); page.locator('#publicationReviewOpen').click()
        expect(page.locator('#compactStatus')).to_have_text('Report published', timeout=15000)
        expect(page.locator('#compactStatus')).to_have_attribute('data-state', 'success')
        expect(page.locator('#compactStatus')).to_have_attribute('data-busy', 'false')
        expect(page.locator('#compactProgress li').nth(0)).to_have_attribute('data-step-state', 'done')
        expect(page.locator('#compactProgress li').nth(1)).to_have_attribute('data-step-state', 'done')
        expect(page.locator('#compactProgress li').nth(2)).to_have_attribute('data-step-state', 'done')
        expect(page.locator('#compactCancel')).to_be_hidden()
        expect(page.locator('#compactCancelHelp')).to_be_hidden()
        artifact = NativeReportArtifact.objects.get()
        assert ReportPermissionGrant.objects.get(report=artifact.report).grant_id == grant.pk
        assert not SourceDisclosureConfirmation.objects.exists() and file_reads == []
        assert len(posts) == 1 and [v['mode'] for v in calls].count('publish') == 1
        assert not worker.process_next()
        status = client.get(base.replace(live_server.url, '') + f'/api/assistant/sessions/{chat.pk}/publication-flows/{PublicationOperation.objects.get().pk}').json()
        assert status['live'] and status['repository_saved']
        report_url = status['availability']['report_url']
        allowed = login(member)
        assert allowed.get(report_url).status_code == 200
        assert allowed.get(base.replace(live_server.url, '') + f'/api/assistant/sessions/{chat.pk}/work').status_code in (403, 404)
        denied = login(unrelated)
        assert denied.get(report_url).status_code in (403, 404)
        assert errors == []
        browser.close()
