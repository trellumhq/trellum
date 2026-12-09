"""Real composer and continuation requests with synthetic provider responses."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import urlsplit

import pytest
from django.db import connection, connections
from playwright.sync_api import expect, sync_playwright

from apps.assistant import llm, source_continuations, source_queries
from apps.assistant.models import AssistantSession
from apps.assistant.tests.test_answer_review import submission, submit_response
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_continuations import QUESTION, source_call
from apps.assistant.tests.test_source_queries import executor  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("background", [
    pytest.param(True, id="background"),
    pytest.param(False, id="selected", marks=pytest.mark.heavy),
])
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
