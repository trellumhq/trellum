"""The day lookup uses normal durable SQL authorization and cardinality evidence."""
import json

import pytest
from django.core.exceptions import PermissionDenied

from apps.assistant import answer_review, llm, source_continuations, source_observation, source_queries, source_tools
from apps.assistant.models import SourceQuery
from apps.assistant.source_day_lookup import catalog_lookup, lookup_sql
from apps.assistant.tests.test_message_sse import frames
from apps.assistant.tests.test_provider_runtime import response, tool
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.tests.test_source_tools import toolbox, vertica_context  # noqa: F401


LOOKUP = {
    "relation": "analytics.sales",
    "date_column": "business_date",
    "measure_column": "net_sales_cad",
    "day": "2026-11-01",
}
QUESTION = "What were net sales for 2026-11-01?"
ROUNDED_SQL = ("SELECT ROUND(net_sales_cad, 2), business_date FROM analytics.sales "
               "WHERE business_date = DATE '2026-11-01' LIMIT 1")


def catalog():
    return {
        "columns": ["table_schema", "table_name", "column_name", "data_type", "ordinal_position"],
        "rows": [["analytics", "sales", "business_date", "date", 1],
                 ["analytics", "sales", "net_sales_cad", "numeric(36,6)", 2],
                 ["analytics", "sales", "gross_sales_cad", "numeric(36,6)", 3]],
        "executed_at": "2026-11-03T02:01:00+00:00", "truncated": False, "preview_truncated": False,
    }


@pytest.mark.parametrize("prompt,expected", [
    (QUESTION, LOOKUP),
    ("Today's net sales, with no comparison.", {**LOOKUP, "day": "today"}),
    ("What is today's gross sales from my_store? No comparison, please.",
     {**LOOKUP, "day": "today", "measure_column": "gross_sales_cad"}),
    ("What were yesterday's net sales?", {**LOOKUP, "day": "2026-11-02"}),
    ("What were today's net sales in USD?", None),
    ("What were today's net sales for Canada?", None),
    ("What were today's sales?", None),
    ("Compare today's net sales and gross sales", None),
    ("What were net sales for 2026-10-31 and 2026-11-01?", None),
    ("Why did net sales change today?", None),
])
def test_catalog_suggests_only_the_requested_native_measure(prompt, expected):
    state = {"transcript": [{"role": "user", "content": prompt}]}
    answer_review.start(state)
    assert catalog_lookup(catalog(), state, "my_store") == expected


@pytest.mark.parametrize("variant", [
    "truncated", "preview_truncated", "ambiguous_date", "multiple_units", "wrong_type", "other_table",
    "unsafe", "no_time", "missing_day", "extra_metric_qualifier",
])
def test_catalog_never_invents_an_exact_lookup(variant):
    state = {"transcript": [{"role": "user", "content": QUESTION}]}
    answer_review.start(state)
    result = catalog()
    rows = result["rows"]
    if variant in {"truncated", "preview_truncated"}:
        result[variant] = True
    elif variant == "ambiguous_date":
        rows.append(["analytics", "sales", "posted_on", "date", 4])
    elif variant == "multiple_units":
        rows.append(["analytics", "sales", "net_sales_usd", "float", 4])
    elif variant == "wrong_type":
        rows[1][3] = "varchar"
    elif variant == "other_table":
        rows[0][1] = "different"
    elif variant == "unsafe":
        rows[0][2] = "invoice date"
    elif variant == "no_time":
        result.pop("executed_at")
    elif variant == "missing_day":
        rows.pop(0)
    else:
        rows[1][2] = "projected_net_sales_cad"
    assert catalog_lookup(result, state, "warehouse") is None


@pytest.mark.parametrize("second_date", [False, True])
def test_catalog_does_not_confuse_all_time_and_daily_measures(second_date):
    state = {"transcript": [{"role": "user", "content": QUESTION}]}
    answer_review.start(state)
    result = catalog()
    result["rows"].append(["analytics", "rollup", "net_sales_cad", "numeric(36,6)", 1])
    if second_date:
        result["rows"].append(["analytics", "rollup", "posted_on", "date", 2])
    assert catalog_lookup(result, state, "warehouse") == (None if second_date else LOOKUP)


@pytest.mark.django_db
def test_catalog_recommends_without_dispatching_a_second_read(vertica_context, executor):
    box = toolbox(vertica_context)
    grant = vertica_context[3]
    box.session.transcript.append({"role": "user", "content": QUESTION})
    answer_review.start(box.session.state)
    box.source_call_id = "catalog"
    args = {"source_id": grant.pk, "search": "analytics.sales"}
    request = json.loads(source_tools.execute(box, "describe_source", args))
    raw = catalog()
    raw.pop("preview_truncated")  # The portal adds this only after validating the worker result.
    raw["rows"].append(["analytics", "rollup", "net_sales_cad", "numeric(36,6)", 1])
    executor.describe_source.return_value.update(raw, query="Source column metadata")
    assert source_queries.process_next(worker_id="test")
    box.session.state["_source_pending"] = {"id": request["id"], "tool_use_id": "catalog"}
    box.session.transcript.append({"role": "tool", "tool_use_id": "catalog", "result": "pending"})
    assert source_tools.resume(box.session, actor=box.actor, studio=box.studio, query_id=request["id"])
    frame = box.session.transcript[-1]["result"]
    payload = json.loads(frame.removeprefix('<data source="source-query">').removesuffix("</data>"))
    assert payload["state"] == "succeeded"
    assert payload["suggested_query_source"] == {"source_id": grant.pk, "day_lookup": LOOKUP}
    assert SourceQuery.objects.filter(session=box.session).count() == 1
    executor.execute_query.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"relation": "sales"}, {"relation": "analytics.sales; --"},
    {"date_column": "business_date OR true"}, {"measure_column": "analytics.sales"},
    {"measure_column": "BUSINESS_DATE"}, {"day": "2026-02-29"},
    {"day": "2026-11-01' OR '1'='1"}, {"day": 20261101}, {"extra": "value"},
])
def test_lookup_sql_rejects_unsafe_specs(changes):
    with pytest.raises(ValueError):
        lookup_sql({**LOOKUP, **changes})


@pytest.mark.parametrize("day", ["today", "2026-12-12"])
def test_unfiltered_sum_is_not_a_daily_result(day):
    from apps.assistant.source_day_lookup import correction

    question = f"What was gross revenue on {day} from retail_warehouse?"
    state = {"transcript": [{"role": "user", "content": question}]}
    answer_review.start(state)
    sql = "SELECT CURRENT_DATE AS day, SUM(gross_revenue_gbp) AS amount FROM commerce.daily_sales"
    assert "unfiltered SUM" in correction(sql, state, "retail_warehouse")
    constant = ('SELECT CAST(CURRENT_DATE AS DATE) AS "report_date", '
                'SUM("gross_revenue_gbp") AS "today_gross_revenue_gbp" FROM "commerce"."daily_sales" '
                'WHERE CAST(CURRENT_DATE AS DATE) = CURRENT_DATE GROUP BY 1')
    assert "unfiltered SUM" in correction(constant, state, "retail_warehouse")
    assert correction(sql + " WHERE business_date = CURRENT_DATE", state, "retail_warehouse") is None
    assert correction(sql.replace("gross", "net"), state, "retail_warehouse") is None
    assert correction(sql + " GROUP BY business_date", state, "retail_warehouse") is None
    state["transcript"][0]["content"] = "Compare gross revenue today with yesterday"
    assert correction(sql, state, "retail_warehouse") is None


def test_rounded_numeric_cast_suggests_unmodified_column():
    from apps.assistant.source_day_lookup import correction

    state = {"transcript": [{"role": "user", "content": QUESTION}]}
    answer_review.start(state)
    sql = ("SELECT business_date AS report_date, ROUND(net_sales_cad::numeric, 2) AS net_sales_cad "
           "FROM analytics.sales WHERE business_date = '2026-11-01'")
    assert json.dumps(LOOKUP) in correction(sql, state, "warehouse")
    assert correction(sql.replace("::numeric", " * 2"), state, "warehouse") is None


def test_rounded_sum_correction_preserves_aggregation_and_date():
    from apps.assistant.source_day_lookup import correction

    state = {"transcript": [{"role": "user", "content": QUESTION}]}
    answer_review.start(state)
    sql = ('SELECT "business_date" AS "reporting_date", ROUND(SUM("net_sales_cad"), 2) AS "total_net_sales_cad" '
           'FROM "analytics"."sales" WHERE "business_date" = \'2026-11-01\' GROUP BY "business_date"')
    hint = correction(sql, state, "warehouse")
    assert "same source_id, date filter and SUM" in hint and "day_lookup" not in hint
    assert correction(sql.replace("net_sales", "gross_sales"), state, "warehouse") is None
    assert correction(sql + ", region", state, "warehouse") is None


def test_lookup_sql_keeps_native_columns_and_checks_two_rows():
    sql = lookup_sql(LOOKUP)
    assert sql == ('SELECT "business_date", "net_sales_cad" FROM "analytics"."sales" '
                   "WHERE \"business_date\" = DATE '2026-11-01' LIMIT 2")
    assert lookup_sql({**LOOKUP, "day": "today"}).endswith("= CURRENT_DATE LIMIT 2")


def test_structured_observation_accepts_exact_catalog_date_name_and_binds_generated_sql():
    spec = {**LOOKUP, "date_column": "invoiced_on"}
    prov = {
        "query": lookup_sql(spec), "columns": ["invoiced_on", "net_sales_cad"],
        "rows": [["2026-11-01", "7618.2641"]], "source_name": "warehouse",
        "executed_at": "2026-11-02T00:00:00+00:00",
    }
    assert source_observation._simple_read(prov, QUESTION) is None
    assert source_observation._simple_read(prov, QUESTION, spec)["date_cell"] == "invoiced_on"
    assert source_observation._simple_read(prov, QUESTION, {**spec, "relation": "analytics.other"}) is None


@pytest.mark.django_db
def test_lookup_rejects_other_engine_and_mixed_tool_input(source_context, vertica_context, executor):
    # The fixture shares this source object. Check mixed arguments while it is Vertica.
    ctx = vertica_context
    grant = ctx[3]
    args = {"source_id": grant.pk, "day_lookup": LOOKUP}
    assert "either day_lookup or sql" in source_tools.execute(toolbox(ctx), "query_source", {**args, "sql": ""})
    grant.datasource.type = "postgres"
    grant.datasource.save(update_fields=["type"])
    assert "authorized Vertica source" in source_tools.execute(toolbox(source_context), "query_source", args)
    assert not SourceQuery.objects.exists()
    executor.execute_query.assert_not_called()


@pytest.mark.django_db
def test_lookup_worker_rechecks_revoked_grant(vertica_context, executor):
    studio, actor, session, grant = vertica_context
    args = {"source_id": grant.pk, "day_lookup": LOOKUP}
    initial = json.loads(source_tools.execute(toolbox(vertica_context), "query_source", args))
    job = SourceQuery.objects.get(pk=initial["id"])
    assert job.sql == lookup_sql(LOOKUP)
    grant.users.clear()
    assert source_queries.process_next(worker_id="test")
    job.refresh_from_db()
    assert job.state == SourceQuery.FAILED and not job.result
    executor.execute_query.assert_not_called()
    with pytest.raises(PermissionDenied):
        source_queries.public_result(job, actor=actor, studio=studio, session=session)


@pytest.mark.parametrize(
    "rows",
    [[], [["2026-11-01", "7618.2641"]], [["2026-11-01", "7618.2641"], ["2026-11-01", "81"]]],
    ids=["empty", "exact", "ambiguous"],
)
@pytest.mark.django_db(transaction=True)
def test_lookup_corrects_raw_display_sql_and_requires_one_complete_row(vertica_context, executor, login, monkeypatch, rows):
    studio, actor, session, grant = vertica_context
    native = lookup_sql(LOOKUP)
    executor.execute_query.return_value.update(columns=["business_date", "net_sales_cad"], rows=rows, query=native)
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            yield response([tool({"source_id": grant.pk, "sql": ROUNDED_SQL}, name="query_source", id="rounded")])
        elif len(calls) == 2:
            correction = next(entry for entry in messages if entry.get("tool_use_id") == "rounded")
            assert "Rounding or LIMIT 1" in correction["result"] and "day_lookup" in correction["result"]
            yield response([tool({"source_id": grant.pk, "day_lookup": LOOKUP}, name="query_source", id="native")])
        else:
            assert len(calls) == 3
            schema = next(item for item in schemas if item["name"] == answer_review.NAME)
            modes = schema["input_schema"]["properties"]["mode"]["enum"]
            assert len(rows) != 1 and "observed" not in modes
            yield response([tool({"mode": "limitation", "text": "The source did not return a unique value."},
                                 name=answer_review.NAME, id="finish")])

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    client = login(actor)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    events = frames(client.post(base + "/message", {"message": QUESTION}, content_type="application/json"))
    pending = next(payload for kind, payload in events if kind == "source_wait")
    assert SourceQuery.objects.filter(session=session).count() == 1
    assert SourceQuery.objects.get(pk=pending["id"]).sql == native
    assert source_queries.process_next(worker_id="test")
    assert source_continuations.process_next()
    session.refresh_from_db()
    executor.execute_query.assert_called_once()
    assert executor.execute_query.call_args.args[1] == native
    review = session.state["_answer_review"]
    assert review["status"] == "accepted"
    if len(rows) == 1:
        assert review["mode"] == "observed"
        assert review["evidence"][0]["tool_result_id"] == "native"
        assert "7,618.2641" in session.transcript[-1]["content"][0]["text"].replace("\\", "")
        assert len(calls) == 2  # The worker result is the final answer.
    else:
        assert review["mode"] == "limitation" and not review["evidence"]


@pytest.mark.django_db(transaction=True)
def test_final_typed_lookup_after_probe_cites_only_its_receipt(vertica_context, executor, login, monkeypatch):
    studio, actor, session, grant = vertica_context
    native = lookup_sql(LOOKUP)
    probe = "SELECT * FROM analytics.sales LIMIT 5"
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            yield response([tool({"source_id": grant.pk, "search": "net sales"}, name="describe_source", id="catalog")])
        elif len(calls) == 2:
            yield response([tool({"source_id": grant.pk, "sql": probe}, name="query_source", id="probe")])
        elif len(calls) == 3:
            probe_entry = next(entry for entry in messages if entry.get("tool_use_id") == "probe")
            assert "99999" in probe_entry["result"]
            yield response([tool({"source_id": grant.pk, "day_lookup": LOOKUP}, name="query_source", id="native")])
        else:
            pytest.fail("A final typed lookup should deliver its checked answer without another model call.")

    def sql_result(info, sql, relations, **kwargs):
        rows = [["2026-11-02", "99999"]] if sql == probe else [["2026-11-01", "7618.2641"]]
        return {
            "columns": ["business_date", "net_sales_cad"], "rows": rows, "query": sql,
            "elapsed_ms": 1, "executed_at": "2026-11-01T12:00:00+00:00", "truncated": False,
        }

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    executor.execute_query.side_effect = sql_result
    client = login(actor)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    events = frames(client.post(base + "/message", {"message": QUESTION}, content_type="application/json"))
    assert any(event == "source_wait" for event, _ in events)
    for _ in range(3):
        assert source_queries.process_next(worker_id="test")
        assert source_continuations.process_next()

    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert review["status"] == "accepted" and review["mode"] == "observed"
    assert [ref["tool_result_id"] for ref in review["evidence"]] == ["native"]
    assert [call.args[1] for call in executor.execute_query.call_args_list] == [probe, native]
    assert len(calls) == 3
    executor.describe_source.assert_called_once()
    answer = session.transcript[-1]["content"][0]["text"].replace('\\', "")
    assert "CAD 7,618.2641" in answer and "2026-11-01" in answer
    assert "99,999" not in answer and "99999" not in answer and "2026-11-02" not in answer


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("variant", ["other_days", "same_value", "conflict", "timestamp", "no_measure", "wrong_type"])
def test_dated_sql_after_failed_guesses_and_a_schema_sample(vertica_context, executor, login, monkeypatch, variant):
    from trellum.data.assistant_query import QueryExecutionError

    studio, actor, session, grant = vertica_context
    source = grant.datasource
    source.name = "retail_warehouse"
    source.save(update_fields=["name"])
    sample = 'SELECT * FROM "analytics"."sales" LIMIT 5'
    lookup = ("SELECT business_date, gross_revenue_gbp FROM analytics.sales "
              "WHERE business_date = '2026-12-12' ORDER BY business_date")
    columns = ["business_date", "gross_revenue_gbp"]
    result = {"columns": columns, "rows": [["2026-12-12", "99618.200000"]], "query": lookup,
              "elapsed_ms": 1, "executed_at": "2026-12-12T12:00:00+00:00", "truncated": False}
    metadata = [["analytics", "sales", "gross_revenue_gbp", "numeric(36,6)", 2],
                ["analytics", "all_days", "gross_revenue_gbp", "numeric(36,6)", 2]]
    if variant == "timestamp":
        metadata.append(["analytics", "sales", "business_date", "timestamp", 1])
    elif variant == "no_measure":
        metadata.pop(0)
    elif variant == "wrong_type":
        metadata[0][3] = "varchar(80)"
    executor.describe_source.return_value = {**result, "columns": catalog()["columns"],
                                             "rows": metadata, "query": "Source column metadata"}
    rows = [[f"2026-12-{day:02}", "77777", 123] for day in range(6, 11)]
    if variant in {"conflict", "same_value"}:
        rows[-1] = ["2026-12-12", "99618.20" if variant == "same_value" else "0", 11]
    executor.execute_query.side_effect = [
        QueryExecutionError("Unknown date column.", confirmed=True),
        QueryExecutionError("Unknown date column.", confirmed=True),
        {**result, "query": sample, "columns": [*columns, "transaction_lines"], "rows": rows}, result,
    ]
    steps = [
        ("describe_source", "columns", {"search": "revenue"}),
        ("query_source", "guess", {"sql": "SELECT sale_date, gross_revenue_gbp FROM analytics.sales"}),
        ("query_source", "retry", {"sql": "SELECT sales_date, gross_revenue_gbp FROM analytics.sales"}),
        ("query_source", "sample", {"sql": sample}),
        ("query_source", "lookup", {"sql": lookup}),
    ]
    accepted = variant in {"other_days", "same_value"}
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(True)
        if len(calls) <= len(steps):
            name, key, args = steps[len(calls) - 1]
            yield response([tool({"source_id": grant.pk, **args}, name=name, id=key)])
        else:
            assert not accepted and len(calls) == len(steps) + 1
            yield response([tool({"mode": "limitation", "text": "The stored definition is unavailable."},
                                 name=answer_review.NAME, id="finish")])

    monkeypatch.setattr(llm, "_adapter", lambda _name: provider)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    prompt = "What was gross revenue on 2026-12-12 from retail_warehouse?"
    events = frames(login(actor).post(url, {"message": prompt}, content_type="application/json"))
    assert any(event == "source_wait" for event, _ in events)
    for _ in steps:
        assert source_queries.process_next(worker_id="test")
        assert source_continuations.process_next()
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert review["status"] == "accepted"
    if not accepted:
        assert review["mode"] == "limitation" and not review["evidence"]
        return
    assert len(calls) == len(steps) and not review["rejections"] and review["mode"] == "observed"
    assert [ref["tool_result_id"] for ref in review["evidence"]] == ["lookup"]
    assert review["checks"]["observed_cells"] == [{"row": 0, "column": name} for name in columns]
    text = session.transcript[-1]["content"][0]["text"].replace("\\", "")
    assert "GBP 99,618.20" in text and "2026-12-12" in text and "77,777" not in text
