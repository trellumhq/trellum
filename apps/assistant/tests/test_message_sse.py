"""The turn endpoint: SSE event protocol, tool loop, persistence, spend."""
import json
from decimal import Decimal

import pytest

from apps.assistant import answer_review, llm
from apps.assistant.models import AssistantSession, LlmUsage

# Tool workers now verify the persisted turn lease on their own connection.
pytestmark = pytest.mark.django_db(transaction=True)


# ── Fake Anthropic client ───────────────────────────────────────────────────

class FakeUsage:
    def __init__(self, input_tokens=1000, output_tokens=500):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_input_tokens = 0
        self.cache_creation_input_tokens = 0


class TextBlock:
    type = "text"

    def __init__(self, text):
        self.text = text

    def model_dump(self):
        return {"type": "text", "text": self.text}


class ToolUseBlock:
    type = "tool_use"

    def __init__(self, id, name, input):  # noqa: A002
        self.id, self.name, self.input = id, name, input

    def model_dump(self):
        return {"type": "tool_use", "id": self.id, "name": self.name, "input": self.input}


class FakeResponse:
    def __init__(self, content, stop_reason="end_turn"):
        self.content = content
        self.stop_reason = stop_reason
        self.usage = FakeUsage()


class FakeStream:
    """Stands in for ``client.messages.stream(...)``'s context manager.

    Text arrives in several chunks, as it does from the real API, so the
    suite exercises the multi-frame path rather than a single-frame one that
    would pass even if streaming were reverted.
    """

    CHUNK = 8

    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def text_stream(self):
        for block in self._response.content:
            if getattr(block, "type", None) != "text":
                continue
            text = block.text or ""
            for i in range(0, len(text), self.CHUNK):
                yield text[i : i + self.CHUNK]

    def get_final_message(self):
        return self._response


class FakeMessages:
    def __init__(self, responses, calls):
        self._responses = list(responses)
        self.calls = calls

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        return FakeStream(self._responses.pop(0))


class FakeClient:
    def __init__(self, responses, calls):
        self.messages = FakeMessages(responses, calls)


@pytest.fixture
def fake_llm(monkeypatch):
    """Install a canned Anthropic response sequence; returns the call log."""
    calls = []

    def _install(*responses):
        monkeypatch.setattr(
            llm, "_anthropic_client", lambda config, client=FakeClient(responses, calls): client
        )
        return calls

    return _install


@pytest.fixture
def session(viewer, org, studio_tree):
    return AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)


def post_message(client, prefix, session, text="how was revenue last week?", **extra):
    payload = {"message": text}
    payload.update(extra)
    return client.post(
        f"{prefix}/sessions/{session.pk}/message",
        data=json.dumps(payload),
        content_type="application/json",
    )


def drain(response) -> str:
    """Consume a streaming response (the generator only runs when read)."""
    return b"".join(response.streaming_content).decode("utf-8")


def frames(response) -> list[tuple[str, dict]]:
    """Parse an SSE body into [(event name, data dict), ...]."""
    raw = drain(response)
    out = []
    for chunk in raw.split("\n\n"):
        if not chunk.strip() or chunk.startswith(":"):  # ": keepalive" comments
            continue
        lines = chunk.split("\n")
        name = lines[0].removeprefix("event: ")
        data = json.loads(lines[1].removeprefix("data: "))
        out.append((name, data))
    return out


class TestEventProtocol:
    def test_plain_answer_stream(self, login, viewer, prefix, session, assistant_config, fake_llm):
        fake_llm(FakeResponse([TextBlock("Unapproved revenue was $5.00."), ToolUseBlock("finish", "submit_answer", {"mode": "limitation"})], "tool_use"))
        resp = post_message(login(viewer), prefix, session)

        assert resp.status_code == 200
        assert resp["Content-Type"] == "text/event-stream"
        assert resp["Cache-Control"] == "no-cache"
        assert resp["X-Accel-Buffering"] == "no"

        events = frames(resp)
        names = [name for name, _ in events]
        # Provider prose is draft; only the server-rendered submission is
        # delivered, after usage has been booked.
        assert names[0] == "turn_start"
        assert names[-4:] == ["usage", "text_delta", "done", "turn_end"]
        assert names.count("text_delta") == 1
        assert set(names) == {"turn_start", "text_delta", "usage", "done", "turn_end"}

        by_type = dict(events)
        assert by_type["turn_start"]["session_id"] == session.pk
        assert by_type["turn_start"]["model"] == "claude-sonnet-4-6"
        streamed = "".join(d["text"] for n, d in events if n == "text_delta")
        assert streamed == answer_review.MESSAGES["limitation"]
        assert by_type["done"]["stop_reason"] == "stop"
        assert by_type["turn_end"]["session_id"] == session.pk

    def test_frames_are_well_formed_sse(self, login, viewer, prefix, session, assistant_config, fake_llm):
        fake_llm(FakeResponse([TextBlock("hi")]))
        raw = drain(post_message(login(viewer), prefix, session))
        assert raw.startswith("event: turn_start\ndata: {")
        assert raw.endswith("\n\n")
        for chunk in [c for c in raw.split("\n\n") if c.strip()]:
            lines = chunk.split("\n")
            assert len(lines) == 2
            assert lines[0].startswith("event: ")
            assert lines[1].startswith("data: ")

    def test_tool_loop_emits_tool_events(
        self, login, viewer, prefix, session, assistant_config, fake_llm, report_row
    ):
        fake_llm(
            FakeResponse(
                [ToolUseBlock("tu_1", "list_reports", {})], stop_reason="tool_use"
            ),
            FakeResponse([ToolUseBlock("finish", "submit_answer", {"mode": "help"})], "tool_use"),
        )
        events = frames(post_message(login(viewer), prefix, session))
        names = [name for name, _ in events]
        # Data tools retain their events. Submission bookkeeping stays
        # internal, with usage preceding the server-rendered answer.
        assert names[:4] == ["turn_start", "usage", "tool_use", "tool_result"]
        assert names[-4:] == ["usage", "text_delta", "done", "turn_end"]
        tool_result = [d for n, d in events if n == "tool_result"][0]
        assert tool_result["is_error"] is False
        assert report_row.slug in tool_result["excerpt"]
        assert f"/s/demo/casino/r/{report_row.slug}/" in tool_result["excerpt"]
        # Every tool_result carries provenance; list_reports has none.
        assert tool_result["provenance"] is None
        session.refresh_from_db()
        tool_entry = [e for e in session.state["transcript"] if e["role"] == "tool"][0]
        assert "provenance" in tool_entry

    def test_query_provenance_rides_the_frame(
        self, login, viewer, prefix, session, assistant_config, fake_llm, report_row, studio_tree
    ):
        out = studio_tree.output_dir / report_row.slug
        out.mkdir(parents=True, exist_ok=True)
        (out / "data.json").write_text(json.dumps({"_ds_d": {
            "_cols": ["date", "n"], "_data": [["2026-03-01", 1]], "_dict": {},
        }}), encoding="utf-8")
        (out / "_meta.json").write_text(json.dumps({
            "slug": report_row.slug, "last_run": "2026-03-02T04:00:00Z", "last_status": "success",
        }), encoding="utf-8")
        fake_llm(
            FakeResponse([ToolUseBlock("tu_1", "query_report_data",
                                       {"slug": report_row.slug, "dataset_id": "d"})],
                         stop_reason="tool_use"),
            FakeResponse([TextBlock("1 row.")]),
        )
        events = frames(post_message(login(viewer), prefix, session))
        prov = [d for n, d in events if n == "tool_result"][0]["provenance"]
        assert prov["report"] == report_row.slug
        assert prov["built_at"] == "2026-03-02T04:00:00Z"
        assert prov["link"] == f"/s/demo/casino/r/{report_row.slug}/"
        assert prov["rows_total"] == prov["rows_after"] == prov["rows_returned"] == 1

    def test_llm_error_becomes_error_event_not_500(
        self, login, viewer, prefix, session, assistant_config, monkeypatch
    ):
        class Boom:
            @property
            def messages(self):
                raise RuntimeError("kaboom")

        monkeypatch.setattr(llm, "_anthropic_client", lambda config: Boom())
        events = frames(post_message(login(viewer), prefix, session))
        assert [n for n, _ in events] == ["turn_start", "error", "turn_end"]
        err = dict(events)["error"]
        # The exception is logged server-side; the stream gets a user-safe line.
        assert err["code"] == "provider"
        assert "kaboom" not in err["message"]
        assert "RuntimeError" not in err["message"]

    def test_org_admins_get_the_technical_detail_viewers_do_not(
        self, login, viewer, org_admin, org, studio_tree, prefix, session,
        make_assistant_config, monkeypatch,
    ):
        # The incident: a gateway that speaks the wrong dialect makes the SDK
        # trip an AssertionError with no message. A viewer sees the safe line
        # only; the admin who set the URL also sees what broke, and where.
        make_assistant_config(org, base_url="https://gw.example.com/v1")

        class Boom:
            @property
            def messages(self):
                raise AssertionError()

        monkeypatch.setattr(llm, "_anthropic_client", lambda config: Boom())
        viewer_err = dict(frames(post_message(login(viewer), prefix, session)))["error"]
        assert viewer_err["code"] == "provider" and "detail" not in viewer_err

        admin_session = AssistantSession.objects.create(user=org_admin, org=org, studio=studio_tree)
        admin_err = dict(frames(post_message(login(org_admin), prefix, admin_session)))["error"]
        assert admin_err["message"] == viewer_err["message"]
        assert admin_err["detail"] == "protocol: The provider returned an invalid response. (gw.example.com)"

    def test_tool_results_reach_the_model_framed_as_data(
        self, login, viewer, prefix, session, assistant_config, fake_llm, report_row
    ):
        calls = fake_llm(
            FakeResponse([ToolUseBlock("tu_1", "list_reports", {})], stop_reason="tool_use"),
            FakeResponse([TextBlock("ok")]),
        )
        events = frames(post_message(login(viewer), prefix, session))
        sent = calls[1]["messages"][-1]["content"][0]["content"]
        assert sent.startswith('<data source="studio:') and sent.rstrip().endswith("</data>")
        # ... while the widget's excerpt stays the plain table.
        assert not dict(events)["tool_result"]["excerpt"].startswith("<data")


class TestReportBoundTurn:
    def test_forbidden_tool_result_and_context_never_reach_model_or_transcript(
        self, login, selected_viewer, org, studio_tree, prefix, report_row,
        assistant_config, fake_llm,
    ):
        (studio_tree.project_root / "assistant.md").write_text(
            "GLOBAL BRIEFING SECRET", encoding="utf-8"
        )
        session = AssistantSession.objects.create(
            user=selected_viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
        )
        calls = fake_llm(
            FakeResponse([
                ToolUseBlock("tu_1", "query_report_data", {
                    "slug": "private-report", "dataset_id": "secret",
                })
            ], stop_reason="tool_use"),
            FakeResponse([TextBlock("That report is outside this conversation.")]),
        )

        response = post_message(
            login(selected_viewer), prefix, session,
            page={"path": f"/s/demo/casino/r/{report_row.slug}/", "title": "Allowed"},
        )
        events = frames(response)
        tool_result = [data for name, data in events if name == "tool_result"][0]
        assert tool_result["is_error"] is True
        assert "cannot access" in tool_result["excerpt"]

        system = json.dumps(calls[0]["system"])
        sent_back = json.dumps(calls[1]["messages"])
        assert "GLOBAL BRIEFING SECRET" not in system
        assert "private-report" not in system
        assert "GLOBAL BRIEFING SECRET" not in sent_back
        session.refresh_from_db()
        assert "GLOBAL BRIEFING SECRET" not in json.dumps(session.state["transcript"])

    def test_other_report_page_requires_a_new_conversation(
        self, login, selected_viewer, org, studio_tree, prefix, report_row,
        assistant_config, fake_llm,
    ):
        session = AssistantSession.objects.create(
            user=selected_viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
        )
        calls = fake_llm(FakeResponse([TextBlock("must not run")]))
        response = post_message(
            login(selected_viewer), prefix, session,
            page={"path": "/s/demo/casino/r/private-report/", "title": "Private"},
        )
        assert response.status_code == 409
        assert response.json()["code"] == "report_context_changed"
        assert calls == []


class TestDeadline:
    def test_slow_tool_hits_the_deadline_and_the_partial_transcript_survives(
        self, login, viewer, prefix, session, assistant_config, fake_llm, settings, monkeypatch
    ):
        from threading import Event
        from types import SimpleNamespace

        from django.db import connections
        from apps.assistant import chat_turn, tools

        settings.ASSISTANT_TURN_DEADLINE_S = 1
        clock = [100.0]
        monkeypatch.setattr(chat_turn, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        entered, release, finished = Event(), Event(), Event()

        def slow_tool(self, name, args):
            # Expire only after this tool starts, independent of prompt/DB time.
            clock[0] += 2
            entered.set()
            try:
                assert release.wait(10), "SSE request did not return at its deadline"
                return "slow result"
            finally:
                connections.close_all()
                finished.set()

        monkeypatch.setattr(tools.AssistantToolbox, "execute", slow_tool)
        calls = fake_llm(
            FakeResponse([ToolUseBlock("tu_1", "list_reports", {})], stop_reason="tool_use"),
            FakeResponse([TextBlock("never reached")]),
        )
        try:
            events = frames(post_message(login(viewer), prefix, session))
            assert entered.is_set() and not finished.is_set()
        finally:
            release.set()
            assert finished.wait(10), "Test tool did not stop"
        assert [n for n, _ in events if n != "keepalive"] == ["turn_start", "usage", "tool_use", "error", "turn_end"]
        assert len(calls) == 1
        err = dict(events)["error"]
        assert err["code"] == "deadline"
        assert err["message"] == "Stopped after 1 seconds. Ask a narrower question."
        session.refresh_from_db()
        assert [e["role"] for e in session.state["transcript"]] == ["user", "assistant"]

    def test_a_provider_failure_after_the_deadline_is_reported_as_the_deadline(self):
        # The provider timed out because we told it to: that is the deadline,
        # not a provider error. Before the deadline it is the provider's.
        expired, live = llm._Clock(lambda: -0.1, 8), llm._Clock(lambda: 30.0, 8)
        assert llm._call_failed(expired, TimeoutError())["code"] == "deadline"
        assert llm._call_failed(live, TimeoutError())["code"] == "provider"

    def test_sdk_clients_leave_retrying_to_the_turn_loop(self):
        # With SDK retries on, one 8 s timeout becomes three and overruns the
        # deadline; the loops already retry rate limits and 5xx themselves.
        assert llm._openai_client(llm.LLMConfig(provider="openai", api_key="k")).max_retries == 0
        assert llm._anthropic_client(llm.LLMConfig(provider="anthropic", api_key="k")).max_retries == 0


class TestPersistenceAndSpend:
    def test_transcript_and_title_persisted(
        self, login, viewer, prefix, session, assistant_config, fake_llm
    ):
        fake_llm(FakeResponse([TextBlock("Unapproved revenue was $5.00."), ToolUseBlock("finish", "submit_answer", {"mode": "limitation"})], "tool_use"))
        drain(post_message(login(viewer), prefix, session, text="how was revenue?"))
        session.refresh_from_db()
        assert session.title == "how was revenue?"
        roles_seen = [e["role"] for e in session.visible_transcript]
        assert roles_seen == ["user", "assistant"]
        assert session.state["usage"]["input_tokens"] == 1000
        assert session.state["usage"]["output_tokens"] == 500

    def test_page_context_stored_but_not_in_message_text(
        self, login, viewer, prefix, session, assistant_config, fake_llm
    ):
        calls = fake_llm(FakeResponse([TextBlock("ok")]))
        drain(post_message(
            login(viewer), prefix, session, text="what is this?",
            page={"path": "/s/demo/casino/r/player-overview/", "title": "Player Overview"},
        ))
        session.refresh_from_db()
        entry = session.state["transcript"][0]
        assert entry["content"] == "what is this?"  # transcript stays clean
        assert "Player Overview" in entry["page"]
        # ... but the model does see it.
        sent = calls[0]["messages"][-1]["content"]
        assert "currently viewing" in json.dumps(sent)

    def test_chart_context_reaches_the_model(
        self, login, viewer, prefix, session, assistant_config, fake_llm
    ):
        calls = fake_llm(FakeResponse([TextBlock("ok")]))
        drain(post_message(
            login(viewer), prefix, session, text="why the dip?",
            page={"path": "/s/demo/casino/r/player-overview/", "title": "Player Overview",
                  "chart": {"section_id": "s1", "title": "Revenue by day",
                            "kind": "LineChart", "dataset_id": "revenue_daily"}},
        ))
        sent = json.dumps(calls[0]["messages"][-1]["content"])
        assert "asking about chart 'Revenue by day' (LineChart, dataset revenue_daily)" in sent

    def test_report_binding_does_not_follow_page_path(
        self, login, viewer, prefix, session, assistant_config, fake_llm, report_row
    ):
        fake_llm(FakeResponse([TextBlock("ok")]))
        drain(post_message(
            login(viewer), prefix, session, text="explain this",
            page={"path": f"/s/demo/casino/r/{report_row.slug}/index.html", "title": "x"},
        ))
        session.refresh_from_db()
        assert session.scope == AssistantSession.SCOPE_FULL
        assert session.report is None

    def test_cost_recorded_to_the_ledger(
        self, login, viewer, org, prefix, session, assistant_config, fake_llm
    ):
        fake_llm(FakeResponse([TextBlock("ok")]))
        events = frames(post_message(login(viewer), prefix, session))
        usage = dict(events)["usage"]
        # 1000 in @ $3/MTok + 500 out @ $15/MTok = $0.0105
        assert usage["cost_delta_usd"] == 0.0105
        assert LlmUsage.user_month_total(org, viewer) == Decimal("0.0105")

    def test_unpriced_model_still_answers_without_recording_unknown_spend(
        self, login, viewer, org, prefix, session, make_assistant_config, fake_llm
    ):
        make_assistant_config(org, model="claude-future-9")
        fake_llm(FakeResponse([TextBlock("ok")]))
        events = frames(post_message(login(viewer), prefix, session))
        usage = dict(events)["usage"]
        assert usage["cost_delta_usd"] is None
        assert usage["session_cost_usd"] is None
        assert LlmUsage.user_month_total(org, viewer) == Decimal("0")
        session.refresh_from_db()
        assert session.usage["input_tokens"] > 0
        assert session.to_summary()["cost_usd"] is None

    def test_second_turn_accumulates(
        self, login, viewer, org, prefix, session, assistant_config, fake_llm
    ):
        fake_llm(FakeResponse([TextBlock("a")]), FakeResponse([TextBlock("b")]))
        client = login(viewer)
        drain(post_message(client, prefix, session))
        drain(post_message(client, prefix, session, text="and now?"))
        assert LlmUsage.user_month_total(org, viewer) == Decimal("0.0210")
        session.refresh_from_db()
        assert len(session.state["transcript"]) == 4


class TestGuards:
    def test_missing_message_400(self, login, viewer, prefix, session, assistant_config):
        resp = post_message(login(viewer), prefix, session, text="   ")
        assert resp.status_code == 400
        assert resp.json()["error"] == "missing 'message'"

    def test_unavailable_503(self, login, viewer, prefix, session, make_assistant_config, org):
        make_assistant_config(org, enabled=False)
        resp = post_message(login(viewer), prefix, session)
        assert resp.status_code == 503
        assert resp.json()["code"] == "unavailable"
        assert "disabled" in resp.json()["error"]

    def test_budget_cap_blocks_the_turn_402(
        self, login, viewer, org, prefix, session, make_assistant_config, fake_llm
    ):
        make_assistant_config(org, per_user_budget_usd=Decimal("0.01"))
        LlmUsage.add_cost(org, viewer, 0.02)
        calls = fake_llm(FakeResponse([TextBlock("should never run")]))
        resp = post_message(login(viewer), prefix, session)
        assert resp.status_code == 402
        assert "Budget cap reached" in resp.json()["error"]
        assert calls == []  # no API call was made

    def test_org_cap_blocks_the_turn(
        self, login, viewer, other_viewer, org, prefix, session, make_assistant_config
    ):
        make_assistant_config(org, monthly_budget_usd=Decimal("1.00"))
        LlmUsage.add_cost(org, other_viewer, 1)
        resp = post_message(login(viewer), prefix, session)
        assert resp.status_code == 402
        assert "Organization budget cap reached" in resp.json()["error"]

    def test_cap_reached_mid_turn_stops_the_loop(
        self, login, viewer, org, prefix, session, make_assistant_config, fake_llm, report_row
    ):
        """One user message can drive many API calls — the cap applies to each."""
        make_assistant_config(org, per_user_budget_usd=Decimal("0.005"))
        calls = fake_llm(
            FakeResponse([ToolUseBlock("tu_1", "list_reports", {})], stop_reason="tool_use"),
            FakeResponse([TextBlock("never reached")]),
        )
        events = frames(post_message(login(viewer), prefix, session))
        names = [n for n, _ in events]
        assert names == ["turn_start", "usage", "error", "turn_end"]
        assert "Budget cap reached" in dict(events)["error"]["message"]
        assert len(calls) == 1

    def test_a_second_turn_while_one_streams_is_409(
        self, login, viewer, prefix, session, assistant_config, fake_llm
    ):
        fake_llm(FakeResponse([TextBlock("a")]), FakeResponse([TextBlock("b")]))
        client = login(viewer)
        first = post_message(client, prefix, session)  # not drained: still in flight
        second = post_message(client, prefix, session, text="again?")
        assert second.status_code == 409
        assert second.json() == {
            "error": "A reply is still streaming in another tab.", "code": "busy"
        }
        drain(first)  # the turn ends and releases the claim
        assert post_message(client, prefix, session, text="now?").status_code == 200

    def test_cancel_turn_releases_in_flight_claim_and_fences_abandoned_turn(
        self, login, viewer, other_viewer, prefix, session, assistant_config, fake_llm
    ):
        fake_llm(FakeResponse([TextBlock("abandoned")]), FakeResponse([TextBlock("fresh")]))
        client = login(viewer)
        first = post_message(client, prefix, session, text="first")  # claimed, not drained
        assert first.status_code == 200
        # Other user cannot cancel this session's turn
        other_cancel = login(other_viewer).post(
            f"{prefix}/sessions/{session.pk}/message",
            data=json.dumps({"cancel_turn": True}),
            content_type="application/json",
        )
        assert other_cancel.status_code == 404
        # Owner cancels the in-flight streaming turn -> releases immediately
        client = login(viewer)
        cancel = client.post(
            f"{prefix}/sessions/{session.pk}/message",
            data=json.dumps({"cancel_turn": True}),
            content_type="application/json",
        )
        assert cancel.status_code == 200
        assert cancel.json() == {"cancelled": True}
        # Immediate next message succeeds without 409 busy
        second = post_message(client, prefix, session, text="second")
        assert second.status_code == 200
        drain(second)
        # Draining the abandoned generator does not clobber the second turn
        drain(first)
        session.refresh_from_db()
        user_texts = [e.get("content") for e in session.visible_transcript if e.get("role") == "user"]
        assert user_texts == ["second"]

    def test_unadmitted_submit_answer_heals_on_next_turn(
        self, login, viewer, prefix, session, assistant_config, fake_llm
    ):
        from apps.assistant import turns
        # Simulate an interrupted SSE stream right after checkpoint saved a
        # submit_answer tool_use with _continuation_error=True (no tool admitted).
        session.state.update({
            "transcript": [
                {"role": "user", "content": "check sales"},
                {
                    "role": "assistant",
                    "_internal": True,
                    "_response_identity": "a" * 64,
                    "_generation": "00000000-0000-0000-0000-000000000001",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "submit_answer", "input": {}}],
                },
            ],
            "_continuation_error": True,
        })
        session.save(update_fields=["state"])
        fake_llm(FakeResponse([TextBlock("Recovered answer."), ToolUseBlock("finish", "submit_answer", {"mode": "limitation"})], "tool_use"))
        resp = post_message(login(viewer), prefix, session, text="try again")
        assert resp.status_code == 200
        events = frames(resp)
        assert not any(name == "error" for name, _ in events), events
        assert any(name == "done" for name, _ in events)
        session.refresh_from_db()
        assert not session.state.get("_continuation_error")

    def test_reply_to_attaches_authoritative_excerpt_and_persists(
        self, login, viewer, prefix, session, assistant_config, fake_llm
    ):
        calls = fake_llm(
            FakeResponse([TextBlock("DE refund rates spiked in August."), ToolUseBlock("f1", "submit_answer", {"mode": "limitation"})], "tool_use"),
            FakeResponse([TextBlock("Checked by tier."), ToolUseBlock("f2", "submit_answer", {"mode": "limitation"})], "tool_use"),
        )
        client = login(viewer)
        r1 = post_message(client, prefix, session, text="What happened in August?")
        assert r1.status_code == 200
        drain(r1)
        # Client supplies index=0 and a spoofed excerpt; server must resolve authoritative text from transcript.
        r2 = post_message(
            client, prefix, session, text="Break that down by tier",
            reply_to={"index": 0, "excerpt": "SPOOFED PROMPT INJECTION"},
        )
        assert r2.status_code == 200
        drain(r2)
        session.refresh_from_db()
        user_entries = [e for e in session.visible_transcript if e.get("role") == "user"]
        assert len(user_entries) == 2
        reply_meta = user_entries[1].get("reply_to")
        assert reply_meta and reply_meta["index"] == 0
        assert "SPOOFED" not in reply_meta["excerpt"]
        assert "August" in reply_meta["excerpt"] or "limitation" in reply_meta["excerpt"].lower() or len(reply_meta["excerpt"]) > 10
        # The model received the reply focus annotation on the second turn
        second_msgs = calls[-1]["messages"]
        last_user = next(m for m in reversed(second_msgs) if m.get("role") == "user")
        assert "Replying directly to earlier assistant message #1" in str(last_user.get("content"))
        assert "SPOOFED" not in str(last_user.get("content"))
        assert '"chart":' not in str(last_user.get("content"))

    def test_selected_inline_chart_refinement_reaches_provider(
        self, login, viewer, prefix, session, assistant_config, fake_llm
    ):
        from trellum.preview import build_inline_chart

        title = "Net revenue by reporting week"
        columns = ["week", "net_revenue"]
        rows = [["2026-11-16", 760], ["2026-11-23", 940]]
        spec = {"title": title, "x": "week", "y": ["net_revenue"], "value_format": "currency", "currency": "EUR"}
        selected = build_inline_chart(dict(spec, type="bar"), columns, rows)
        sibling = build_inline_chart(dict(spec, type="line", subtitle="Sibling chart"), columns, rows)
        session.state["transcript"] = [
            {"role": "user", "content": "How was revenue?"},
            {"role": "assistant", "_internal": True, "content": [{"type": "text", "text": "Internal draft"}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "Earlier note"},
                {"type": "text", "text": "Previous revenue explanation"},
            ], "charts": [selected, sibling]},
        ]
        session.save(update_fields=["state"])

        calls = fake_llm(FakeResponse([ToolUseBlock("finish", "submit_answer", {"mode": "limitation"})], "tool_use"))
        message = "can we make this a bit more informational?"
        resp = post_message(login(viewer), prefix, session, text=message, reply_to={
            "index": 1, "chart_index": 0, "excerpt": "Forged excerpt", "chart": {"title": "Forged chart"},
        })
        assert resp.status_code == 200
        assert "done" in dict(frames(resp))
        assert len(calls) == 1
        sent = calls[0]["messages"][-1]["content"][0]["text"]
        data = json.loads(sent.split('<data source="reply-target">', 1)[1].split("</data>", 1)[0])
        assert sent.startswith(message + "\n")
        assert "Replying directly to earlier assistant message #2" in sent
        assert "Forged" not in sent and "Sibling chart" not in sent
        assert data["excerpt"] == f'Chart "{title}" (bar)'
        assert data["chart"] == {k: v for k, v in selected.items() if k not in {"paletteDark", "paletteLight"}}
        prompt = "\n".join(block["text"] for block in calls[0]["system"])
        assert "return a revised inline chart via submit_answer" in prompt
        assert "revise the visual only if requested" in prompt

        session.refresh_from_db()
        saved = session.visible_transcript[-2]
        assert saved["content"] == message
        assert saved["reply_to"] == {"index": 1, "chart_index": 0, "excerpt": data["excerpt"]}

    def test_other_users_session_404(self, login, other_viewer, prefix, session, assistant_config):
        assert post_message(login(other_viewer), prefix, session).status_code == 404

    def test_unauthenticated_401(self, client, prefix, session):
        assert post_message(client, prefix, session).status_code == 401

    def test_get_not_allowed(self, login, viewer, prefix, session, assistant_config):
        assert login(viewer).get(f"{prefix}/sessions/{session.pk}/message").status_code == 405


class TestAuditRegressions:
    def test_readonly_tool_interrupted_at_deadline_heals_next_turn(
        self, login, viewer, prefix, session, assistant_config, fake_llm, settings, monkeypatch, report_row
    ):
        from threading import Event
        from types import SimpleNamespace
        from django.db import connections
        from apps.assistant import chat_turn, tools

        settings.ASSISTANT_TURN_DEADLINE_S = 1
        clock = [100.0]
        monkeypatch.setattr(chat_turn, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        entered, release, finished = Event(), Event(), Event()
        orig_execute = tools.AssistantToolbox.execute

        def slow_first_call(self, name, args):
            if name == "list_reports":
                clock[0] += 2
                entered.set()
                try:
                    assert release.wait(10)
                    return "slow"
                finally:
                    connections.close_all()
                    finished.set()
            return orig_execute(self, name, args)

        monkeypatch.setattr(tools.AssistantToolbox, "execute", slow_first_call)
        fake_llm(
            FakeResponse([ToolUseBlock("tu_ro", "list_reports", {})], stop_reason="tool_use"),
            FakeResponse([TextBlock("Draft"), ToolUseBlock("fin", "submit_answer", {"mode": "help"})], "tool_use"),
        )
        client = login(viewer)
        try:
            first_events = frames(post_message(client, prefix, session))
            assert entered.is_set()
        finally:
            release.set()
            assert finished.wait(10)
        assert dict(first_events)["error"]["code"] == "deadline"

        monkeypatch.setattr(tools.AssistantToolbox, "execute", orig_execute)
        follow = post_message(client, prefix, session, text="Try again")
        assert follow.status_code == 200
        follow_events = frames(follow)
        assert any(name == "done" for name, _ in follow_events), follow_events

    def test_multitool_batch_cancel_after_first_tool_heals_unanswered_call(
        self, login, viewer, prefix, session, assistant_config, fake_llm, settings, monkeypatch, report_row
    ):
        from threading import Event
        from types import SimpleNamespace
        from django.db import connections
        from apps.assistant import chat_turn, tools

        settings.ASSISTANT_TURN_DEADLINE_S = 1
        clock = [100.0]
        monkeypatch.setattr(chat_turn, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        release, finished = Event(), Event()
        orig_execute = tools.AssistantToolbox.execute
        count = [0]

        def slow_second(self, name, args):
            count[0] += 1
            if name == "list_reports" and count[0] == 2:
                clock[0] += 2
                try:
                    assert release.wait(10)
                    return "late"
                finally:
                    connections.close_all()
                    finished.set()
            return orig_execute(self, name, args)

        monkeypatch.setattr(tools.AssistantToolbox, "execute", slow_second)
        fake_llm(
            FakeResponse([
                ToolUseBlock("tu_1", "list_reports", {}),
                ToolUseBlock("tu_2", "list_reports", {}),
            ], stop_reason="tool_use"),
            FakeResponse([ToolUseBlock("fin", "submit_answer", {"mode": "help"})], "tool_use"),
        )
        client = login(viewer)
        try:
            events = frames(post_message(client, prefix, session))
        finally:
            release.set()
            assert finished.wait(10)
        assert dict(events)["error"]["code"] == "deadline"
        session.refresh_from_db()
        assert any(e.get("tool_use_id") == "tu_1" for e in session.transcript)

        monkeypatch.setattr(tools.AssistantToolbox, "execute", orig_execute)
        follow = post_message(client, prefix, session, text="Continue")
        assert follow.status_code == 200
        follow_events = frames(follow)
        assert any(name == "done" for name, _ in follow_events), follow_events

    def test_turns_release_removes_claim_and_provider_reservations(self, session):
        from apps.assistant import storage, turns
        from apps.assistant.models import ChatStorageReservation

        turns.claim(session, 30)
        storage.reserve(session, key=f"provider:{session._turn_token}:0", binding=["p", 0], ordinary=32768)
        assert ChatStorageReservation.objects.filter(session_id=session.pk).count() >= 2
        turns.release(session)
        assert ChatStorageReservation.objects.filter(session_id=session.pk).count() == 0

    def test_session_message_header_and_size_guards_before_get_session(self, login, viewer, prefix, assistant_config):
        client = login(viewer)
        for bad_len in ("abc", "-1"):
            resp = client.post(
                f"{prefix}/sessions/999999/message",
                data=json.dumps({"message": "hi"}),
                content_type="application/json",
                CONTENT_LENGTH=bad_len,
            )
            assert resp.status_code == 400
        oversized = json.dumps({"message": "x" * 70000})
        resp = client.post(
            f"{prefix}/sessions/999999/message",
            data=oversized,
            content_type="application/json",
        )
        assert resp.status_code == 413
        assert resp.json()["code"] == "chat_payload_too_large"

    def test_claim_proposal_expired_leaves_no_reservation(self, viewer, org, studio_tree, report_row):
        from datetime import timedelta
        from django.utils import timezone
        from apps.assistant import views
        from apps.assistant.models import ChatStorageReservation, ProposedAction

        s = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
        proposal = ProposedAction.objects.create(
            session=s, org=org, studio=studio_tree, user=viewer,
            tool="run_report", summary="Run", arguments={"slug": report_row.slug},
            required_role="developer", expires_at=timezone.now() - timedelta(seconds=10),
        )
        before = list(ChatStorageReservation.objects.filter(session_id=s.pk).values_list("key", flat=True))
        assert views._claim_proposal(proposal) is False
        after = list(ChatStorageReservation.objects.filter(session_id=s.pk).values_list("key", flat=True))
        assert after == before

    def test_stale_turn_error_emits_turn_cancelled_sse(
        self, login, viewer, prefix, session, assistant_config, fake_llm, monkeypatch
    ):
        from apps.assistant import turns

        fake_llm(FakeResponse([TextBlock("hi")]))
        orig_boundary = turns.boundary
        calls = [0]

        def go_stale(toolbox):
            calls[0] += 1
            if calls[0] >= 2:
                raise turns.StaleTurnError(turns.STALE)
            return orig_boundary(toolbox)

        monkeypatch.setattr(llm, "boundary" if hasattr(llm, "boundary") else "stream_turn", go_stale) if False else None
        monkeypatch.setattr(turns, "boundary", go_stale)
        events = frames(post_message(login(viewer), prefix, session))
        assert dict(events)["error"]["code"] == "turn_cancelled"

    def test_suppressed_review_text_does_not_mask_quota_error(self, monkeypatch, studio_tree):
        from dataclasses import replace
        from apps.assistant.tools import AssistantToolbox
        from apps.assistant.tests.test_provider_errors import CONFIG, sdk_error

        def adapter(*args, **kwargs):
            yield {"type": "text_delta", "text": "Unapproved draft prose"}
            raise sdk_error({"code": "insufficient_quota", "type": "insufficient_quota"})

        monkeypatch.setattr(llm, "_adapter", lambda provider: adapter)
        monkeypatch.setattr(llm.time, "sleep", lambda s: None)
        state = {"transcript": []}
        events = list(llm.stream_turn(
            CONFIG, state, "What were sales?",
            toolbox=AssistantToolbox(studio_tree), system_blocks=[],
        ))
        assert events[-1]["code"] == "provider"
        assert events[-1]["detail"].startswith("quota:")

    def test_unadmitted_protected_tool_before_admission_recovers_on_next_turn(
        self, login, make_user, grant_studio, org, studio_tree, prefix, assistant_config, fake_llm
    ):
        import uuid
        from apps.assistant.models import SourceReadGrant
        from apps.core import roles
        from apps.datasources.models import DataSource

        dev = make_user("dev-metering@demo.example", org=org)
        grant_studio(dev, studio_tree, roles.DEVELOPER)
        source = DataSource.objects.create(
            studio=studio_tree, name="wh", type="postgres",
            config={"host": "synthetic.invalid"}, credentials={"user": "u", "password": "p"},
        )
        grant = SourceReadGrant.objects.create(
            studio=studio_tree, datasource=source, enabled=True, relations=["analytics.sales"],
        )
        grant.users.add(dev)
        ws_session = AssistantSession.objects.create(
            user=dev, org=org, studio=studio_tree, purpose="workspace",
            state={
                "transcript": [
                    {"role": "user", "content": "query it"},
                    {
                        "role": "assistant",
                        "content": [{
                            "type": "tool_use",
                            "id": "tu_unadmitted",
                            "name": "query_source",
                            "input": {"grant_id": str(grant.pk), "sql": "SELECT 1"},
                        }],
                        "_response_identity": "resp_unadmitted",
                        "_generation": str(uuid.uuid4()),
                    },
                ],
                "_continuation_error": True,
            },
        )
        fake_llm(FakeResponse([ToolUseBlock("finish", "submit_answer", {"mode": "limitation"})], "tool_use"))
        c = login(dev)
        resp = c.post(
            f"{prefix}/sessions/{ws_session.pk}/message?purpose=workspace",
            data=json.dumps({"message": "try again"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        events = frames(resp)
        assert any(name == "done" for name, _ in events)
        ws_session.refresh_from_db()
        assert not ws_session.state.get("_continuation_error")

    def test_failed_proposal_approve_after_claim_does_not_brick_chat(
        self, login, make_user, grant_studio, org, studio_tree, prefix, report_row, make_assistant_config, fake_llm, monkeypatch
    ):
        from datetime import timedelta
        from django.db import DatabaseError
        from django.utils import timezone
        from apps.assistant import actions
        from apps.assistant.models import ProposedAction
        from apps.core import roles

        make_assistant_config(org, actions_enabled=True)
        dev = make_user("dev-proposal@demo.example", org=org)
        grant_studio(dev, studio_tree, roles.DEVELOPER)
        dev_session = AssistantSession.objects.create(user=dev, org=org, studio=studio_tree, purpose="portal")
        proposal = ProposedAction.objects.create(
            session=dev_session,
            org=org,
            studio=studio_tree,
            user=dev,
            tool="run_report",
            status=ProposedAction.PROPOSED,
            required_role=roles.DEVELOPER,
            arguments={"slug": report_row.slug},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        monkeypatch.setattr(actions, "execute", lambda *a, **kw: (_ for _ in ()).throw(DatabaseError("boom")))
        c = login(dev)
        approve_resp = c.post(
            f"{prefix}/proposals/{proposal.pk}/approve?purpose=portal",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert approve_resp.status_code == 200
        assert approve_resp.json()["status"] == ProposedAction.FAILED
        proposal.refresh_from_db()
        assert proposal.status == ProposedAction.FAILED

        fake_llm(FakeResponse([ToolUseBlock("finish", "submit_answer", {"mode": "limitation"})], "tool_use"))
        msg_resp = c.post(
            f"{prefix}/sessions/{dev_session.pk}/message?purpose=portal",
            data=json.dumps({"message": "continue after failure"}),
            content_type="application/json",
        )
        assert msg_resp.status_code == 200
        assert any(name == "done" for name, _ in frames(msg_resp))

        # When a proposal legitimately remains APPROVED, session_message reports action_unconfirmed.
        ProposedAction.objects.create(
            session=dev_session,
            org=org,
            studio=studio_tree,
            user=dev,
            tool="run_report",
            status=ProposedAction.APPROVED,
            required_role=roles.DEVELOPER,
            arguments={"slug": report_row.slug},
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        blocked_resp = c.post(
            f"{prefix}/sessions/{dev_session.pk}/message?purpose=portal",
            data=json.dumps({"message": "blocked by approved proposal"}),
            content_type="application/json",
        )
        assert blocked_resp.status_code == 409
        assert blocked_resp.json()["code"] == "action_unconfirmed"

