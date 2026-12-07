"""Real composer and continuation requests with synthetic provider responses."""
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import urlsplit

import pytest
from django.db import connection, connections
from playwright.sync_api import expect, sync_playwright

from apps.assistant import llm, source_continuations, source_queries
from apps.assistant.models import AssistantSession, WorkRevision
from apps.assistant.tests.test_answer_review import submission, submit_response
from apps.assistant.tests.test_conversation_tree_browser import choose
from apps.assistant.tests.test_message_sse import FakeResponse, ToolUseBlock, fake_llm  # noqa: F401
from apps.assistant.tests.test_private_authoring import FILES
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_continuations import QUESTION, source_call
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.tests.test_workspace_browser import (  # noqa: F401
    REAL_STREAM, author_workspace_browser, fast_renderer, installed_package, trusted_install, workspace_browser,
)
from apps.assistant.tests.test_workspace_report_context_browser import prepare_source_reports
from apps.orgs.models import OrgAssistantConfig

pytestmark = pytest.mark.django_db(transaction=True)


def test_edited_queued_requests_keep_exact_report_target(author_workspace_browser, fast_renderer, monkeypatch, fake_llm):
    page, base, chat, _, errors = author_workspace_browser
    OrgAssistantConfig.objects.filter(org=chat.org).update(actions_enabled=True)
    _, (one, two) = prepare_source_reports(chat, "Revenue preview", "Audience preview")
    chat.authoring_context = {"version": 1, "pins": []}
    chat.state["transcript"] = [{"role": "assistant", "content": [{"type": "text", "text": "Earlier private answer"}]}]
    chat.save(update_fields=["authoring_context", "state"])
    monkeypatch.setattr(llm, "stream_turn", REAL_STREAM)
    updated_files = [dict(file, content=file["content"].replace("name: Example", "name: Updated revenue"))
                     for file in FILES]
    calls = fake_llm(
        FakeResponse([ToolUseBlock("edit", "append_private_source", {
            "work_id": str(one[0].pk), "expected_revision": str(one[1].pk), "files": updated_files,
        })], "tool_use"),
        FakeResponse([ToolUseBlock("finish", "submit_answer", {
            "mode": "help", "text": "The revenue report was updated.",
        })], "tool_use"),
    )
    page.goto(base + f"/chat?conversation={chat.pk}&work={one[0].pk}")
    canvas = page.frame_locator("#privateReportFrame iframe").locator("canvas").first
    expect(canvas).to_be_visible()
    draft = page.locator("#assistantInput")
    select = page.locator("#privateReportSelect")
    for count, text in enumerate(("Change the chart axis", "Update the chart labels"), start=1):
        expect(select).to_be_enabled()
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
    expect(draft).to_have_value(re.compile("Update the chart labels"))
    original = draft.input_value()
    assert "Change the chart axis" in original and "Update the chart labels" in original
    page.locator("#privateOverlayClose").click()
    choose(page, two)
    expect(page.locator('#privateReportFrame iframe[title^="Audience preview"]')).to_be_visible()
    if not draft.is_visible():
        page.locator("#privateReportChat").click()
    edited = original.replace("axis", "scale").replace("labels", "captions")
    draft.fill(edited)
    expect(page.locator('#assistantContextChips [data-kind="work"]')).to_have_count(1)
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/message")) as sent:
        page.locator("#assistantSend").click()
    payload = sent.value.post_data_json
    assert payload["message"] == edited
    assert "active_report" not in payload
    assert [ref["revision"] for ref in payload["context_refs"]] == [str(one[1].pk)]
    expect(page.locator("#assistantMessages")).to_contain_text("The revenue report was updated.", timeout=15000)
    schema = next(item["input_schema"] for item in calls[0]["tools"] if item["name"] == "append_private_source")
    assert schema["properties"]["work_id"]["enum"] == [str(one[0].pk)]
    assert WorkRevision.objects.filter(work=one[0], parent=one[1]).exists()
    assert list(WorkRevision.objects.filter(work=two[0]).values_list("pk", flat=True)) == [two[1].pk]

    assert errors == []


@pytest.mark.parametrize("background", [False, True], ids=["selected", "background"])
def test_worker_owned_poll_loads_transcript_once_when_selected(
    source_context, executor, login, live_server, monkeypatch, background,
):
    studio, actor, chat, grant = source_context
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setitem(connection.settings_dict, "CONN_MAX_AGE", 0)
    sibling = AssistantSession.objects.create(org=studio.org, studio=studio, user=actor,
                                               purpose="workspace", title="Another conversation")
    calls = []
    preparing, release = Event(), Event()

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            yield source_call(grant)
        else:
            preparing.set()
            assert release.wait(15)
            entry = next(row for row in reversed(messages) if row.get("tool_use_id") == "read")
            args = submission(entry)
            args["claims"][0]["column"] = "total"
            args["text"] = "The scheduled answer is ready. " + args["text"]
            yield from submit_response(args)

    def worker():
        try:
            return source_continuations.process_next()
        finally:
            connections.close_all()

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    client = login(actor)
    base = f"{live_server.url}/s/{studio.org.slug}/{studio.slug}"
    detail = f"{base}/api/assistant/sessions/{chat.pk}"
    reads, posts = [], []

    def record(req):
        if req.method == "GET" and req.url.split("?", 1)[0] == detail:
            reads.append(urlsplit(req.url).query)
        if req.method == "POST" and req.url == detail + "/message":
            posts.append(req.post_data_json)

    def poll(response):
        return response.url == detail + "?status=1"

    with sync_playwright() as playwright, ThreadPoolExecutor(max_workers=1) as pool:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1600, "height": 900})
        context.add_cookies([{"name": name, "value": cookie.value, "url": live_server.url}
                             for name, cookie in client.cookies.items()])
        page = context.new_page()
        page.goto(base + f"/chat?conversation={chat.pk}")
        expect(page.locator("#assistantInput")).to_be_enabled()
        page.on("request", record)
        page.locator("#assistantInput").fill(QUESTION)
        page.locator("#assistantSend").click()
        expect(page.locator(".assistant-source-progress")).to_be_visible()
        if background:
            page.locator(f'#chatHistoryList a[data-conversation="{sibling.pk}"]').click()
            expect(page.locator(".assistant-empty")).to_be_visible()
        assert source_queries.process_next(worker_id="test")
        future = pool.submit(worker)
        try:
            assert preparing.wait(10)
            for _ in range(2):
                status = page.wait_for_event("response", predicate=poll).json()
                assert status["in_flight"] and "transcript" not in status
            assert reads == ["status=1"] * len(reads)
        finally:
            release.set()
        assert future.result(timeout=10)
        if background:
            unread = page.locator(f'#chatHistoryList li:has(a[data-conversation="{chat.pk}"])')
            expect(unread).to_have_attribute("data-chat-state", "unread", timeout=10000)
            assert "" not in reads
            unread.locator("a[data-conversation]").click()
        expect(page.locator("#assistantMessages")).to_contain_text("The scheduled answer is ready.", timeout=10000)
        assert reads.count("") == 1 and reads[-1] == ""
        assert [post["message"] for post in posts] == [QUESTION]
        assert len(calls) == 2
        browser.close()
