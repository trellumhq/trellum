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
