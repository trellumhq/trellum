"""Capacity feedback uses the shared composer and keeps an unsent draft."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from apps.assistant.models import AssistantSession
from apps.assistant.tests.test_workspace_browser import workspace_browser  # noqa: F401


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('phone', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_byte_capacity_retains_draft_and_history(workspace_browser, settings, phone, tmp_path):
    page, base, old, calls, errors = workspace_browser
    settings.TRELLUM_CHAT_ORG_BYTES = 65536
    AssistantSession.objects.create(org=old.org, user=old.user, studio=old.studio,
        purpose='workspace', title='Synthetic capacity', state={'transcript': [], 'padding': 'x' * 58000})
    if phone:
        page.set_viewport_size({'width': 390, 'height': 844})
    draft = 'Keep my unsent question at byte capacity'
    page.locator('#assistantInput').fill(draft)
    page.locator('#assistantSend').click()
    expect(page.locator('.assistant-error-banner')).to_contain_text('Chat storage is full')
    expect(page.locator('.assistant-retry')).to_have_count(0)
    expect(page.locator('.assistant-error-banner').get_by_role('link', name='Manage my chats')).to_be_visible()
    expect(page.locator('#assistantInput')).to_have_value(draft)
    expect(page.locator('#assistantSend')).to_have_text('Send')
    assert calls == []
    assert AssistantSession.objects.get(pk=old.pk).state['transcript'][0]['content'] == 'Earlier private answer'
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', tmp_path))
    artifacts.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(artifacts / ('capacity-phone-390x844.png' if phone else 'capacity-desktop-1600x900.png')))
    assert errors == []
