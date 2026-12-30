"""Real Django/PostgreSQL journey with only the model-turn boundary replaced."""
import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright
from django.db import connection

from apps.assistant import llm, turn_stream
from apps.assistant.models import AssistantSession
from apps.assistant.tests.private_preview_fixtures import fast_renderer, installed_package, trusted_install  # noqa: F401
from apps.assistant.tests.test_message_sse import fake_llm  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401

ARTIFACTS = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-chat-slice-review'))
REAL_STREAM = llm.stream_turn
EVIDENCE = {
    'kind': 'source_query', 'query_id': '11111111-1111-1111-1111-111111111111',
    'columns': ['region', 'total'], 'rows': [['North', 42]], 'rows_returned': 1,
    'query': 'SELECT region, total FROM analytics.sales', 'truncated': False,
}


def ensure_work_overview(page, *, opened=True):
    """Reach the flat work list through the shared phone navigation drawer."""
    toggle = page.locator('[data-console-toggle]')
    if toggle.is_visible() and (toggle.get_attribute('aria-expanded') == 'true') != opened:
        if opened:
            toggle.click()
        else:
            page.locator('#consoleSidebar [data-console-close]').click()


def open_publication_review(page, row=None):
    ensure_work_overview(page)
    if row is None:
        row = page.locator('#privateWorkList > li').filter(has=page.get_by_role(
            'button', name='Review publication', exact=True, include_hidden=True))
        expect(row).to_have_count(1)
    expect(row).to_be_visible()
    actions = row.locator('details')
    if not actions.evaluate('(node) => node.open'):
        actions.locator('summary').click()
    row.get_by_role('button', name='Review publication', exact=True).click()


@pytest.fixture
def workspace_browser(live_server, viewer, org, studio_tree, login, assistant_config, monkeypatch):
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    streams = []
    stream_type = turn_stream.TurnStream

    def track_stream(events):
        stream = stream_type(events)
        streams.append(stream)
        return stream

    monkeypatch.setattr(turn_stream, 'TurnStream', track_stream)

    turns = []
    def fake_turn(config, state, message, **kwargs):
        turns.append(message)
        state.setdefault('transcript', []).extend([
            {'role': 'user', 'content': message},
            {'role': 'tool', 'provenance': EVIDENCE},
            {'role': 'assistant', 'content': 'Synthetic answer from the model boundary.'},
        ])
        yield {'type': 'source_evidence', 'evidence': EVIDENCE}
        yield {'type': 'text_delta', 'text': 'Synthetic answer from the model boundary.'}
        yield {'type': 'done'}
    monkeypatch.setattr(llm, 'stream_turn', fake_turn)
    old = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree, purpose='workspace', title='Earlier question',
        state={'transcript': [{'role': 'assistant', 'content': 'Earlier private answer'}]})
    client = login(viewer)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={'width': 1600, 'height': 900})
        context.add_cookies([{'name': name, 'value': cookie.value, 'url': live_server.url}
                            for name, cookie in client.cookies.items()])
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        base = f'{live_server.url}/s/{org.slug}/{studio_tree.slug}'
        try:
            page.goto(base + '/chat')
            expect(page.locator('#assistantInput')).to_be_enabled()
            yield page, base, old, turns, errors
        finally:
            browser.close()
            # Accepted turns can still write telemetry after the browser disconnects.
            for stream in streams:
                with stream._changed:
                    finished = stream._changed.wait_for(lambda: stream._finished, timeout=20)
                assert finished, 'Workspace chat turn did not finish before database teardown'


@pytest.fixture
def author_workspace_browser(viewer, studio_tree, request):
    from apps.assistant.tests.repository_fixtures import ready_repo
    ready_repo(studio_tree)
    from apps.studios.models import StudioMembership

    StudioMembership.objects.filter(user=viewer, studio=studio_tree).update(role='developer')
    return request.getfixturevalue('workspace_browser')


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.django_db(transaction=True)
def test_non_json_forbidden_send_is_a_refusal_and_never_replayed(workspace_browser, existing):
    page, base, old, turns, errors = workspace_browser
    if existing:
        page.goto(base + f'/chat?conversation={old.pk}')
        expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    writes = []
    def reject(route):
        if route.request.method != 'POST':
            return route.continue_()
        writes.append(route.request.url)
        route.fulfill(status=403, content_type='text/html', body='<h1>Private gateway diagnostic</h1>')
    path = f'/sessions/{old.pk}/message' if existing else '/sessions'
    page.route('**/api/assistant' + path, reject)
    page.locator('#assistantInput').fill('Revenue for yesterday')
    page.locator('#assistantSend').click()
    status = page.locator('#assistantSystemStatus')
    expect(status).to_contain_text('Chat request refused (403)')
    expect(status).not_to_contain_text('unconfirmed')
    expect(status).not_to_contain_text('Private gateway diagnostic')
    expect(page.locator('#assistantInput')).to_be_disabled()
    assert len(writes) == 1 and not turns and not errors


@pytest.mark.django_db(transaction=True)
def test_new_send_inline_evidence_reopen_reload_back_and_widget(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    expect(page.locator('.assistant-empty')).to_contain_text('Ask about reports and data you can access.')
    assert AssistantSession.objects.count() == 1  # Loading did not POST an empty chat.
    assert page.locator('#assistantPanel').get_attribute('role') == 'region'
    assert page.locator('#assistantAsk, #assistantPill, #assistantClose').count() == 0
    page.locator('#assistantInput').fill('Compare regions')
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    page.wait_for_url('**/chat?conversation=*')
    current = AssistantSession.objects.exclude(pk=old.pk).get()
    assert turns == ['Compare regions']
    assert f'conversation={current.pk}' in page.url
    page.reload()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    page.locator('#assistantInput').fill('An unsent draft')
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    assert page.locator('.assistant-source-evidence').count() == 0
    page.go_back()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    expect(page.locator('#assistantInput')).to_have_value('An unsent draft')
    page.go_forward()
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    page.locator('#chatNew').click()
    expect(page.locator('.assistant-empty')).to_contain_text('Ask about reports and data you can access.')
    assert 'conversation=' not in page.url
    assert AssistantSession.objects.count() == 2
    page.locator(f'#chatHistoryList a[data-conversation="{current.pk}"]').click()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / 'chat-desktop-1600x900.png'), full_page=True)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.locator('#assistantInput').fill('')
    page.goto(base + '/')  # Existing contextual widget, same controller.
    expect(page.locator('#assistantAsk')).to_be_visible()
    page.locator('#assistantAsk').click()
    expect(page.locator('#assistantPanel')).to_be_visible()
    assert page.locator('#assistantPanel').get_attribute('role') == 'dialog'
    assert page.locator('[data-assistant-workspace]').count() == 0
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_submitted_new_chat_draft_is_not_restored_as_another_new_chat(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    page.locator('#assistantInput').fill('A question saved while visiting history')
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    page.locator('#chatNew').click()
    expect(page.locator('#assistantInput')).to_have_value('A question saved while visiting history')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantSend')).to_have_text('Send')
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    page.locator('#chatNew').click()
    expect(page.locator('#assistantInput')).to_have_value('')
    assert turns == ['A question saved while visiting history'] and errors == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("connection_failure", [False, True])
def test_browser_navigation_preserves_pending_source_and_draft(workspace_browser, executor, monkeypatch, connection_failure):
    from apps.assistant import source_continuations, source_queries
    from apps.assistant.models import SourceQuery, SourceReadGrant
    from apps.datasources.models import DataSource
    from apps.assistant.tests.test_provider_runtime import response, tool

    page, base, chat, _, errors = workspace_browser
    source = DataSource.objects.create(studio=chat.studio, name='Warehouse', type='postgres',
        config={'host': 'synthetic.invalid'}, credentials={'user': 'synthetic', 'password': 'test-only'})
    grant = SourceReadGrant.objects.create(studio=chat.studio, datasource=source, enabled=True,
        relations=['analytics.sales'])
    grant.users.add(chat.user)
    calls = []
    def adapter(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            yield response([tool(name='query_source', args={
                'source_id': grant.pk, 'sql': 'SELECT count(*) FROM analytics.sales'})])
        elif connection_failure:
            raise ConnectionError('private synthetic detail')
        else:
            yield response([{'type': 'text', 'text': 'Count completed with limited data.'}])
    monkeypatch.setattr(llm, '_adapter', lambda provider: adapter)
    monkeypatch.setattr(llm, 'stream_turn', REAL_STREAM)
    dialogs, posts = [], []
    page.on('dialog', lambda dialog: (dialogs.append(dialog.type), dialog.accept()))
    page.on('request', lambda request: posts.append(request.post_data_json) if request.url.endswith('/message') else None)
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Count sales')
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-source-progress')).to_contain_text(re.compile('queued|Reading'))
    page.locator('#assistantInput').fill('Draft for later')
    page.get_by_role('link', name='Portal', exact=True).click()
    page.wait_for_url(base + '/')
    job = SourceQuery.objects.get(session=chat)
    assert job.state == SourceQuery.ACCEPTED
    assert source_queries.process_next(worker_id='browser-navigation-synthetic')
    assert source_continuations.process_next()
    page.go_back()
    if connection_failure:
        expect(page.locator('.assistant-error-banner:visible').first).to_contain_text('connection to the model failed')
    else:
        expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    expect(page.locator('#assistantInput')).to_have_value('Draft for later')
    page.reload()
    if connection_failure:
        expect(page.locator('.assistant-error-banner:visible').first).to_contain_text('connection to the model failed')
        expect(page.locator('body')).not_to_contain_text('private synthetic detail')
    expect(page.locator('#assistantInput')).to_have_value('Draft for later')
    expect(page.locator('#assistantMessages .assistant-msg.user')).to_have_count(1)
    assert len(calls) == 2 and executor.execute_query.call_count == 1
    assert [body['message'] for body in posts] == ['Count sales']
    assert not dialogs and not errors


@pytest.mark.django_db(transaction=True)
def test_browser_opens_current_query_evidence_after_explanation_is_cut_off(
    workspace_browser, executor, monkeypatch,
):
    from apps.assistant import source_continuations, source_queries
    from apps.assistant.models import SourceQuery, SourceReadGrant
    from apps.assistant.tests.test_provider_runtime import response, tool
    from apps.assistant.transport import TransportError
    from apps.datasources.models import DataSource

    page, base, chat, _, errors = workspace_browser
    source = DataSource.objects.create(studio=chat.studio, name="Warehouse", type="postgres",
        config={"host": "synthetic.invalid"}, credentials={"user": "synthetic", "password": "test-only"})
    grant = SourceReadGrant.objects.create(studio=chat.studio, datasource=source, enabled=True,
        relations=["analytics.sales"])
    grant.users.add(chat.user)
    calls = []

    def adapter(*args, **kwargs):
        calls.append(1)
        if len(calls) <= 2:
            yield response([tool(name="query_source", id=f"synthetic-read-{len(calls)}", args={
                "source_id": grant.pk,
                "sql": "SELECT count(*) FROM analytics.sales" if len(calls) == 1
                else "SELECT count(*) FROM analytics.sales WHERE amount > 0",
            })])
        else:
            yield {"type": "text_delta", "text": "Partial synthetic explanation"}
            raise TransportError("protocol", "<tool_call><invalid-arguments/></tool_call>")

    monkeypatch.setattr(llm, "_adapter", lambda name: adapter)
    monkeypatch.setattr(llm, "stream_turn", REAL_STREAM)
    posts = []
    page.on("request", lambda request: posts.append(request.post_data_json) if request.url.endswith("/message") else None)
    page.goto(base + f"/chat?conversation={chat.pk}")
    page.locator("#assistantInput").fill("Count sales and positive sales")
    page.locator("#assistantSend").click()
    expect(page.locator(".assistant-source-progress")).to_contain_text(re.compile("queued|Reading"))
    page.locator("#assistantInput").fill("Draft for later")
    earlier = SourceQuery.objects.get(session=chat)
    assert source_queries.process_next(worker_id="browser-synthetic")
    assert source_continuations.process_next()
    current = SourceQuery.objects.get(session=chat, state=SourceQuery.ACCEPTED)
    assert current.pk != earlier.pk

    detail_url = base + f"/api/assistant/sessions/{chat.pk}"
    with page.expect_response(lambda r: r.url == detail_url) as reconciled:
        assert source_queries.process_next(worker_id="browser-synthetic")
        assert source_continuations.process_next()
    assert reconciled.value.json()["interrupted_source_query_id"] == str(current.pk)

    card = page.locator(f'[data-source-query="{current.pk}"]')
    earlier_disclosure = page.locator(f'[data-source-query="{earlier.pk}"] .assistant-source-disclosure')
    result = card.get_by_role("region", name="Source query result")
    banner = page.locator(".assistant-error-banner:visible")
    for reload_page in (False, True):
        if reload_page:
            page.reload()
        expect(banner).to_contain_text("The data source query finished.")
        expect(banner).to_contain_text("The model explanation was interrupted and was not retried.")
        expect(result).to_be_visible()
        expect(result.get_by_role("cell", name="42", exact=True)).to_be_visible()
        expect(earlier_disclosure).to_have_js_property("open", False)
        expect(page.locator("#assistantInput")).to_have_value("Draft for later")
        expect(page.locator("#assistantMessages .assistant-msg.user")).to_have_count(1)
        expect(page.locator("#assistantMessages")).not_to_contain_text("Partial synthetic explanation")
        expect(page.get_by_role("button", name=re.compile("retry", re.I))).to_have_count(0)
    assert "invalid-arguments" not in page.content()
    assert len(calls) == 3 and executor.execute_query.call_count == 2
    assert [body.get("message") for body in posts] == ["Count sales and positive sales"]
    assert not errors


@pytest.mark.django_db(transaction=True)
def test_account_switch_clears_private_draft_and_cannot_create_chat_for_new_user(
    workspace_browser, login, other_viewer,
):
    page, base, old, turns, errors = workspace_browser
    page.locator('#assistantInput').fill('Private draft for the first account')
    # A second tab signed in as someone else; the open page still has its old actor.
    client = login(other_viewer)
    page.context.add_cookies([{'name': name, 'value': cookie.value, 'url': base.split('/s/')[0]}
                             for name, cookie in client.cookies.items()])
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantSystemStatus')).to_contain_text('account changed')
    expect(page.locator('#assistantInput')).to_be_disabled()
    expect(page.locator('#assistantInput')).to_have_value('')
    assert page.locator('#chatHistoryList a').count() == 0
    assert 'Private draft' not in page.locator('#assistantMessages').inner_text()
    assert AssistantSession.objects.count() == 1 and turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_mobile_workspace(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    expect(page.locator('[data-console-toggle]')).to_have_attribute('aria-expanded', 'false')
    page.locator('#assistantInput').fill('Compare regions')
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-source-table td').last).to_have_text('42')
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / 'chat-mobile-390x844.png'), full_page=True)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert page.locator('#assistantInput').bounding_box()['y'] < 844
    page.locator('[data-console-toggle]').click()
    expect(page.locator('#chatNew')).to_be_visible()
    expect(page.locator('#chatSearch')).to_be_visible()
    expect(page.locator('#chatHistoryList a[data-conversation="' + str(old.pk) + '"]')).to_be_visible()
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_returning_to_visible_chat_preserves_reading_position_and_draft(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    old.state = {'transcript': [
        {'role': 'assistant', 'content': f'Answer {i}. ' + 'Details in this private conversation. ' * 20}
        for i in range(20)
    ]}
    old.save(update_fields=['state'])
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Answer 19.')
    page.locator('#assistantInput').fill('A draft while reading')
    messages = page.locator('#assistantMessages')
    messages.evaluate('(node) => { node.scrollTop = 120; }')
    assert messages.evaluate('(node) => node.scrollTop') == 120
    with page.expect_response(lambda r: r.url.endswith(f'/sessions/{old.pk}')):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator('#assistantInput')).to_be_enabled()
    expect(page.locator('#assistantInput')).to_have_value('A draft while reading')
    assert messages.evaluate('(node) => node.scrollTop') == 120
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / 'chat-long-conversation-1600x900.png'), full_page=True)
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('denied_status', [403, 404])
def test_stale_session_read_revocation_and_scope_are_fenced(workspace_browser, denied_status):
    page, base, old, turns, errors = workspace_browser
    held = []
    page.route(f'**/sessions/{old.pk}', lambda route: held.append(route))
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    expect(page.locator('#assistantInput')).to_be_disabled()
    assert page.locator('.assistant-msg').count() == 0
    page.locator('#chatNew').click()
    expect(page.locator('.assistant-empty')).to_contain_text('Ask about reports and data you can access.')
    assert held
    held.pop().fulfill(json={'id': old.pk, 'scope': 'full', 'transcript': [{'role': 'assistant', 'content': 'OBSOLETE PRIVATE ANSWER'}]})
    page.locator('#assistantInput').fill('A new draft')
    assert 'OBSOLETE' not in page.locator('#assistantMessages').inner_text()
    page.route(f'**/sessions/{old.pk}', lambda route: route.fulfill(status=denied_status, json={'error': 'Conversation access changed'}))
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    # Application failures use the shared composer status, not an authored bubble.
    expect(page.locator('#assistantSystemStatus')).to_be_visible()
    expect(page.locator('#assistantSystemStatus')).to_contain_text('unavailable')
    expect(page.locator('#assistantInput')).to_be_disabled()
    expect(page.locator('#assistantInput')).to_have_value('')
    assert page.locator('.assistant-msg').count() == 0
    page.locator('#chatNew').click()
    expect(page.locator('#assistantInput')).to_have_value('A new draft')
    page.route(f'**/sessions/{old.pk}', lambda route: route.fulfill(json={'id': old.pk, 'scope': 'report', 'report': 'one', 'transcript': [{'role': 'assistant', 'content': 'REPORT ONLY'}]}))
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    expect(page.locator('#assistantSystemStatus')).to_contain_text('unavailable in this context')
    assert 'REPORT ONLY' not in page.locator('#assistantMessages').inner_text()
    assert turns == [] and errors == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_busy_switch_confirmation_and_late_stream_are_fenced(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    held = []
    page.route('**/message', lambda route: held.append(route))
    page.locator('#assistantInput').fill('A pending question')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantSend')).to_have_text('Stop')
    page.wait_for_url('**/chat?conversation=*')
    old_link = page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]')
    # Switching conversations while busy works immediately without blocking dialogs.
    old_link.click()
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    assert held
    held.pop().fulfill(body='data: {"type":"text_delta","text":"LATE STREAM MUST STAY HIDDEN"}\n\ndata: {"type":"done"}\n\n', content_type='text/event-stream')
    page.locator('#assistantInput').fill('Draft in the selected chat')
    assert 'LATE STREAM' not in page.locator('#assistantMessages').inner_text()
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_reply_to_message_attaches_composer_bar_and_renders_quote(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    reply_btn = page.locator('#assistantMessages .assistant-msg.assistant .assistant-reply').first
    expect(reply_btn).to_be_visible()
    reply_btn.click()
    expect(page.locator('#assistantReplyBar')).to_be_visible()
    expect(page.locator('#assistantReplyExcerpt')).to_contain_text('Earlier private answer')
    # Clear and re-attach
    page.locator('#assistantReplyClear').click()
    expect(page.locator('#assistantReplyBar')).to_be_hidden()
    reply_btn.click()
    expect(page.locator('#assistantReplyBar')).to_be_visible()
    # Send follow-up and verify reply_to payload + quoted user bubble
    seen_payloads = []
    def handle_msg(route):
        seen_payloads.append(route.request.post_data_json)
        route.fulfill(
            status=200,
            content_type='text/event-stream',
            body='event: turn_start\ndata: {"type":"turn_start"}\n\nevent: text_delta\ndata: {"type":"text_delta","text":"Scoped follow-up."}\n\nevent: done\ndata: {"type":"done"}\n\nevent: turn_end\ndata: {"type":"turn_end"}\n\n',
        )
    page.route('**/sessions/*/message', handle_msg)
    page.locator('#assistantInput').fill('Tell me more about that answer')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantReplyBar')).to_be_hidden()
    expect(page.locator('#assistantMessages .assistant-msg.user .assistant-reply-quote').last).to_contain_text('Earlier private answer')
    assert seen_payloads and seen_payloads[0].get('reply_to') == {'index': 0}
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_analysis_research_brief_toolbar_tables_and_status_badges(workspace_browser):
    import json
    from apps.assistant.tests.repository_fixtures import ready_repo
    from apps.studios.models import StudioMembership

    page, base, old, turns, errors = workspace_browser
    ready_repo(old.studio)
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    page.goto(base + '/chat')
    work_id = '11111111-1111-1111-1111-111111111111'
    rev_id = '22222222-2222-2222-2222-222222222222'
    cand_id = '33333333-3333-3333-3333-333333333333'
    kept_id = '44444444-4444-4444-4444-444444444444'
    result_path = f'/s/demo/casino/api/assistant/sessions/{old.pk}/results/{cand_id}'

    page.route(f'**/sessions/{old.pk}/work?*', lambda route: route.fulfill(
        status=200,
        content_type='application/json',
        body=json.dumps({
            'work': [
                {
                    'id': work_id,
                    'title': 'Monthly Revenue Deep Dive',
                    'label': 'Monthly Revenue Deep Dive',
                    'output_kind': 'analysis',
                    'latest_number': 1,
                    'latest_revision': rev_id,
                    'candidate': cand_id,
                    'result_url': result_path,
                    'generated_at': '2026-11-22T20:00:00Z',
                },
                {
                    'id': kept_id,
                    'title': 'Executive KPI Report',
                    'label': 'Executive KPI Report',
                    'output_kind': 'report',
                    'latest_number': 2,
                    'latest_revision': '55555555-5555-5555-5555-555555555555',
                    'kept_revision_id': '55555555-5555-5555-5555-555555555555',
                    'kept_number': 2,
                },
            ],
            'page': 1,
            'has_more': False,
        }),
    ))
    page.route(f'**/sessions/{old.pk}/results/{cand_id}', lambda route: route.fulfill(
        status=200,
        content_type='application/json',
        body=json.dumps({
            'version': 1,
            'kind': 'analysis_result',
            'tables': [{
                'label': 'Monthly observations',
                'columns': ['MONTH', 'COMPLETED_ORDERS', 'RECORDED_AMOUNT_EUR', 'REFUND_RATE_PCT'],
                'rows': [['2026-08', 12450, 984320.5, 6.82], ['2026-09', 11200, None, 2.1]],
            }],
            'notes': ['Filtered to completed orders across DE and FR Enterprise accounts.'],
        }),
    ))
    page.route('**/context?*', lambda route: route.fulfill(
        status=200,
        content_type='application/json',
        body=json.dumps({
            'results': [{
                'kind': 'work',
                'id': 'signed-work-ref',
                'revision': rev_id,
                'work_id': work_id,
                'label': 'Monthly Revenue Deep Dive',
            }],
        }),
    ))

    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    # Color-coded sidebar badges: Draft (is-draft) and Kept (is-kept)
    draft_badge = page.locator(f'#privateWorkList li[data-work="{work_id}"] .assistant-work-badge')
    kept_badge = page.locator(f'#privateWorkList li[data-work="{kept_id}"] .assistant-work-badge')
    expect(draft_badge).to_have_class('ui-badge assistant-work-badge is-draft')
    expect(kept_badge).to_have_class('ui-badge assistant-work-badge is-kept')

    # Open the Analysis -> Research Brief layout, humanized headers, formatted cells, top notes, no 320px cap
    page.locator(f'#privateWorkList li[data-work="{work_id}"] .assistant-work-open').click()
    expect(page.locator('#privateAnalysisPane')).to_be_visible()
    expect(page.locator('#privateWorkDetail .assistant-work-detail-pill.is-draft')).to_have_text('Working draft')
    expect(page.locator('#privateAnalysisContent .assistant-analysis-notes')).to_contain_text('Filtered to completed orders')
    headers = page.locator('#privateAnalysisContent th').all_inner_texts()
    assert headers == ['Month', 'Completed Orders', 'Recorded Amount (EUR)', 'Refund Rate (%)']
    expect(page.locator('#privateAnalysisContent')).to_contain_text('NULL (missing)')
    assert page.locator('#privateAnalysisContent td.num').count() >= 5
    # Verify nested vertical max-height cap is removed in Analysis pane
    max_h = page.locator('#privateAnalysisContent .assistant-source-table').evaluate('el => getComputedStyle(el).maxHeight')
    assert max_h == 'none'

    # Ask about this analysis attaches the context chip in the composer
    page.locator('#privateAnalysisAsk').click()
    expect(page.locator('#privateAnalysisPane')).to_be_hidden()
    expect(page.locator('#assistantContextChips')).to_contain_text('Monthly Revenue Deep Dive')

    # Re-open and test Build report from this prefills draft when empty
    page.locator(f'#privateWorkList li[data-work="{work_id}"] .assistant-work-open').click()
    page.locator('#privateAnalysisBuildReport').click()
    expect(page.locator('#privateAnalysisPane')).to_be_hidden()
    expect(page.locator('#assistantInput')).to_have_value(re.compile('interactive visual report'))
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_sidebar_three_states_and_in_flight_chat_switch_resume(workspace_browser):
    from datetime import timedelta
    from django.utils import timezone

    page, base, old, turns, errors = workspace_browser
    busy_chat = AssistantSession.objects.create(
        user=old.user, org=old.org, studio=old.studio, purpose='workspace',
        title='Deep research in progress',
        in_flight_until=timezone.now() + timedelta(seconds=120),
        state={'transcript': [{'role': 'user', 'content': 'Analyze Q3 revenue drops'}]},
    )
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')

    busy_li = page.locator(f'#chatHistoryList li:has(a[data-conversation="{busy_chat.pk}"])')
    old_li = page.locator(f'#chatHistoryList li:has(a[data-conversation="{old.pk}"])')
    # State 1 (seen/active) on old, State 2 (working) on busy_chat
    expect(busy_li).to_have_attribute('data-chat-state', 'working')
    expect(busy_li).to_contain_text('Working…')
    expect(old_li).to_have_attribute('data-chat-state', 'seen')

    # Switching into busy_chat immediately shows Thinking + Stop + Waiting for a reply…
    busy_li.locator('a').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Analyze Q3 revenue drops')
    expect(page.locator('#assistantMessages .assistant-thinking')).to_be_visible()
    expect(page.locator('#assistantSend')).to_have_text('Stop')

    # Switch back to old while busy_chat completes on the server -> flips to State 3 (unread)
    old_li.locator('a').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    busy_chat.refresh_from_db()
    busy_chat.in_flight_until = None
    busy_chat.state['transcript'].append({'role': 'assistant', 'content': 'Q3 revenue dipped 4.2% in DE.'})
    busy_chat.save(update_fields=['state', 'in_flight_until', 'updated_at'])

    expect(busy_li).to_have_attribute('data-chat-state', 'unread', timeout=8000)
    expect(busy_li).to_contain_text('New reply')

    # Clicking busy_chat clears unread -> seen and renders the completed answer
    busy_li.locator('a').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Q3 revenue dipped 4.2% in DE.')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    expect(busy_li).to_have_attribute('data-chat-state', 'seen')
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_deeplink_poll_stop_context_reply_and_escape_lifecycle(workspace_browser, report_row):
    from datetime import timedelta
    from django.utils import timezone

    page, base, old, _, errors = workspace_browser
    sibling = AssistantSession.objects.create(
        user=old.user, org=old.org, studio=old.studio, purpose='workspace', title='Sibling chat',
        state={'transcript': [{'role': 'assistant', 'content': 'Sibling answer'}]},
    )

    # 1. Deep-link with empty localStorage does not mark sibling chats unread.
    expect(page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]')).to_be_visible()
    page.evaluate('localStorage.clear()')
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator(f'#chatHistoryList li:has(a[data-conversation="{sibling.pk}"])')).to_have_attribute('data-chat-state', 'seen')

    # 2. pollInFlight preserves context chips and Thinking..., recovers from 503 and visibilitychange.
    poll_count = [0]
    in_flight = [True]

    def handle_session(route):
        url = route.request.url
        if route.request.method == 'GET' and f'/sessions/{old.pk}' in url and '/work' not in url:
            poll_count[0] += 1
            if poll_count[0] == 2:
                route.fulfill(status=503, json={'error': 'Temporary outage'})
                return
            transcript = list(old.state['transcript'])
            if not in_flight[0]:
                transcript.append({'role': 'assistant', 'content': 'Completed after 503 recovery'})
            route.fulfill(json={
                'id': old.pk, 'title': old.title, 'scope': 'full', 'purpose': 'workspace',
                'report': None, 'alert_title': None,
                'transcript': transcript,
                'usage': {'input_tokens': 0, 'output_tokens': 0, 'cost_usd': 0},
                'in_flight': in_flight[0],
                'private_run_pending': None, 'private_continuation': None,
                'source_pending': None, 'context_refs': [],
            })
            return
        route.continue_()

    page.route(f'**/api/assistant/sessions/{old.pk}*', handle_session)
    page.route(
        '**/api/assistant/context?*',
        lambda route: route.fulfill(json={
            'results': [
                {'kind': 'report', 'id': report_row.slug, 'label': 'Sales v1', 'revision': 'rev-1', 'detail': 'v1'},
            ],
        }),
    )
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('.assistant-thinking')).to_be_visible()

    # Attach context chip while pollInFlight is running, verify chip & Thinking... survive poll + 503.
    page.locator('#assistantAddContext').click()
    expect(page.locator('#assistantContextPicker .assistant-context-choice').first).to_be_visible()
    page.locator('#assistantContextPicker .assistant-context-choice').first.click()
    expect(page.locator('.assistant-context-chip')).to_have_count(1)
    # Wait past poll #2 (503) and wake up cleanly via visibilitychange with finished transcript.
    page.wait_for_timeout(2300)
    assert poll_count[0] >= 2
    expect(page.locator('.assistant-context-chip')).to_have_count(1)
    expect(page.locator('.assistant-thinking')).to_be_visible()
    in_flight[0] = False
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator('#assistantMessages')).to_contain_text('Completed after 503 recovery')
    expect(page.locator('.assistant-context-chip')).to_have_count(1)

    # Duplicate kind+id with newer revision deduplicates in place.
    page.route(
        '**/api/assistant/context?*',
        lambda route: route.fulfill(json={
            'results': [
                {'kind': 'report', 'id': report_row.slug, 'label': 'Sales v2', 'revision': 'rev-2', 'detail': 'v2'},
            ],
        }),
    )
    page.locator('#assistantAddContext').click()
    expect(page.locator('#assistantContextPicker .assistant-context-choice').first).to_be_visible()
    page.locator('#assistantContextPicker .assistant-context-choice').first.click()
    expect(page.locator('.assistant-context-chip')).to_have_count(1)
    expect(page.locator('.assistant-context-chip-label').first).to_have_text('Sales v2')

    # Escape closes open picker without closing authoring overlay.
    page.locator('[data-assistant-workspace]').evaluate("n => n.classList.add('authoring-overlay-open')")
    page.locator('#assistantAddContext').click()
    expect(page.locator('#assistantContextPicker')).to_be_visible()
    page.keyboard.press('Escape')
    expect(page.locator('#assistantContextPicker')).to_be_hidden()
    assert page.locator('[data-assistant-workspace].authoring-overlay-open').count() == 1

    # 3. Reply bar preserved across clarify submit, cleared on Escape without closing authoring overlay.
    page.unroute(f'**/api/assistant/sessions/{old.pk}*')
    msg_calls = [0]

    def clarify_and_stop(route):
        url = route.request.url
        if route.request.method == 'POST' and url.endswith(f'/sessions/{old.pk}/message'):
            body = route.request.post_data_json or {}
            if body.get('cancel_turn'):
                route.fulfill(json={'ok': True})
                return
            msg_calls[0] += 1
            if msg_calls[0] == 1:
                route.fulfill(
                    status=200,
                    content_type='text/event-stream',
                    body=(
                        'event: text_delta\ndata: {"type":"text_delta","text":"Clarification (assistant-authored):\\n\\nWhich?"}\n\n'
                        'event: done\ndata: {"type":"done","stop_reason":"stop","clarification":{"fields":["s"],"questions":[{"id":"s","header":"S","question":"Pick?","options":[{"label":"All"}]}]}}\n\n'
                        'event: turn_end\ndata: {"type":"turn_end"}\n\n'
                    ),
                )
            elif msg_calls[0] == 2:
                route.fulfill(
                    status=200,
                    content_type='text/event-stream',
                    body='event: text_delta\ndata: {"type":"text_delta","text":"Clarified answer"}\n\nevent: done\ndata: {"type":"done"}\n\nevent: turn_end\ndata: {"type":"turn_end"}\n\n',
                )
            elif msg_calls[0] == 3:
                route.fulfill(status=409, json={'code': 'busy', 'error': 'busy'})
            else:
                route.fulfill(
                    status=200,
                    content_type='text/event-stream',
                    body='event: text_delta\ndata: {"type":"text_delta","text":"Retried after 409 busy"}\n\nevent: done\ndata: {"type":"done"}\n\nevent: turn_end\ndata: {"type":"turn_end"}\n\n',
                )
            return
        route.continue_()

    page.route(f'**/api/assistant/sessions/{old.pk}/message', clarify_and_stop)
    page.locator('#assistantInput').fill('Ask for clarification')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantClarify')).to_be_visible()
    page.locator('.assistant-msg.assistant .assistant-reply').first.click()
    expect(page.locator('#assistantReplyBar')).to_be_visible()
    page.locator('#assistantClarify .assistant-clarify-opt').first.click()
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantClarify')).to_be_hidden()
    expect(page.locator('#assistantReplyBar')).to_be_visible()

    page.locator('#assistantInput').focus()
    page.keyboard.press('Escape')
    expect(page.locator('#assistantReplyBar')).to_be_hidden()
    assert page.locator('[data-assistant-workspace].authoring-overlay-open').count() == 1

    # 3b. Stop during open stream sets _stoppedSid and retries immediately on 409 busy.
    page.evaluate(r"""() => {
      window.__openHang = false;
      const origFetch = window.fetch;
      window.fetch = (url, opts) => {
        if (window.__openHang && String(url).endsWith('/message') && opts && opts.method === 'POST') {
          const b = JSON.parse(opts.body || '{}');
          if (!b.cancel_turn) {
            window.__openHang = false;
            const stream = new ReadableStream({
              start(ctrl) {
                window.__hangCtrl = ctrl;
                ctrl.enqueue(new TextEncoder().encode('event: turn_start\ndata: {"type":"turn_start"}\n\n'));
                if (opts.signal) opts.signal.addEventListener('abort', () => { try { ctrl.close(); } catch (_) {} });
              }
            });
            return Promise.resolve(new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }));
          }
        }
        return origFetch(url, opts);
      };
      window.__openHang = true;
    }""")
    page.locator('#assistantInput').fill('Hanging request')
    page.locator('#assistantSend').click()
    page.wait_for_function('() => !!window.__hangCtrl')
    page.locator('#assistantSend').click()  # Stop
    expect(page.locator('#assistantSend')).to_have_text('Send')
    page.locator('#assistantInput').fill('Immediate re-send')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Retried after 409 busy')

    # 4. ensureSession survives context tab switch while POST /sessions is pending.
    page.locator('#chatNew').click()
    page.evaluate("""() => {
      window.__sessionCreates = 0;
      const origFetch = window.fetch;
      window.fetch = (url, opts) => {
        if (String(url).endsWith('/api/assistant/sessions') && opts && opts.method === 'POST') {
          window.__sessionCreates++;
          return new Promise((resolve) => {
            window.__resolveSessionCreate = () => resolve(new Response(JSON.stringify({
              id: 99991, title: 'Created live', scope: 'full', purpose: 'workspace', report: null,
              transcript: [], usage: {}, in_flight: false, context_refs: []
            }), { status: 201, headers: { 'Content-Type': 'application/json' } }));
          });
        }
        return origFetch(url, opts);
      };
    }""")
    page.route(
        '**/api/assistant/context?*',
        lambda route: route.fulfill(json={'results': [{'kind': 'work', 'id': 'w1', 'label': 'W1', 'revision': 'r1'}]}),
    )
    page.locator('#assistantAddContext').click()
    work_tab = page.locator('#assistantContextPicker .assistant-context-tab[data-kind="work"]')
    if work_tab.count():
        work_tab.click()
    assert page.evaluate('() => window.__sessionCreates <= 1')
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_analysis_formatting_toolbar_work_discard_popstate_and_compact_recovery(workspace_browser, fast_renderer):
    from apps.assistant import private_preview as previews, work
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
    from apps.assistant.tests.test_source_review import FILES
    from apps.studios.models import StudioMembership

    page, base, chat, _, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='admin')
    cand_1 = '33333333-3333-3333-3333-333333333331'
    cand_2 = '33333333-3333-3333-3333-333333333332'
    cand_src = '33333333-3333-3333-3333-333333333333'
    chat.state = {
        'transcript': [
            {'role': 'user', 'content': 'Compare outputs'},
            {'role': 'tool', 'private_result': {'work': 'work-1', 'candidate': cand_1,
                            'title': 'Analysis One', 'kind': 'analysis',
                            'result_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/results/{cand_1}'}},
            {'role': 'assistant', 'content': 'First analysis finding text'},
            {'role': 'tool', 'private_result': {'work': 'work-2', 'candidate': cand_2,
                            'title': 'Analysis Two', 'kind': 'analysis',
                            'result_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/results/{cand_2}'}},
            {'role': 'assistant', 'content': 'Second analysis finding text'},
        ]
    }
    chat.save(update_fields=['state'])

    works = [
        {'id': 'work-1', 'output_kind': 'analysis', 'title': 'Analysis One', 'label': 'Analysis One',
         'latest_revision': 'rev-1', 'candidate': cand_1,
         'result_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/results/{cand_1}',
         'preparation': None, 'pending_preparation': None, 'kept_preparation': None,
         'preview_number': 1, 'latest_number': 1, 'conversation': chat.pk},
        {'id': 'work-source', 'output_kind': 'source', 'title': 'Source Helper', 'label': 'Source Helper',
         'latest_revision': None, 'candidate': None, 'preparation': None,
         'result_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/results/{cand_src}',
         'preview_number': 1, 'latest_number': 1, 'conversation': chat.pk},
    ]

    def api_stub(route):
        url = route.request.url
        path = url.split(f'/sessions/{chat.pk}', 1)[-1].split('?', 1)[0]
        if path == '/work':
            route.fulfill(json={'work': works, 'page': 1, 'has_next': False, 'has_previous': False})
        elif path == f'/results/{cand_1}':
            route.fulfill(json={
                'version': 1, 'kind': 'analysis_result', 'title': 'Analysis One',
                'tables': [{
                    'label': 'Prototype Check',
                    'columns': ['CONSTRUCTOR', 'user_id', 'tiny_delta', 'neg_zero'],
                    'rows': [['RowA', 12345, 0.000005, -0.0]],
                }],
                'notes': [],
            })
        elif path in (f'/results/{cand_2}', f'/results/{cand_src}'):
            route.fulfill(json={'version': 1, 'kind': 'analysis_result', 'title': 'Analysis Two', 'tables': [], 'notes': []})
        elif path.endswith('/discard') and route.request.method == 'POST':
            wid = path.split('/')[2]
            works[:] = [w for w in works if w['id'] != wid]
            route.fulfill(json={'ok': True})
        else:
            route.continue_()

    page.route(f'**/api/assistant/sessions/{chat.pk}/**', api_stub)
    page.on('dialog', lambda d: d.accept())
    page.goto(base + f'/chat?conversation={chat.pk}')

    # Open work-1 analysis: verify humanizeColumn('CONSTRUCTOR'), numeric formatting, non-stolen sibling finding, and toolbar buttons.
    page.locator('#privateWorkList button[data-work="work-1"]').click()
    content = page.locator('#privateAnalysisContent')
    expect(content).to_contain_text('Constructor')
    assert 'native code' not in content.inner_text()
    expect(content.locator('td').nth(1)).to_have_text('12345')
    assert '0.000005' in content.inner_text()
    assert '-0' not in content.inner_text()
    expect(content).to_contain_text('First analysis finding text')
    assert 'Second analysis finding text' not in content.inner_text()
    expect(page.locator('#privateAnalysisAsk')).to_be_visible()
    expect(page.locator('#privateAnalysisBuildReport')).to_be_visible()

    # Non-analysis source work hides Ask/Build buttons.
    page.locator('#privateWorkList button[data-work="work-source"]').click()
    expect(page.locator('#privateAnalysisPane')).to_be_visible()
    expect(page.locator('#privateAnalysisAsk')).to_be_hidden()
    expect(page.locator('#privateAnalysisBuildReport')).to_be_hidden()

    # Sibling work-source can be discarded cleanly while analysis toolbar is hidden.
    page.locator('#privateAnalysisBack').click()
    src_actions = page.locator('#privateWorkList li[data-work="work-source"] .assistant-work-actions')
    src_actions.locator('summary').click()
    page.locator('#work-actions-work-source button[data-work-action="Discard"]').click()
    expect(page.locator('#privateWorkList li[data-work="work-source"]')).to_have_count(0)

    # Active analysis work Discard closes analysis pane and clears ?work= URL.
    page.locator('#privateWorkList button[data-work="work-1"]').click()
    expect(page.locator('#privateAnalysisPane')).to_be_visible()
    w1_actions = page.locator('#privateWorkList li[data-work="work-1"] .assistant-work-actions')
    w1_actions.locator('summary').click()
    page.locator('#work-actions-work-1 button[data-work-action="Discard"]').click()
    expect(page.locator('#privateAnalysisPane')).to_be_hidden()
    assert page.evaluate("() => !new URL(location.href).searchParams.get('work')")

    # Real prepared report + kept v1 vs latest v2 popstate + #compactCheck 409 recovery + report Discard.
    page.unroute(f'**/api/assistant/sessions/{chat.pk}/**')
    chat.state = {'transcript': []}
    chat.save(update_fields=['state'])
    ctx = {'studio': chat.studio, 'actor': chat.user, 'session': chat}
    report_work, rev1, cand1 = synthetic_candidate(ctx, title='Regional sales')
    prep1 = previews.admit(cand1, idempotency_key='pop-p1', **ctx)
    assert previews.run_once()
    expired_review_hits = [0]
    latest_rev = [str(rev1.pk)]
    op_exp = '11111111-1111-4111-8111-111111111111'
    expired_op = {
        'operation_id': op_exp, 'review_id': 'rev-exp', 'work': str(report_work.pk),
        'state': 'expired', 'repository_saved': False, 'live': False,
    }

    def pub_seam(route):
        path = route.request.url.split('?', 1)[0]
        if path.endswith('/publication-flow'):
            route.fulfill(json={'operation': expired_op})
        elif path.endswith(f'/publication-flows/{op_exp}'):
            route.fulfill(json=expired_op)
        elif path.endswith('/review-status'):
            route.fulfill(json={'latest_revision': latest_rev[0], 'latest_review': 'rev-exp', 'operation_ids': [], 'publication_operation_id': None})
        elif path.endswith('/reviews/rev-exp'):
            expired_review_hits[0] += 1
            route.fulfill(status=409, json={'error': 'Expired review'})
        elif path.endswith('/review') and route.request.method == 'POST':
            route.fulfill(status=202, json={'operation_id': 'op-new', 'state': 'pending'})
        elif '/review-operations/' in path:
            op_id = path.rsplit('/', 1)[-1]
            route.fulfill(json={'operation_id': op_id, 'state': 'done', 'review_id': 'rev-fresh', 'audience': 'private', 'audience_grants': []})
        elif path.endswith('/reviews/rev-fresh'):
            route.fulfill(json={'id': 'rev-fresh', 'digest': 'd2', 'revision': latest_rev[0], 'latest_revision': latest_rev[0],
                                'audience': 'private', 'audience_grants': [], 'status': 'ready', 'files': []})
        elif path.endswith('/disclosure'):
            route.fulfill(json={'review_id': 'rev-fresh', 'digest': 'd2', 'policy': 'p', 'notice': 'Notice',
                                'destination': 'd', 'branch': 'main', 'path': 'r',
                                'audience': {'audience': 'private', 'grants': []}, 'expires_at': '2099-01-01T00:00:00Z',
                                'approval_token': 'tok', 'dispatch_available': True,
                                'publish_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/reviews/rev-fresh/publish-report'})
        else:
            route.continue_()

    page.route(f'**/api/assistant/sessions/{chat.pk}/**', pub_seam)
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator(f'#privateWorkList li[data-work="{report_work.pk}"] .assistant-work-open').click()
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_be_visible()
    page.locator('#privateReportKeep').click()
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')

    # Add revision v2 preview so Open kept v1 contrasts with v2 for ?kept=1 popstate.
    rev2 = work.append_revision(report_work, parent_revision=rev1, files=[{'path': 'report.py', 'content': '# v2'}], **ctx)
    latest_rev[0] = str(rev2.pk)
    _, _, cand2 = synthetic_candidate(ctx, revision=rev2, title='Regional sales v2')
    previews.admit(cand2, idempotency_key='pop-p2', **ctx)
    assert previews.run_once()
    page.reload()
    rep_li = page.locator(f'#privateWorkList li[data-work="{report_work.pk}"]')
    expect(rep_li.locator('.assistant-work-badge')).to_have_text('Changed')
    rep_li.locator('.assistant-work-actions summary').click()
    page.locator(f'#work-actions-{report_work.pk} button[data-work-action^="Open kept"]').click()
    page.wait_for_function("() => new URL(location.href).searchParams.get('kept') === '1'")
    page.go_back()
    page.wait_for_function("() => !new URL(location.href).searchParams.get('kept')")

    # Compact Check 409 renewal recovery.
    page.locator('#publicationReviewOpen').click()
    expect(page.locator('#compactCheck')).to_be_visible()
    page.locator('#compactCheck').click()
    expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.')
    assert expired_review_hits[0] == 1
    page.locator('#compactBack').click()

    # Active report Discard clears ?work= and hides #privateReportPane.
    rep_li.locator('.assistant-work-actions summary').click()
    page.locator(f'#work-actions-{report_work.pk} button[data-work-action="Discard"]').click()
    expect(page.locator('#privateReportPane')).to_be_hidden()
    assert page.evaluate("() => !new URL(location.href).searchParams.get('work')")
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_layout_clarify_chips_mobile_targets_and_light_dark_contrast(workspace_browser, report_row, tmp_path):
    page, base, chat, _, errors = workspace_browser
    scratch = tmp_path / 'scratch'
    scratch.mkdir(parents=True, exist_ok=True)
    chat.state = {'transcript': [{'role': 'assistant', 'content': 'Synthetic response for UI checks.'}]}
    chat.save(update_fields=['state'])
    page.route(
        f'**/api/assistant/sessions/{chat.pk}/work*',
        lambda route: route.fulfill(json={
            'work': [{
                'id': 'w-ui', 'output_kind': 'report', 'title': 'Contrast Work', 'label': 'Contrast Work',
                'latest_revision': 'r1', 'candidate': 'c1', 'preparation': 'p1',
                'preview_number': 2, 'kept_number': 1, 'kept_preparation': 'p0',
                'latest_number': 2, 'conversation': chat.pk,
            }],
            'page': 1, 'has_next': False, 'has_previous': False,
        }),
    )

    def seed_crowded_composer():
        page.evaluate("""() => {
          const clarify = document.getElementById('assistantClarify');
          clarify.hidden = false;
          clarify.innerHTML = '<div class="assistant-clarify-head"><span class="assistant-clarify-title"><span class="assistant-clarify-dot"></span><span>Quick question</span></span><button class="assistant-clarify-close" type="button" aria-label="Dismiss">×</button></div>'
            + '<div class="assistant-clarify-steps"><button class="assistant-clarify-step is-current" type="button">1. Scope</button><button class="assistant-clarify-step" type="button">2. Grain</button></div>'
            + '<div class="assistant-clarify-q">Pick a segmentation grain across all active markets and sales channels for Q4 reporting?</div>'
            + '<div class="assistant-clarify-options">'
            + '<button class="assistant-clarify-opt" type="button"><span class="assistant-clarify-key">A</span><span class="assistant-clarify-opt-text"><strong>Weekly cohorts</strong><span class="assistant-clarify-opt-desc">Group transactions by UTC ISO week with refund reconciliation notes included.</span></span></button>'
            + '<button class="assistant-clarify-opt" type="button"><span class="assistant-clarify-key">B</span><span class="assistant-clarify-opt-text"><strong>Monthly cohorts</strong><span class="assistant-clarify-opt-desc">Aggregate orders and returns by calendar month across all regions.</span></span></button>'
            + '<button class="assistant-clarify-opt" type="button"><span class="assistant-clarify-key">C</span><span class="assistant-clarify-opt-text"><strong>Quarterly cohorts</strong><span class="assistant-clarify-opt-desc">Summarize fiscal quarters with YoY comparison deltas and coverage warnings.</span></span></button>'
            + '</div>'
            + '<div class="assistant-clarify-foot"><button class="assistant-clarify-nav" type="button">Next</button></div>';
          document.getElementById('assistantReplyBar').hidden = false;
          document.getElementById('assistantReplyExcerpt').textContent = 'Synthetic response for UI checks.';
          const chips = document.getElementById('assistantContextChips');
          chips.innerHTML = Array.from({ length: 8 }, (_, i) =>
            '<button type="button" class="assistant-context-chip"><span class="assistant-context-chip-label">Report #' + (i + 1) + '</span><span class="assistant-context-chip-x">×</span></button>'
          ).join('');
        }""")

    contrast_js = """() => {
      const cv = document.createElement('canvas');
      cv.width = cv.height = 1;
      const ctx = cv.getContext('2d', { willReadFrequently: true });
      function parseCssColor(str) {
        ctx.clearRect(0, 0, 1, 1);
        ctx.fillStyle = str;
        ctx.fillRect(0, 0, 1, 1);
        const d = ctx.getImageData(0, 0, 1, 1).data;
        return [d[0], d[1], d[2], d[3] / 255];
      }
      function blend(top, base) {
        const a = top[3];
        return [top[0] * a + base[0] * (1 - a), top[1] * a + base[1] * (1 - a), top[2] * a + base[2] * (1 - a), 1];
      }
      function effectiveBg(el) {
        const layers = [];
        for (let cur = el; cur && cur.nodeType === 1; cur = cur.parentElement) {
          const c = parseCssColor(getComputedStyle(cur).backgroundColor);
          if (c[3] > 0) layers.unshift(c);
        }
        let rgb = document.documentElement.dataset.theme === 'dark' ? [15, 17, 21, 1] : [255, 255, 255, 1];
        for (const l of layers) rgb = blend(l, rgb);
        return rgb;
      }
      function lum(rgb) {
        const [r, g, b] = rgb.slice(0, 3).map(v => {
          v /= 255;
          return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
        });
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
      }
      function ratio(sel) {
        const el = document.querySelector(sel);
        if (!el) return null;
        const bg = effectiveBg(el);
        const fg = blend(parseCssColor(getComputedStyle(el).color), bg);
        const l1 = lum(fg), l2 = lum(bg);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      }
      return {
        replyTitle: ratio('.assistant-reply-bar-title'),
        replyExcerpt: ratio('.assistant-reply-bar-excerpt'),
        clarifyKey: ratio('.assistant-clarify-key'),
        badge: ratio('#privateWorkList .assistant-work-badge'),
      };
    }"""

    for theme in ('light', 'dark'):
        page.set_viewport_size({'width': 1440, 'height': 900})
        page.evaluate(f"localStorage.setItem('mgmt-theme', '{theme}')")
        page.goto(base + f'/chat?conversation={chat.pk}')
        expect(page.locator('#privateWorkList .assistant-work-badge')).to_be_visible()
        seed_crowded_composer()
        page.wait_for_timeout(260)
        geom_desktop = page.evaluate("""() => {
          const p = document.getElementById('assistantPanel').getBoundingClientRect();
          const s = document.getElementById('assistantSend').getBoundingClientRect();
          const m = document.getElementById('assistantMessages').getBoundingClientRect();
          const c = document.getElementById('assistantClarify');
          return {
            pBottom: p.bottom, sBottom: s.bottom, msgHeight: m.height,
            clarifyNoScroll: c.scrollHeight <= c.clientHeight + 1,
            scrollOk: document.documentElement.scrollWidth <= innerWidth,
          };
        }""")
        assert geom_desktop['scrollOk'] and geom_desktop['sBottom'] <= geom_desktop['pBottom'] + 1
        assert geom_desktop['clarifyNoScroll'], f'{theme} clarify overflowed on desktop: {geom_desktop}'
        assert geom_desktop['msgHeight'] >= 72, f'{theme} messages shrank below 72px: {geom_desktop}'
        ratios = page.evaluate(contrast_js)
        for k, v in ratios.items():
            assert v is not None and v >= 4.5, f'{theme} {k} contrast {v} < 4.5 (all={ratios})'
        page.screenshot(path=str(scratch / f'verify-desktop-{theme}.png'))

        page.set_viewport_size({'width': 390, 'height': 844})
        page.wait_for_timeout(200)
        geom_mobile = page.evaluate("""() => {
          const p = document.getElementById('assistantPanel').getBoundingClientRect();
          const s = document.getElementById('assistantSend').getBoundingClientRect();
          const box = sel => {
            const n = document.querySelector(sel);
            return n ? n.getBoundingClientRect() : null;
          };
          return {
            pBottom: p.bottom, sBottom: s.bottom,
            scrollOk: document.documentElement.scrollWidth <= innerWidth,
            send: box('#assistantSend'), addCtx: box('#assistantAddContext'),
            replyClose: box('#assistantReplyClear'), clarifyClose: box('.assistant-clarify-close'),
            actionBtn: box('.assistant-actions button'), chip: box('.assistant-context-chip'),
          };
        }""")
        assert geom_mobile['scrollOk'] and geom_mobile['sBottom'] <= geom_mobile['pBottom'] + 1
        for key in ('send', 'addCtx', 'replyClose', 'clarifyClose', 'actionBtn'):
            b = geom_mobile[key]
            assert b and b['height'] >= 43.5, f'{theme} mobile {key} height {b}'
        assert geom_mobile['chip']['height'] >= 43.5
        page.screenshot(path=str(scratch / f'verify-mobile-{theme}.png'))

    # Also check overlay widget header buttons >= 44px on <=767px mobile viewport.
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(base + '/')
    if page.locator('#assistantPill').is_visible():
        page.locator('#assistantPill').click()
        expect(page.locator('#assistantPanel')).to_be_visible()
        hdr_btns = page.evaluate("""() => Array.from(document.querySelectorAll('#assistantPanel .assistant-header button'))
            .filter(b => b.offsetParent !== null)
            .map(b => b.getBoundingClientRect().height)""")
        assert hdr_btns and all(h >= 43.5 for h in hdr_btns), f'widget header heights: {hdr_btns}'
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_work_outputs_no_duplicate_card_bg_source_wait_resume_and_scroll_bottom(workspace_browser):
    import json

    page, base, chat, _, errors = workspace_browser
    cand_legacy = '44444444-4444-4444-8444-444444444441'
    work_legacy = '55555555-5555-4555-8555-555555555551'
    qid = '66666666-6666-4666-8666-666666666661'

    long_history = []
    for i in range(8):
        long_history.append({'role': 'user', 'content': f'Earlier sales turn {i} with multi-line breakdown detail'})
        long_history.append({'role': 'assistant', 'content': f'Earlier answer {i}:\n\n' + '\n'.join(f'- Item {k} metric observation' for k in range(6))})

    chat.state = {
        'transcript': long_history + [
            {'role': 'tool', 'private_result': {
                'kind': 'analysis', 'status': 'analysis_result', 'candidate': cand_legacy,
                'result_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/results/{cand_legacy}',
            }},
            {'role': 'assistant', 'content': 'Previous product analysis summary.'},
            {'role': 'user', 'content': 'Can you also check the refunds'},
        ],
    }
    chat.save(update_fields=['state'])

    chat2 = AssistantSession.objects.create(
        user=chat.user, org=chat.org, studio=chat.studio,
        purpose='workspace', title='Refunds deep dive',
        state={'transcript': long_history},
    )

    state = {'poll_hits': 0, 'resumed': False, 'resume_bodies': []}

    def api_stub(route):
        url = route.request.url
        path = url.split('/api/assistant', 1)[-1].split('?', 1)[0]
        if path == '/history':
            route.fulfill(json={
                'sessions': [
                    {'id': chat2.pk, 'title': chat2.title, 'scope': 'full', 'purpose': 'workspace',
                     'report': None, 'updated_at': '2026-11-23T20:00:00Z' if state['resumed'] else '2026-11-23T19:59:00Z',
                     'working': False},
                    {'id': chat.pk, 'title': chat.title, 'scope': 'full', 'purpose': 'workspace',
                     'report': None, 'updated_at': '2026-11-23T19:50:00Z', 'working': False},
                ],
                'page': 1, 'num_pages': 1, 'has_next': False, 'has_previous': False,
            })
        elif path == f'/sessions/{chat.pk}/work':
            route.fulfill(json={'work': [{
                'id': work_legacy, 'output_kind': 'analysis', 'title': 'Product Check',
                'label': 'Product Check', 'latest_revision': 'rev-1', 'candidate': cand_legacy,
                'result_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/results/{cand_legacy}',
                'preparation': None, 'pending_preparation': None, 'kept_preparation': None,
                'preview_number': 1, 'latest_number': 1, 'conversation': chat.pk,
            }], 'page': 1, 'has_next': False, 'has_previous': False})
        elif path == f'/sessions/{chat.pk}/results/{cand_legacy}':
            route.fulfill(json={'version': 1, 'kind': 'analysis_result', 'title': 'Product Check', 'tables': [], 'notes': []})
        elif path == f'/sessions/{chat2.pk}':
            route.fulfill(json={
                'id': chat2.pk, 'scope': 'full', 'purpose': 'workspace', 'report': None,
                'in_flight': False,
                'source_pending': None if state['resumed'] else {'id': qid, 'status_url': f'/s/demo/casino/api/assistant/sessions/{chat2.pk}/source-queries/{qid}'},
                'private_run_pending': None, 'private_continuation': None, 'context_refs': [],
                'transcript': long_history + (
                    [{'role': 'tool', 'provenance': EVIDENCE}, {'role': 'assistant', 'content': 'Refunds resumed cleanly in background.'}]
                    if state['resumed'] else [{'role': 'user', 'content': 'Check refunds in background'}]
                ),
            })
        elif path == f'/sessions/{chat2.pk}/work':
            route.fulfill(json={'work': [], 'page': 1, 'has_next': False, 'has_previous': False})
        elif path == f'/sessions/{chat2.pk}/source-queries/{qid}':
            state['poll_hits'] += 1
            route.fulfill(json={'id': qid, 'state': 'running' if state['poll_hits'] == 1 else 'succeeded'})
        elif path == f'/sessions/{chat2.pk}/message' and route.request.method == 'POST':
            state['resume_bodies'].append(json.loads(route.request.post_data or '{}'))
            state['resumed'] = True
            body = (
                f"data: {json.dumps({'type': 'source_evidence', 'evidence': EVIDENCE})}\n\n"
                f"data: {json.dumps({'type': 'text_delta', 'text': 'Refunds resumed cleanly in background.'})}\n\n"
                f"data: {json.dumps({'type': 'done'})}\n\n"
            )
            route.fulfill(status=200, headers={'Content-Type': 'text/event-stream'}, body=body)
        else:
            route.continue_()

    page.route('**/api/assistant/**', api_stub)
    page.goto(base + f'/chat?conversation={chat.pk}')

    # Legacy transcript card without work ID matches by candidate so #assistantWorkOutputs does not duplicate it under later messages.
    expect(page.locator(f'[data-private-result="{cand_legacy}"]')).to_have_attribute('data-work', work_legacy)
    expect(page.locator('#assistantWorkOutputs')).to_be_hidden()
    expect(page.locator('#assistantWorkOutputs .assistant-output-card')).to_have_count(0)

    # Opening chat2 with source_pending + long transcript unhides #assistantActivity and scrolls fully to the bottom.
    page.locator(f'#chatHistoryList a[data-conversation="{chat2.pk}"]').click()
    expect(page.locator('#assistantActivity')).to_be_visible()
    page.wait_for_function("() => { const m = document.getElementById('assistantMessages'); return m.scrollHeight - m.scrollTop - m.clientHeight <= 2; }")

    # Switching back to chat keeps chat2 Working... in sidebar, polls source_queries, and auto-resumes before marking New reply.
    page.locator(f'#chatHistoryList a[data-conversation="{chat.pk}"]').click()
    chat2_li = page.locator(f'#chatHistoryList a[data-conversation="{chat2.pk}"]').locator('..')
    expect(chat2_li).to_have_attribute('data-chat-state', 'working')
    expect(chat2_li).to_have_attribute('data-chat-state', 'unread', timeout=10000)
    assert state['resume_bodies'] and state['resume_bodies'][0].get('resume_source_query') == qid

    # Returning to chat2 shows the resumed evidence + reply scrolled completely to the bottom.
    page.locator(f'#chatHistoryList a[data-conversation="{chat2.pk}"]').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Refunds resumed cleanly in background.')
    page.wait_for_function("() => { const m = document.getElementById('assistantMessages'); return m.scrollHeight - m.scrollTop - m.clientHeight <= 2; }")
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_incomplete_turn_notice_desktop_mobile_and_followup_clears(workspace_browser):
    import json
    import os
    from pathlib import Path

    page, base, chat, _, errors = workspace_browser
    cand = '77777777-7777-4777-8777-777777777771'
    work_id = '88888888-8888-4888-8888-888888888881'
    chat.state = {
        'transcript': [
            {'role': 'user', 'content': 'Can you also check the refunds'},
            {'role': 'tool', 'private_result': {
                'kind': 'analysis', 'status': 'analysis_result', 'candidate': cand, 'work': work_id,
                'result_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/results/{cand}',
            }},
        ],
    }
    chat.save(update_fields=['state'])

    state = {'empty_done': False}

    def api_stub(route):
        url = route.request.url
        path = url.split('/api/assistant', 1)[-1].split('?', 1)[0]
        if path == f'/sessions/{chat.pk}/work':
            route.fulfill(json={'work': [{
                'id': work_id, 'output_kind': 'analysis', 'title': 'Refunds Analysis',
                'label': 'Refunds Analysis', 'latest_revision': 'rev-1', 'candidate': cand,
                'result_url': f'/s/demo/casino/api/assistant/sessions/{chat.pk}/results/{cand}',
                'preparation': None, 'pending_preparation': None, 'kept_preparation': None,
                'preview_number': 1, 'latest_number': 1, 'conversation': chat.pk,
            }], 'page': 1, 'has_next': False, 'has_previous': False})
        elif path == f'/sessions/{chat.pk}/results/{cand}':
            route.fulfill(json={'version': 1, 'kind': 'analysis_result', 'title': 'Refunds Analysis', 'tables': [], 'notes': []})
        elif path == f'/sessions/{chat.pk}/message' and route.request.method == 'POST' and state['empty_done']:
            body = (
                f"data: {json.dumps({'type': 'turn_start', 'session_id': chat.pk})}\n\n"
                f"data: {json.dumps({'type': 'done', 'stop_reason': 'stop'})}\n\n"
                f"data: {json.dumps({'type': 'turn_end', 'session_id': chat.pk})}\n\n"
            )
            route.fulfill(status=200, headers={'Content-Type': 'text/event-stream'}, body=body)
        else:
            route.continue_()

    page.route('**/api/assistant/**', api_stub)
    page.goto(base + f'/chat?conversation={chat.pk}')

    notice = page.locator('#assistantMessages .assistant-incomplete-turn')
    expect(notice).to_be_visible()
    expect(notice).to_contain_text('private work finished, but this turn ended before the assistant replied in chat')

    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-ui-artifacts'))
    artifacts.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(artifacts / 'incomplete-turn-desktop.png'))
    page.set_viewport_size({'width': 390, 'height': 844})
    expect(notice).to_be_visible()
    # Finish the desktop sidebar's exit transition before measuring the mobile layout.
    page.screenshot(path=str(artifacts / 'incomplete-turn-mobile.png'), animations='disabled')
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    page.set_viewport_size({'width': 1600, 'height': 900})

    # Follow-up reply clears the stale notice cleanly.
    page.locator('#assistantInput').fill('Please summarize those refunds')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantMessages .assistant-msg.assistant').last).to_contain_text('Synthetic answer from the model boundary.')
    expect(page.locator('#assistantMessages .assistant-incomplete-turn')).to_have_count(0)

    # An in-stream `done` with no assistant text also surfaces the notice immediately.
    state['empty_done'] = True
    page.locator('#assistantInput').fill('Check without reply')
    page.locator('#assistantSend').click()
    expect(notice).to_be_visible()
    expect(notice).to_contain_text('This turn ended before the assistant replied in chat')
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_unavailable_conversation_delete_sidebar_delete_and_kept_work_link(workspace_browser):
    import json
    from apps.assistant.work_models import PrivateWork, WorkRevision

    page, base, old, _, errors = workspace_browser
    erased = AssistantSession.objects.create(
        user=old.user,
        org=old.org,
        studio=old.studio,
        purpose='workspace',
        title='Erased private analysis',
        state={
            'transcript': [{'role': 'assistant', 'content': 'Secret must stay hidden'}],
            '_private_results': [{'candidate': '00000000-0000-4000-8000-000000000001'}],
        },
    )
    kept_chat = AssistantSession.objects.create(
        user=old.user,
        org=old.org,
        studio=old.studio,
        purpose='workspace',
        title='Kept work chat',
        state={'transcript': [{'role': 'assistant', 'content': 'Kept answer'}]},
    )
    pw = PrivateWork.objects.create(session=kept_chat, org=old.org, studio=old.studio, user=old.user)
    rev = WorkRevision.objects.create(
        work=pw,
        number=1,
        content={'files': []},
        byte_count=2,
        file_count=0,
        source_hash='0' * 64,
        provenance=[],
    )
    pw.kept_revision = rev
    pw.save(update_fields=['kept_revision'])

    page.goto(base + '/chat')
    expect(page.locator('#chatHistoryList a[data-conversation]')).to_have_count(3)
    manage_link = page.locator('.assistant-workspace-manage-link')
    expect(manage_link).to_be_visible()
    expect(manage_link).to_have_attribute('href', f'/orgs/{old.org.slug}/my-chats')

    # Clicking an unavailable (403) conversation preserves the sidebar and surfaces escape/delete actions.
    page.locator(f'#chatHistoryList a[data-conversation="{erased.pk}"]').click()
    sys_status = page.locator('#assistantSystemStatus')
    expect(sys_status).to_be_visible()
    expect(sys_status).to_contain_text('unavailable')
    expect(sys_status.locator(f'[data-chat-delete-banner="{erased.pk}"]')).to_be_visible()
    expect(sys_status.locator('[data-chat-new-banner]')).to_be_visible()
    expect(sys_status.locator(f'a[href="/orgs/{old.org.slug}/my-chats"]')).to_be_visible()
    expect(page.locator('#assistantInput')).to_be_disabled()
    assert page.locator('.assistant-msg').count() == 0
    assert 'Secret must stay hidden' not in page.locator('#assistantMessages').inner_text()
    expect(page.locator('#chatHistoryList a[data-conversation]')).to_have_count(3)

    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / 'unavailable-delete-desktop.png'))
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')

    # Mobile viewport check: banner buttons >= 44px, zero horizontal overflow, sidebar delete >= 44px.
    page.set_viewport_size({'width': 390, 'height': 844})
    expect(page.locator('#consoleSidebar')).to_be_hidden()
    expect(sys_status.locator(f'[data-chat-delete-banner="{erased.pk}"]')).to_be_visible()
    boxes = []
    for selector in (
        f'#assistantSystemStatus [data-chat-delete-banner="{erased.pk}"]',
        '#assistantSystemStatus [data-chat-new-banner]',
        f'#assistantSystemStatus a[href="/orgs/{old.org.slug}/my-chats"]',
    ):
        box = page.locator(selector).bounding_box()
        assert box is not None and box['height'] >= 44
        boxes.append(box)
    assert abs(boxes[0]['height'] - boxes[2]['height']) <= 1
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    page.screenshot(path=str(ARTIFACTS / 'unavailable-delete-mobile.png'))

    ensure_work_overview(page, opened=True)
    sidebar_del = page.locator(f'#chatHistoryList button[data-chat-delete="{erased.pk}"]')
    expect(sidebar_del).to_be_visible()
    sbox = sidebar_del.bounding_box()
    mbox = manage_link.bounding_box()
    assert sbox is not None and sbox['height'] >= 44 and sbox['width'] >= 44
    assert mbox is not None and mbox['height'] >= 44
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    ensure_work_overview(page, opened=False)
    page.set_viewport_size({'width': 1600, 'height': 900})
    expect(page.locator('#consoleSidebar')).to_be_visible()

    # Escape via Start new chat inside banner restores an enabled empty composer.
    sys_status.locator('[data-chat-new-banner]').click()
    expect(page.locator('#assistantInput')).to_be_enabled()
    expect(sys_status).to_be_hidden()

    # Re-open the unavailable chat and delete it directly from the banner (real DB delete).
    page.locator(f'#chatHistoryList a[data-conversation="{erased.pk}"]').click()
    expect(sys_status.locator(f'[data-chat-delete-banner="{erased.pk}"]')).to_be_visible()
    sys_status.locator(f'[data-chat-delete-banner="{erased.pk}"]').click()
    expect(page.locator(f'#chatHistoryList a[data-conversation="{erased.pk}"]')).to_have_count(0)
    expect(page.locator('#assistantInput')).to_be_enabled()
    assert not AssistantSession.objects.filter(pk=erased.pk).exists()

    # Delete an ordinary conversation directly from the sidebar row button.
    page.locator(f'#chatHistoryList button[data-chat-delete="{old.pk}"]').click()
    expect(page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]')).to_have_count(0)
    assert not AssistantSession.objects.filter(pk=old.pk).exists()

    # Post-discard 403 recovery: discarding output-producing work warns in confirm and leaves sidebar intact.
    post_discard_chat = AssistantSession.objects.create(
        user=old.user,
        org=old.org,
        studio=old.studio,
        purpose='workspace',
        title='Post discard chat',
        state={'transcript': [{'role': 'assistant', 'content': 'Generated analysis'}]},
    )
    work_uuid = '99999999-9999-4999-8999-999999999991'
    cand_uuid = '99999999-9999-4999-8999-999999999992'
    discarded = {'done': False}

    def post_discard_route(route):
        url = route.request.url
        path = url.split('/api/assistant', 1)[-1].split('?', 1)[0]
        if path == f'/sessions/{post_discard_chat.pk}/work':
            if discarded['done']:
                route.fulfill(status=403, json={'error': 'Private result access changed.'})
            else:
                route.fulfill(json={'work': [{
                    'id': work_uuid,
                    'output_kind': 'analysis',
                    'title': 'Refunds Check',
                    'latest_revision': 'rev-1',
                    'candidate': cand_uuid,
                    'result_url': f'/s/{old.org.slug}/{old.studio.slug}/api/assistant/sessions/{post_discard_chat.pk}/results/{cand_uuid}',
                    'preparation': None,
                    'pending_preparation': None,
                    'kept_preparation': None,
                    'preview_number': 1,
                    'latest_number': 1,
                    'conversation': post_discard_chat.pk,
                }], 'page': 1, 'has_next': False, 'has_previous': False})
        elif path == f'/sessions/{post_discard_chat.pk}/work/{work_uuid}/discard' and route.request.method == 'POST':
            discarded['done'] = True
            route.fulfill(json={'ok': True})
        else:
            route.continue_()

    page.route('**/api/assistant/**', post_discard_route)
    page.goto(base + f'/chat?conversation={post_discard_chat.pk}')
    work_row = page.locator(f'#privateWorkList > li[data-work="{work_uuid}"]')
    expect(work_row).to_be_visible()
    work_row.locator('details summary').click()
    dialogs = []

    def accept_discard(dialog):
        dialogs.append(dialog.message)
        dialog.accept()

    page.once('dialog', accept_discard)
    page.locator(f'#work-actions-{work_uuid} button[data-work-action="Discard"]').click()
    assert dialogs and 'unavailable for new turns' in dialogs[0]
    expect(sys_status.locator(f'[data-chat-delete-banner="{post_discard_chat.pk}"]')).to_be_visible()
    expect(page.locator('#assistantInput')).to_be_disabled()
    expect(page.locator(f'#chatHistoryList a[data-conversation="{kept_chat.pk}"]')).to_be_visible()
    page.unroute('**/api/assistant/**')

    # Deleting a chat with kept work via sidebar returns 409 and links to Review deletion.
    page.locator(f'#chatHistoryList button[data-chat-delete="{kept_chat.pk}"]').click()
    review_link = sys_status.locator(f'a[href="/orgs/{old.org.slug}/my-chats/{kept_chat.pk}/delete"]')
    expect(review_link).to_be_visible()
    expect(review_link).to_have_text('Review deletion')
    expect(page.locator(f'#chatHistoryStatus a[href="/orgs/{old.org.slug}/my-chats/{kept_chat.pk}/delete"]')).to_be_visible()
    assert AssistantSession.objects.filter(pk=kept_chat.pk).exists()
    review_link.click()
    page.wait_for_url(f'**/orgs/{old.org.slug}/my-chats/{kept_chat.pk}/delete')
    expect(page.get_by_role('button', name='Delete chat')).to_be_visible()
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_open_report_chat_captures_visible_revision_after_a_b_a(
    workspace_browser, fast_renderer, monkeypatch, assistant_config, fake_llm,
):
    from apps.assistant import context_refs, private_preview as previews, private_runtime, work
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
    from apps.assistant.tests.test_message_sse import FakeResponse, TextBlock, ToolUseBlock
    from apps.assistant.tests.test_private_authoring import FILES
    from apps.assistant.work_models import PrivateWork, WorkRevision
    from apps.orgs.models import OrgAssistantConfig
    from apps.assistant.tests.repository_fixtures import ready_repo
    from apps.studios.models import StudioMembership

    page, base, old, _, errors = workspace_browser
    old.authoring_context = {"version": 1, "pins": []}
    old.state["transcript"] = [{"role": "assistant", "content": [{"type": "text", "text": "Earlier private answer"}]}]
    old.save(update_fields=["authoring_context", "state"])
    ready_repo(old.studio)
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    ctx = dict(studio=old.studio, actor=old.user, session=old)

    def prepare(title):
        item, revision = work.create_work(files=FILES, **ctx)
        _, _, candidate = synthetic_candidate(ctx, title=title, revision=revision)
        previews.admit(str(candidate.pk), idempotency_key=str(item.pk), **ctx)
        assert previews.run_once()
        return item, revision

    a, a1 = prepare('Retail Sales Overview')
    b, b1 = prepare('Net Sales by Region')
    old.state['_private_edit_work_id'] = str(b.pk)
    old.save(update_fields=['state'])

    current, = context_refs.choices(kind="work", query=str(a.pk), **ctx)["results"]
    expected = {key: current[key] for key in ("kind", "id", "revision")}
    finish = FakeResponse([TextBlock("Synthetic answer from the model boundary.")])
    monkeypatch.setattr(llm, 'stream_turn', REAL_STREAM)
    calls = fake_llm(
        FakeResponse([ToolUseBlock("edit", "append_private_source", {
            "work_id": str(a.pk), "expected_revision": str(a1.pk), "files": FILES,
        })], "tool_use"),
        finish,
        finish,
    )
    page.goto(base + f'/chat?conversation={old.pk}')

    def show(item, title):
        ensure_work_overview(page)
        page.locator(f'#privateWorkList li[data-work="{item.pk}"] .assistant-work-open').click()
        expect(page.locator(f'#privateReportFrame iframe[title="{title} · private native report"]')).to_be_visible()
        expect(page.locator('#privateReportFrame iframe')).to_have_count(1)
        expect(page.locator('#privateReportPane')).not_to_have_class(re.compile(r'\bis-opening\b'))
        expect(page.locator('#privateReportChat')).to_be_enabled()

    def open_composer():
        chat = page.locator('#privateReportChat')
        if chat.get_attribute('aria-expanded') != 'true':
            chat.click()
        expect(page.locator('#assistantInput')).to_be_visible()

    show(a, 'Retail Sales Overview')
    open_composer()
    question = 'can you add it to this report instead?'
    draft = page.locator('#assistantInput')
    draft.fill(question)
    endpoint = f'/sessions/{old.pk}/message'
    posts = []
    page.on('request', lambda r: posts.append(r.post_data_json) if r.url.endswith(endpoint) and r.method == 'POST' else None)

    # Deliver the old reply after navigation, even after the browser aborts it.
    page.evaluate("""() => {
        const original = window.fetch;
        window.fetch = async (url, opts) => {
            if (!String(url).includes('/context?')) return original(url, opts);
            window.fetch = original;
            const response = await original(url, {...opts, signal: undefined});
            return new Promise(resolve => { window.releaseReportContext = () => resolve(response); });
        };
    }""")
    page.locator('#assistantSend').click()
    page.wait_for_function('typeof window.releaseReportContext === "function"')
    show(b, 'Net Sales by Region')
    show(a, 'Retail Sales Overview')
    open_composer()
    page.evaluate('window.releaseReportContext()')
    expect(page.locator('#assistantSend')).to_be_enabled()
    expect(draft).to_have_value(question)
    assert posts == []

    # The sent body is already pinned to A when the user opens B again.
    held = []
    message_pattern = f'**{endpoint}'
    page.route(message_pattern, lambda route: held.append(route))
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantSend')).to_have_text('Stop')
    show(b, 'Net Sales by Region')
    assert len(held) == 1
    with page.expect_response(lambda r: r.url.endswith(endpoint) and r.request.method == 'POST') as submitted:
        held[0].continue_()
    page.unroute(message_pattern)
    assert submitted.value.ok
    # SSE headers arrive before the tool loop and its saved reply finish.
    expect(page.locator('#assistantMessages')).to_contain_text(
        'Synthetic answer from the model boundary.', timeout=15000,
    )
    expect(page.locator('#assistantSend')).to_have_text('Send')
    assert len(posts) == 1 and posts[0]['message'] == question and posts[0]['context_refs'] == []
    assert posts[0]['active_report'] == expected
    assert WorkRevision.objects.get(work=a, number=2).parent_id == a1.pk
    assert WorkRevision.objects.get(work=b).pk == b1.pk
    assert PrivateWork.objects.filter(session=old).count() == 2

    page.locator('#privateChatView').click()
    expect(page.locator('#privateReportPane')).to_be_hidden()
    draft.fill('Add another chart')
    with page.expect_response(lambda r: r.url.endswith(endpoint) and r.request.method == 'POST'):
        page.locator('#assistantSend').click()
    expect(page.locator('#assistantSend')).to_have_text('Send')
    assert 'active_report' not in posts[1]
    offered = {tool["name"]: tool["input_schema"] for tool in calls[-1]["tools"]}
    assert offered["append_private_source"]["properties"]["work_id"]["enum"] == [str(a.pk)]
    assert not errors


@pytest.mark.django_db(transaction=True)
def test_report_overlay_persistence_height_minimize_scroll_and_live_refresh(workspace_browser, fast_renderer):
    import json
    import uuid
    from apps.assistant import private_preview as previews, work
    from apps.assistant.tests.test_private_preview_browser import setup_reports
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
    from trellum.preview import export_preview
    from trellum.testing.test_native_preview import synthetic_context

    from apps.studios.models import StudioMembership

    page, base, old, _, errors = workspace_browser
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role='developer')
    transcript = []
    for idx in range(1, 19):
        transcript.append({'role': 'user', 'content': f'Authoring prompt #{idx}: check regional margin and cohort detail.'})
        transcript.append({'role': 'assistant', 'content': f'Reply #{idx}: verified margin breakdown and updated charts for cohort {idx}.'})
    old.state = {'transcript': transcript}
    old.save(update_fields=['state'])

    ctx, one, _two = setup_reports(old)
    job1 = previews.admit(str(one[2].pk), idempotency_key=str(uuid.uuid4()), **ctx)
    assert previews.run_once()

    empty_chat = AssistantSession.objects.create(
        user=old.user,
        org=old.org,
        studio=old.studio,
        purpose='workspace',
        title='No reports chat',
        state={'transcript': [{'role': 'user', 'content': 'Hi'}, {'role': 'assistant', 'content': 'Hello'}]},
    )

    page.goto(base + f'/chat?conversation={empty_chat.pk}')
    expect(page.locator('#chatSelectedTree')).to_be_hidden()
    page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').click()
    expect(page.locator('#chatSelectedTree')).to_be_visible()
    expect(page.locator('#assistantMessages .assistant-msg')).to_have_count(36)
    ensure_work_overview(page)
    work_row = page.locator(f'#privateWorkList li[data-work="{one[0].pk}"]')
    work_row.locator('.assistant-work-open').click()
    native = page.frame_locator('#privateReportFrame iframe')
    expect(native.locator('.fw-kpi-value')).to_have_text('100')

    # Verify unselected Conversation button fits flush inside the active card and delete icon is legible.
    chat_btn = page.locator('#privateChatView')
    li_box = page.locator(f'#chatHistoryList a[data-conversation="{old.pk}"]').locator('..').bounding_box()
    chat_box = chat_btn.bounding_box()
    assert li_box is not None and chat_box is not None
    assert chat_box['x'] + chat_box['width'] <= li_box['x'] + li_box['width'] + 0.5
    assert chat_btn.evaluate("n => getComputedStyle(n).borderTopColor") == 'rgba(0, 0, 0, 0)'
    del_icon_box = page.locator(f'#chatHistoryList button[data-chat-delete="{old.pk}"] .assistant-delete-icon').bounding_box()
    assert del_icon_box is not None and del_icon_box['width'] >= 18 and del_icon_box['height'] >= 18

    # 1. The default dock leaves the report toolbar alongside Chat. Check the original floating layout too.
    page.locator('#privateReportChat').click()
    expect(page.locator('[data-assistant-workspace].authoring-overlay-open')).to_have_count(1)
    dock = page.locator('[data-assistant-mount]').bounding_box()
    review = page.locator('#publicationReviewOpen').bounding_box()
    assert review['x'] + review['width'] <= dock['x']
    page.get_by_role('button', name='Float chat', exact=True).click()
    expect(page.locator('#privateChatLayout')).to_have_text('Dock chat')
    minimize_btn = page.locator('#privateOverlayClose')
    expect(minimize_btn).to_be_visible()
    expect(minimize_btn).to_contain_text('Minimize')
    mount_box = page.locator('[data-assistant-mount]').bounding_box()
    review_box = page.locator('#publicationReviewOpen').bounding_box()
    assert mount_box is not None and mount_box['height'] > 640
    assert review_box is not None and review_box['y'] + review_box['height'] <= mount_box['y'] + 1
    page.wait_for_function(
        "() => { const m = document.getElementById('assistantMessages'); return m && m.scrollHeight > m.clientHeight && (m.scrollHeight - m.scrollTop - m.clientHeight) <= 2; }"
    )

    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / 'report-overlay-tall-desktop.png'), animations='disabled')
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')

    # Mobile check: full height, >=44px Minimize touch target, no horizontal overflow.
    page.set_viewport_size({'width': 390, 'height': 844})
    expect(page.locator('#consoleSidebar')).to_be_hidden()
    expect(minimize_btn).to_be_visible()
    mbox = minimize_btn.bounding_box()
    assert mbox is not None and mbox['height'] >= 44
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    page.screenshot(path=str(ARTIFACTS / 'report-overlay-tall-mobile.png'), animations='disabled')
    page.set_viewport_size({'width': 1600, 'height': 900})
    expect(page.locator('#consoleSidebar')).to_be_visible()

    # 2. Moving to big chat and back auto-reopens the previously open overlay and keeps bottom scroll.
    page.locator('#privateChatView').click()
    expect(page.locator('#privateReportPane')).to_be_hidden()
    page.wait_for_function(
        "() => { const m = document.getElementById('assistantMessages'); return m && m.scrollHeight > m.clientHeight && (m.scrollHeight - m.scrollTop - m.clientHeight) <= 2; }"
    )
    ensure_work_overview(page)
    work_row.locator('.assistant-work-open').click()
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    expect(page.locator('[data-assistant-workspace].authoring-overlay-open')).to_have_count(1)
    page.wait_for_function(
        "() => { const m = document.getElementById('assistantMessages'); return m && m.scrollHeight > m.clientHeight && (m.scrollHeight - m.scrollTop - m.clientHeight) <= 2; }"
    )

    # 3. Clicking Minimize dismisses overlay and remembers minimized preference across switches.
    minimize_btn.click()
    expect(page.locator('[data-assistant-workspace].authoring-overlay-open')).to_have_count(0)
    page.locator('#privateChatView').click()
    ensure_work_overview(page)
    work_row.locator('.assistant-work-open').click()
    expect(native.locator('.fw-kpi-value')).to_have_text('100')
    expect(page.locator('[data-assistant-workspace].authoring-overlay-open')).to_have_count(0)

    # 4. Updating a report via chat refreshes the open report in place while keeping overlay open.
    page.locator('#privateReportChat').click()
    expect(page.locator('[data-assistant-workspace].authoring-overlay-open')).to_have_count(1)
    rev2 = work.append_revision(
        one[0],
        parent_revision=one[1],
        files=[{'path': 'report.py', 'content': '# revised synthetic source v2'}],
        **ctx,
    )
    doc = json.loads(export_preview(synthetic_context()))
    doc['title'] = 'Synthetic revenue preview v2'
    doc['subtitle'] = 'Synthetic preview UI · revised v2'
    for dataset in doc['datasets']:
        value_idx = next(i for i, c in enumerate(dataset['columns']) if c['name'] == 'value')
        for row_vals in dataset['rows']:
            row_vals[value_idx] *= 10
    one_v2 = synthetic_candidate(ctx, title='Synthetic revenue preview v2', revision=rev2, value=json.dumps(doc).encode())
    job2 = previews.admit(str(one_v2[2].pk), idempotency_key=str(uuid.uuid4()), **ctx)
    assert previews.run_once()
    assert job2.pk != job1.pk

    def live_update_route(route):
        if route.request.method == 'POST' and route.request.url.endswith(f'/sessions/{old.pk}/message'):
            ev_result = {
                'type': 'private_result',
                'kind': 'report',
                'work': str(one[0].pk),
                'candidate': str(one_v2[2].pk),
                'preparation': str(job2.pk),
                'revision_number': 2,
                'title': 'Synthetic revenue preview v2',
                'status': 'preview_preparing',
            }
            body = (
                f"data: {json.dumps({'type': 'turn_start', 'session_id': old.pk})}\n\n"
                f"data: {json.dumps(ev_result)}\n\n"
                f"data: {json.dumps({'type': 'text_delta', 'text': 'Updated your report to v2 cleanly.'})}\n\n"
                f"data: {json.dumps({'type': 'done', 'stop_reason': 'stop'})}\n\n"
                f"data: {json.dumps({'type': 'turn_end', 'session_id': old.pk})}\n\n"
            )
            route.fulfill(status=200, headers={'Content-Type': 'text/event-stream'}, body=body)
        else:
            route.continue_()

    def simulated_context(route):
        if route.request.url.endswith(str(one[0].pk)):
            route.fulfill(json={'results': [{
                'kind': 'work', 'id': 'synthetic-active-report', 'output_kind': 'report',
                'work_id': str(one[0].pk), 'revision': str(one[1].pk),
            }]})
        else:
            route.continue_()

    page.route('**/api/assistant/context?*', simulated_context)
    page.route(f'**/sessions/{old.pk}/message', live_update_route)
    page.locator('#assistantInput').fill('Multiply KPI values by 10')
    page.locator('#assistantSend').click()
    expect(page.locator('#privateReportVersion')).to_contain_text('v2')
    page.wait_for_function(
        "() => { const box = document.getElementById('privateReportFrame'); "
        "const frames = box ? box.querySelectorAll('iframe') : []; "
        "return box?.dataset.nativeFit === 'true' && frames.length === 1 && "
        "frames[0].title.includes('v2'); }"
    )
    expect(native.locator('.fw-kpi-value')).to_have_text('1.0k')
    expect(page.locator('#assistantMessages')).to_contain_text('Updated your report to v2 cleanly.')
    expect(page.locator('[data-assistant-workspace].authoring-overlay-open')).to_have_count(1)
    page.wait_for_function(
        "() => { const m = document.getElementById('assistantMessages'); return m && m.scrollHeight > m.clientHeight && (m.scrollHeight - m.scrollTop - m.clientHeight) <= 2; }"
    )
    page.unroute('**/api/assistant/context?*', simulated_context)
    page.unroute(f'**/sessions/{old.pk}/message')

    # 5. Starting work in big chat and returning to report while still working auto-opens the overlay.
    minimize_btn.click()
    expect(page.locator('[data-assistant-workspace].authoring-overlay-open')).to_have_count(0)
    page.locator('#privateChatView').click()
    held = []
    page.route(f'**/sessions/{old.pk}/message', lambda route: held.append(route) if route.request.method == 'POST' and not (route.request.post_data_json or {}).get('cancel_turn') else route.fulfill(json={'ok': True}))
    page.locator('#assistantInput').fill('Analyze Q4 trends while I look at the report')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantSend')).to_have_text('Stop')
    ensure_work_overview(page)
    work_row.locator('.assistant-work-open').click()
    expect(native.locator('.fw-kpi-value')).to_have_text('1.0k')
    expect(page.locator('[data-assistant-workspace].authoring-overlay-open')).to_have_count(1)
    expect(page.locator('#privateReportChat')).to_have_class(re.compile(r'\bis-working\b'))
    page.wait_for_function(
        "() => { const m = document.getElementById('assistantMessages'); return m && m.scrollHeight > m.clientHeight && (m.scrollHeight - m.scrollTop - m.clientHeight) <= 2; }"
    )
    assert held
    held.pop().fulfill(
        status=200,
        headers={'Content-Type': 'text/event-stream'},
        body='data: {"type":"text_delta","text":"Q4 analysis finished."}\n\ndata: {"type":"done","stop_reason":"stop"}\n\ndata: {"type":"turn_end"}\n\n',
    )
    expect(page.locator('#assistantSend')).to_have_text('Send')
    page.unroute(f'**/sessions/{old.pk}/message')
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_double_click_send_preserves_turn_and_separate_stop(workspace_browser):
    page, base, chat, turns, errors = workspace_browser
    held, cancelled = [], []

    def hold_turn(route):
        if (route.request.post_data_json or {}).get('cancel_turn'):
            cancelled.append(route.request.post_data_json)
            route.fulfill(json={'cancelled': True})
        else:
            held.append(route)

    page.route(f'**/sessions/{chat.pk}/message', hold_turn)
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Keep this reply running')
    page.locator('#assistantSend').dblclick()
    expect(page.locator('#assistantSend')).to_have_text('Stop')
    expect(page.locator('.assistant-msg.user').filter(has_text='Keep this reply running')).to_have_count(1)
    assert len(held) == 1
    assert cancelled == []
    with page.expect_response(lambda response: response.url.endswith(f'/sessions/{chat.pk}/message')
                              and (response.request.post_data_json or {}).get('cancel_turn')) as stopped:
        page.locator('#assistantSend').click()
    assert stopped.value.status == 200
    expect(page.locator('#assistantSend')).to_have_text('Send')
    # The explicit subsequent click still invokes the real cancellation endpoint.
    assert cancelled == [{'cancel_turn': True, 'purpose': 'workspace'}]
    page.unroute(f'**/sessions/{chat.pk}/message')
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_clicking_active_chat_mid_stream_keeps_stream_alive(workspace_browser):
    page, base, chat, turns, errors = workspace_browser
    held = []

    def hold_turn(route):
        if route.request.method == 'POST' and not (route.request.post_data_json or {}).get('cancel_turn'):
            held.append(route)
        else:
            route.fulfill(json={'ok': True})

    page.route(f'**/sessions/{chat.pk}/message', hold_turn)
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Stream in progress')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantSend')).to_have_text('Stop')
    # Clicking the active conversation link mid-stream must not abort or reload it.
    page.evaluate('() => { window._fwNoReloadSentinel = true; }')
    page.locator(f'#chatHistoryList a[data-conversation="{chat.pk}"]').click()
    assert page.evaluate('() => window._fwNoReloadSentinel === true')
    expect(page.locator('#assistantSend')).to_have_text('Stop')
    assert held
    held.pop().fulfill(
        status=200,
        headers={'Content-Type': 'text/event-stream'},
        body='data: {"type":"text_delta","text":"Still streaming cleanly."}\n\ndata: {"type":"done","stop_reason":"stop"}\n\ndata: {"type":"turn_end"}\n\n',
    )
    expect(page.locator('#assistantSend')).to_have_text('Send')
    expect(page.locator('#assistantMessages')).to_contain_text('Still streaming cleanly.')
    page.unroute(f'**/sessions/{chat.pk}/message')
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_saved_report_clarification_search_and_select_resumes_turn(workspace_browser, report_row, other_studio):
    from apps.reports.models import Report

    page, base, old, turns, errors = workspace_browser
    Report.objects.filter(pk=report_row.pk).update(name='Store Health')
    Report.objects.create(studio=other_studio, slug='hidden-store', name='Hidden Store')
    old.state['transcript'] = [
        {'role': 'user', 'content': 'Chart daily sales from a report'},
        {'role': 'assistant', 'content': 'Assistant explanation (not independently verified):\n\nEarlier answer.'},
        {'role': 'assistant', 'content': 'Clarification (assistant-authored):\n\nAssistant explanation (not independently verified):\n\nWhich report should I use?',
         'clarification': {'fields': ['report'], 'questions': []}},
    ]
    old.save(update_fields=['state'])
    page.goto(base + f'/chat?conversation={old.pk}')

    choose = page.get_by_role('button', name='Choose a report')
    expect(choose).to_be_visible()
    expect(page.locator('#assistantMessages')).not_to_contain_text('Assistant explanation')
    expect(page.locator('#assistantInput')).not_to_have_attribute('placeholder', 'Ask the AI assistant…')
    choose.click()
    picker = page.get_by_role('dialog', name='Choose a report')
    search = picker.get_by_role('searchbox', name='Search reports')
    expect(picker.get_by_role('button', name='Store Health')).to_be_visible()
    expect(picker.get_by_text('Hidden Store')).to_have_count(0)
    search.fill('missing')
    expect(picker.get_by_role('status')).to_have_text('No matching context.')
    search.fill('health')
    expect(picker.get_by_role('button', name='Store Health')).to_be_visible()
    search.press('ArrowDown')
    page.keyboard.press('Enter')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    expect(page.locator('#assistantMessages')).to_contain_text('Synthetic answer from the model boundary.')
    expect(page.locator('#assistantContextChips')).to_contain_text('Store Health')
    old.refresh_from_db()
    ref = old.state['_turn_context_refs'][0]
    from apps.assistant import context_refs
    assert context_refs.resolve([ref], studio=old.studio, actor=old.user, session=old)[0]['report'] == report_row.slug
    assert turns == ['Use the selected report.']
    assert errors == []
