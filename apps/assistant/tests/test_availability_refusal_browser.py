"""A configuration refusal is known to precede message admission."""
import pytest
from playwright.sync_api import expect

from apps.assistant.tests.test_workspace_browser import author_workspace_browser, workspace_browser  # noqa: F401
from apps.orgs.models import OrgAssistantConfig


@pytest.mark.django_db(transaction=True)
def test_disabled_assistant_preserves_configuration_guidance(author_workspace_browser):
    page, base, chat, turns, errors = author_workspace_browser
    page.goto(base + f"/chat?conversation={chat.pk}")
    OrgAssistantConfig.objects.filter(org=chat.org).update(enabled=False)
    draft = page.locator("#assistantInput")
    draft.fill("Change the report title")
    with page.expect_response("**/message") as response:
        page.locator("#assistantSend").click()
    assert response.value.status == 503
    assert response.value.json()["code"] == "unavailable"
    status = page.locator("#assistantSystemStatus")
    expect(status).to_contain_text("disabled for this organization")
    expect(status).not_to_contain_text("unconfirmed")
    expect(page.get_by_role("button", name="Retry", exact=True)).to_have_count(0)
    expect(draft).to_have_value("Change the report title")
    chat.refresh_from_db()
    assert chat.in_flight_until is None and turns == [] and errors == []
    assert not any(entry.get("role") == "user" for entry in chat.state["transcript"])
