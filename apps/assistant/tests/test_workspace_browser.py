"""Real Django/PostgreSQL journey with only the model-turn boundary replaced."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright
from django.db import connection

from apps.assistant import llm
from apps.assistant.models import AssistantSession

ARTIFACTS = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-chat-slice-review'))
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
        page.goto(base + '/chat')
        expect(page.locator('#assistantInput')).to_be_enabled()
        yield page, base, old, turns, errors
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_new_send_inline_evidence_reopen_reload_back_and_widget(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    expect(page.locator('.assistant-empty')).to_have_text('What would you like to do?')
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
    expect(page.locator('.assistant-empty')).to_have_text('What would you like to do?')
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
    expect(page.locator('.assistant-empty')).to_have_text('What would you like to do?')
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
    page, base, old, turns, errors = workspace_browser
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
    assert 'interactive visual report' in page.locator('#assistantInput').input_value()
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
