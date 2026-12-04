"""Private pilot through the same provider/tool loop that serves portal chat."""
from dataclasses import replace

from apps.assistant import answer_review
from apps.assistant.tests import test_answer_review as journey
from apps.assistant.tests.test_provider_runtime import response, tool


def query(columns=("value",), **presentation):
    return tool({"slug": "sales", "dataset_id": "daily", "metrics": [{"column": "value", "agg": "sum"}],
                 "present": {"columns": list(columns), **presentation}}, name="query_report_data")


def box():
    return journey.Box(journey.evidence("report_query", dataset="daily"))


def test_query_returns_actual_cells_in_one_provider_call(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    frame = response([query(chart={"type": "bogus", "y": None})])
    events, state, calls, _ = journey.run(monkeypatch, [[frame]], box=box())
    assert len(calls) == 1
    assert "42" in journey.rendered(events)
    assert state["_answer_review"]["status"] == "accepted"
    assert state["_answer_review"]["mode"] == "table"
    assert not events[-1].get("charts")
    assert "present" not in next(e["input"] for e in events if e["type"] == "tool_use")


def test_query_scope_mismatch_needs_repair_without_reexecuting(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    args = query()
    args["input"]["filters"] = {"country": "NL"}
    responses = [[response([args])], journey.submit_response({"mode": "limitation", "text": "The returned scope differs from the requested filter."})]
    events, state, calls, _ = journey.run(monkeypatch, responses, box=box())
    assert len(calls) == 2 and state["_answer_review"]["attempts"] == 1
    assert state["_answer_review"]["mode"] == "limitation"
    assert len([e for e in events if e["type"] == "tool_use"]) == 1
    assert "42" not in journey.rendered(events)


def test_repair_cannot_repeat_the_read_or_call_another_tool(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    replies = [[response([query(columns=("wrong_column",))])], [response([query()])]]
    events, state, calls, _ = journey.run(monkeypatch, replies, box=box())
    assert len(calls) == 2 and [s["name"] for s in calls[-1][2]] == ["submit_answer"]
    assert [e["name"] for e in events if e["type"] == "tool_use"] == ["query_report_data"]
    assert state["_answer_review"]["status"] == "limited"
    assert journey.rendered(events) == answer_review.LIMITATION


def test_pilot_rollout_does_not_change_legacy_or_resumed_turns(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    replies = [journey.submit_response({"mode": "help", "text": "I can show the report."})]
    _, state, calls, _ = journey.run(monkeypatch, replies, box=box())
    assert calls[0][2][-1] == answer_review.SCHEMA
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    state["_answer_review"].pop("status")
    _, _, resumed, _ = journey.run(monkeypatch, replies, message=None, state=state, box=box())
    assert resumed[0][2][-1] == answer_review.SCHEMA
