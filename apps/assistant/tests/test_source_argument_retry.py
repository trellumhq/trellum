"""Incomplete read argument repair stays before durable dispatch."""
from decimal import Decimal
from unittest.mock import Mock

import pytest

from apps.assistant import llm, source_continuations, source_queries
from apps.assistant.models import SourceQuery
from apps.assistant.tests.test_message_sse import frames
from apps.assistant.tests.test_provider_runtime import USAGE, response, tool
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.tools import AssistantToolbox


pytestmark = pytest.mark.django_db(transaction=True)
QUESTION = "What were net sales for 2026-11-01?"
SQL = "SELECT business_date, net_sales_cad FROM analytics.sales WHERE business_date = DATE '2026-11-01'"
UNDISPATCHED = "SELECT private_argument_must_not_appear_in_repair"


def post(ctx, login):
    studio, actor, session, _ = ctx
    client = login(actor)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    return frames(client.post(base + "/message", {"message": QUESTION}, content_type="application/json"))


def bad_read(call_id="invalid"):
    return tool({"sql": UNDISPATCHED}, name="query_source", id=call_id)


@pytest.mark.parametrize("missing", ["source_id", "read", "blank_sql", "conflict"])
def test_missing_source_id_repairs_before_one_durable_read(
        source_context, executor, settings, login, monkeypatch, missing):
    _, _, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    datasource = grant.datasource
    datasource.type = "vertica"
    datasource.save(update_fields=["type"])
    monkeypatch.setattr(source_queries, "sql_executor", lambda _engine: executor)
    executor.execute_query.return_value.update(
        columns=["business_date", "net_sales_cad"], rows=[["2026-11-01", "7618.2600"]], query=SQL,
    )
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            args = {
                "source_id": {"sql": UNDISPATCHED},
                "read": {"source_id": grant.pk},
                "blank_sql": {"source_id": grant.pk, "sql": "  "},
                "conflict": {"source_id": grant.pk, "sql": UNDISPATCHED, "day_lookup": {
                    "relation": "analytics.sales", "date_column": "business_date",
                    "measure_column": "net_sales_cad", "day": "2026-11-01",
                }},
            }[missing]
            yield response([tool(args, name="query_source", id="invalid")])
        elif len(calls) == 2:
            assert not SourceQuery.objects.filter(session=session).exists()
            correction = messages[-1]["content"]
            assert "The read did not run." in correction and "source_id" in correction
            if missing != "source_id":
                assert "day_lookup" in correction and "sql" in correction
            assert UNDISPATCHED not in correction
            yield response([tool({"source_id": grant.pk, "sql": SQL}, name="query_source", id="corrected")])
        else:
            assert len(calls) == 3
            yield response([tool({"mode": "observed"}, name="submit_answer", id="final")])

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    events = post(source_context, login)
    assert [event["id"] for kind, event in events if kind == "tool_use"] == ["corrected"]
    assert sum(kind == "source_wait" for kind, _ in events) == 1
    assert SourceQuery.objects.filter(session=session).count() == 1
    assert source_queries.process_next(worker_id="test")
    assert source_continuations.process_next()
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert review["read_argument_repairs"] == 1
    assert review["status"] == "accepted"
    assert [ref["tool_result_id"] for ref in review["evidence"]] == ["corrected"]
    assert "CAD 7,618" in session.transcript[-1]["content"][0]["text"]
    assert session.state["usage"]["input_tokens"] == 3 * USAGE["input_tokens"]
    assert SourceQuery.objects.filter(session=session).count() == 1
    executor.execute_query.assert_called_once()
    assert len(calls) == 3


@pytest.mark.parametrize("source_id_only", [True, False])
def test_incomplete_read_repairs_are_capped_before_dispatch(
        source_context, settings, login, monkeypatch, source_id_only):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    calls = []
    dispatch = Mock(side_effect=AssertionError("An invalid tool batch reached dispatch."))
    monkeypatch.setattr(AssistantToolbox, "execute", dispatch)

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        assert len(calls) <= 3
        call_id = f"invalid-{len(calls)}"
        request = (tool({"source_id": source_context[3].pk}, name="query_source", id=call_id)
                   if source_id_only else bad_read(call_id))
        yield response([request])

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    events = post(source_context, login)
    assert len(calls) == 3
    assert "source_id" in calls[1][-1]["content"] and "source_id" in calls[2][-1]["content"]
    assert not any(kind in {"tool_use", "source_wait"} for kind, _ in events)
    assert any(kind == "error" and payload["code"] == "provider" for kind, payload in events)
    assert not SourceQuery.objects.exists()
    dispatch.assert_not_called()
    session = source_context[2]
    session.refresh_from_db()
    assert session.state["_answer_review"]["read_argument_repairs"] == 2
    assert session.state["usage"]["input_tokens"] == 3 * USAGE["input_tokens"]


@pytest.mark.parametrize("reason", ["write", "mixed_batch", "incomplete", "unknown", "unmetered"])
def test_other_invalid_responses_are_never_retried(source_context, assistant_config, settings, login, monkeypatch, reason):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    calls = []
    dispatch = Mock(side_effect=AssertionError("An invalid tool batch reached dispatch."))
    monkeypatch.setattr(AssistantToolbox, "execute", dispatch)
    if reason in {"write", "mixed_batch"}:
        assistant_config.actions_enabled = True
        assistant_config.save(update_fields=["actions_enabled"])
    elif reason == "unmetered":
        assistant_config.monthly_budget_usd = Decimal("1.00")
        assistant_config.save(update_fields=["monthly_budget_usd"])

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        assert len(calls) == 1
        if reason in {"write", "mixed_batch"}:
            assert any(schema["name"] == "create_private_source" for schema in schemas)
        variant = {
            "write": [tool({}, name="create_private_source", id="write")],
            "mixed_batch": [bad_read(), tool({}, name="create_private_source", id="write")],
            "incomplete": [bad_read()],
            "unknown": [tool({}, name="unlisted_database_tool", id="unknown")],
            "unmetered": [bad_read()],
        }[reason]
        if reason == "unmetered":
            assert config.budgeted
        result = response(variant, usage=None if reason == "unmetered" else USAGE)
        result["stop_reason"] = "length" if reason == "incomplete" else "tool_calls"
        yield result

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    events = post(source_context, login)
    assert len(calls) == 1
    assert not any(kind in {"tool_use", "source_wait"} for kind, _ in events)
    if reason == "unmetered":
        assert any(kind == "error" and "omitted usage" in payload["message"] for kind, payload in events)
        assistant_config.refresh_from_db()
        assert assistant_config.connection_check["checks"]["usage"]["ok"] is False
    else:
        assert any(kind == "error" and payload["code"] == "provider" for kind, payload in events)
    assert not SourceQuery.objects.exists()
    dispatch.assert_not_called()
    session = source_context[2]
    session.refresh_from_db()
    assert not session.state["_answer_review"].get("read_argument_repairs")
