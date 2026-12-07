"""One query, explicit intended scope, server-rendered cells."""
from copy import deepcopy

import json

import pytest
from django.core.exceptions import PermissionDenied

from apps.assistant import answer_review as review, llm
from apps.assistant.tests.test_answer_review import Box, evidence, state_for


def report_table():
    query = {"slug": "store", "dataset_id": "sales", "group_by": ["day"],
             "metrics": [{"column": "revenue"}], "filters": {"game": "GOP3"},
             "date_column": "day", "date_from": "2026-10-01", "date_to": "2026-10-31"}
    context = review.query_context("query_report_data", query)
    entry = evidence("report_query", **context, rows=[["2026-10-01", 100.25], ["2026-10-02", None]],
                     columns=["day", "revenue"])
    entry["input"] = query
    args = {"mode": "table", "tool_result_id": entry["tool_use_id"], "context": deepcopy(context),
            "columns": ["day", "revenue"]}
    return entry, args


def test_table_renders_actual_cells_keeps_receipt_and_drops_bad_chart():
    entry, args = report_table()
    entry["provenance"]["rows"][0][0] = "A|B\n**unsafe**"
    args["chart"] = {"type": "bogus", "x": "nothing", "y": ["revenue"]}
    state = state_for(entry)
    text, feedback = review.submit(args, state, Box())
    assert feedback is None and r"A\|B \*\*unsafe\*\*" in text
    assert r"100\.25" in text and "| null |" in text
    assert state["_answer_review"]["charts"] is None
    review.deliver(state, text)
    assert state["transcript"][-1]["_answer_table_columns"] == args["columns"]
    receipt = state["transcript"][-1]["_answer_evidence"]
    assert receipt == [{"tool_result_id": entry["tool_use_id"], "evidence_hash": review.digest(entry["provenance"])}]
    for outward in (review.visible_transcript(state["transcript"]),
                    llm._transcript_to_api_messages(state["transcript"]),
                    llm._transcript_to_openai_messages(state["transcript"], "system"),
                    review.done_event(state)):
        assert "_answer_evidence" not in json.dumps(outward)
        assert "_answer_table_columns" not in json.dumps(outward)


def test_table_valid_chart_uses_cells_and_marks_truncation():
    entry, args = report_table()
    entry["provenance"].update(rows=[["2026-10-01", 19], ["2026-10-02", 21]], truncated=True)
    state = state_for(entry)
    args["chart"] = {"type": "line", "x": "day", "y": ["revenue"]}
    text, feedback = review.submit(args, state, Box())
    assert feedback is None and "truncated result" in text
    assert len(review.done_event(state)["charts"]) == 1
    assert review.done_event(state)["charts"][0]["datasets"][0]["data"] == [19, 21]


def test_table_rejects_all_scope_errors_then_limits():
    entry, args = report_table()
    args["context"].update(date_range=None, filters={}, aggregate=[], currency="USD")
    del args["context"]["group_by"]
    args["columns"] = ["bogus"]
    state = state_for(entry)
    text, feedback = review.submit(args, state, Box())
    assert text is None
    for field in ("filters", "date_range", "aggregate", "group_by", "context.currency", "columns"):
        assert field in feedback
    assert review.submit(args, state, Box()) == (review.LIMITATION, None)
    assert state["_answer_review"]["attempts"] == 2


@pytest.mark.parametrize("operation", ["stale", "ambiguous", "superseded", "failed", "source", "nohashlookup"])
def test_table_requires_current_unambiguous_structured_query(operation):
    entry, args = report_table()
    state = state_for(entry)
    if operation == "stale":
        state["transcript"].append({"role": "user", "content": "Now switch to monthly."})
        review.start(state)
    elif operation == "ambiguous":
        state["transcript"].append(deepcopy(entry))
    elif operation == "superseded":
        state["transcript"].append({**entry, "tool_use_id": "later"})
    elif operation == "failed":
        state["transcript"][-1]["is_error"] = True
    elif operation == "source":
        state["transcript"][-1] = evidence()
    else:
        args["tool_result_id"] = "missing"
    text, feedback = review.submit(args, state, Box())
    assert text is None and "latest successful" in feedback


def test_table_empty_results_are_not_zero():
    entry, args = report_table()
    entry["provenance"]["rows"] = []
    text, feedback = review.submit(args, state_for(entry), Box())
    assert feedback is None and "returned no rows" in text and "| 0 |" not in text


def test_table_displays_decimal_sums_without_losing_source_precision():
    entry, args = report_table()
    value = 38015.409999999996
    entry["provenance"]["rows"][0][1] = value
    text, feedback = review.submit(args, state_for(entry), Box())
    assert feedback is None and r"38015\.41" in text
    assert "rounded for display" in text
    assert entry["provenance"]["rows"][0][1] == value


def test_table_discloses_rows_missing_a_grouping_key():
    entry, args = report_table()
    entry["provenance"].update(rows_after=10, rows_grouped=7)
    text, feedback = review.submit(args, state_for(entry), Box())
    assert feedback is None and "rows omitted because a grouping field was missing: 3" in text


def test_canonical_table_checks_period_timezone_metric_and_access():
    query = {"slug": "store", "dataset_id": "sales", "metric_id": "net_sales", "start": "2026-11-01", "end": "2026-12-01"}
    context = review.query_context("query_metric", query)
    entry = evidence("metric_query", **context)
    entry["input"] = query
    args = {"mode": "table", "tool_result_id": entry["tool_use_id"], "context": deepcopy(context), "columns": ["value"]}
    text, feedback = review.submit(args, state_for(entry), Box())
    assert feedback is None and "| 42 |" in text and "net\\_sales" in text
    box = Box()
    box._access_error = lambda slug: "Report revoked"
    with pytest.raises(PermissionDenied):
        review.submit(args, state_for(entry), box)
    args["context"].update(timezone="UTC", metric_id="different", period={"start": "2030-01-01", "end": "2030-02-01"})
    text, feedback = review.submit(args, state_for(entry), Box())
    assert text is None
    for field in ("period", "metric_id", "timezone"):
        assert field in feedback


@pytest.mark.parametrize("extra", [
    {"date_from": "2026-10-01"}, {"limit": -2}, {"sort_by": "unknown"}, {"unknown": "ignored"},
    {"metrics": [{"column": "a", "agg": "max"}, {"column": "a", "agg": "min"}]},
    {"metrics": [{"column": "a", "unexpected": True}]},
])
def test_query_context_refuses_unrepresentable_report_scope(extra):
    assert review.query_context("query_report_data", {"slug": "store", "dataset_id": "sales", **extra}) is None


@pytest.mark.parametrize("repair_mode", ["prose_draft", "analysis", "batched"])
def test_failed_repair_ends_compact_submission_even_if_provider_switches_mode(repair_mode):
    entry, args = report_table()
    args["columns"] = ["bogus"]
    state = state_for(entry)
    assert review.submit(args, state, Box())[0] is None
    if repair_mode == "analysis":
        result = review.submit({"mode": "analysis"}, state, Box())
    else:
        result = review.reject(state, "Use a grounded answer.", mode=repair_mode)
    assert result == (review.LIMITATION, None)
    assert state["_answer_review"]["attempts"] == 2


def test_chart_does_not_silently_sum_repeated_labels():
    entry, args = report_table()
    entry["provenance"]["rows"] = [["same", 11], ["same", 22]]
    args["chart"] = {"type": "bar", "x": "day", "y": ["revenue"]}
    state = state_for(entry)
    text, feedback = review.submit(args, state, Box())
    assert feedback is None and "| 11 |" in text and "| 22 |" in text
    assert "chart could not display" in text
    assert state["_answer_review"]["charts"] is None


def test_manual_retry_cannot_silently_discard_original_query_constraints():
    entry, args = report_table()
    entry["input"]["sort_by"] = "missing"
    text, feedback = review.submit(args, state_for(entry), Box())
    assert text is None and "outside the compact scope" in feedback
    del entry["input"]["sort_by"]
    entry["input"]["filters"] = {"game": "other"}
    text, feedback = review.submit(args, state_for(entry), Box())
    assert text is None and "filters" in feedback
