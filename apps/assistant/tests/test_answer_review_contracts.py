"""Schema-validator parity checks and production log failure replay tests for answer_review."""
import copy

import pytest

from apps.assistant import answer_review as review
from apps.assistant.llm import _validate_arguments
from apps.assistant.tests.test_answer_review import (
    Box,
    evidence,
    rendered,
    response,
    run,
    state_for,
    submission,
    submit_response,
    tool,
)


def test_identifier_scan_excludes_long_tokens_and_amounts():
    prompt = "a" * 16000 + " GOP3 PS5 USD100 kg12"
    assert review._verified_identifiers([{"role": "user", "content": prompt}]) == {"gop3", "ps5"}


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


def test_normalization_strips_null_optionals_empty_limitation_checks_and_string_y():
    entry = evidence(
        "report_query",
        columns=["day", "revenue"],
        rows=[["2026-11-01", 100], ["2026-11-02", 150]],
    )
    args, ref = _line_submission(entry)
    upper_ref = {
        "tool_result_id": "  " + ref["tool_result_id"] + " ",
        "evidence_hash": " " + ref["evidence_hash"].upper() + " ",
    }
    args["proposal_id"] = None
    args["clarify"] = None
    args["questions"] = None
    args["claims"][0].update(upper_ref)
    args["claims"][0]["context"] = None
    args["intended"][0].update(upper_ref)
    args["intended"][0]["context"] = {"report": "sales", "date_range": None, "currency": None, "dataset": None}
    args["checks"]["question_interpretation"]["evidence"] = [upper_ref]
    args["checks"]["reconciliation"]["evidence"] = [upper_ref]
    args["charts"] = [
        {
            "type": "bar",
            "title": "Revenue trend",
            "x": "day",
            "y": "revenue",
            "subtitle": None,
            "currency": "EUR",
            "show_values": True,
            **upper_ref,
        }
    ]
    state = state_for(entry)
    text, fb = review.submit(args, state, Box(entry))
    assert fb is None and text
    assert state["_answer_review"]["charts"][0]["currency"] == "EUR"

    # Empty checks: {} on limitation is tolerated rather than failing schema validation.
    lim = {
        "mode": "limitation",
        "text": "The dataset omits requested refund records.",
        "checks": {},
        "claims": [],
        "charts": None,
        "clarify": None,
        "questions": None,
    }
    lim_text, lim_fb = review.submit(lim, state_for(), Box())
    assert lim_fb is None and "refund records" in lim_text

    # Nullable intended.context.date_range=None still works for period not_applicable.
    na_args, _ = _line_submission(entry)
    na_args["intended"][0]["context"]["date_range"] = None
    na_args["checks"]["period_bounds_timezone"].update(
        state="not_applicable",
        note="This report has no requested date scope across rows.",
    )
    na_text, na_fb = review.submit(na_args, state_for(entry), Box(entry))
    assert na_fb is None and "period bounds timezone (not_applicable)" in na_text

    # Nullable expected=None still matches NULL cells and never accepts 0.
    null_entry = evidence("source_query", columns=["value"], rows=[[None]])
    null_args = submission(null_entry)
    null_args["claims"][0]["expected"] = None
    null_text, null_fb = review.submit(null_args, state_for(null_entry), Box(null_entry))
    assert null_fb is None and "NULL (missing; not zero)" in null_text


def test_postgres_numeric_strings_match_expected_while_bool_and_null_fail_closed():
    entry = evidence(
        "source_query",
        columns=["rev_str", "whole_str", "neg_str", "null_val", "zero_val", "one_val"],
        rows=[["43118.400000000000", "150.00", "-12.50", None, 0, 1]],
    )
    ref = {k: review.reference(entry)[k] for k in ("tool_result_id", "evidence_hash")}
    args = submission(entry)
    args["claims"] = [
        {**ref, "id": "r", "row": 0, "column": "rev_str", "scope": "cell", "expected": 43118.4},
        {**ref, "id": "w", "row": 0, "column": "whole_str", "scope": "cell", "expected": 150},
        {**ref, "id": "n", "row": 0, "column": "neg_str", "scope": "cell", "expected": -12.5},
    ]
    args["text"] = "Values are {{r}}, {{w}}, {{n}}."
    text, fb = review.submit(args, state_for(entry), Box(entry))
    assert fb is None and "43,118\\.40" in text and "150\\.00" in text and "\\-12\\.50" in text

    for col, bad_expected in [("null_val", 0), ("zero_val", False), ("one_val", True), ("rev_str", 999)]:
        bad = submission(entry)
        bad["claims"] = [{**ref, "id": "c", "row": 0, "column": col, "scope": "cell", "expected": bad_expected}]
        bad["text"] = "Value is {{c}}."
        res, err = review.submit(bad, state_for(entry), Box(entry))
        assert res is None and "claims[0].expected mismatch" in err


def test_bi_identifiers_with_digits_between_letters_grounded_and_blocks_stay_strict():
    entry = evidence(
        "source_query",
        columns=["d7_retention", "b2b", "value"],
        rows=[[0.42, "p95_latency", 10]],
    )
    ref = {k: review.reference(entry)[k] for k in ("tool_result_id", "evidence_hash")}
    args = submission(entry)
    args["claims"] = [{**ref, "id": "v", "row": 0, "column": "value", "scope": "cell"}]
    args["text"] = "Count {{v}} covers d7_retention for b2b and p95_latency."
    text, fb = review.submit(args, state_for(entry), Box(entry))
    assert fb is None and "Count 10 covers d7_retention for b2b and p95_latency." in text

    for blocked in (
        "Count {{v}} covers d30_roas without evidence.",
        "Count {{v}} covers Q4 without evidence.",
        "Count {{v}} covers m2 without evidence.",
        "Count {{v}} covers Last 30 days.",
    ):
        bad = copy.deepcopy(args)
        bad["text"] = blocked
        assert review.submit(bad, state_for(entry), Box(entry))[0] is None


def test_pinpoint_feedback_across_context_checks_claims_and_schema():
    entry = evidence("metric_query")

    # Bad schema highlights exact failing field.
    res, fb = review.submit({"mode": "analysis", "charts": "not-a-list"}, state_for(entry), Box(entry))
    assert res is None and "charts" in fb

    # Intended missing metric_id
    missing_intended = submission(entry)
    missing_intended["intended"][0]["context"].pop("metric_id")
    res, fb = review.submit(missing_intended, state_for(entry), Box(entry))
    assert res is None and "intended[0].context missing: metric_id" in fb

    # Intended mismatch highlights field name
    mismatch = submission(entry)
    mismatch["intended"][0]["context"]["currency"] = "USD"
    res, fb = review.submit(mismatch, state_for(entry), Box(entry))
    assert res is None and "intended[0].context.currency" in fb

    # Check bounds & state pinpoint checks.<name>
    short_note = submission(entry)
    short_note["checks"]["data_quality"]["note"] = "Too short"
    res, fb = review.submit(short_note, state_for(entry), Box(entry))
    assert res is None and "checks.data_quality.note" in fb

    bad_state = submission(entry)
    bad_state["checks"]["reconciliation"]["state"] = "unknown"
    bad_state["checks"]["reconciliation"]["evidence"] = []
    res, fb = review.submit(bad_state, state_for(entry), Box(entry))
    assert res is None and "checks.reconciliation.state" in fb

    # Out-of-bounds claim & unused claim indices
    oob = submission(entry)
    oob["claims"][0]["row"] = 99
    res, fb = review.submit(oob, state_for(entry), Box(entry))
    assert res is None and "claims[0]" in fb

    unused = submission(entry)
    ref = {k: unused["claims"][0][k] for k in ("tool_result_id", "evidence_hash")}
    unused["claims"].append({**ref, "id": "extra", "row": 0, "column": "value", "scope": "cell"})
    res, fb = review.submit(unused, state_for(entry), Box(entry))
    assert res is None and "unused claim indices: 1" in fb


def test_stream_turn_litellm_quirk_recovery_end_to_end(monkeypatch):
    entry = evidence(
        "source_query",
        columns=["day", "revenue"],
        rows=[["2026-11-01", "100.00"], ["2026-11-02", "150.50"]],
    )
    box = Box(entry)
    base_args = {
        "mode": "analysis",
        "interpretation": {
            "question": "Summarize daily GOP3 revenue across the returned exploratory dates.",
            "approach": "exploratory",
        },
        "intended": [
            {
                "tool_result_id": "tool-1",
                "evidence_hash": None,
                "context": {"source_id": 1, "date_range": {"start": "2026-11-01", "end": "2026-11-02"}},
            }
        ],
        "checks": {
            key: {
                "state": "assessed" if key in {"question_interpretation", "reconciliation"} else "unknown",
                "note": f"Assessment note for {key} covering GOP3 exploratory behavior.",
                "evidence": [{"tool_result_id": "tool-1", "evidence_hash": ""}]
                if key in {"question_interpretation", "reconciliation"}
                else [],
            }
            for key in review.CHECKS
        },
        "claims": [
            {"id": "r0", "tool_result_id": "tool-1", "evidence_hash": "", "row": 0, "column": "revenue", "scope": "cell", "expected": 100},
            {"id": "r1", "tool_result_id": "tool-1", "evidence_hash": "", "row": 1, "column": "revenue", "scope": "cell", "expected": 150.5},
        ],
        "text": "GOP3 revenue was {{r0}} then {{r1}}.",
        "charts": None,
    }

    def attempt1(state):
        # First query call returns tool-1, then model sends malformed date_range + null charts.
        ev_item = next(e for e in state["transcript"] if e.get("provenance"))
        h = review.reference(ev_item)["evidence_hash"]
        bad = copy.deepcopy(base_args)
        bad["intended"][0]["evidence_hash"] = h
        for c in bad["claims"]:
            c["evidence_hash"] = h
        for ck in ("question_interpretation", "reconciliation"):
            bad["checks"][ck]["evidence"][0]["evidence_hash"] = h
        return [response([tool(bad, name=review.NAME, id="sub-1")])]

    def attempt2(state):
        # Model fixes date_range=None and attaches a line chart with sort="asc" and string y="revenue".
        ev_item = next(e for e in state["transcript"] if e.get("provenance"))
        h = review.reference(ev_item)["evidence_hash"]
        good = copy.deepcopy(base_args)
        good["intended"][0]["evidence_hash"] = h
        good["intended"][0]["context"]["date_range"] = None
        for c in good["claims"]:
            c["evidence_hash"] = h
        for ck in ("question_interpretation", "reconciliation"):
            good["checks"][ck]["evidence"][0]["evidence_hash"] = h
        good["charts"] = [
            {
                "type": "line",
                "title": "Daily GOP3 Revenue",
                "x": "day",
                "y": "revenue",
                "sort": "asc",
                "subtitle": None,
                "tool_result_id": "tool-1",
                "evidence_hash": h,
            }
        ]
        return [response([tool(good, name=review.NAME, id="sub-2")])]

    events, state, calls, _ = run(
        monkeypatch,
        [
            [response([tool({"source_id": 1, "sql": "SELECT day, revenue"}, name="query_source", id="tool-1")])],
            attempt1,
            attempt2,
        ],
        message="Plot daily GOP3 revenue",
        box=box,
    )
    assert len(calls) == 3
    assert state["_answer_review"]["status"] == "accepted"
    assert state["_answer_review"]["attempts"] == 1
    assert "GOP3 revenue was 100\\.00 then 150\\.50." in rendered(events)
    assert any(e.get("type") == "done" and len(e.get("charts") or []) == 1 for e in events)



def test_ordinary_clarification_needs_a_question_without_field_tags():
    text_question = "Should revenue use booked sales or collected payments?"
    structured_question = {
        "id": "revenue_definition",
        "question": text_question,
        "options": [{"label": "Booked sales"}, {"label": "Collected payments"}],
    }
    for payload in ({"text": text_question}, {"questions": [structured_question]}):
        state = state_for(_line_evidence())
        text, feedback = review.submit({"mode": "clarification", **payload}, state, Box())
        assert feedback is None
        assert text.endswith(text_question)
        assert review.done_event(state)["clarification"] == {
            "fields": [], "questions": payload.get("questions", []),
        }

    text, feedback = review.submit({"mode": "clarification"}, state_for(_line_evidence()), Box())
    assert text is None and "specific clarification question" in feedback


@pytest.mark.parametrize("text", [
    "I couldn't verify which revenue definition the source uses.",
    "The gross revenue definition could not be independently verified from the available metadata.",
    "The refund treatment couldn’t be verified with the available source.",
])
def test_limitation_can_express_inability_to_verify(text):
    rendered, feedback = review.submit(
        {"mode": "limitation", "text": text}, state_for(_line_evidence()), Box(),
    )
    assert feedback is None and rendered == text


def test_limitation_still_rejects_positive_assurance_after_negation():
    text, feedback = review.submit(
        {"mode": "limitation", "text": "Refund treatment could not be verified, but the result is certified."},
        state_for(_line_evidence()), Box(),
    )
    assert text is None and "cannot assert verification or approval" in feedback
    assert "State what you could not verify" in feedback
