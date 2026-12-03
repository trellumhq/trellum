"""Synthetic quota HTTP failure rendered by real Chat; no provider network calls."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from apps.assistant import llm
from apps.assistant.tests.test_provider_errors import SECRET, sdk_error
from apps.assistant.tests.test_workspace_browser import workspace_browser  # noqa: F401

REAL_TURN = llm.stream_turn


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mobile', [False, pytest.param(True, marks=pytest.mark.heavy)])
@pytest.mark.parametrize('admin', [False, True])
def test_quota_stop_message_retains_draft(workspace_browser, monkeypatch, login, org_admin, assistant_config, mobile, admin, tmp_path):
    page, base, old, turns, errors = workspace_browser
    if admin:
        client = login(org_admin)
        page.context.clear_cookies()
        page.context.add_cookies([{'name': name, 'value': cookie.value, 'url': base}
                                 for name, cookie in client.cookies.items()])
        page.goto(base + '/chat')
    if mobile:
        page.set_viewport_size({'width': 390, 'height': 844})
    assistant_config.provider = "openai"
    assistant_config.model = "gpt-4o"
    assistant_config.save()
    attempts = []
    def fail(*args, **kwargs):
        attempts.append(1)
        raise sdk_error({'code': 'credit_balance_exhausted', 'type': 'insufficient_quota',
                         'message': SECRET, 'param': SECRET})
        yield  # adapter generator
    monkeypatch.setattr(llm, 'stream_turn', REAL_TURN)
    monkeypatch.setattr(llm, '_adapter', lambda provider: fail)
    draft = 'Summarize my synthetic report'
    page.locator('#assistantInput').fill(draft)
    page.locator('#assistantSend').click()
    banner = page.locator('.assistant-error-banner')
    expect(banner).to_contain_text('provider account reached a credit, spend, or usage limit')
    expect(banner).to_contain_text('Contact your administrator')
    expect(page.locator('#assistantInput')).to_have_value(draft)
    expect(page.locator('#assistantSend')).to_have_text('Send')
    expect(page.locator('.assistant-error-detail')).to_have_count(1 if admin else 0)
    assert SECRET not in page.content()
    assert 'Reply outcome unconfirmed' not in banner.inner_text()
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', str(tmp_path)))
    artifacts.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(artifacts / f'quota-{"admin" if admin else "viewer"}-{"phone" if mobile else "desktop"}.png'))
    assert attempts == [1] and errors == [] and turns == []


@pytest.mark.django_db(transaction=True)
def test_transport_failure_keeps_unconfirmed_outcome_and_draft(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    page.route('**/sessions/*/message', lambda route: route.abort('failed'))
    page.locator('#assistantInput').fill('Retain this synthetic question')
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-error-banner')).to_contain_text('Reply outcome unconfirmed')
    expect(page.locator('#assistantInput')).to_have_value('Retain this synthetic question')
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_server_sse_error_shows_actual_message_not_unconfirmed(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    page.route(
        '**/sessions/*/message',
        lambda route: route.fulfill(
            status=200,
            content_type='text/event-stream',
            body=(
                'event: turn_start\ndata: {"type":"turn_start"}\n\n'
                'event: error\ndata: {"type":"error","code":"new_conversation","message":"This conversation has unfinished provider tool calls. Start a new conversation."}\n\n'
                'event: turn_end\ndata: {"type":"turn_end"}\n\n'
            ),
        ),
    )
    page.locator('#assistantInput').fill('Follow up')
    page.locator('#assistantSend').click()
    banner = page.locator('.assistant-error-banner')
    expect(banner).to_contain_text('unfinished provider tool calls')
    assert 'Reply outcome unconfirmed' not in banner.inner_text()
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_truncated_http_200_sse_eof_shows_unconfirmed_and_retains_draft(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    page.route(
        '**/sessions/*/message',
        lambda route: route.fulfill(
            status=200,
            content_type='text/event-stream',
            body=(
                'event: turn_start\ndata: {"type":"turn_start"}\n\n'
                'event: text_delta\ndata: {"type":"text_delta","text":"Partial chunk"}\n\n'
            ),
        ),
    )
    page.locator('#assistantInput').fill('Check truncated EOF stream')
    page.locator('#assistantSend').click()
    banner = page.locator('.assistant-error-banner')
    expect(banner).to_contain_text('Reply outcome unconfirmed')
    expect(page.locator('#assistantInput')).to_have_value('Check truncated EOF stream')
    expect(page.locator('#assistantSend')).to_have_text('Send')
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_detached_stream_switch_error_and_waiting_lifecycle(workspace_browser):
    from apps.assistant.models import AssistantSession

    page, base, chat_a, _, errors = workspace_browser
    chat_b = AssistantSession.objects.create(
        user=chat_a.user, org=chat_a.org, studio=chat_a.studio, purpose='workspace', title='Chat B',
        state={'transcript': [{'role': 'assistant', 'content': 'Existing answer in B'}]},
    )
    chat_c = AssistantSession.objects.create(
        user=chat_a.user, org=chat_a.org, studio=chat_a.studio, purpose='workspace', title='Chat C',
        state={'transcript': [{'role': 'assistant', 'content': 'Existing answer in C'}]},
    )
    # Controllable ReadableStream so we switch conversations mid-stream without blocking Playwright.
    page.add_init_script(r"""(() => {
      window.__sseControllers = {};
      const origFetch = window.fetch;
      window.fetch = (url, opts) => {
        const s = String(url);
        const m = s.match(/\/sessions\/(\d+)\/message$/);
        if (m && opts && opts.method === 'POST') {
          const sid = m[1];
          const stream = new ReadableStream({
            start(controller) {
              window.__sseControllers[sid] = controller;
              const enc = new TextEncoder();
              controller.enqueue(enc.encode('event: turn_start\ndata: {"type":"turn_start","session_id":' + sid + '}\n\n'));
            }
          });
          return Promise.resolve(new Response(stream, {
            status: 200,
            headers: { 'Content-Type': 'text/event-stream' }
          }));
        }
        return origFetch(url, opts);
      };
      window.__pushSse = (sid, frame, close) => {
        const c = window.__sseControllers[String(sid)];
        if (!c) return false;
        if (frame) c.enqueue(new TextEncoder().encode(frame));
        if (close) c.close();
        return true;
      };
    })();""")
    page.goto(base + f'/chat?conversation={chat_a.pk}')
    page.locator('#assistantInput').fill('Message while switching')
    page.locator('#assistantSend').click()
    page.wait_for_function(f'() => !!(window.__sseControllers && window.__sseControllers["{chat_a.pk}"])')

    # Switch to Chat B while Chat A stream is active, then fail Chat A cleanly in background.
    page.locator(f'#chatHistoryList a[data-conversation="{chat_b.pk}"]').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Existing answer in B')
    assert page.evaluate(f'''() => window.__pushSse("{chat_a.pk}",
        'event: error\\ndata: {{"type":"error","code":"provider","message":"Provider synthetic outage"}}\\n\\n' +
        'event: turn_end\\ndata: {{"type":"turn_end"}}\\n\\n', true)''')
    expect(page.locator(f'#chatHistoryList li:has(a[data-conversation="{chat_a.pk}"])')).to_have_attribute('data-chat-state', 'seen')

    # Returning to Chat A after detached error displays error banner without clobbering typed draft.
    page.locator(f'#chatHistoryList a[data-conversation="{chat_a.pk}"]').click()
    expect(page.locator('.assistant-error-banner')).to_be_visible()
    expect(page.locator('#assistantInput')).to_have_value('Message while switching')
    page.locator('#assistantInput').fill('Preserved typed draft in A')

    # Start stream in C and emit source_wait while switched back to B.
    page.locator(f'#chatHistoryList a[data-conversation="{chat_c.pk}"]').click()
    page.locator('#assistantInput').fill('Run durable source C')
    page.locator('#assistantSend').click()
    page.wait_for_function(f'() => !!(window.__sseControllers && window.__sseControllers["{chat_c.pk}"])')
    page.locator(f'#chatHistoryList a[data-conversation="{chat_b.pk}"]').click()
    assert page.evaluate(f'''() => window.__pushSse("{chat_c.pk}",
        'event: source_wait\\ndata: {{"type":"source_wait","id":"1","status_url":"/x","kind":"query"}}\\n\\n' +
        'event: turn_end\\ndata: {{"type":"turn_end"}}\\n\\n', true)''')
    expect(page.locator(f'#chatHistoryList li:has(a[data-conversation="{chat_c.pk}"])')).to_have_attribute('data-chat-state', 'working')
    page.locator(f'#chatHistoryList a[data-conversation="{chat_a.pk}"]').click()
    expect(page.locator('#assistantInput')).to_have_value('Preserved typed draft in A')
    assert errors == []
