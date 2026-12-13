"""A compact, grounded answer derived from one fresh dated SQL row."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.exceptions import PermissionDenied

from apps.assistant import answer_review, llm, source_continuations, source_observation, source_queries
from apps.assistant.tests.test_message_sse import frames
from apps.assistant.tests.test_provider_runtime import response, tool
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401


SQL = ("SELECT business_date, SUM(net_sales_cad) AS net_sales_cad FROM analytics.sales "
       "WHERE business_date = DATE '2026-11-01' GROUP BY business_date")
QUESTION = "What were net sales for 2026-11-01? No comparison, please."
CLOCK_SQL = ('SELECT CAST(CURRENT_DATE AS DATE) AS "report_date", '
             'SUM("net_sales_cad") AS "net_sales_cad" FROM "analytics"."sales" '
             'WHERE "business_date" = CURRENT_DATE GROUP BY 1')
TODAY_QUESTION = "What were today's net sales? No comparison, please."



def observation_state():
    state = {"transcript": [{"role": "user", "content": QUESTION}]}
    answer_review.start(state)
    state["transcript"].append({
        "role": "tool", "name": "query_source", "tool_use_id": "read",
        "input": {"source_id": 1},
        "provenance": {
            "status": "answered", "kind": "source_query", "columns": ["business_date", "net_sales_cad"],
            "rows": [["2026-11-01", "7618.2600"]], "truncated": False, "preview_truncated": False,
            "rows_returned": 1, "source_id": 1, "query_id": "job", "policy_revision": "pin",
            "source_name": "store_warehouse", "query": SQL, "executed_at": "2026-11-02T00:00:00Z",
        },
    })
    return state


@pytest.fixture
def observation(monkeypatch):
    state = observation_state()
    job = SimpleNamespace(grant=SimpleNamespace(datasource=SimpleNamespace(type="vertica")))
    recheck = Mock(return_value=job)
    monkeypatch.setattr(source_observation.source_presentation, "recheck", recheck)
    box = SimpleNamespace(session=SimpleNamespace(purpose="workspace"), workspace_source_first=True, actor=None, studio=None)
    return state, box, job, recheck


@pytest.mark.parametrize("reason", [
    "interpretation", "comparison", "ambiguous", "other_source", "other_read", "private", "failed",
    "truncated", "preview_truncated", "empty", "no_date", "null", "constant", "date_mismatch", "multiple_rows",
    "postgres", "report", "wrong_day", "wrong_metric", "wrong_unit", "requested_filter", "extra_filter", "count",
])
def test_observation_rejects_unsuitable_evidence(observation, reason):
    state, box, job, recheck = observation
    entry = state["transcript"][-1]
    prov = entry["provenance"]
    if reason in {"interpretation", "comparison", "ambiguous"}:
        state["transcript"][0]["content"] = {
            "interpretation": "Why were net sales lower?",
            "comparison": "What was net sales compared with last week?",
            "ambiguous": "What were gross and net sales for that day?",
        }[reason]
    elif reason in {"wrong_day", "wrong_metric", "wrong_unit", "requested_filter"}:
        state["transcript"][0]["content"] = {
            "wrong_day": QUESTION.replace("2026-11-01", "2026-11-02"),
            "wrong_metric": QUESTION.replace("net", "gross"),
            "wrong_unit": QUESTION.replace("net sales", "net sales in GBP"),
            "requested_filter": QUESTION.replace("net sales", "net sales for the United Kingdom"),
        }[reason]
    elif reason == "other_source":
        state["transcript"].append({"role": "tool", "name": "describe_source", "input": {"source_id": 2}})
    elif reason == "other_read":
        state["transcript"].append({**entry, "tool_use_id": "other", "is_error": True})
    elif reason == "private":
        state["_private_results"] = ["private-result"]
    elif reason == "failed":
        entry["is_error"] = True
    elif reason in {"truncated", "preview_truncated"}:
        prov[reason] = True
    elif reason == "empty":
        prov.update(rows=[], rows_returned=0)
    elif reason == "no_date":
        prov["rows"] = [[33, "7618.2600"]]
    elif reason == "null":
        prov["rows"] = [["2026-11-01", None]]
    elif reason == "constant":
        prov["query"] = SQL.replace("SUM(net_sales_cad)", "7618.2600")
    elif reason == "count":
        prov["query"] = SQL.replace("SUM(net_sales_cad)", "COUNT(net_sales_cad)")
    elif reason == "extra_filter":
        prov["query"] = SQL.replace("GROUP BY", "AND region = 'east' GROUP BY")
    elif reason == "date_mismatch":
        prov["query"] = SQL.replace("2026-11-01", "2026-11-02")
    elif reason == "multiple_rows":
        prov.update(rows=prov["rows"] * 2, rows_returned=2)
    elif reason == "postgres":
        job.grant.datasource.type = "postgres"
    elif reason == "report":
        box.workspace_source_first = False
    assert source_observation.candidate(box, state) is None
    if reason != "postgres":
        recheck.assert_not_called()


@pytest.mark.parametrize("change", [
    {"input": {"source_id": 2}}, {"result": "Not executed (deferred)"}, {"provenance": {}},
    {"is_error": True}, {"name": "query_source"}, {"proposal": {"id": 1}},
])
def test_observation_never_skips_an_uncertain_deferred_result(observation, change):
    state, box, _, recheck = observation
    entry = {
        "role": "tool", "name": "describe_source", "tool_use_id": "extra",
        "input": {}, "result": source_observation.source_tools.DEFERRED_RESULT,
        "is_error": False, "ts": 1, **change,
    }
    state["transcript"].insert(-1, entry)
    assert source_observation.candidate(box, state) is None
    recheck.assert_not_called()


def test_observation_checks_authority_and_worker_evidence(observation, monkeypatch):
    state, box, _, recheck = observation
    args = {"mode": "observed"}
    recheck.side_effect = PermissionDenied("The source result expired or access changed.")
    with pytest.raises(PermissionDenied):
        source_observation.submission(args, state, box)
    recheck.side_effect = None
    monkeypatch.setattr(source_queries, "public_result", Mock(return_value={}))
    changed = deepcopy(state["transcript"][-1]["provenance"])
    changed["rows"][0][1] = "16.00"
    monkeypatch.setattr(source_observation.source_tools, "evidence", Mock(return_value=changed))
    with pytest.raises(PermissionDenied, match="changed"):
        source_observation.submission(args, state, box)


@pytest.mark.parametrize(
    "current_date,amount,expected",
    [(False, 7618, "CAD 7,618.00"), (False, 17.1, "CAD 17.10"), (True, "0.001234", "CAD 0.001234")],
)
def test_one_measure_uses_sql_predicate_and_ignores_alias(observation, monkeypatch, current_date, amount, expected):
    state, box, _, _ = observation
    prov = state["transcript"][-1]["provenance"]
    prov["columns"] = ["gross_sales_gbp"]
    prov["rows"] = [[amount]]
    prov["query"] = SQL.replace("business_date, ", "").replace("AS net_sales_cad", "AS gross_sales_gbp")
    if current_date:
        prov["query"] = prov["query"].replace("DATE '2026-11-01'", "CURRENT_DATE")
        state["transcript"][0]["content"] = "What were today's net sales?"
    monkeypatch.setattr(source_queries, "public_result", Mock(return_value={}))
    monkeypatch.setattr(source_observation.source_tools, "evidence", Mock(return_value=prov))
    text, refs, checks = source_observation.submission({"mode": "observed"}, state, box)
    assert "net sales" in text and expected in text.replace("\\", "")
    assert "gross" not in text and "GBP" not in text
    assert checks == {
        "observed_cells": [{"row": 0, "column": "gross_sales_gbp"}],
        "observed_date_predicate": {"column": "business_date",
                                    "value": "CURRENT_DATE" if current_date else "2026-11-01"},
    }
    assert refs[0]["tool_result_id"] == "read"
    if current_date:
        assert "source’s current date" in text and "2026" not in text
    else:
        assert answer_review.escaped("2026-11-01") in text


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "completion",
    ["observed", "prose", "explore", "limitation", "question", "incomplete", "invalid_final", "invalid_incomplete",
     "invalid_mode", "missing_mode"],
)
def test_normal_workspace_can_submit_compact_observation(
        source_context, executor, settings, login, monkeypatch, completion):
    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    datasource = grant.datasource
    datasource.type = "vertica"
    datasource.save(update_fields=["type"])
    monkeypatch.setattr(source_queries, "sql_executor", lambda _engine: executor)
    clock = completion in {"invalid_final", "invalid_incomplete"}
    sql = CLOCK_SQL if clock else SQL
    date_column = "report_date" if clock else "business_date"
    executor.execute_query.return_value.update(
        columns=[date_column, "net_sales_cad"], rows=[["2026-11-01", "7618.2600"]], query=sql,
        executed_at="2026-11-01T12:00:00+00:00",
    )
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        spec = next(tool for tool in schemas if tool["name"] == answer_review.NAME)
        modes = spec["input_schema"]["properties"]["mode"]["enum"]
        calls.append(modes)
        if len(calls) == 1:
            assert "observed" not in modes
            yield response([tool({"source_id": grant.pk, "sql": sql}, name="query_source", id="read")])
        elif len(calls) == 2:
            assert "observed" in modes and "analysis" in modes
            assert '{"mode":"observed"}' in spec["description"]
            if completion == "observed":
                yield response([tool({"mode": "observed"}, name=answer_review.NAME, id="finish")])
            elif completion == "explore":
                yield response([tool({"source_id": grant.pk}, name="describe_source", id="inspect")])
            elif completion == "limitation":
                yield response([tool({"mode": "limitation", "text": "The definition is unavailable."},
                                     name=answer_review.NAME, id="finish")])
            elif completion in {"invalid_final", "invalid_incomplete"}:
                draft = response([tool({"mode": "analysis", "text": "Sales were CAD 123.45."},
                                       name=answer_review.NAME, id="unbound")])
                draft["stop_reason"] = "length" if completion == "invalid_incomplete" else "tool_calls"
                yield draft
            elif completion in {"invalid_mode", "missing_mode"}:
                args = {"text": "Sales were CAD 123.45."}
                if completion == "invalid_mode":
                    args["mode"] = "approximate"
                yield response([tool(args, name=answer_review.NAME, id="unbound")])
            elif completion == "question":
                yield response([{"type": "text", "text": "Which sales definition should I use?"}])
            else:
                draft = response([{"type": "text", "text": "Sales were CAD 123.45."}])
                if completion == "incomplete":
                    draft["stop_reason"] = "length"
                yield draft
        elif len(calls) == 3:
            assert completion in {"explore", "question", "incomplete", "invalid_incomplete"}
            if completion == "question":
                args = {"mode": "clarification", "text": "Which sales definition should I use?"}
            else:
                args = {"mode": "limitation", "text": "The definition is unavailable."}
            yield response([tool(args, name=answer_review.NAME, id="finish")])
        else:
            pytest.fail("The provider received an unexpected follow-up.")

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    client = login(actor)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    events = frames(client.post(base + "/message", {"message": TODAY_QUESTION if clock else QUESTION}, content_type="application/json"))
    assert any(kind == "source_wait" for kind, _ in events)
    assert source_queries.process_next(worker_id="test")
    assert source_continuations.process_next()
    session.refresh_from_db()
    if completion == "explore":
        assert session.state.get("_source_pending")
        assert session.state["_answer_review"].get("status") != "accepted"
        assert source_queries.process_next(worker_id="test")
        assert source_continuations.process_next()
        session.refresh_from_db()
        executor.describe_source.assert_called_once()
    review = session.state["_answer_review"]
    assert review["status"] == "accepted"
    if completion in {"explore", "limitation", "question", "incomplete", "invalid_incomplete"}:
        assert review["mode"] == ("clarification" if completion == "question" else "limitation")
        assert len(calls) == (2 if completion == "limitation" else 3)
        return
    assert review["mode"] == "observed"
    assert review["judgment"] == "observed_query_result"
    assert review["checks"]["observed_cells"] == [
        {"row": 0, "column": date_column}, {"row": 0, "column": "net_sales_cad"},
    ]
    if clock:
        assert review["checks"]["observed_date_predicate"] == {"column": "business_date", "value": "CURRENT_DATE"}
        assert review["attempts"] == 1
    ref, = review["evidence"]
    assert ref["tool_result_id"] == "read" and ref["evidence_hash"]
    assert len(calls) == 2
    text = session.transcript[-1]["content"][0]["text"]
    assert answer_review.escaped("2026-11-01") in text
    assert "7,618.26" in text.replace("\\", "") and "123.45" not in text
    assert "net sales" in text and "CAD 7,618" in text
    assert answer_review.escaped(grant.datasource.name) in text


def multi_measure(state, projections, columns, row, sort="1"):
    prov = state["transcript"][-1]["provenance"]
    prov.update(
        query=f"SELECT {projections} FROM analytics.sales WHERE business_date = DATE '2026-11-01' ORDER BY {sort}",
        columns=["business_date", *columns],
        rows=[["2026-11-01", *row]],
    )
    return prov


@pytest.mark.parametrize("sort", ["1", "business_date", "net_sales_cad"])
def test_observation_selects_only_requested_measure_from_dated_row(observation, monkeypatch, sort):
    state, box, _, _ = observation
    prov = multi_measure(
        state, "business_date, gross_sales_cad, net_sales_cad",
        ["gross_sales_cad", "net_sales_cad"], ["8078.66", "7618.2600"], sort,
    )
    monkeypatch.setattr(source_queries, "public_result", Mock(return_value={}))
    monkeypatch.setattr(source_observation.source_tools, "evidence", Mock(return_value=prov))
    text, refs, checks = source_observation.submission({"mode": "observed"}, state, box)
    assert "Net sales" in text and "CAD 7,618.26" in text.replace("\\", "")
    assert "gross" not in text and "8,078.66" not in text
    assert checks["observed_cells"] == [
        {"row": 0, "column": "business_date"}, {"row": 0, "column": "net_sales_cad"},
    ]
    assert refs[0]["tool_result_id"] == "read"


@pytest.mark.parametrize("extra, requested, sort", [
    ("net_sales_usd", "net sales", "1"),
    ("gross_sales_gbp", "net sales in GBP", "1"),
    ("7618.26 AS net_sales_usd", "net sales in USD", "1"),
    ("gross_sales_cad", "net sales", "4"),
    ("gross_sales_cad", "net sales", "net_sales_cad + 1"),
    ("gross_sales_cad", "net sales", "1 LIMIT 1"),
])
def test_observation_rejects_ambiguous_measure_wrong_currency_and_complex_order(observation, extra, requested, sort):
    state, box, _, recheck = observation
    state["transcript"][0]["content"] = f"What were {requested} for 2026-11-01?"
    multi_measure(state, f"business_date, net_sales_cad, {extra}", ["net_sales_cad", extra.split()[-1]],
                  ["7618.26", "7618.26"], sort)
    assert source_observation.candidate(box, state) is None
    recheck.assert_not_called()


@pytest.mark.parametrize("change", [
    "other_table", "other_schema", "where", "order", "unlimited", "over_cap", "subquery", "projection",
    "join", "other_day_type", "missing_day", "missing_amount", "duplicate_day", "truncated", "partial",
    "present", "aggregate", "alias", "clock", "cast", "different_amount", "empty",
])
def test_schema_sample_cannot_hide_a_competing_read(change):
    observed = {"day": source_observation.date(2026, 11, 1), "value": source_observation.Decimal("123.45"),
                "label": "net_sales_cad", "measure_cell": "net_sales_cad", "relation": ("analytics", "sales"),
                "date_cell": "business_date", "day_column": "business_date", "total": change == "aggregate",
                "clock_projection": change == "clock", "requires_native_date": change == "cast"}
    table = {"other_table": "analytics.orders", "other_schema": "other.sales",
             "subquery": "(SELECT * FROM analytics.sales) s", "join": "analytics.sales CROSS JOIN analytics.other",
             "where": "analytics.sales WHERE business_date = '2026-11-01'",
             "order": "analytics.sales ORDER BY business_date"}.get(change, "analytics.sales")
    limit = {"unlimited": "", "over_cap": " LIMIT 51"}.get(change, " LIMIT 5")
    fields = "business_date, net_sales_cad" if change == "projection" else "*"
    data = {"query": f"SELECT {fields} FROM {table}{limit}", "columns": ["business_date", "net_sales_cad"],
            "rows": [["2026-11-01", "123.45"]], "truncated": change == "truncated",
            "preview_truncated": change == "partial"}
    if change == "alias":
        observed["measure_cell"] = "amount"
    if change == "other_day_type":
        data["rows"][0][0] += "T00:00:00"
    if change == "missing_day":
        data["columns"][0] = "other_day"
    if change == "missing_amount":
        data["columns"][1] = "different_sales"
    if change == "duplicate_day":
        data["rows"] *= 2
    if change == "different_amount":
        data["rows"][0][1] = "99999"
    if change == "empty":
        data["rows"] = []
    data["rows_returned"] = len(data["rows"])
    entry = {"input": {"present": change == "present"}, "provenance": data}
    assert not source_observation._schema_sample(entry, observed)


def test_observation_allows_same_grant_failed_attempt_and_nonbinding_limit(observation):
    state, box, _, recheck = observation
    entry = state["transcript"][-1]
    entry["provenance"]["query"] = (
        "SELECT business_date, net_sales_cad FROM analytics.sales "
        "WHERE business_date = '2026-11-01' LIMIT 5"
    )
    state["transcript"].insert(-1, {
        "role": "tool", "name": "query_source", "tool_use_id": "failed",
        "input": {"source_id": 1}, "is_error": True,
    })
    assert source_observation.candidate(box, state)[0]["tool_result_id"] == "read"
    recheck.assert_called_once()


@pytest.mark.parametrize("suffix", [
    "LIMIT 1", "LIMIT 0", "LIMIT 2 + 3", "LIMIT ALL", "LIMIT 5 OFFSET 0",
    "ORDER BY business_date FETCH FIRST 5 ROWS WITH TIES",
])
def test_observation_rejects_binding_or_nonliteral_limits(observation, suffix):
    state, box, _, recheck = observation
    state["transcript"][-1]["provenance"]["query"] += f" {suffix}"
    assert source_observation.candidate(box, state) is None
    recheck.assert_not_called()


@pytest.mark.parametrize("previous_kind", ["other_grant", "other_result", "failed_with_evidence"])
def test_observation_requires_only_one_usable_read(observation, previous_kind):
    state, box, _, recheck = observation
    entry = state["transcript"][-1]
    previous = deepcopy(entry)
    previous["tool_use_id"] = "previous"
    previous["provenance"]["query_id"] = "previous_job"
    if previous_kind == "other_grant":
        previous.update(input={"source_id": 2}, is_error=True)
        previous.pop("provenance")
    elif previous_kind == "failed_with_evidence":
        previous["is_error"] = True
    state["transcript"].insert(-1, previous)
    # A direct-table selection can allow earlier successful reads. An observed
    # scalar still requires one successful execution.
    state["_answer_review"]["present_source"] = {"call": "read", "job": "job"}
    assert source_observation.candidate(box, state) is None
    recheck.assert_not_called()


@pytest.mark.parametrize("projection,group", [
    ("CAST(CURRENT_DATE AS DATE)", "1"),
    ("CURRENT_DATE", '"business_date"'),
    ("CAST(CURRENT_DATE AS DATE)", "CAST(CURRENT_DATE AS DATE)"),
])
def test_requested_today_keeps_projected_source_clock_cells(projection, group):
    prov = observation_state()["transcript"][-1]["provenance"]
    prov.update(
        query=CLOCK_SQL.replace("CAST(CURRENT_DATE AS DATE)", projection).replace("GROUP BY 1", f"GROUP BY {group}"),
        columns=["report_date", "net_sales_cad"],
        executed_at="2026-11-01T12:00:00+00:00",
    )
    observed = source_observation._simple_read(prov, "What were today's net sales?")
    assert observed["clock_projection"] and observed["date_cell"] == "report_date"
    assert observed["day_column"] == "business_date"


@pytest.mark.parametrize("variant", [
    "literal_projection", "other_clock", "wrong_predicate", "wrong_returned_day",
    "wrong_alias", "group_by_measure", "group_by_alias", "group_by_extra",
])
def test_projected_source_clock_rejects_unproven_date_or_grouping(variant):
    prov = observation_state()["transcript"][-1]["provenance"]
    prov.update(query=CLOCK_SQL, columns=["report_date", "net_sales_cad"], executed_at="2026-11-01T12:00:00+00:00")
    replacements = {
        "literal_projection": ("CAST(CURRENT_DATE AS DATE)", "DATE '2026-11-01'"),
        "other_clock": ("CAST(CURRENT_DATE AS DATE)", "CAST(CURRENT_TIMESTAMP AS DATE)"),
        "wrong_predicate": ("= CURRENT_DATE", "= DATE '2026-11-01'"),
        "group_by_measure": ("GROUP BY 1", "GROUP BY 2"),
        "group_by_alias": ("GROUP BY 1", 'GROUP BY "report_date"'),
        "group_by_extra": ("GROUP BY 1", 'GROUP BY 1, "net_sales_cad"'),
    }
    if variant in replacements:
        prov["query"] = CLOCK_SQL.replace(*replacements[variant])
    elif variant == "wrong_returned_day":
        prov["rows"] = [["2026-10-31", "7618.26"]]
    else:
        prov["columns"] = ["other_date", "net_sales_cad"]
    assert source_observation._simple_read(prov, TODAY_QUESTION) is None


@pytest.mark.parametrize("variant", [
    "missing", "successful", "partial", "wrong_error", "wrong_path", "unreadable",
    "unsafe", "live_file", "provenance", "proposal", "source_access_card", "private_result",
    "other_tool", "raw_query",
])
def test_only_empty_failed_document_lookup_can_precede_explicit_observation(observation, tmp_path, variant):
    from apps.assistant.source_day_lookup import lookup_sql

    state, box, _, recheck = observation
    typed = {
        "relation": "analytics.sales",
        "date_column": "business_date",
        "measure_column": "net_sales_cad",
        "day": "2026-11-01",
    }
    final = state["transcript"][-1]
    if variant != "raw_query":
        final["input"]["day_lookup"] = typed
        final["provenance"]["query"] = lookup_sql(typed)
    relative = "project_context/revenue.md"
    path = tmp_path / relative
    box._resolve_read_path = Mock(return_value=path)
    doc = {"role": "tool", "name": "read_doc", "tool_use_id": "doc", "input": {"path": relative},
           "is_error": True, "result": f"Error: file not found: {relative}"}
    if variant == "successful":
        doc.update(is_error=False, result='<data source="file:project_context/revenue.md">Definition</data>')
    elif variant == "partial":
        doc["result"] += "\nDefinitions were partially read."
    elif variant == "wrong_error":
        doc["result"] = "Error: report source is unavailable."
    elif variant == "wrong_path":
        doc["result"] = "Error: file not found: README.md"
    elif variant == "unreadable":
        box._resolve_read_path.return_value = None
    elif variant == "unsafe":
        doc["input"]["path"] = "project_context/../revenue.md"
        doc["result"] = "Error: file not found: project_context/../revenue.md"
    elif variant == "live_file":
        path.parent.mkdir()
        path.write_text(doc["result"])
    elif variant in {"provenance", "proposal", "source_access_card", "private_result"}:
        doc[variant] = {"id": "not-an-empty-read"}
    elif variant == "other_tool":
        doc["name"] = "run_private_source"
    state["transcript"].insert(-1, doc)
    selected = source_observation.candidate(box, state)
    if variant == "missing":
        assert selected[0]["tool_result_id"] == "read"
        box._resolve_read_path.assert_called_once_with(relative)
        recheck.assert_called_once()
    else:
        assert selected is None
        recheck.assert_not_called()


@pytest.mark.parametrize("change", ["allowed", "report_bound", "partial", "made_up", "disclosure", "effect"])
def test_blocked_registry_receipt_never_hides_content_or_a_policy_change(observation, change):
    from apps.assistant import metric_context

    _, box, _, _ = observation
    box.share_report_source = change == "allowed"
    box.is_report_bound = change == "report_bound"
    box._resolve_read_path = Mock(side_effect=AssertionError("Do not touch disabled files"))
    entry = {"role": "tool", "name": "read_doc", "input": {"path": "metrics.yaml"},
             "is_error": True, "result": metric_context.SHARING_DISABLED}
    if change == "partial":
        entry["result"] += " Contents follow."
    if change == "made_up":
        entry["result"] = "Error: unavailable."
    if change == "disclosure":
        entry["is_error"] = False
    if change == "effect":
        entry["proposal"] = {"id": 8}
    assert not source_observation._empty_doc_read(box, entry)
    box._resolve_read_path.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("blocked_docs", [False, True])
def test_worker_finalizes_typed_lookup_after_missing_document(
        source_context, executor, settings, login, monkeypatch, assistant_config, blocked_docs):
    from apps.assistant.metric_context import SHARING_DISABLED
    from apps.assistant.source_day_lookup import lookup_sql

    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    datasource = grant.datasource
    datasource.type = "vertica"
    datasource.save(update_fields=["type"])
    monkeypatch.setattr(source_queries, "sql_executor", lambda _engine: executor)
    lookup = {
        "relation": "analytics.sales", "date_column": "business_date",
        "measure_column": "net_sales_cad", "day": "2026-11-01",
    }
    native = lookup_sql(lookup)
    executor.execute_query.return_value.update(
        columns=["business_date", "net_sales_cad"], rows=[["2026-11-01", "7618.2600"]], query=native,
    )
    path = "project_context/missing-metric-notes.md"
    calls = []
    if blocked_docs:
        assistant_config.share_report_source = False
        assistant_config.save(update_fields=["share_report_source"])
        executor.describe_source.return_value = {
            "columns": ["table_schema", "table_name", "column_name", "data_type", "ordinal_position"],
            "rows": [["analytics", "sales", "business_date", "date", 1],
                     ["analytics", "sales", "net_sales_cad", "numeric(36,6)", 2]],
            "query": "Source column metadata", "elapsed_ms": 1,
            "executed_at": "2026-11-02T10:00:00+00:00", "truncated": False,
        }

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        if blocked_docs and len(calls) == 1:
            yield response([tool({"path": "context/metrics.yaml"}, name="read_doc", id="outside"),
                            tool({"path": "metrics.yaml"}, name="read_doc", id="disabled"),
                            tool({"source_id": grant.pk, "search": "sales"}, name="describe_source", id="catalog")])
        elif len(calls) == 1:
            yield response([tool({"path": path}, name="read_doc", id="doc")])
        elif len(calls) == 2:
            docs = [entry for entry in messages if entry.get("role") == "tool" and entry["name"] == "read_doc"]
            if blocked_docs:
                assert len(docs) == 2 and all(doc["is_error"] for doc in docs)
                assert "outside the readable part" in docs[0]["result"] and docs[1]["result"] == SHARING_DISABLED
            else:
                assert docs[0]["result"] == f"Error: file not found: {path}"
            yield response([tool({"source_id": grant.pk, "day_lookup": lookup}, name="query_source", id="native")])
        else:
            pytest.fail("The worker should finalize an independently verified typed lookup.")

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    client = login(actor)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    events = frames(client.post(base + "/message", {"message": QUESTION}, content_type="application/json"))
    assert any(event == "source_wait" for event, _ in events)
    for _ in range(2 if blocked_docs else 1):
        assert source_queries.process_next(worker_id="test")
        assert source_continuations.process_next()
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert review["status"] == "accepted" and review["mode"] == "observed"
    assert [ref["tool_result_id"] for ref in review["evidence"]] == ["native"]
    assert len(calls) == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("catalog", [
    "verified", "wrong_relation", "wrong_type", "missing_date", "truncated",
    "cast_date", "cast_timestamp", "cast_wrong_alias", "literal_projection", "range_date", "range_timestamp",
    "display_date", "display_timestamp", "deferred_describe", "deferred_missing_date",
])
def test_worker_finalizes_only_catalog_confirmed_raw_lookup(source_context, executor, settings, login, monkeypatch, catalog):
    from trellum.data.assistant_query import QueryExecutionError

    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    datasource = grant.datasource
    datasource.type = "vertica"
    datasource.save(update_fields=["type"])
    monkeypatch.setattr(source_queries, "sql_executor", lambda _engine: executor)
    sql = ('SELECT "business_date", "gross_revenue_gbp", "transaction_lines" FROM "analytics"."sales" '
           'WHERE "business_date" = \'2026-11-01\' ORDER BY "business_date"')
    bad = ('SELECT "business_date" AS "period_date", SUM("gross_revenue_gbp") AS "gross_revenue_gbp", '
           '"transaction_lines" AS "sales_count" FROM "analytics"."sales" '
           'WHERE "business_date" = CURRENT_DATE GROUP BY "business_date" ORDER BY "business_date"')
    date_column = "business_date"
    if catalog.startswith("cast") or catalog == "literal_projection":
        date_column = "wrong" if catalog == "cast_wrong_alias" else "date"
        projection = ("CAST('2026-11-01' AS DATE)" if catalog == "literal_projection"
                      else 'CAST("business_date" AS DATE)')
        sql = (f'SELECT {projection} AS "date", "gross_revenue_gbp", "transaction_lines" FROM "analytics"."sales" '
               """WHERE CAST("business_date" AS DATE) = '2026-11-01'""")
    if catalog.startswith("range"):
        date_column = "date"
        sql = ("SELECT business_date::DATE AS date, SUM(gross_revenue_gbp) AS gross_revenue_gbp, "
               "SUM(transaction_lines) FROM analytics.sales "
               "WHERE business_date >= '2026-11-01' AND business_date < '2026-11-02' GROUP BY business_date")
    if catalog.startswith("display"):
        date_column = "date_day"
        sql = ('SELECT CAST("business_date" AS VARCHAR(10)) AS "date_day", "gross_revenue_gbp", "transaction_lines" '
               'FROM "analytics"."sales" WHERE "business_date" = CAST(\'2026-11-01\' AS DATE)')
    if catalog.startswith("deferred"):
        sql = ('SELECT "business_date", "gross_revenue_gbp", "transaction_lines" FROM "analytics"."sales" '
               'WHERE "business_date" = CURRENT_DATE')
    eligible = catalog in {"verified", "cast_date", "range_date", "display_date", "deferred_describe"}
    amount = "7618.2600"
    result = {
        "columns": [date_column, "gross_revenue_gbp", "transaction_lines"], "rows": [["2026-11-01", amount, 99]],
        "query": sql, "elapsed_ms": 1, "executed_at": "2026-11-01T12:00:00+00:00", "truncated": False,
    }
    executor.execute_query.side_effect = [
        QueryExecutionError("Invalid grouped query.", confirmed=True),
        QueryExecutionError("Invalid grouped query.", confirmed=True),
        result,
    ]
    table = "other" if catalog == "wrong_relation" else "sales"
    datatype = "varchar(200)" if catalog == "wrong_type" else "numeric(36,6)"
    metadata = [["analytics", table, "gross_revenue_gbp", datatype, 2]]
    if catalog not in {"missing_date", "deferred_missing_date"}:
        metadata.insert(0, ["analytics", table, "business_date", "timestamp" if catalog.endswith("_timestamp") else "date", 1])
    executor.describe_source.return_value = {
        **result,
        "columns": ["table_schema", "table_name", "column_name", "data_type", "ordinal_position"],
        "rows": metadata, "query": "Source column metadata", "truncated": catalog == "truncated",
    }
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            requests = [tool({"source_id": grant.pk, "search": "analytics.sales"}, name="describe_source", id="catalog")]
            if catalog.startswith("deferred"):
                requests.append(tool({"source_id": grant.pk, "search": "business_date"},
                                     name="describe_source", id="extra"))
            yield response(requests)
        elif len(calls) in {2, 3}:
            yield response([tool({"source_id": grant.pk, "sql": bad}, name="query_source", id=f"failed{len(calls)}")])
        elif len(calls) == 4:
            yield response([tool({"source_id": grant.pk, "sql": sql}, name="query_source", id="read")])
        else:
            assert not eligible and len(calls) == 5
            yield response([tool({"mode": "limitation", "text": "The stored definition is unavailable."},
                                 name=answer_review.NAME, id="finish")])

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    client = login(actor)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    events = frames(client.post(base + "/message", {"message": "What is today's gross revenue? No comparison."},
                                content_type="application/json"))
    assert any(event == "source_wait" for event, _ in events)
    for _ in range(4):
        assert source_queries.process_next(worker_id="test")
        assert source_continuations.process_next()
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert review["status"] == "accepted"
    if catalog.startswith("deferred"):
        closure, = [e for e in session.transcript if e.get("tool_use_id") == "extra"]
        assert closure["input"] == {} and closure["result"] == source_observation.source_tools.DEFERRED_RESULT
        assert not closure.get("provenance")
    if eligible:
        assert len(calls) == 4
        assert review["mode"] == "observed"
        assert [ref["tool_result_id"] for ref in review["evidence"]] == ["read"]
        assert review["checks"]["observed_cells"][0] == {"row": 0, "column": date_column}
        answer = session.transcript[-1]["content"][0]["text"].replace(chr(92), "")
        assert "GBP 7,618.26" in answer and "2026-11-01" in answer
        assert "99" not in answer
    else:
        assert len(calls) == 5
        assert review["mode"] == "limitation" and not review["evidence"]


@pytest.mark.parametrize("projection,where,suffix,alias,allowed", [
    ('CAST("business_date" AS VARCHAR(10)) AS "date"',
     """"business_date" = '2026-11-01'""", "", "date", True),
    ('CAST("business_date" AS VARCHAR(10)) AS "date"',
     """CAST("business_date" AS VARCHAR(10)) = '2026-11-01'""", "", "date", False),
    ('CAST("business_date" AS VARCHAR(10)) AS "date"',
     """"business_date" = '2026-11-01'""", "", "unrelated", False),
    ('CAST("other_date" AS VARCHAR(10)) AS "date"',
     """"business_date" = '2026-11-01'""", "", "date", False),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST("business_date" AS DATE) = '2026-11-01'""", "", "date", True),
    ('CAST(CAST("business_date" AS DATE) AS DATE) AS "date"',
     """'2026-11-01' = CAST(CAST("business_date" AS DATE) AS DATE)""",
     'ORDER BY CAST("business_date" AS DATE)', "date", True),
    ('"business_date"', """"business_date" = '2026-11-01'""",
     'GROUP BY CAST("business_date" AS DATE) ORDER BY CAST(CAST("business_date" AS DATE) AS DATE)',
     "business_date", True),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST("other_date" AS DATE) = '2026-11-01'""", "", "date", False),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST("business_date" AS DATE) = CAST("other_date" AS DATE)""", "", "date", False),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST('2026-11-01' AS DATE) = '2026-11-01'""", "", "date", False),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST(CAST("business_date" AS TIMESTAMP) AS DATE) = '2026-11-01'""", "", "date", False),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST("business_date" AS DATE FORMAT 'YYYY-MM-DD') = '2026-11-01'""", "", "date", False),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST(DATE_TRUNC('day', "business_date") AS DATE) = '2026-11-01'""", "", "date", False),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST("business_date" AS DATE) = '2026-11-02'""", "", "date", False),
    ('CAST("business_date" AS DATE) AS "date"',
     """CAST("business_date" AS DATE) = '2026-11-01'""", 'ORDER BY CAST("other_date" AS DATE)', "date", False),
])
def test_native_date_cast_normalization_preserves_exact_scope(projection, where, suffix, alias, allowed):
    prov = observation_state()["transcript"][-1]["provenance"]
    prov.update(
        query=f'SELECT {projection}, SUM("net_sales_cad") AS "net_sales_cad" FROM analytics.sales WHERE {where} {suffix}',
        columns=[alias, "net_sales_cad"],
    )
    observed = source_observation._simple_read(prov, "What were net sales for 2026-11-01?")
    if allowed:
        assert observed["day_column"] == "business_date"
        assert observed["requires_native_date"] is True
        assert observed["date_cell"] == alias
    else:
        assert observed is None


@pytest.mark.parametrize("bounds", [
    "business_date >= '2026-11-01' AND business_date <= '2026-11-02'",
    "business_date >= '2026-11-01' AND business_date < '2026-11-03'",
    "business_date >= '2026-11-01' AND other_date < '2026-11-02'",
    "business_date >= '2026-11-01' OR business_date < '2026-11-02'",
    "business_date >= '2026-11-01' AND business_date < '2026-11-02' AND country = 'CA'",
])
def test_range_rejects_nonmatching_predicates(bounds):
    prov = observation_state()["transcript"][-1]["provenance"]
    prov["query"] = SQL.replace("business_date = DATE '2026-11-01'", bounds)
    assert source_observation._simple_read(prov, "Net sales for 2026-11-01?") is None
