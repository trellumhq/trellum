"""Schema-validator parity checks and production log failure replay tests for answer_review."""
import copy

import pytest

from apps.assistant import answer_review as review
from apps.assistant.llm import _validate_arguments
from apps.assistant.tests.test_answer_review import Box, evidence, state_for, submission


def _line_evidence():
    return evidence(
        "source_query",
        columns=["day", "revenue"],
        rows=[["2026-11-01", 100], ["2026-11-02", 150]],
    )


def _line_submission(entry):
    ref = {k: review.reference(entry)[k] for k in ("tool_result_id", "evidence_hash")}
    args = submission(entry)
    args["claims"] = [
        {**ref, "id": "d0", "row": 0, "column": "day", "scope": "cell"},
        {**ref, "id": "r0", "row": 0, "column": "revenue", "scope": "cell", "expected": 100},
        {**ref, "id": "d1", "row": 1, "column": "day", "scope": "cell"},
        {**ref, "id": "r1", "row": 1, "column": "revenue", "scope": "cell", "expected": 150},
    ]
    args["text"] = "Daily revenue for {{d0}} was {{r0}} and for {{d1}} was {{r1}}."
    return args, ref


def test_schema_documents_nullable_context_and_chart_type_restrictions():
    date_desc = review.CONTEXT_FIELDS["date_range"].get("description", "")
    assert "column" in date_desc and "from" in date_desc and "to" in date_desc

    currency_desc = review.CONTEXT_FIELDS["currency"].get("description", "")
    assert "null" in currency_desc.lower()

    props = review._CHART_SPEC["properties"]
    for key in ("sort", "horizontal", "top_n", "stacked", "stack_by", "label", "center_total"):
        assert "description" in props[key] and props[key]["description"], f"missing description for chart.{key}"


@pytest.mark.parametrize(
    "chart_type,extra_cross_type_keys",
    [
        ("line", {"sort": "asc", "horizontal": False, "top_n": 10, "stacked": False, "center_total": False}),
        ("area", {"sort": "desc", "horizontal": False, "top_n": 5}),
        ("bar", {"center_total": False, "center_label": "Ignored", "normalize_toggle": False}),
        ("stacked_bar", {"sort": "asc", "horizontal": False, "top_n": 10}),
        ("doughnut", {"sort": "desc", "horizontal": True, "stacked": False}),
    ],
)
def test_cross_type_optional_chart_keys_in_schema_do_not_reject_answers(chart_type, extra_cross_type_keys):
    if chart_type == "stacked_bar":
        entry = evidence(
            "source_query",
            columns=["day", "platform", "revenue"],
            rows=[["2026-11-01", "ios", 100], ["2026-11-01", "android", 50]],
        )
        ref = {k: review.reference(entry)[k] for k in ("tool_result_id", "evidence_hash")}
        args = submission(entry)
        args["claims"] = [
            {**ref, "id": "d0", "row": 0, "column": "day", "scope": "cell"},
            {**ref, "id": "p0", "row": 0, "column": "platform", "scope": "cell"},
            {**ref, "id": "r0", "row": 0, "column": "revenue", "scope": "cell"},
        ]
        args["text"] = "On {{d0}} ({{p0}}), revenue was {{r0}}."
        base_chart = {
            "type": "stacked_bar",
            "title": "Revenue by platform",
            "x": "day",
            "stack_by": "platform",
            "value": "revenue",
            **ref,
        }
    else:
        entry = _line_evidence()
        args, ref = _line_submission(entry)
        if chart_type == "doughnut":
            base_chart = {"type": "doughnut", "title": "Revenue split", "label": "day", "value": "revenue", **ref}
        else:
            base_chart = {"type": chart_type, "title": "Revenue trend", "x": "day", "y": ["revenue"], **ref}

    chart = {**base_chart, **extra_cross_type_keys}
    _validate_arguments(chart, review._CHART_SPEC)
    args["charts"] = [chart]
    state = state_for(entry)
    text, feedback = review.submit(args, state, Box(entry))
    assert feedback is None and text
    assert len(state["_answer_review"]["charts"]) == 1


def test_truly_unknown_chart_keys_remain_rejected():
    entry = _line_evidence()
    args, ref = _line_submission(entry)
    args["charts"] = [{"type": "line", "title": "Trend", "x": "day", "y": ["revenue"], "extra": 1, **ref}]
    text, feedback = review.submit(args, state_for(entry), Box(entry))
    assert text is None and "submission schema" in feedback


def test_verified_entity_identifiers_allowed_everywhere_while_ungrounded_tokens_blocked():
    entry = _line_evidence()
    args, ref = _line_submission(entry)
    args["text"] = "GOP3 revenue on {{d0}} was {{r0}} and on {{d1}} was {{r1}}."
    args["interpretation"]["question"] = "Compare daily GOP3 revenue across the returned exploratory dates."
    args["checks"]["question_interpretation"]["note"] = "Interpreted the request as daily GOP3 revenue using the returned query rows."
    args["charts"] = [{"type": "line", "title": "Daily GOP3 Revenue", "x": "day", "y": ["revenue"], **ref}]

    state = {
        "transcript": [
            {"role": "user", "content": "Show daily revenue for GOP3 and PS5"},
            copy.deepcopy(entry),
            {
                "role": "tool",
                "tool_use_id": "meta-1",
                "name": "list_reports",
                "result": '[{"slug": "new-map-launch", "title": "GA4 Daily Overview"}]',
                "is_error": False,
            },
        ]
    }
    review.start(state)

    # User prompt (GOP3, PS5) and metadata tool output (GA4) are permitted (case-insensitive).
    text, feedback = review.submit(copy.deepcopy(args), copy.deepcopy(state), Box(entry))
    assert feedback is None and "GOP3 revenue" in text

    lim_args = {"mode": "limitation", "text": "No refund data is available for gop3, PS5, or GA4 in the connected sources."}
    lim_text, lim_fb = review.submit(lim_args, copy.deepcopy(state), Box())
    assert lim_fb is None and "gop3" in lim_text

    clar_args = {
        "mode": "clarification",
        "clarify": ["business_meaning"],
        "text": "Which metric definition should apply to GOP3?",
        "questions": [
            {
                "id": "metric_scope",
                "header": "GOP3 scope",
                "question": "Should GOP3 include test accounts?",
                "options": [{"label": "Exclude test accounts"}, {"label": "Compare PS5 and GOP3"}],
            }
        ],
    }
    clar_text, clar_fb = review.submit(clar_args, copy.deepcopy(state), Box())
    assert clar_fb is None and "GOP3" in clar_text

    # Ungrounded identifiers NOT in transcript, units (m2), dates (2026-11-02), and counts ("Top 5") stay blocked.
    for bad_text in (
        "GOP9 revenue on {{d0}} was {{r0}} and on {{d1}} was {{r1}}.",
        "Revenue in m2 on {{d0}} was {{r0}} and on {{d1}} was {{r1}}.",
        "On 2026-11-02 revenue on {{d0}} was {{r0}} and on {{d1}} was {{r1}}.",
        "Top 5 revenue on {{d0}} was {{r0}} and on {{d1}} was {{r1}}.",
    ):
        bad = copy.deepcopy(args)
        bad["text"] = bad_text
        res, err = review.submit(bad, copy.deepcopy(state), Box(entry))
        assert res is None and err, bad_text


def test_identifiers_in_result_cells_or_provenance_metadata_are_grounded():
    entry = evidence(
        "report_query",
        report="distribution-gop3",
        columns=["game", "orders"],
        rows=[["GOP3", 90], ["GA4", 10]],
    )
    ref = {k: review.reference(entry)[k] for k in ("tool_result_id", "evidence_hash")}
    args = submission(entry)
    args["claims"] = [
        {**ref, "id": "g0", "row": 0, "column": "game", "scope": "cell"},
        {**ref, "id": "o0", "row": 0, "column": "orders", "scope": "cell"},
    ]
    args["text"] = "For {{g0}} (from distribution-gop3), orders reached {{o0}}."
    args["charts"] = [{"type": "bar", "title": "GOP3 and GA4 orders", "x": "game", "y": ["orders"], "sort": "desc", **ref}]
    state = state_for(entry)
    text, feedback = review.submit(args, state, Box(entry))
    assert feedback is None and text


def test_non_analysis_feedback_lists_disallowed_fields_and_avoids_placeholder_catch22():
    entry = _line_evidence()
    state = state_for(entry)

    # Catch 1: leftover analysis fields on limitation are explicitly named.
    analysis_args = submission(entry)
    bad_lim = {
        "mode": "limitation",
        "text": "The available dataset omits refund records.",
        "checks": analysis_args["checks"],
        "interpretation": {"question": "Check refund rate availability across tables.", "approach": "exploratory"},
    }
    res, fb = review.submit(bad_lim, state, Box(entry))
    assert res is None
    assert "checks" in fb and "interpretation" in fb

    # Catch 2: ungrounded digit in limitation must NOT instruct model to use claim/context placeholders.
    bad_digit = {"mode": "limitation", "text": "No refund data is recorded for 2026 in the table."}
    res, fb = review.submit(bad_digit, state, Box())
    assert res is None
    assert "claim placeholders" not in fb.lower()
    assert "context placeholders" not in fb.lower()
    assert "Rephrase qualitatively" in fb

    # Recovery succeeds.
    good = {"mode": "limitation", "text": "No refund data is recorded in the available dataset."}
    text, fb = review.submit(good, state, Box())
    assert fb is None and "No refund data" in text


def test_bad_intended_date_range_and_evidence_ref_feedback_are_actionable():
    entry = _line_evidence()
    state = {
        "transcript": [
            {"role": "user", "content": "Show revenue and schema"},
            {"role": "tool", "tool_use_id": "schema-call-99", "name": "describe_source", "result": "columns: day, revenue", "is_error": False},
            copy.deepcopy(entry),
        ]
    }
    review.start(state)
    args, ref = _line_submission(entry)

    # 1) Non-existent / schema tool ID in check evidence reports exact field and valid IDs (never raw rows).
    bad_ref = copy.deepcopy(args)
    bad_ref["checks"]["source_suitability"]["evidence"] = [
        {"tool_result_id": "schema-call-99", "evidence_hash": ref["evidence_hash"]}
    ]
    res, fb = review.submit(bad_ref, state, Box(entry))
    assert res is None
    assert "checks.source_suitability.evidence[0]" in fb
    assert "evidence-call" in fb
    assert "100" not in fb

    # 2) Valid ID + wrong hash identifies hash mismatch and location.
    bad_hash = copy.deepcopy(args)
    bad_hash["claims"][1]["evidence_hash"] = "0" * 64
    res, fb = review.submit(bad_hash, state, Box(entry))
    assert res is None
    assert "claims[1]" in fb and "evidence_hash mismatch" in fb

    # 3) Malformed intended date_range tells model exact {column, from, to} contract.
    bad_dr = copy.deepcopy(args)
    bad_dr["intended"][0]["context"]["date_range"] = {"start": "2026-11-01", "end": "2026-11-02"}
    res, fb = review.submit(bad_dr, state, Box(entry))
    assert res is None
    assert "column" in fb and "from" in fb and "to" in fb

    # 4) Line chart with sort key + valid submission recovers cleanly on attempt 4 (< MAX_ATTEMPTS=5).
    good = copy.deepcopy(args)
    good["charts"] = [{"type": "line", "title": "Revenue", "x": "day", "y": ["revenue"], "sort": "asc", **ref}]
    text, fb = review.submit(good, state, Box(entry))
    assert fb is None and text
    assert state["_answer_review"]["attempts"] == 3
    assert len(state["_answer_review"]["rejections"]) == 3
