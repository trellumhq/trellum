"""Synthetic availability reads never invoke a provider or submit recovery drafts."""
import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .test_workspace_browser import workspace_browser  # noqa: F401


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('phone', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_identity_and_read_only_recovery(workspace_browser, phone, tmp_path):
    page, base, old, turns, errors = workspace_browser
    if phone:
        page.set_viewport_size({'width': 390, 'height': 844})
    page.locator('#assistantInput').fill('Identity <script> plain text')
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-msg.user .assistant-speaker')).to_have_text('You')
    expect(page.locator('.assistant-msg.assistant .assistant-speaker')).to_have_text('Trellum')
    expect(page.locator('.assistant-message-body').last).to_contain_text('Synthetic answer')
    page.reload()
    expect(page.locator('.assistant-msg.user .assistant-speaker')).to_have_text('You')
    expect(page.locator('.assistant-msg.assistant .assistant-speaker')).to_have_text('Trellum')
    page.locator('#assistantInput').fill('Keep this unsent draft')
    state = {'available': False, 'reason': 'The AI assistant is not configured. An organization admin must set up AI.', 'can_configure': False}
    reads = []
    def probe(route):
        reads.append(True)
        if state.get('fail'):
            route.fulfill(status=503, body='unavailable')
        else:
            route.fulfill(content_type='application/json', body=json.dumps(state))
    page.route('**/api/assistant/available?*', probe)
    def recheck():
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    recheck()
    expect(page.locator('#assistantAvailability')).to_contain_text('organization admin')
    expect(page.locator('#assistantAvailability a')).to_have_count(0)
    expect(page.locator('#assistantSend')).to_be_disabled()
    expect(page.locator('#assistantInput')).to_be_enabled()
    state.update(can_configure=True, settings_url='/orgs/demo/settings/assistant', configured=False)
    recheck()
    expect(page.locator('#assistantAvailability a')).to_have_text('Set up AI')
    composer = page.locator('.assistant-input-row').bounding_box()
    status = page.locator('#assistantAvailability').bounding_box()
    assert abs(composer['x'] - status['x']) <= 1
    assert abs(composer['width'] - status['width']) <= 1
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', os.environ.get('TRELLUM_TEST_ARTIFACTS', tmp_path)))
    artifacts.mkdir(parents=True, exist_ok=True)
    for theme in ('light', 'dark'):
        page.evaluate("theme => { document.documentElement.dataset.theme = theme; document.documentElement.style.colorScheme = theme; }", theme)
        page.screenshot(path=str(artifacts / f'setup-{phone}-{theme}.png'), full_page=True)
    state.update(reason='The AI assistant is disabled for this organization.', configured=True)
    recheck()
    expect(page.locator('#assistantAvailability')).to_contain_text('disabled')
    state['fail'] = True
    recheck()
    expect(page.locator('#assistantAvailability')).to_contain_text('Reconnecting automatically')
    expect(page.locator('#assistantAvailability a')).to_have_count(0)
    state.update(fail=False, available=True)
    recheck()
    expect(page.locator('#assistantSend')).to_be_enabled()
    expect(page.locator('#assistantInput')).to_have_value('Keep this unsent draft')
    assert len(turns) == 1
    assert len(reads) >= 5
    for theme in ('light', 'dark'):
        page.evaluate("theme => { document.documentElement.dataset.theme = theme; document.documentElement.style.colorScheme = theme; }", theme)
        page.screenshot(path=str(artifacts / f'identity-{phone}-{theme}.png'), full_page=True)
    assert not errors


@pytest.mark.django_db(transaction=True)
def test_probe_account_change_clears_private_draft_without_send(workspace_browser, login, other_viewer):
    page, base, old, turns, errors = workspace_browser
    page.locator('#assistantInput').fill('Private first account text')
    client = login(other_viewer)
    page.context.add_cookies([{'name': name, 'value': cookie.value, 'url': base.split('/s/')[0]}
                             for name, cookie in client.cookies.items()])
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator('#assistantAvailability')).to_contain_text('access changed')
    expect(page.locator('#assistantInput')).to_have_value('')
    expect(page.locator('#assistantSend')).to_be_disabled()
    expect(page.locator('#assistantMessages')).to_be_empty()
    assert not turns and not errors


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_hidden_probe_cannot_enable_send_from_stale_result(workspace_browser):
    page, base, old, turns, errors = workspace_browser
    expect(page.locator('#assistantSend')).to_be_enabled()
    page.locator('#assistantInput').fill('Retain while hidden')
    held = []
    page.route('**/api/assistant/available?*', lambda route: held.append(route))
    with page.expect_request('**/api/assistant/available?*'):
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true, value:true}); document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator('#assistantSend')).to_be_disabled()
    if held:
        held[0].fulfill(json={'available': True})
    expect(page.locator('#assistantSend')).to_be_disabled()
    expect(page.locator('#assistantInput')).to_have_value('Retain while hidden')
    page.unroute('**/api/assistant/available?*')
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true, value:false}); document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator('#assistantSend')).to_be_enabled()
    assert not turns and not errors
