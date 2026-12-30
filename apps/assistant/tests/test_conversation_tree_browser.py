"""Conversation tree and shared native interaction; synthetic providers/results only."""
import json
import os
import re
from pathlib import Path
import uuid

import pytest
from playwright.sync_api import expect

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import private_preview as previews
from apps.assistant.models import AssistantSession
from apps.assistant.tests.test_workspace_browser import author_workspace_browser, workspace_browser  # noqa: F401
from apps.assistant.tests.test_private_preview_browser import setup_reports
from apps.assistant.tests.private_preview_fixtures import installed_package, trusted_install, fast_renderer  # noqa: F401

ARTIFACTS = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-conversation-tree-review'))


def capture(page, name):
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / name), full_page=False, animations='disabled')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def navigation(page):
    toggle = page.locator('[data-console-toggle]')
    if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()


def choose(page, item):
    navigation(page)
    page.locator(f'#privateWorkList li[data-work="{item[0].pk}"] .assistant-work-open').click()


def prepare_reports(old):
    ctx, one, two = setup_reports(old)
    for item in (one, two):
        previews.admit(str(item[2].pk), idempotency_key=str(uuid.uuid4()), **ctx)
        assert previews.run_once()
    return ctx, one, two


@pytest.mark.django_db(transaction=True)
def test_tree_two_reports_overlay_queue_keep_and_back(author_workspace_browser, fast_renderer):
    page, base, old, turns, errors = author_workspace_browser
    ctx, one, two = prepare_reports(old)
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantWorkOutputs .assistant-output-card')).to_have_count(2)
    assert page.locator('[data-assistant-workspace] .assistant-workspace-history').count() == 0
    expect(page.locator('.tl-console-sidebar #chatHistoryList')).to_be_visible()
    expect(page.locator('[data-console-nav-group="studio-settings"]')).to_have_count(0)
    page.locator('#assistantInput').fill('A conversation draft to preserve')
    capture(page, 'two-outputs-desktop.png')
    choose(page, one)
    native = page.frame_locator('#privateReportFrame iframe')
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    expect(page.locator('[data-assistant-mount]')).to_be_hidden()
    assert page.locator('#privateReportPane').bounding_box()['width'] > 1250
    expect(page.locator('#privateReportSelect')).to_be_enabled()
    # Native filter/search state is restored by the fixed package adapter.
    native.locator('.fw-table-search').fill('alpha')
    expect(native.locator('tbody tr')).to_have_count(1)
    page.wait_for_function("Object.keys(sessionStorage).some(k => k.startsWith('trellum-report-view:'))")
    page.locator('#privateReportChat').click()
    expect(page.locator('#assistantInput')).to_have_value('A conversation draft to preserve')
    chat = page.locator('[data-assistant-mount]')
    layout = page.locator('#privateChatLayout')
    expect(layout).to_have_text('Float chat')
    pane = page.locator('#privateReportPane').bounding_box()
    assert pane['x'] + pane['width'] <= chat.bounding_box()['x']
    send = page.locator('#assistantSend').bounding_box()
    assert send['y'] + send['height'] <= page.viewport_size['height']
    capture(page, 'report-docked-desktop.png')
    layout.click()
    expect(layout).to_have_text('Dock chat')
    pane = page.locator('#privateReportPane').bounding_box()
    assert pane['x'] + pane['width'] > chat.bounding_box()['x']
    capture(page, 'report-overlay-desktop.png')
    layout.click()
    expect(page.locator('#assistantInput')).to_have_value('A conversation draft to preserve')
    page.locator('#privateOverlayClose').click()
    page.locator('#privateReportSelect').click()
    with page.expect_response(lambda r: '/assistant/context?' in r.url) as resolved:
        native.locator('.fw-kpi-card').press('Enter')
    assert resolved.value.status == 200
    choice = resolved.value.json()['results'][0]
    assert choice['work_id'] == str(one[0].pk)
    assert choice['revision'] == str(one[1].pk)
    assert choice['id'] != str(one[0].pk)
    assert resolved.value.request.headers['x-trellum-chat-purpose'] == 'workspace'
    expect(page.locator('#assistantContextChips')).to_contain_text('Total')
    expect(page.locator('#assistantInput')).to_have_value('A conversation draft to preserve')
    expect(page.locator('#assistantInput')).to_be_visible()
    page.locator('#assistantInput').fill('Explain this total')
    page.locator('#privateQueueDraft').click()
    expect(page.locator('#privateQueueCount')).to_have_text('1')
    assert turns == []  # Queue has no execution side effect.
    page.locator('#privateOverlayClose').click()
    page.locator('#privateReportQueue').click()
    expect(page.locator('#privateQueueList textarea')).to_have_value('Explain this total')
    page.locator('#privateQueueUse').click()
    expect(page.locator('#assistantInput')).to_have_value('Synthetic revenue preview · Total: Explain this total')
    page.locator('#privateOverlayClose').click()
    page.locator('#privateReportKeep').click()
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    choose(page, two)
    expect(page.locator('#privateReportFrame iframe[title*="Synthetic audience preview"]')).to_be_visible(timeout=15000)
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1, timeout=15000)
    expect(native.locator('.fw-kpi-value')).to_have_text('1.0k')
    page.go_back()
    expect(page.locator('#privateReportFrame iframe[title*="Synthetic revenue preview"]')).to_be_visible(timeout=15000)
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1, timeout=15000)
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    expect(native.locator('.fw-table-search')).to_have_value('alpha')
    page.reload()
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    expect(native.locator('.fw-table-search')).to_have_value('alpha')
    page.locator('#privateReportChat').click()
    expect(page.locator('#assistantInput')).to_have_value('Synthetic revenue preview · Total: Explain this total')
    assert page.locator('#privateReportFrame iframe').get_attribute('sandbox') == 'allow-scripts'
    assert errors == [] and turns == []


@pytest.mark.django_db(transaction=True)
def test_draft_report_links_answer_preserves_text_and_waits_for_send(
        author_workspace_browser, assistant_config, monkeypatch):
    from apps.assistant import private_runtime
    page, base, old, turns, errors = author_workspace_browser
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())
    type(assistant_config).objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    old.state['transcript'].extend([
        {'role': 'user', 'content': 'Revenue by day'},
        {'role': 'assistant', 'content': 'Results\n\n| Day | Gross |\n| --- | --- |\n| Friday | 100 |'},
    ])
    old.save(update_fields=['state'])
    page.goto(base + f'/chat?conversation={old.pk}')
    button = page.locator('.assistant-draft-report')
    expect(button).to_be_visible()
    field = page.locator('#assistantInput')
    field.fill('Break it out by region.')
    button.click()
    button.click()
    assert field.input_value().count('Build a new private report') == 1
    assert field.input_value().endswith('Break it out by region.')
    expect(page.locator('#assistantReplyExcerpt')).to_contain_text('Results')
    assert not errors and not turns
    capture(page, 'draft-from-table.png')
    type(assistant_config).objects.filter(pk=assistant_config.pk).update(actions_enabled=False)
    page.reload()
    expect(page.locator('#assistantInput')).to_be_enabled()
    expect(button).to_be_hidden()


@pytest.mark.django_db(transaction=True)
def test_previous_next_versions_preserve_kept_preview_and_pin_url(author_workspace_browser, fast_renderer):
    from apps.assistant import work
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
    page, base, old, turns, errors = author_workspace_browser
    ctx = {'studio': old.studio, 'actor': old.user, 'session': old}
    ready_repo(old.studio)
    one = synthetic_candidate(ctx, title='Baseline')
    first = previews.admit(one[2], idempotency_key='baseline', **ctx)
    assert previews.run_once()
    previews.keep(first.pk, **ctx)
    revision = work.append_revision(one[0], parent_revision=one[1],
        files=[{'path': 'report.py', 'content': '# changed'}], **ctx)
    two = synthetic_candidate(ctx, revision=revision, title='Edited')
    previews.admit(two[2], idempotency_key='changed', **ctx)
    assert previews.run_once()
    page.goto(base + f'/chat?conversation={old.pk}')
    choose(page, two)
    frame = page.locator('#privateReportFrame iframe')
    expect(frame).to_have_attribute('title', re.compile('Edited'))
    previous = page.locator('#privateReportPrevious')
    expect(previous).to_contain_text('Previous v1')
    previous.click()
    expect(frame).to_have_attribute('title', re.compile('Baseline'))
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    assert 'preparation=' + str(first.pk) in page.url
    page.reload()
    expect(frame).to_have_attribute('title', re.compile('Baseline'))
    next_button = page.locator('#privateReportNext')
    expect(next_button).to_contain_text('Next v2')
    next_button.click()
    expect(frame).to_have_attribute('title', re.compile('Edited'))
    expect(page.locator('#privateReportKeep')).to_have_text('Keep this version')
    assert 'preparation=' not in page.url
    assert not errors and not turns
    capture(page, 'report-versions.png')


@pytest.mark.django_db(transaction=True)
def test_context_purpose_wire_and_removable_refs(workspace_browser, report_row):
    page, base, old, turns, errors = workspace_browser
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    page.locator('#assistantInput').fill('Summarize the referenced report')
    with page.expect_response(lambda r: '/assistant/context?' in r.url) as discovered:
        page.locator('#assistantAddContext').click()
    response = discovered.value
    assert response.status == 200
    assert response.headers['cache-control'] == 'private, no-store'
    assert response.request.headers['x-trellum-chat-purpose'] == 'workspace'
    choice = response.json()['results'][0]
    assert choice['report'] == report_row.slug
    ref = {key: choice[key] for key in ('kind', 'id', 'revision')}
    assert ref['id'] != str(report_row.pk)
    page.get_by_role('button', name=choice['label'], exact=True).click()
    expect(page.locator('#assistantInput')).to_have_value('Summarize the referenced report')
    page.reload()
    expect(page.locator('#assistantInput')).to_be_enabled()
    expect(page.locator('#assistantContextChips')).to_contain_text(choice['label'])
    page.get_by_role('button', name='Remove context: ' + choice['label']).click()
    expect(page.locator('#assistantContextChips button')).to_have_count(0)
    page.locator('#assistantAddContext').click()
    page.get_by_role('button', name=choice['label'], exact=True).click()
    with page.expect_request(lambda r: r.method == 'POST' and r.url.endswith('/message')) as submitted:
        page.locator('#assistantSend').click()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    body = submitted.value.post_data_json
    assert body['purpose'] == 'workspace' and body['context_refs'] == [ref]
    assert submitted.value.headers['x-trellum-chat-purpose'] == 'workspace'
    session = AssistantSession.objects.get(pk=old.pk)
    assert session.purpose == 'workspace' and session.state['_turn_context_refs'] == [ref]
    assert turns == ['Summarize the referenced report']
    # A picker-issued selector must fail after actual report revocation, before
    # the fake provider is called. Revocation clears visible private state.
    page.locator('#assistantAddContext').click()
    page.get_by_role('button', name=choice['label'], exact=True).click()
    page.locator('#assistantInput').fill('Unsent question before context revocation')
    type(report_row).objects.filter(pk=report_row.pk).update(present_in_scan=False)
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/message')) as denied:
        page.locator('#assistantSend').click()
    assert denied.value.status == 403
    expect(page.locator('#assistantSystemStatus')).to_be_visible()
    expect(page.locator('#assistantSystemStatus')).to_contain_text('Conversation context is unavailable or changed.')
    expect(page.locator('#assistantMessages')).to_be_empty()
    expect(page.locator('#assistantInput')).to_have_value('')
    expect(page.locator('#assistantInput')).to_be_disabled()
    expect(page.locator('#assistantContextChips button')).to_have_count(0)
    assert turns == ['Summarize the referenced report'] and errors == []


@pytest.mark.django_db(transaction=True)
def test_new_context_session_reopens_and_submits_same_signed_reference(workspace_browser, report_row):
    page, base, old, turns, errors = workspace_browser
    page.locator('#assistantInput').fill('A question attached before the first send')
    with page.expect_response(lambda r: '/assistant/context?' in r.url) as discovered:
        page.locator('#assistantAddContext').click()
    choice = discovered.value.json()['results'][0]
    ref = {key: choice[key] for key in ('kind', 'id', 'revision')}
    page.get_by_role('button', name=choice['label'], exact=True).click()
    current = AssistantSession.objects.exclude(pk=old.pk).get()
    page.wait_for_url(f'**/chat?conversation={current.pk}')
    assert current.purpose == 'workspace' and current.transcript == []
    page.reload()
    expect(page.locator('#assistantInput')).to_be_enabled()
    expect(page.locator('#assistantInput')).to_have_value('A question attached before the first send')
    expect(page.locator('#assistantContextChips')).to_contain_text(choice['label'])
    with page.expect_request(lambda r: r.method == 'POST' and r.url.endswith('/message')) as submitted:
        page.locator('#assistantSend').click()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    assert submitted.value.url.endswith(f'/sessions/{current.pk}/message')
    assert submitted.value.post_data_json['context_refs'] == [ref]
    assert AssistantSession.objects.count() == 2
    assert turns == ['A question attached before the first send'] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_mobile_chat_two_outputs_full_report_overlay_and_portal_form(author_workspace_browser, fast_renderer, login, org_admin):
    page, base, old, turns, errors = author_workspace_browser
    ctx, one, two = prepare_reports(old)
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantWorkOutputs .assistant-output-card')).to_have_count(2)
    capture(page, 'two-outputs-mobile.png')
    page.locator('#assistantInput').fill('Unsent mobile question')
    capture(page, 'chat-mobile.png')
    choose(page, one)
    native = page.frame_locator('#privateReportFrame iframe')
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    expect(page.locator('[data-assistant-mount]')).to_be_hidden()
    capture(page, 'report-mobile.png')
    page.locator('#privateReportChat').click()
    expect(page.locator('#assistantInput')).to_have_value('Unsent mobile question')
    assert page.locator('#assistantInput').bounding_box()['y'] < 844
    capture(page, 'report-overlay-mobile.png')
    page.locator('#privateOverlayClose').click()
    navigation(page)
    page.locator('#privateChatView').click()
    expect(page.locator('#assistantInput')).to_have_value('Unsent mobile question')
    # Use an ordinary existing form with its real shared save handler.
    client = login(org_admin)
    page.context.add_cookies([{'name': name, 'value': cookie.value, 'url': base.split('/s/')[0]} for name, cookie in client.cookies.items()])
    page.once('dialog', lambda d: d.accept())
    page.goto(base + '/settings/repo')
    expect(page.locator('form[data-settings-save]').first).to_be_visible()
    capture(page, 'portal-form-mobile.png')
    page.set_viewport_size({'width': 1600, 'height': 900})
    expect(page.locator('.tl-console-sidebar')).to_have_attribute('aria-hidden', 'false')
    capture(page, 'portal-form-desktop.png')
    assert errors == [] and turns == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_late_selection_context_cannot_change_another_report_draft(author_workspace_browser, fast_renderer):
    page, base, old, turns, errors = author_workspace_browser
    ctx, one, two = prepare_reports(old)
    held = []
    page.route('**/assistant/context?*', lambda route: held.append(route))
    page.goto(base + f'/chat?conversation={old.pk}')
    choose(page, one)
    expect(page.locator('#privateReportSelect')).to_be_enabled()
    page.locator('#privateReportSelect').click()
    page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-card').press('Enter')
    expect(page.locator('#assistantInput')).to_be_visible()
    assert held
    page.locator('#assistantInput').fill('Draft for the next report')
    choose(page, two)
    expect(page.locator('#privateReportFrame iframe[title*="Synthetic audience preview"]')).to_be_visible(timeout=15000)
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1, timeout=15000)
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('1.0k')
    held.pop().fulfill(json={'results': [{'kind': 'work', 'id': 'signed-old-work', 'work_id': str(one[0].pk),
                                        'revision': str(one[1].pk), 'label': 'Old report'}]})
    page.locator('#privateReportChat').click()
    expect(page.locator('#assistantInput')).to_have_value('Draft for the next report')
    expect(page.locator('#assistantContextChips button')).to_have_count(0)
    assert errors == [] and turns == []


@pytest.mark.django_db(transaction=True)
def test_report_questions_real_handoff_is_empty_and_reissues_context(
    author_workspace_browser, report_row, fast_renderer,
):
    from apps.assistant import context_refs, work
    from apps.assistant.models import PreparedPreview
    from apps.reports.native_models import NativeReportArtifact

    page, base, old, turns, errors = author_workspace_browser
    ctx, one, _two = prepare_reports(old)
    output = PreparedPreview.objects.get(candidate=one[2])
    # Seed a frozen published artifact from the installed test renderer. Every
    # browser request, including the report host, context and handoff, is real.
    NativeReportArtifact.objects.create(report=report_row, receipt_identity=uuid.uuid4(),
        renderer=output.renderer, content=output.content, content_digest=work.digest(output.content),
        byte_count=len(json.dumps(output.content, ensure_ascii=True).encode()),
        commit='a' * 40, tree='b' * 40, review_digest='c' * 64)
    question = AssistantSession.objects.create(user=old.user, org=old.org, studio=old.studio,
        purpose='report_qa', scope='report', report=report_row,
        state={'transcript': [{'role': 'assistant', 'content': 'Private report question history'}],
               '_source_disclosure': {'must_not_transfer': True}})
    page.evaluate("([key, id]) => localStorage.setItem('assistant_session_id_v2', JSON.stringify({[key]:id}))",
                  [f'{old.org.slug}/{old.studio.slug}/report_qa/{report_row.slug}', question.pk])
    page.goto(base + f'/r/{report_row.slug}/')
    expect(page.locator('[data-native-frame] iframe')).to_have_count(1)
    page.locator('#assistantAsk').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Private report question history')
    page.locator('#assistantInput').fill('Keep my report question draft separate')
    assert AssistantSession.objects.filter(purpose='workspace').count() == 1
    discovery, handoffs = [], []
    def forward_context(route):
        response = route.fetch()
        discovery.append((response.status, response.json()))
        route.fulfill(response=response)
    def forward_handoff(route):
        response = route.fetch()
        handoffs.append((route.request, response.status, response.json()))
        route.fulfill(response=response)
    page.route('**/assistant/context?*', forward_context)
    page.route('**/sessions/*/handoff', forward_handoff)
    page.locator('#assistantEditWorkspace').click()
    page.wait_for_url('**/chat?conversation=*')
    assert discovery[0][0] == 200 and handoffs[0][1] == 201
    selector = {k: discovery[0][1]['results'][0][k] for k in ('kind', 'id', 'revision')}
    assert handoffs[0][0].post_data_json == {'report_ref': selector}
    assert handoffs[0][0].headers['x-trellum-chat-purpose'] == 'report_qa'
    metadata = handoffs[0][2]
    assert metadata['purpose'] == 'workspace' and metadata['transcript'] == []
    assert metadata['report'] is None and metadata['id'] not in (old.pk, question.pk)
    page.wait_for_url(f'**/chat?conversation={metadata["id"]}')
    expect(page.locator('.assistant-empty')).to_have_text('What would you like to do?')
    expect(page.locator('#assistantInput')).to_have_value('')
    expect(page.locator('#assistantContextChips')).to_contain_text(report_row.name)
    destination = AssistantSession.objects.get(pk=metadata['id'])
    assert destination.state.get('_source_disclosure') is None
    assert destination.transcript == []
    attached = destination.to_full()['context_refs'][0]
    assert attached['id'] != selector['id'] and attached['revision'] == selector['revision']
    assert context_refs.resolve([{k: attached[k] for k in ('kind', 'id', 'revision')}],
        studio=old.studio, actor=old.user, session=destination)[0]['report'] == report_row.slug
    question.refresh_from_db()
    assert question.transcript == [{'role': 'assistant', 'content': 'Private report question history'}]
    assert question.state['_source_disclosure'] == {'must_not_transfer': True}
    capture(page, 'handoff-empty-workspace-desktop.png')
    page.go_back()
    page.locator('#assistantAsk').click()
    expect(page.locator('#assistantInput')).to_have_value('Keep my report question draft separate')
    assert turns == [] and errors == []


@pytest.mark.parametrize('viewport', [
    pytest.param({'width': 1600, 'height': 900}, id='desktop'),
    pytest.param({'width': 390, 'height': 844}, id='phone', marks=pytest.mark.heavy),
])
@pytest.mark.django_db(transaction=True)
def test_compact_tree_icons_actions_focus_and_refresh(workspace_browser, fast_renderer, viewport):
    from apps.assistant import work
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
    from apps.studios.models import StudioMembership

    page, base, old, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    page.set_viewport_size(viewport)
    old.title = 'Revenue trends and customer retention across regions'
    old.save(update_fields=['title'])
    ctx = {'studio': old.studio, 'actor': old.user, 'session': old}
    ready_repo(old.studio)
    title = 'Regional revenue and customer retention overview'
    one = synthetic_candidate(ctx, title=title)
    two = synthetic_candidate(ctx, title='Operations pulse')
    jobs = []
    for item in (one, two):
        jobs.append(previews.admit(str(item[2].pk), idempotency_key=str(uuid.uuid4()), **ctx))
        assert previews.run_once()
    previews.keep(jobs[0].pk, **ctx)
    work.append_revision(one[0], parent_revision=one[1], files=[{'path': 'report.py', 'content': '# revised synthetic source'}], **ctx)
    analysis, _ = work.create_work(files=[{'path': 'analysis.py', 'content': '# synthetic analysis source'}], **ctx)
    held = []
    page.route('**/previews/*/content', lambda route: held.append(route))
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#privateWorkList > li')).to_have_count(3)
    navigation(page)
    history = page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]')
    expect(history).to_contain_text(old.title)
    expect(history).to_have_attribute('aria-current', 'true')
    for control in (history, page.locator('#chatNew'), page.locator('#privateChatView')):
        expect(control.locator('svg[aria-hidden="true"][focusable="false"]')).to_have_count(1)
    rows = page.locator('#privateWorkList > li')
    expect(rows.locator('.assistant-work-open > svg')).to_have_count(3)
    first = page.locator(f'#privateWorkList > li[data-work="{one[0].pk}"]')
    second = page.locator(f'#privateWorkList > li[data-work="{two[0].pk}"]')
    expect(first).to_contain_text(title)
    expect(first.locator('.assistant-work-badge')).to_have_text('Changed')
    expect(second.locator('.assistant-work-badge')).to_have_text('Draft')
    expect(page.locator(f'li[data-work="{analysis.pk}"] .assistant-work-badge')).to_have_text('Draft')
    with page.expect_request(lambda r: r.url.endswith('/content')):
        first.locator('.assistant-work-open').click()
    navigation(page)
    expect(first.locator('.assistant-work-open')).to_have_attribute('aria-current', 'page')
    expect(first).to_have_class(re.compile(r'\bis-selected\b'))
    expect(page.locator('#privateWorkDetail')).to_contain_text('Changes not kept')
    expect(page.locator('#privateWorkDetail')).to_contain_text('Latest source v2')
    expect(page.locator('#privateWorkDetail')).to_contain_text('Kept source v1')
    original_url = page.url
    trigger = second.locator('summary')
    menu = second.locator('.assistant-work-menu')
    trigger.focus()
    trigger.press('Enter')
    expect(menu).to_be_visible()
    expect(trigger).to_have_attribute('aria-expanded', 'true')
    page.keyboard.press('Tab')
    expect(menu.get_by_role('button', name='Review publication', exact=True)).to_be_focused()
    # The ready preview delivery refreshes work metadata while its sibling's
    # action panel is open. Neither selection nor keyboard focus may be lost.
    assert held
    with page.expect_response(lambda r: r.url.endswith('/work') or '/work?' in r.url):
        held.pop().fulfill(json=previews.deliver(jobs[0].pk, **ctx))
    expect(page.locator('#privateReportFrame iframe')).to_have_count(1)
    expect(menu.get_by_role('button', name='Review publication', exact=True)).to_be_focused()
    expect(trigger).to_have_attribute('aria-expanded', 'true')
    expect(first.locator('.assistant-work-open')).to_have_attribute('aria-current', 'page')
    expect(first).to_have_class(re.compile(r'\bis-selected\b'))
    expect(page.locator('#privateWorkDetail')).to_contain_text('This exact output is kept.')
    box = menu.bounding_box()
    assert box['x'] >= 0 and box['x'] + box['width'] <= viewport['width']
    assert box['y'] >= 0 and box['y'] + box['height'] <= viewport['height']
    for control in (trigger, first.locator('.assistant-work-open'), menu.locator('button').first):
        assert control.bounding_box()['height'] >= 44
    assert trigger.bounding_box()['width'] >= 44
    if viewport['width'] == 390:
        assert page.locator('#chatSearch').evaluate('(n) => getComputedStyle(n).fontSize') == '16px'
    else:
        assert page.locator('.tl-console-sidebar').bounding_box()['width'] == 280
    size = f"{viewport['width']}x{viewport['height']}"
    capture(page, f'compact-tree-menu-{size}.png')
    page.keyboard.press('Escape')
    expect(menu).to_be_hidden()
    expect(trigger).to_be_focused()
    if viewport['width'] == 390:
        expect(page.locator('[data-console-shell]')).to_have_class(re.compile(r'\bis-open\b'))
    trigger.press('Space')
    expect(menu).to_be_visible()
    trigger.press('Space')
    expect(menu).to_be_hidden()
    # Pointer/touch-sized disclosure works without hover or selecting work.
    trigger.click()
    expect(menu).to_be_visible()
    page.locator('#chatSearch').click()
    expect(menu).to_be_hidden()
    expect(first.locator('.assistant-work-open')).to_have_attribute('aria-current', 'page')
    first.locator('.assistant-work-open').scroll_into_view_if_needed()
    capture(page, f'compact-tree-{size}.png')
    first.locator('summary').click()
    capture(page, f'quiet-selected-menu-{size}.png')
    page.keyboard.press('Escape')
    page.locator('#privateWorkDetail').scroll_into_view_if_needed()
    capture(page, f'quiet-selected-detail-{size}.png')
    assert page.url == original_url
    assert type(one[0]).objects.filter(pk__in=[one[0].pk, two[0].pk, analysis.pk]).count() == 3
    assert errors == [] and turns == []


@pytest.mark.django_db(transaction=True)
def test_quiet_status_exact_output_pin_and_detail_lifecycle(author_workspace_browser, fast_renderer):
    from apps.assistant import work
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate

    page, base, old, turns, errors = author_workspace_browser
    ctx = {'studio': old.studio, 'actor': old.user, 'session': old}
    ready_repo(old.studio)
    one = synthetic_candidate(ctx)
    first = previews.admit(str(one[2].pk), idempotency_key=str(uuid.uuid4()), **ctx)
    assert previews.run_once()
    previews.keep(first.pk, **ctx)
    analysis, revision = work.create_work(files=[{'path': 'analysis.py', 'content': '# analysis'}], **ctx)
    work.keep_revision(analysis, revision, **ctx)
    page.goto(base + f'/chat?conversation={old.pk}')
    row = page.locator(f'#privateWorkList > li[data-work="{one[0].pk}"]')
    detail = page.locator('#privateWorkDetail')
    expect(row.locator('.assistant-work-badge')).to_have_text('Kept')
    expect(detail).to_be_hidden()
    choose(page, one)
    expect(detail).to_contain_text('Kept in this chat')
    expect(detail).to_contain_text('This exact output is kept.')
    # A second output for the SAME source and candidate has a different pin.
    second = previews.admit(str(one[2].pk), idempotency_key=str(uuid.uuid4()), **ctx)
    assert previews.run_once()
    assert second.pk != first.pk
    page.reload()
    expect(row.locator('.assistant-work-badge')).to_have_text('Changed')
    expect(detail).to_contain_text('Changes not kept')
    expect(detail).to_contain_text('Latest source v1')
    expect(detail).to_contain_text('Kept source v1')
    expect(detail).to_contain_text('This output is not the kept output.')
    row.locator('summary').click()
    row.get_by_role('button', name='Open kept v1', exact=True).click()
    expect(detail).to_contain_text('This exact output is kept.')
    expect(row.locator('.assistant-work-badge')).to_have_text('Changed')
    page.locator('#privateChatView').click()
    expect(detail).to_be_hidden()
    expect(row).not_to_have_class('is-selected')
    page.locator(f'li[data-work="{analysis.pk}"] .assistant-work-open').click()
    expect(detail).to_contain_text('Kept in this chat')
    expect(detail).to_contain_text('(source only)')
    expect(detail).not_to_contain_text('Viewing output')
    page.locator('#privateChatView').click()
    choose(page, one)
    page.once('dialog', lambda dialog: dialog.accept())
    row.locator('summary').click()
    row.get_by_role('button', name='Discard', exact=True).click()
    expect(row).to_have_count(0)
    expect(detail).to_be_hidden()
    page.locator('#chatNew').click()
    expect(detail).to_be_hidden()
    page.goto(base + f'/chat?conversation={old.pk}&work={analysis.pk}')
    expect(detail).to_contain_text('(source only)')
    # An authoritative refusal clears the selected work and its details.
    page.route('**/work?page=*', lambda route: route.fulfill(status=403, json={'error': 'Unavailable'}))
    page.reload()
    expect(page.locator('#privateWorkList > li')).to_have_count(0)
    expect(detail).to_be_hidden()
    assert errors == [] and turns == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_quiet_detail_pagination_and_obsolete_conversation_reply(workspace_browser):
    from apps.assistant import work

    page, base, old, turns, errors = workspace_browser
    ctx = {'studio': old.studio, 'actor': old.user, 'session': old}
    ready_repo(old.studio)
    items = [work.create_work(files=[{'path': 'analysis.py', 'content': '# source'}], **ctx)[0]
             for _ in range(26)]
    page.goto(base + f'/chat?conversation={old.pk}')
    detail = page.locator('#privateWorkDetail')
    page.locator(f'li[data-work="{items[-1].pk}"] .assistant-work-open').click()
    expect(detail).to_contain_text('Working draft')
    expect(detail).to_contain_text('configured cleanup may remove it')
    with page.expect_response(lambda response: response.url.endswith('/work?page=2')) as next_page:
        page.locator('#workNext').click()
    payload = next_page.value.json()
    expect(detail).to_be_hidden()
    expect(page.locator('#privateWorkList > li')).to_have_count(1)
    page.locator('#workPrevious').click()
    expect(page.locator('#privateWorkList > li')).to_have_count(25)
    expect(detail).to_contain_text('Working draft')
    held = []
    page.route('**/work?page=2', lambda route: held.append(route))
    page.locator('#workNext').click()
    expect(detail).to_be_hidden()
    page.locator('#chatNew').click()
    expect(detail).to_be_hidden()
    assert held
    held.pop().fulfill(json=payload)
    expect(page.locator('#privateWorkList > li')).to_have_count(0)
    expect(detail).to_be_hidden()
    assert errors == [] and turns == []
