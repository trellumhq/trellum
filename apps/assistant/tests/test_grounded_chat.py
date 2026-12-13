"""Private pilot through the same provider/tool loop that serves portal chat."""
from dataclasses import replace

import pytest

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


def _failed_metric_then_report():
    class Queries(journey.Box):
        @property
        def schemas(self):
            return [*super().schemas, {"name": "query_metric", "description": "synthetic metric read",
                                      "input_schema": {"type": "object"}}]

        def execute(self, name, args):
            if name == "query_metric":
                self.provenance = None
                return '{"status":"unsupported"}'
            return super().execute(name, args)

    args = {"slug": "player-overview", "dataset_id": "main", "date_column": "event_date",
            "date_from": "2026-11-04", "date_to": "2026-12-04", "metrics": [{"column": "total_revenue"}]}
    prov = journey.evidence("report_query", **answer_review.query_context("query_report_data", args),
                            columns=["total_revenue"], rows=[[525877.0]])
    reads = [[response([tool({"slug": "player-overview", "dataset_id": "main"}, name="query_metric", id="failed")])],
             [response([tool(args, name="query_report_data", id="succeeded")])]]
    return Queries(prov), reads


def test_uncoached_revenue_scalar_survives_prose_and_malformed_table_serialization(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    toolbox, reads = _failed_metric_then_report()
    private = "PRIVATE_MODEL_VALUE 888999"
    replies = [*reads, [response([{"type": "text", "text": private}])],
               journey.submit_response({"mode": "table", "text": private, "table": {"rows": [[888999]]}})]
    events, state, calls, _ = journey.run(monkeypatch, replies, box=toolbox, message="how is the revenue")
    assert len(calls) == 4
    assert [e["name"] for e in events if e["type"] == "tool_use"] == ["query_metric", "query_report_data"]
    text = journey.rendered(events)
    assert r"525877\.0" in text and r"2026\-11\-04" in text and r"2026\-12\-04" in text
    assert "does not show change over time" in text and private not in text and "888999" not in text
    assert state["_answer_review"]["mode"] == "table" and state["_answer_review"]["attempts"] == 1
    assert state["_answer_review"]["evidence"][0]["tool_result_id"] == "succeeded"
    schema = next(s for s in calls[-1][2] if s["name"] == "submit_answer")
    assert '{"mode":"table"}' in schema["description"]
    assert "tool_result_id" not in schema["input_schema"]["properties"]


def test_repeated_prose_after_single_aggregate_can_show_only_the_scoped_observation(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    toolbox, reads = _failed_metric_then_report()
    prose = [response([{"type": "text", "text": "PRIVATE_MODEL_VALUE"}])]
    events, state, calls, _ = journey.run(monkeypatch, [*reads, prose, prose], box=toolbox, message="how is the revenue")
    assert len(calls) == 4 and state["_answer_review"]["mode"] == "table"
    assert r"525877\.0" in journey.rendered(events) and "PRIVATE_MODEL_VALUE" not in journey.rendered(events)


def test_current_table_refuses_a_second_successful_query_or_stale_result():
    toolbox, _ = _failed_metric_then_report()
    entry = dict(toolbox.entry, input={"slug": "player-overview", "dataset_id": "main", "date_column": "event_date",
                                      "date_from": "2026-11-04", "date_to": "2026-12-04",
                                      "metrics": [{"column": "total_revenue"}]})
    state = journey.state_for(entry)
    assert answer_review.current_report_table(state) is not None
    state["transcript"].append(dict(entry, tool_use_id="second result"))
    assert answer_review.current_report_table(state) is None
    state["transcript"].append({"role": "user", "content": "What about cancellations?"})
    answer_review.start(state)
    assert answer_review.current_report_table(state) is None


def test_observed_default_does_not_override_explicit_disagreeing_scope(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    toolbox, reads = _failed_metric_then_report()
    mismatch = journey.submit_response({"mode": "table", "context": {"date_range": None}})
    events, state, calls, _ = journey.run(monkeypatch, [*reads, mismatch, mismatch], box=toolbox)
    assert len(calls) == 4 and state["_answer_review"]["status"] == "limited"
    assert "525877" not in journey.rendered(events)

def test_scalar_prose_fallback_excludes_incomplete_or_unrelated_work():
    toolbox, _ = _failed_metric_then_report()
    entry = dict(toolbox.entry, input={"slug": "player-overview", "dataset_id": "main", "date_column": "event_date",
                                      "date_from": "2026-11-04", "date_to": "2026-12-04",
                                      "metrics": [{"column": "total_revenue"}]})
    state = journey.state_for(entry)
    assert answer_review.current_report_table(state, scalar_only=True)
    prov = state["transcript"][-1]["provenance"]
    prov["truncated"] = True
    assert answer_review.current_report_table(state, scalar_only=True) is None
    prov["truncated"] = False
    state["transcript"].append({"role": "tool", "name": "create_private_source", "tool_use_id": "action"})
    assert answer_review.current_report_table(state, scalar_only=True) is None


def test_explicit_report_boolean_delivers_aggregate_in_one_call(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    args = {"slug": "monetization", "dataset_id": "rev", "metrics": [{"column": "total_revenue", "agg": "sum"}]}
    prov = journey.evidence("report_query", **answer_review.query_context("query_report_data", args),
                            columns=["total_revenue"], rows=[[525877.0]])
    toolbox = journey.Box(prov)
    toolbox.workspace_source_first = False
    events, state, calls, _ = journey.run(monkeypatch, [[response([
        tool(dict(args, present=True), name="query_report_data")])]], box=toolbox)
    assert len(calls) == 1
    offered = next(s for s in calls[0][2] if s["name"] == "query_report_data")["input_schema"]
    assert offered["properties"]["present"]["type"] == "boolean" and "present" in offered["required"]
    assert state["_answer_review"]["mode"] == "table" and r"525877\.0" in journey.rendered(events)


def test_explicit_report_boolean_false_is_exploration(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    toolbox = box()
    toolbox.workspace_source_first = False
    read = query()
    read["input"]["present"] = False
    events, state, calls, _ = journey.run(monkeypatch, [[response([read])],
        journey.submit_response({"mode": "limitation", "text": "The requested breakdown is unavailable."})], box=toolbox)
    assert len(calls) == 2 and state["_answer_review"]["mode"] == "limitation"
    assert "42" not in journey.rendered(events)


def test_report_presentation_never_discards_model_scope_or_malformed_columns():
    import pytest
    from apps.assistant import grounded_chat
    from apps.assistant.transport import TransportError

    for presentation in ["false", None, {"columns": None}, {"columns": ["value"], "context": {"filters": {}}}]:
        read = query()
        read["input"]["present"] = presentation
        with pytest.raises(TransportError):
            grounded_chat.validation_response(response([read]), [])


def test_explicit_report_direct_boolean_must_match_executed_filters(settings, monkeypatch):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))
    toolbox = box()
    toolbox.workspace_source_first = False
    read = query()
    read["input"].update(present=True, filters={"country": "NL"})
    events, state, calls, _ = journey.run(monkeypatch, [[response([read])],
        journey.submit_response({"mode": "limitation", "text": "The filter was unavailable."})], box=toolbox)
    assert len(calls) == 2 and state["_answer_review"]["mode"] == "limitation"
    assert "42" not in journey.rendered(events)


def test_interpretive_and_multi_source_questions_keep_raw_reads_intermediate():
    from apps.assistant import grounded_chat

    def requirements(text):
        return grounded_chat.response_requirements({"transcript": [{"role":"user", "content":text}],
            "_answer_review":{"start":0}}, [("postgres","order_book"), ("file","plan_records"),
                                           ("vertica", "retail_warehouse")])

    for legacy in (None, {}, {"transcript": [], "_answer_review": {"start": 2}},
                   {"transcript": [None], "_answer_review": {"start": "0"}}):
        assert grounded_chat.response_requirements(legacy) == (True, False, False)
    assert requirements("How is the revenuue ?") == (True, False, False)
    assert requirements("What are sales in the spreadsheet?") == (True, False, False)
    assert requirements("Show me revenue by channel.") == (True, False, False)
    assert requirements("Show daily revenue as a table.") == (False, False, False)
    assert requirements("Show a reviewed table of gross and net revenue by business_date for "
                        "2026-12-06 through 2026-12-12 from retail_warehouse. Include only dates in that range "
                        "and currency GBP.") == (False, False, False)
    assert requirements("Show a compact table and write a briefing.") == (True, False, False)
    assert requirements("Show a daily table and recommend next steps.") == (True, False, False)
    assert requirements("Do not show a reviewed table.") == (True, False, False)
    assert requirements("Show a reviewed table and explain the gap.") == (True, False, True)
    assert requirements("Return the raw query results.") == (False, False, False)
    assert requirements("Return the raw rows.") == (False, False, False)
    assert requirements("Create a saved report showing revenue as a table.") == (True, False, False)
    assert requirements("Compare order_book against plan records.") == (True, True, False)
    assert requirements("Show a reviewed table from retail_warehouse and plan records.") == (False, True, False)
    assert requirements("Show a compact table from Vertica and a spreadsheet.") == (False, True, False)
    assert requirements("Compare the warehouse with the target sheet.") == (True, True, False)
    assert requirements("What would sales be if Online were flat? Tell me what it assumes.") == (True, False, True)
    assert requirements("What data would test the cause using our order book and target sheet?") == (True, True, True)
    assert requirements("Show a table and explain why it changed.") == (True, False, True)
    assert requirements("Show a table and give me a short summary.") == (True, False, False)
    assert requirements("Give me a table-free overview, no tables please.") == (True, False, False)
    assert requirements("Don't show a table, give me revenue as a summary.") == (True, False, False)
    state = {"_answer_review":{"start":0}, "transcript":[{"role":"tool","name":"compare_source_periods","provenance":{"status":"answered"}}]}
    assert grounded_chat.submission_issue(state, "table", True, True, True)
    assert grounded_chat.submission_issue(state, "reconcile", True, True, False) == grounded_chat.NARRATIVE
    assert grounded_chat.submission_issue(state, "analysis", True, True, True) == grounded_chat.BOTH_SOURCES
    state["transcript"].append({"role":"tool","name":"read_tabular_source","provenance":{"status":"answered"}})
    assert grounded_chat.submission_issue(state, "analysis", True, True, True) is None


@pytest.mark.parametrize("repair_mode", ["analysis", "table"])
def test_region_correction_after_country_reuses_evidence_only_in_analysis(settings, monkeypatch, repair_mode):
    from apps.assistant.source_tools import SOURCE_SCHEMAS

    settings.TRELLUM_GROUNDED_CHAT_ORGS = ["88"]
    monkeypatch.setattr(journey, "CONFIG", replace(journey.CONFIG, org_id="88"))

    class Workspace(journey.Box):
        workspace_source_first = True
        schemas = [schema for schema in SOURCE_SCHEMAS if schema["name"] == "query_source"]

    day = "2026-11-27"
    columns = ["Order date", "Region", "Net sales (USD)", "Daily total (USD)", "Rows with missing sales or region"]
    regional = [("East", "2190.25"), ("West", "1770.26"), ("North", "1680.75"), ("South", "1510.84")]
    sql = (
        "SELECT order_date, region, SUM(net_sales_usd), SUM(SUM(net_sales_usd)) OVER (), "
        "COUNT(*) FILTER (WHERE net_sales_usd IS NULL OR region IS NULL) "
        "FROM analytics.sales WHERE order_date = '2026-11-27' GROUP BY order_date, region"
    )
    prior = journey.evidence(query=sql, columns=columns,
                             rows=[[day, region, amount, "7152.10", 0] for region, amount in regional])
    prior["input"] = {"source_id": prior["provenance"]["source_id"], "sql": prior["provenance"]["query"]}
    state = {"transcript": [
        {"role": "user", "content": "Show net sales by region for the selected date."},
        prior,
        {"role": "user", "content": "What about by country?"},
        {"role": "assistant", "content": "Country is unavailable in this source."},
    ]}
    scope = {"date_range": {"column": "order_date", "from": day, "to": day},
             "group_by": ["region"], "currency": "USD", "timezone": "UTC"}
    table = {"mode": "table", "tool_result_id": prior["tool_use_id"], "columns": columns[:3]}
    draft = {**table, "context": scope, "text": "Draft caption for the regional split."}

    if repair_mode == "analysis":
        repair = journey.submission(prior)
        identity = repair["checks"]["reconciliation"]["evidence"][0]
        repair["claims"] = [
            {**identity, "id": claim, "row": row, "column": column, "scope": "cell"}
            for row, (region, _) in enumerate(regional)
            for claim, column in ((region + "Label", columns[1]), (region, columns[2]))
        ] + [
            {**identity, "id": "day", "row": 0, "column": columns[0], "scope": "cell"},
            {**identity, "id": "total", "row": 0, "column": columns[3], "scope": "cell"},
        ]
        lines = ["Net sales by region for {{day}} (USD)", *[
            "{{" + region + "Label}}: {{" + region + "}}" for region, _ in regional
        ], "Daily total: {{total}}"]
        repair["text"] = "\n".join(lines)
        repair["interpretation"]["question"] = "Read the previously returned sales observations grouped by region for the selected day."
    else:
        repair = {**table, "context": {**scope, "dataset": "analytics.sales", "filters": {},
                                      "aggregate": [{"column": "net_sales_usd", "agg": "sum"}]}}

    replies = [journey.submit_response(draft, id="first"), journey.submit_response(repair, id="correction")]
    events, state, calls, _ = journey.run(monkeypatch, replies, state=state, box=Workspace(prior),
                                         message="I mean the region. Show a table.")
    assert len(calls) == 2 and not any(e["type"] == "tool_use" for e in events)
    initial = next(schema for schema in calls[0][2] if schema["name"] == "submit_answer")
    offered, = calls[1][2]
    for schema in (initial, offered):
        properties = schema["input_schema"]["properties"]
        assert "analysis" in properties["mode"]["enum"] and "table" not in properties["mode"]["enum"]
        assert {"context", "columns", "tool_result_id", "chart"}.isdisjoint(properties)
    feedback = state["_answer_review"]["rejections"][0]
    assert "Remove unsupported table fields: text." in feedback
    assert "Table mode requires a query from this question." in feedback
    assert answer_review.digest(prior["provenance"]) in calls[1][1][-1]["text"]
    assert "Draft caption" not in journey.rendered(events)
    if repair_mode == "analysis":
        assert state["_answer_review"]["status"] == "accepted"
        assert state["_answer_review"]["mode"] == "analysis"
        assert state["_answer_review"]["evidence"] == [identity]
        rendered = journey.rendered(events)
        assert all(region in rendered for region, _ in regional)
        assert all(value in rendered for value in (r"2,190\.25", r"1,770\.26", r"1,680\.75", r"1,510\.84", r"7,152\.10"))
    else:
        assert state["_answer_review"]["status"] == "limited"
        assert journey.rendered(events) == answer_review.LIMITATION
        assert "narrow" not in journey.rendered(events)
