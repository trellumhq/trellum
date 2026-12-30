"""Direct OpenCode-style Chat harness: streaming Markdown, render_chart, and safe SQL errors."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from apps.assistant import llm
from apps.assistant.models import AssistantSession
from apps.assistant.tests.test_message_sse import FakeResponse, TextBlock, ToolUseBlock, fake_llm, frames  # noqa: F401
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.tools import AssistantToolbox
from trellum.data._tls import classify_sql_error


@pytest.mark.django_db(transaction=True)
def test_direct_harness_streams_markdown_and_attaches_render_chart(source_context, executor, fake_llm, login):
    """Chat streams natural Markdown (numbers, %, dates) without submit_answer and plots charts via render_chart."""
    from apps.assistant import source_queries

    studio, user, session, grant = source_context
    executor.execute_query.return_value = {
        "columns": ["report_date", "gross_revenue"],
        "rows": [["2026-12-12", 166810.94], ["2026-12-13", 130019.26]],
        "truncated": False,
        "elapsed_ms": 45,
        "query": "SELECT report_date, gross_revenue FROM analytics.sales",
        "executed_at": "2026-12-14T09:30:00+00:00",
    }
    calls = fake_llm(
        FakeResponse([ToolUseBlock("q1", "query_source", {
            "source_id": grant.pk,
            "sql": "SELECT report_date, gross_revenue FROM analytics.sales",
        })], "tool_use"),
        FakeResponse([ToolUseBlock("ch1", "render_chart", {
            "type": "bar",
            "title": "Gross Revenue (2026-12-12 vs 2026-12-13)",
            "x": "report_date",
            "y": ["gross_revenue"],
            "y_format": "currency",
            "currency": "EUR",
        })], "tool_use"),
        FakeResponse([TextBlock(
            "Yesterday's gross revenue was **€130,019.26** vs **€166,810.94** the previous day (**-22.06%**)."
        )]),
    )
    client = login(user)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(url, data=json.dumps({"message": "How is revenue?"}), content_type="application/json"))
    pending = next(data for name, data in events if name == "source_wait")
    assert source_queries.process_next(worker_id="harness-test")

    resumed = frames(client.post(url, data=json.dumps({"resume_source_query": pending["id"]}), content_type="application/json"))
    offered_names = {t["name"] for t in calls[0]["tools"]}
    assert "create_private_source" not in offered_names
    assert "connected and initialized" in calls[0]["system"][0]["text"]
    assert "submit_answer" not in offered_names
    assert "render_chart" in offered_names
    assert "query_source" in offered_names

    text = "".join(data["text"] for name, data in resumed if name == "text_delta")
    assert "€130,019.26" in text and "-22.06%" in text
    done = next(data for name, data in resumed if name == "done")
    assert len(done.get("charts") or []) == 1
    assert done["charts"][0]["title"] == "Gross Revenue (2026-12-12 vs 2026-12-13)"

    session.refresh_from_db()
    last_msg = session.transcript[-1]
    assert last_msg["role"] == "assistant"
    assert len(last_msg.get("charts") or []) == 1
    assert last_msg["_answer_evidence"][0]["tool_result_id"] == "q1"


@pytest.mark.django_db
def test_render_chart_hidden_without_session_and_rejects_missing_evidence(org, studio_tree, viewer):
    mcp_box = AssistantToolbox(studio_tree, role="viewer", session=None)
    assert "render_chart" not in {s["name"] for s in mcp_box.schemas}

    session = AssistantSession.objects.create(org=org, studio=studio_tree, user=viewer, purpose="workspace")
    chat_box = AssistantToolbox(studio_tree, actor=viewer, role="viewer", session=session)
    assert "render_chart" in {s["name"] for s in chat_box.schemas}
    err = chat_box.execute("render_chart", {"type": "bar", "title": "Revenue", "x": "day", "y": ["rev"]})
    assert err.startswith("Error:") and "No answered query result" in err


@pytest.mark.parametrize("engine,raw_msg,sqlstate,expected_fragment", [
    ("vertica", 'Severity: ERROR, Message: Column "secret_col" does not exist (value=12345)', None, "referenced column does not exist"),
    ("vertica", 'Severity: ERROR, Message: Relation "analytics.missing_tbl" does not exist', None, "referenced table, view, or schema does not exist"),
    ("vertica", 'Severity: ERROR, Message: Syntax error at or near "FROM"', None, "syntax error"),
    ("vertica", 'Severity: ERROR, Message: Column must appear in the GROUP BY clause', None, "ungrouped column"),
    ("vertica", 'Severity: ERROR, Message: Division by zero', None, "division by zero"),
    ("vertica", 'Severity: ERROR, Message: Permission denied for relation secret_tbl', None, "lacks SELECT or USAGE permission"),
    ("vertica", 'Severity: ERROR, Message: Function foo(varchar) does not exist', None, "data type mismatch or unsupported function"),
    ("postgres", 'column "secret_val" does not exist; password=hunter2', "42703", "referenced column does not exist"),
    ("postgres", 'canceling statement due to statement timeout', "57014", "exceeded its deadline"),
    ("clickhouse", 'Unknown column secret_x', None, "referenced column does not exist"),
])
def test_classify_sql_error_returns_actionable_hint_without_leaking_raw_text(engine, raw_msg, sqlstate, expected_fragment):
    class FakeSqlError(Exception):
        pass

    exc = FakeSqlError(raw_msg)
    if sqlstate:
        exc.sqlstate = sqlstate
    hint = classify_sql_error(exc, engine)
    assert expected_fragment in hint
    for sensitive in ("secret_col", "secret_tbl", "secret_val", "secret_x", "hunter2", "12345", "missing_tbl"):
        assert sensitive not in hint


@pytest.mark.django_db(transaction=True)
def test_ask_clarification_attaches_widget_with_numbers_dates_and_currencies(source_context, fake_llm, login):
    """ask_clarification allows digits, dates, %, and currency symbols and attaches cleanly to done/transcript."""
    studio, user, session, _ = source_context
    calls = fake_llm(
        FakeResponse([ToolUseBlock("c1", "ask_clarification", {
            "fields": ["metric", "period"],
            "questions": [
                {
                    "header": "Metric",
                    "question": "Which revenue definition should I use?",
                    "options": [
                        {"label": "Gross revenue (€)", "description": "Total before VAT and refunds"},
                        {"label": "Net revenue (€, excl. 21% VAT)", "description": "Revenue after 21% VAT and refunds"},
                    ],
                },
                {
                    "header": "Period",
                    "question": "Which period do you want to check?",
                    "options": [
                        {"label": "Last 7 days"},
                        {"label": "Last 30 days"},
                        {"label": "Q4 2026"},
                    ],
                },
            ],
        })], "tool_use"),
        FakeResponse([TextBlock("Which revenue definition and period should I check?")]),
    )
    client = login(user)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(
        url,
        data=json.dumps({"message": "How is the revenue?", "purpose": "workspace"}),
        content_type="application/json",
    ))

    offered_names = {t["name"] for t in calls[0]["tools"]}
    assert "ask_clarification" in offered_names
    schema = next(tool for tool in calls[0]["tools"] if tool["name"] == "ask_clarification")
    assert schema["description"].startswith("Call before offering selectable options")
    assert "choose_report=true" in schema["description"]
    prompt = " ".join(calls[0]["system"][-1]["text"].split())
    assert "Call `ask_clarification` before offering selectable options" in prompt
    assert "query_report_data" not in offered_names
    text = "".join(data["text"] for name, data in events if name == "text_delta")
    assert "Which revenue definition and period should I check?" in text

    done = next(data for name, data in events if name == "done")
    clarification = done.get("clarification")
    assert clarification is not None
    assert clarification["fields"] == ["metric", "period"]
    assert len(clarification["questions"]) == 2
    q0, q1 = clarification["questions"]
    assert q0["id"] == "Metric"
    assert [opt["label"] for opt in q0["options"]] == ["Gross revenue (€)", "Net revenue (€, excl. 21% VAT)"]
    assert q1["id"] == "Period"
    assert [opt["label"] for opt in q1["options"]] == ["Last 7 days", "Last 30 days", "Q4 2026"]

    session.refresh_from_db()
    visible = session.to_full()["transcript"]
    assert visible[-1]["role"] == "assistant"
    assert visible[-1]["clarification"] == clarification


@pytest.mark.django_db(transaction=True)
def test_ask_clarification_hidden_without_session_and_never_aborts_turn_on_bad_args(
    org, studio_tree, viewer, report_row, assistant_config, fake_llm, login
):
    """MCP hides ask_clarification; invalid or extra args never abort a turn or block Markdown delivery."""
    mcp_box = AssistantToolbox(studio_tree, role="viewer", session=None)
    assert "ask_clarification" not in {s["name"] for s in mcp_box.schemas}

    report_session = AssistantSession.objects.create(
        org=org, studio=studio_tree, user=viewer,
        scope=AssistantSession.SCOPE_REPORT, report=report_row, purpose="report_qa",
    )
    report_box = AssistantToolbox(
        studio_tree, actor=viewer, role="viewer", session=report_session,
        scope=AssistantSession.SCOPE_REPORT, report=report_row,
    )
    assert "ask_clarification" in {s["name"] for s in report_box.schemas}
    assert report_box.execute("ask_clarification", {}).startswith("Error:")
    assert report_box.execute("ask_clarification", {"questions": [{"question": "Q?"}] * 5}).startswith("Error:")
    assert report_box.execute("ask_clarification", {
        "questions": [{"question": "Q?", "options": [{"label": "A"}] * 5}],
    }).startswith("Error:")
    assert report_box.execute("ask_clarification", {"choose_report": True}).startswith("Error:")
    assert report_box.latest_clarification is None

    studio_session = AssistantSession.objects.create(org=org, studio=studio_tree, user=viewer, purpose="portal")
    studio_box = AssistantToolbox(studio_tree, actor=viewer, role="viewer", session=studio_session)
    assert not studio_box.execute("ask_clarification", {"choose_report": True}).startswith("Error:")
    assert studio_box.latest_clarification == {"fields": ["report"], "questions": []}
    fake_llm(
        FakeResponse([ToolUseBlock("c_bad", "ask_clarification", {
            "choose_report": False,
            "unexpected_hint": "ignored",
            "questions": [],
        })], "tool_use"),
        FakeResponse([TextBlock("Could you let me know which metric and timeframe you want?")]),
    )
    client = login(viewer)
    url = f"/s/{org.slug}/{studio_tree.slug}/api/assistant/sessions/{studio_session.pk}/message"
    events = frames(client.post(
        url,
        data=json.dumps({"message": "How is the revenue?", "purpose": "portal"}),
        content_type="application/json",
    ))
    assert not any(name == "error" for name, _ in events)
    tool_res = next(data for name, data in events if name == "tool_result")
    assert tool_res["is_error"] is True
    text = "".join(data["text"] for name, data in events if name == "text_delta")
    assert "which metric and timeframe" in text
    done = next(data for name, data in events if name == "done")
    assert "clarification" not in done


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("case", ["preceding_text", "zero_text"])
def test_ask_clarification_preserves_widget_when_text_precedes_tool_or_is_omitted(
    source_context, fake_llm, login, case
):
    """Widget survives both text-before-tool and tool-only responses with empty post-tool blocks."""
    studio, user, session, _ = source_context
    first_blocks = [ToolUseBlock("c1", "ask_clarification", {
        "questions": [{"header": "Period", "question": "Which timeframe should I inspect?", "options": [{"label": "Last 7 days"}]}],
    })]
    if case == "preceding_text":
        first_blocks.insert(0, TextBlock("Let me confirm the timeframe first."))
    fake_llm(
        FakeResponse(first_blocks, "tool_use"),
        FakeResponse([]),
    )
    client = login(user)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(
        url,
        data=json.dumps({"message": "Revenue?", "purpose": "workspace"}),
        content_type="application/json",
    ))
    text = "".join(data["text"] for name, data in events if name == "text_delta")
    expected_text = "Let me confirm the timeframe first." if case == "preceding_text" else "Which timeframe should I inspect?"
    assert expected_text in text
    done = next(data for name, data in events if name == "done")
    assert done["clarification"]["questions"][0]["question"] == "Which timeframe should I inspect?"

    session.refresh_from_db()
    visible = session.to_full()["transcript"]
    last_assistant = [entry for entry in visible if entry["role"] == "assistant"][-1]
    assert last_assistant["clarification"] == done["clarification"]
    assert any(b.get("type") == "text" and expected_text in b.get("text", "") for b in last_assistant["content"])
