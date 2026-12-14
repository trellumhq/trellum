# ruff: noqa: F401,F811
"""Chromium journeys with synthetic source/controller/package seams only."""
import os
import subprocess
import uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from django.db import connections
from unittest.mock import patch
import pytest
from django.db import connection
from django.template import engines
from django.utils import timezone
from playwright.sync_api import sync_playwright, expect
from apps.assistant import agent_runs, regeneration, remote_verify_process, private_preview
from apps.assistant.analysis_models import AnalysisCandidate
from apps.assistant.tests.test_regeneration_adapters import (
    existing, native, ctx, backend, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query, FILES, proof,
)
from apps.assistant.tests.test_workspace_browser import workspace_browser
from apps.assistant.tests.test_private_preview_browser import open_navigation, row
from apps.assistant.tests.test_generated_data_retention import aged, copies
from apps.assistant import generated_data_retention as expiry

ARTIFACTS = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-regeneration-browser'))


def capture(page, name):
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / name))
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('viewport', [(1600, 900), pytest.param((390, 844), marks=pytest.mark.heavy)])
def test_private_regeneration_retains_keep_draft_and_never_sends(workspace_browser, viewport, grant_studio, monkeypatch):
    page, base, session, turns, errors = workspace_browser
    from apps.studios.models import StudioMembership
    StudioMembership.objects.filter(user=session.user, studio=session.studio).update(role='developer')
    context = dict(studio=session.studio, actor=session.user, session=session)
    policy = expiry.Policy('synthetic-private-browser', 7, timezone.now())
    monkeypatch.setattr(expiry, '_effective_policy', lambda org: policy)
    source, revision, candidate = aged(context)
    _, output, _ = copies(context, source, revision, candidate)
    assert expiry.sweep_page(org_id=session.org_id)['payload_rows'] == 3
    page.set_viewport_size(dict(width=viewport[0], height=viewport[1]))
    page.goto(base + f'/chat?conversation={session.pk}')
    page.locator('#assistantInput').fill('My existing unsent request')
    open_navigation(page)
    row(page, (source, revision, candidate)).locator('.assistant-work-open').click()
    expect(page.locator('#privateReportStatus')).to_have_text('Generated data expired. Your source is saved.')
    capture(page, f'private-expired-{viewport[0]}.png')
    page.get_by_role('button', name='Regenerate / Open in Chat', exact=True).click()
    expect(page.locator('#assistantInput')).to_have_value(__import__('re').compile('My existing unsent request.*Regenerate this retained work', __import__('re').S))
    capture(page, f'private-unsent-{viewport[0]}.png')
    assert not turns and not errors
    source.refresh_from_db()
    assert source.kept_revision_id == revision.pk and source.kept_preview_id == output.pk


@pytest.mark.django_db(transaction=True)
def test_edit_active_native_report_in_private_chat(live_server, existing, login, monkeypatch, settings):
    from django.urls import reverse
    from apps.assistant import llm
    from apps.assistant.native_replacement_models import NativeSourceImport
    from apps.assistant.tests.qualification_workspace import _followup

    context, report, artifact = existing[:3]
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(report.studio.org_id)]
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    prior = artifact.receipt_identity, artifact.content_digest, artifact.content
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        if not calls:
            draft, = _followup(system)['selected_drafts']
            assert 'create_private_source' not in {s['name'] for s in schemas}
            name, args = 'rename_private_report', {
                'work_id': draft['work_id'], 'expected_revision': draft['revision_id'], 'title': 'Private edit'}
            calls.append(name)
            yield {'type': 'response', 'blocks': [{'type': 'tool_use', 'id': f'call-{len(calls)}',
                   'name': name, 'input': args}], 'stop_reason': 'tool_use',
                   'usage': {'input_tokens': 0, 'output_tokens': 0}}
        else:
            assert messages[-1]['name'] == 'rename_private_report' and not messages[-1].get('is_error')
            calls.append('reply')
            yield {'type': 'response', 'blocks': [{'type': 'text',
                   'text': 'Your renamed revision is saved privately.'}], 'stop_reason': 'end_turn',
                   'usage': {'input_tokens': 0, 'output_tokens': 0}}

    monkeypatch.setattr(llm, '_adapter', lambda _: provider)
    client = login(context['actor'])
    report_url = live_server.url + reverse('report-page', kwargs={
        'org_slug': report.studio.org.slug, 'studio_slug': report.studio.slug, 'slug': report.slug})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={'width': 1600, 'height': 900})
        page.context.add_cookies([{'name': k, 'value': v.value, 'url': live_server.url} for k, v in client.cookies.items()])
        page.goto(report_url)
        trigger = page.get_by_text('Options', exact=True)
        edit = page.get_by_role('button', name='Open in Chat', exact=True)
        trigger.click()
        expect(edit).to_be_visible()
        assert edit.evaluate("el => getComputedStyle(el.parentElement).position === 'fixed'")
        capture(page, 'native-private-edit-desktop.png')
        page.set_viewport_size({'width': 390, 'height': 844})
        page.goto(report_url)
        trigger.click()
        expect(edit).to_be_visible()
        capture(page, 'native-private-edit-mobile.png')
        edit.focus()
        page.keyboard.press('Escape')
        expect(trigger).to_be_focused()
        expect(edit).to_be_hidden()
        trigger.click()
        expect(edit).to_be_visible()
        page.locator('[data-native-report] h1').click()
        expect(edit).to_be_hidden()
        page.set_viewport_size({'width': 1600, 'height': 900})
        page.goto(report_url)
        assert not NativeSourceImport.objects.exists()
        page.get_by_text('Options', exact=True).click()
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/regenerate')) as admission:
            page.get_by_role('button', name='Open in Chat', exact=True).click()
        assert admission.value.status == 202
        with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': proof(FILES)}):
            assert regeneration.process_next()
        page.wait_for_url('**/chat?conversation=*&editPrivate=1')
        expect(page.locator('[data-regeneration-chat-notice]')).to_contain_text('repository source is ready')
        page.locator('#assistantInput').fill('Rename this private report to Private edit.')
        page.get_by_role('button', name='Attach private draft').click()
        expect(page.locator('#assistantContextChips [data-kind="work"]')).to_have_count(1)
        expect(page.locator('#assistantInput')).to_have_value('Rename this private report to Private edit.')
        page.locator('#assistantSend').click()
        expect(page.locator('#assistantMessages')).to_contain_text('Your renamed revision is saved privately.')
        browser.close()
    assert calls == ['rename_private_report', 'reply']
    imported = NativeSourceImport.objects.get()
    first, edited = imported.work.revisions.order_by('number')
    assert edited.parent_id == first.pk
    assert {f['path']: f['content'] for f in first.content} == {f['path']: f['content'] for f in FILES}
    assert any(f['path'].endswith('/report.yaml') and 'Private edit' in f['content'] for f in edited.content)
    artifact.refresh_from_db()
    report.refresh_from_db()
    assert report.name == 'Existing' and report.data_expired_at is None
    assert (artifact.receipt_identity, artifact.content_digest, artifact.content) == prior


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('viewport', [(1600, 900), pytest.param((390, 844), marks=pytest.mark.heavy)])
def test_native_owned_handoff_review_replacement_and_unavailable(live_server, existing, backend, login, monkeypatch, assistant_config, viewport):
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    context, report, artifact = existing[:3]
    type(report).objects.filter(pk=report.pk).update(data_expired_at=timezone.now())
    client = login(context['actor'])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        bc = browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]})
        bc.add_cookies([{'name': n, 'value': c.value, 'url': live_server.url} for n, c in client.cookies.items()])
        page = bc.new_page(); errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        base = f'{live_server.url}/s/{context["studio"].org.slug}/{context["studio"].slug}'
        # Use the canonical named route; slash redirects vary by route layout.
        from django.urls import reverse
        report_url = live_server.url + reverse('report-page', kwargs={'org_slug': context['studio'].org.slug, 'studio_slug': context['studio'].slug, 'slug': report.slug})
        assistant_config.enabled = False
        assistant_config.save(update_fields=['enabled'])
        page.goto(report_url)
        expect(page.locator('[data-native-report]')).to_contain_text('The AI assistant is disabled for this organization.')
        expect(page.get_by_role('link', name='Open AI settings', exact=True)).to_have_attribute(
            'href', reverse('org-assistant', kwargs={'org_slug': context['studio'].org.slug}))
        expect(page.get_by_role('button', name='Regenerate', exact=True)).to_have_count(0)
        capture(page, f'native-ai-disabled-{viewport[0]}.png')
        assistant_config.enabled = True
        assistant_config.save(update_fields=['enabled'])
        page.goto(report_url)
        expect(page.get_by_role('button', name='Regenerate', exact=True)).to_be_visible()
        capture(page, f'native-expired-{viewport[0]}.png')
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/regenerate')) as admission:
            page.get_by_role('button', name='Regenerate', exact=True).click()
        assert admission.value.status == 202, admission.value.text()
        expect(page.locator('[data-regeneration-status]')).to_contain_text('Preparing')
        capture(page, f'native-preparing-{viewport[0]}.png')
        from apps.assistant.native_replacement_models import NativeSourceImport
        imported = NativeSourceImport.objects.get()
        with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': proof(FILES)}):
            regeneration.process_next()
        expect(page.locator('[data-regeneration-status]')).to_contain_text('Source saved')
        chat = page.locator('[data-regeneration-chat]').get_attribute('href')
        page.goto(live_server.url + chat)
        expect(page.locator('[data-regeneration-chat-notice]')).to_contain_text('Execution is unavailable')
        capture(page, f'native-runtime-unavailable-{viewport[0]}.png')
        page.locator('#assistantInput').fill('Preserve this draft')
        page.get_by_role('button', name='Open source / Prepare prompt').click()
        expect(page.locator('#assistantInput')).to_have_value(__import__('re').compile('Preserve this draft.*Regenerate', __import__('re').S))
        imported.refresh_from_db()
        current = context | {'session': imported.session}
        revision = imported.work.revisions.get()
        run, _ = agent_runs.admit_run(imported.work_id, revision, kind='report', idempotency_key=str(uuid.uuid4()), **current)
        def build():
            try:
                return backend[0].run_once(run, **current)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as worker:
            assert worker.submit(build).result(timeout=30).code == 'succeeded'
        page.reload()
        open_navigation(page)
        entry = page.locator('#privateWorkList li[data-work="' + str(imported.work_id) + '"]')
        entry.locator('summary').click()
        entry.get_by_role('button', name='Review publication', exact=True).click()
        expect(page.locator('#publicationNew')).to_have_text('Prepare replacement review')
        page.locator('#publicationNew').click()
        expect(page.locator('#publicationStatus')).to_contain_text('Checking')
        assert private_preview.run_once()
        regeneration.process_next()
        expect(page.locator('#publicationFiles button')).to_have_count(len(FILES))
        for file in page.locator('#publicationFiles button').all():
            with page.expect_response(lambda r: '/files/' in r.url and r.request.method == 'GET') as exact_file:
                file.click()
            assert exact_file.value.status == 200
            expect(page.locator('#publicationFilePath')).to_have_text(exact_file.value.json()['path'])
        capture(page, f'native-exact-review-{viewport[0]}.png')
        page.locator('#publicationAcknowledgement').check()
        page.locator('#publicationConfirm').click()
        expect(page.locator('#publicationPublish')).to_have_text('Use repository source for replacement')
        with patch('apps.assistant.publication_operations.browser_current'):
            page.locator('#publicationPublish').click()
            expect(page.locator('#publicationStatus')).to_contain_text('Replacing')
            regeneration.process_next()
            expect(page.locator('#publicationStatus')).to_contain_text('Report replaced')
        capture(page, f'native-replaced-{viewport[0]}.png')
        # A definite failed import is terminal; polling never re-admits it.
        type(report).objects.filter(pk=report.pk).update(data_expired_at=timezone.now())
        page.goto(live_server.url + reverse('report-page', kwargs={'org_slug': context['studio'].org.slug, 'studio_slug': context['studio'].slug, 'slug': report.slug}))
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/regenerate')):
            page.get_by_role('button', name='Regenerate', exact=True).click()
        with patch.object(remote_verify_process, 'run', return_value={'state': 'failure'}):
            regeneration.process_next()
        expect(page.locator('[data-regeneration-status]')).to_contain_text('needs input')
        capture(page, f'native-needs-input-{viewport[0]}.png')
        expect(page.get_by_role('button', name='Start new source import')).to_be_enabled()
        page.goto(live_server.url + page.locator('[data-regeneration-chat]').get_attribute('href'))
        expect(page.locator('[data-regeneration-chat-notice]')).to_contain_text('needs input')
        capture(page, f'chat-needs-input-{viewport[0]}.png')
        assert not errors, errors
        browser.close()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('viewport', [(1600, 900), pytest.param((390, 844), marks=pytest.mark.heavy)])
def test_actual_main_notice_pattern_comparison(live_server, existing, login, monkeypatch, viewport):
    """Main has no native host or Chat workspace; compare its ordinary notice/shell."""
    from django.http import HttpResponse
    from django.template import Engine, RequestContext
    from apps.reports import native_delivery
    context, report = existing[:2]
    type(report).objects.filter(pk=report.pk).update(data_expired_at=timezone.now())
    client = login(context['actor'])
    baseline = os.environ.get('TRELLUM_UI_BASELINE_REF')
    if not baseline:
        pytest.skip('Set TRELLUM_UI_BASELINE_REF to the explicit UI comparison baseline.')
    baseline = subprocess.check_output(['git', 'rev-parse', '--verify', baseline + '^{commit}'], text=True).strip()
    main_base = subprocess.check_output(['git', 'show', baseline + ':templates/base.html'], text=True)
    main_notice = subprocess.check_output(['git', 'show', baseline + ':templates/report_data_expired.html'], text=True)
    current = engines['django'].engine
    engine = Engine(dirs=current.dirs, libraries=current.libraries,
        context_processors=current.context_processors,
        loaders=[('django.template.loaders.locmem.Loader', {'base.html': main_base}),
                 'django.template.loaders.filesystem.Loader', 'django.template.loaders.app_directories.Loader'])
    def render_main(request, template, values):
        return HttpResponse(engine.from_string(main_notice).render(RequestContext(request, values | {
            'prefix': f'/s/{context["studio"].org.slug}/{context["studio"].slug}',
            'org_name': context['studio'].org.name, 'studio_name': context['studio'].name,
            'can_rebuild': False})))
    monkeypatch.setattr(native_delivery, 'render', render_main)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        bc = browser.new_context(viewport={'width': viewport[0], 'height': viewport[1]})
        bc.add_cookies([{'name': n, 'value': c.value, 'url': live_server.url} for n, c in client.cookies.items()])
        page = bc.new_page()
        def main_asset(route):
            name = route.request.url.split('/static/', 1)[1].split('?', 1)[0]
            result = subprocess.run(['git', 'show', baseline + ':static/' + name], capture_output=True)
            if result.returncode == 0:
                mime = 'text/css' if name.endswith('.css') else 'text/javascript' if name.endswith('.js') else None
                route.fulfill(status=200, body=result.stdout, content_type=mime)
            else:
                route.continue_()
        page.route('**/static/**', main_asset)
        from django.urls import reverse
        page.goto(live_server.url + reverse('report-page', kwargs={'org_slug': context['studio'].org.slug, 'studio_slug': context['studio'].slug, 'slug': report.slug}))
        expect(page.get_by_role('heading', name="This report's data has been deleted")).to_be_visible()
        capture(page, f'main-ordinary-expiry-{viewport[0]}.png')
        browser.close()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_lost_handoff_hidden_poll_read_recovery_and_cancel(live_server, existing, login, monkeypatch, assistant_config):
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    context, report = existing[:2]
    type(report).objects.filter(pk=report.pk).update(data_expired_at=timezone.now())
    client = login(context['actor'])
    from django.urls import reverse
    from apps.assistant.native_replacement_models import NativeSourceImport
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        bc = browser.new_context(viewport={'width': 1600, 'height': 900})
        # LAN HTTP exposes getRandomValues but does not expose randomUUID.
        bc.add_init_script("Object.defineProperty(crypto, 'randomUUID', {value: undefined})")
        bc.add_cookies([{'name': n, 'value': c.value, 'url': live_server.url} for n, c in client.cookies.items()])
        page = bc.new_page(); writes = []; reads = []
        def lose_response(route):
            writes.append(route.request.method)
            assert route.fetch().status == 202
            route.abort('failed')
        report_url = live_server.url + reverse('report-page', kwargs={'org_slug': context['studio'].org.slug, 'studio_slug': context['studio'].slug, 'slug': report.slug})
        from apps.orgs.models import Organization
        page.goto(report_url)
        assistant_config.share_report_source = False
        assistant_config.save(update_fields=['share_report_source'])
        with page.expect_response(lambda response: response.request.method == 'POST' and response.url.endswith('/regenerate')) as denied:
            page.get_by_role('button', name='Regenerate', exact=True).click()
        assert denied.value.status == 403
        expect(page.locator('[data-regeneration-status]')).to_contain_text('current access does not permit')
        expect(page.get_by_role('button', name='Regenerate', exact=True)).to_be_disabled()
        assistant_config.share_report_source = True
        assistant_config.save(update_fields=['share_report_source'])
        Organization.objects.filter(pk=context['studio'].org_id).update(chat_limit=1)
        page.reload()
        expect(page.get_by_role('button', name='Regenerate', exact=True)).to_be_enabled()
        with page.expect_response(lambda response: response.request.method == 'POST' and response.url.endswith('/regenerate')) as refused:
            page.get_by_role('button', name='Regenerate', exact=True).click()
        assert refused.value.status == 409 and refused.value.json()['code'] == 'chat_limit_reached'
        expect(page.get_by_role('button', name='Start new source import', exact=True)).to_be_enabled()
        page.reload()
        expect(page.get_by_role('button', name='Regenerate', exact=True)).to_be_enabled()
        assert not NativeSourceImport.objects.exists()
        Organization.objects.filter(pk=context['studio'].org_id).update(chat_limit=200)
        page.route('**/api/assistant/reports/*/regenerate', lose_response)
        page.get_by_role('button', name='Regenerate', exact=True).click()
        expect(page.locator('[data-regeneration-chat]')).to_be_visible(timeout=10000)
        assert writes == ['POST'] and NativeSourceImport.objects.count() == 1
        operation = str(NativeSourceImport.objects.get().pk)
        # Exercise the persisted-page lifecycle, without replaying admission.
        with page.expect_response(lambda response: response.request.method == 'GET' and response.url.endswith('/regenerate/' + operation)):
            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true})); window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
        assert writes == ['POST']
        page.goto(live_server.url + page.locator('[data-regeneration-chat]').get_attribute('href'))
        expect(page.locator('[data-regeneration-chat-notice]')).to_contain_text('Preparing repository source')
        open_navigation(page)
        other_chat = page.locator('#chatHistoryList a[data-conversation="' + str(context['session'].pk) + '"]')
        expect(other_chat).to_be_visible()
        assert 'regeneration=' not in other_chat.get_attribute('href')
        other_chat.click()
        expect(page.locator('[data-regeneration-chat-notice]')).to_be_hidden()
        assert 'regeneration=' not in page.url
        page.go_back()
        expect(page.locator('[data-regeneration-chat-notice]')).to_contain_text('Preparing repository source')
        page.on('request', lambda request: reads.append(request.url) if '/native-imports/' in request.url and request.method == 'GET' else None)
        page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,get:()=>true}); document.dispatchEvent(new Event('visibilitychange'))")
        baseline = len(reads)
        page.wait_for_timeout(1300)  # Targeted heavy timing check: one poll period.
        assert len(reads) == baseline
        page.route('**/native-imports/*', lambda route: route.fulfill(status=503, content_type='application/json', body='{"error":"temporarily unavailable"}') if route.request.method == 'GET' else route.continue_())
        page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,get:()=>false}); document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator('[data-regeneration-chat-notice]')).to_contain_text('Reconnecting')
        capture(page, 'chat-status-error-1600.png')
        page.unroute('**/native-imports/*')
        expect(page.get_by_role('button', name='Cancel source import')).to_be_visible(timeout=10000)
        page.get_by_role('button', name='Cancel source import').click()
        expect(page.locator('[data-regeneration-chat-notice]')).to_contain_text('cancelled')
        assert NativeSourceImport.objects.get().state == 'cancelled'
        with patch('apps.assistant.native_source.run_once', side_effect=AssertionError('Cancelled import replay')):
            regeneration.process_next()
        assert writes == ['POST']
        capture(page, 'chat-cancelled-1600.png')
        browser.close()
