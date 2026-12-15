"""Retry a held, unadmitted queued edit without consuming the next draft."""
import pytest
from playwright.sync_api import expect

from apps.assistant import context_refs, llm
from apps.assistant.models import WorkRevision
from apps.assistant.tests.test_conversation_tree_browser import choose
from apps.assistant.tests.test_message_sse import FakeResponse, TextBlock, ToolUseBlock, fake_llm  # noqa: F401
from apps.assistant.tests.test_private_authoring import FILES
from apps.assistant.tests.test_workspace_browser import (  # noqa: F401
    REAL_STREAM, author_workspace_browser, fast_renderer, installed_package, trusted_install, workspace_browser,
)
from apps.assistant.tests.test_workspace_report_context_browser import prepare_source_reports
from apps.orgs.models import OrgAssistantConfig


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("new_draft", [
    pytest.param("A new question about audience", id="typed"),
    pytest.param("", id="reply-only", marks=pytest.mark.heavy),
])
def test_queued_retry_retains_report_revision_and_new_draft(
    author_workspace_browser, fast_renderer, monkeypatch, fake_llm, new_draft,
):
    page, base, chat, _, errors = author_workspace_browser
    OrgAssistantConfig.objects.filter(org=chat.org).update(actions_enabled=True)
    context, (one, two) = prepare_source_reports(chat, "Revenue preview", "Audience preview")
    chat.state["transcript"] = [
        {"role": "user", "content": "What about revenue?"},
        {"role": "assistant", "content": [{"type": "text", "text": "Earlier revenue answer"}]},
        {"role": "user", "content": "What about audience?"},
        {"role": "assistant", "content": [{"type": "text", "text": "Earlier audience answer"}]},
    ]
    chat.authoring_context = {"version": 1, "pins": []}
    chat.save(update_fields=["authoring_context", "state"])

    from apps.assistant import private_runtime
    monkeypatch.setattr(private_runtime, "get_runtime", lambda: object())
    monkeypatch.setattr(llm, "stream_turn", REAL_STREAM)
    updated_files = [
        dict(file, content=file["content"].replace("name: Example", "name: Updated revenue"))
        for file in FILES
    ]
    calls = fake_llm(
        FakeResponse([ToolUseBlock("edit", "append_private_source", {
            "work_id": str(one[0].pk), "expected_revision": str(one[1].pk), "files": updated_files,
        })], "tool_use"),
        FakeResponse([TextBlock("The revenue report was updated.")]),
    )

    page.goto(base + f"/chat?conversation={chat.pk}&work={one[0].pk}")
    canvas = page.frame_locator("#privateReportFrame iframe").locator("canvas").first
    expect(canvas).to_be_visible()
    select = page.locator("#privateReportSelect")
    draft = page.locator("#assistantInput")
    for count, text in enumerate(("Change the chart axis", "Update the chart labels"), start=1):
        if select.get_attribute("aria-pressed") != "true":
            select.click()
        canvas.press("Enter")
        expect(page.locator("#privateQueueDraft")).to_be_visible()
        draft.fill(text)
        page.locator("#privateQueueDraft").click()
        expect(page.locator("#privateQueueCount")).to_have_text(str(count))
        page.locator("#privateOverlayClose").click()

    page.locator("#privateReportQueue").click()
    page.locator("#privateQueueUse").click()
    expect(draft).not_to_have_value("")
    edited = draft.input_value().replace("axis", "scale").replace("labels", "captions")
    assert "Change the chart scale" in edited and "Update the chart captions" in edited
    page.locator("#privateOverlayClose").click()
    choose(page, two)
    audience = page.locator('#privateReportFrame iframe[title^="Audience preview"]')
    expect(audience).to_be_visible()
    if not draft.is_visible():
        page.locator("#privateReportChat").click()

    reply_buttons = page.get_by_role("button", name="Reply to this response")
    reply_buttons.nth(0).click()
    draft.fill(edited)
    message_url = f"{base}/api/assistant/sessions/{chat.pk}/message"
    held = []
    page.route(message_url, lambda route: held.append(route))
    send = page.locator("#assistantSend")
    with page.expect_request(message_url) as original:
        send.click()
    original_body = original.value.post_data_json
    assert original_body["message"] == edited
    assert "active_report" not in original_body
    assert original_body["reply_to"] == {"index": 0}
    assert [ref["revision"] for ref in original_body["context_refs"]] == [str(one[1].pk)]

    draft.fill(new_draft)
    reply_buttons.nth(1).click()
    chips = page.locator('#assistantContextChips [data-kind="work"]')
    chips.click()
    audience_choice, = context_refs.choices(kind="work", query=str(two[0].pk), **context)["results"]
    page.locator("#assistantAddContext").click()
    page.get_by_role("button", name="This chat", exact=True).click()
    page.get_by_role("button", name=audience_choice["label"], exact=True).click()
    expect(chips).to_have_text(audience_choice["label"])
    reply = page.locator("#assistantReplyExcerpt")
    expect(reply).to_have_text("Earlier audience answer")

    retry = page.get_by_role("button", name="Retry", exact=True)
    for _ in range(2):
        held.pop(0).fulfill(status=503, json={"code": "chat_busy", "error": "Chat is busy. Try again."})
        expect(retry).to_be_visible()
        expect(send).to_have_text("Send")
        assert not held and calls == []
        with page.expect_request(message_url) as retried:
            retry.dblclick()
        assert retried.value.post_data_json == original_body
        expect(send).to_have_text("Stop")
        expect(draft).to_have_value(new_draft)
        expect(chips).to_have_text(audience_choice["label"])
        expect(reply).to_have_text("Earlier audience answer")

    held.pop(0).continue_()
    expect(page.locator("#assistantMessages")).to_contain_text("The revenue report was updated.", timeout=15000)
    expect(send).to_have_text("Send")
    expect(draft).to_have_value(new_draft)
    expect(chips).to_have_text(audience_choice["label"])
    expect(reply).to_have_text("Earlier audience answer")
    expect(audience).to_be_visible()
    schema = next(item["input_schema"] for item in calls[0]["tools"] if item["name"] == "append_private_source")
    assert schema["properties"]["work_id"]["enum"] == [str(one[0].pk)]
    assert WorkRevision.objects.filter(work=one[0], parent=one[1]).count() == 1
    assert list(WorkRevision.objects.filter(work=two[0]).values_list("pk", flat=True)) == [two[1].pk]
    assert not held and errors == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("status", [
    pytest.param(504),
    pytest.param(500, marks=pytest.mark.heavy),
    pytest.param(502, marks=pytest.mark.heavy),
])
def test_uncertain_gateway_failure_does_not_offer_message_retry(author_workspace_browser, status):
    page, base, chat, _, errors = author_workspace_browser
    page.goto(base + f"/chat?conversation={chat.pk}")
    posts = []

    def gateway(route):
        posts.append(route.request.post_data_json)
        route.fulfill(status=status, json={"error": "Gateway could not confirm the response."})

    page.route("**/message", gateway)
    draft = page.locator("#assistantInput")
    draft.fill("Change the report title")
    page.locator("#assistantSend").click()
    expect(page.locator("#assistantSystemStatus")).to_contain_text("Reply outcome unconfirmed")
    expect(page.get_by_role("button", name="Retry", exact=True)).to_have_count(0)
    expect(draft).to_have_value("Change the report title")
    assert len(posts) == 1 and errors == []
