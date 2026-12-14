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
