"""Client error guidance distinguishes malformed model calls from configuration failures."""
import json

import pytest
from playwright.sync_api import expect

from apps.assistant.tests.test_workspace_browser import workspace_browser  # noqa: F401


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('kind,links', [('tool_arguments', 0), ('authentication', 1)])
def test_model_argument_error_does_not_send_user_to_settings(workspace_browser, kind, links):
    page, base, chat, turns, errors = workspace_browser
    detail = kind + ': Test provider diagnostic.'
    event = {'type': 'error', 'code': 'provider', 'message': 'The model left out required information.',
             'detail': detail}
    page.route(f'**/sessions/{chat.pk}/message', lambda route: route.fulfill(
        content_type='text/event-stream', body='data: ' + json.dumps(event) + '\n\n'))
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Test provider error')
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-error-detail')).to_contain_text(detail)
    expect(page.locator('.assistant-error-detail a')).to_have_count(links)
    expect(page.locator('#assistantInput')).to_have_value('Test provider error')
    expect(page.locator('#assistantSend')).to_be_enabled()
    assert turns == [] and errors == []
