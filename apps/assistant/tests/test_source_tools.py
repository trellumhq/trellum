"""The model pauses for durable reads and resumes with scoped evidence."""
import json

import pytest
from django.core.exceptions import PermissionDenied

from apps.assistant import answer_review, source_tools, source_queries
from apps.assistant.models import SourceQuery
from apps.assistant.tools import AssistantToolbox
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.tests.test_message_sse import (  # noqa: F401
    fake_llm, FakeResponse, ToolUseBlock, TextBlock, frames,
)

pytestmark = pytest.mark.django_db(transaction=True)


def toolbox(ctx):
    studio, user, session, _ = ctx
    return AssistantToolbox(studio, actor=user, session=session, role="org_admin")


def test_discovery_pins_history_and_revocation(source_context):
    box = toolbox(source_context)
    payload = json.loads(source_tools.execute(box, "list_data_sources", {}))
    assert payload["sources"][0]["source_id"] == source_context[3].pk
    source_tools.check_history(box.session, actor=box.actor, studio=box.studio)
    source_context[3].users.clear()
    with pytest.raises(PermissionDenied):
        source_tools.check_history(box.session, actor=box.actor, studio=box.studio)


def test_jobs_resume_with_actual_evidence_without_new_user_message(source_context, executor):
    box = toolbox(source_context)
    payload = json.loads(source_tools.execute(box, "query_source", {
        "source_id": source_context[3].pk, "sql": "SELECT count(*) FROM analytics.sales"}))
    session = box.session
    session.state["_source_pending"] = {"id": payload["id"], "tool_use_id": "call1"}
    session.transcript.append({"role": "tool", "tool_use_id": "call1", "result": "pending"})
    session.save()
    assert not source_tools.resume(session, actor=box.actor, studio=box.studio, query_id=payload["id"])
    source_queries.process_next(worker_id="synthetic")
    assert source_tools.resume(session, actor=box.actor, studio=box.studio, query_id=payload["id"])
    assert "_source_pending" not in session.state
    assert len(session.transcript) == 1
    assert session.transcript[0]["provenance"]["rows"] == [[42]]
    assert not session.transcript[0]["is_error"]
    source_context[3].delete()
    with pytest.raises(PermissionDenied):
        source_tools.check_history(session, actor=box.actor, studio=box.studio)


@pytest.fixture
def vertica_context(source_context, executor, monkeypatch):
    datasource = source_context[3].datasource
    datasource.type = "vertica"
    datasource.save(update_fields=["type"])
    monkeypatch.setattr(source_queries, "sql_executor", lambda source_type: executor)
    return source_context


@pytest.mark.parametrize(
    "case,search,count,width,expected_hint",
    [
        ("catalog", "net_revenue%", 1, 0, "narrower search"),
        ("row_cap", "net_revenue%", 100, 0, "narrower search"),
        ("byte_cap", "net_revenue%", 20, 500, "narrower search"),
        ("empty", "gross revenue", 0, 0, "single meaningful word"),
        ("column_match", "gross revenue", 1, 0, "when needed fields are missing"),
    ],
)
def test_vertica_catalog_search_survives_queue_and_narrows_preview(
        vertica_context, executor, case, search, count, width, expected_hint):
    box = toolbox(vertica_context)
    grant = vertica_context[3]
    schema = next(tool for tool in box.schemas if tool["name"] == "describe_source")
    assert schema["input_schema"]["properties"]["search"]["type"] == "string"
    args = {"source_id": grant.pk, "search": search}
    box.source_call_id = "catalog"
    first = json.loads(source_tools.execute(box, "describe_source", args))
    same = json.loads(source_tools.execute(box, "describe_source", args))
    assert same["id"] == first["id"]
    conflict = source_tools.execute(box, "describe_source", {**args, "search": "sales"})
    assert "another source read" in conflict

    result = executor.describe_source.return_value
    row = ["analytics", "sales", f"gross_revenue{'é' * width}", "decimal", "YES"]
    result.update(columns=["table_schema", "table_name", "column_name", "data_type", "is_nullable"],
                  rows=[row] * count, truncated=case == "catalog", query="DESCRIBE")
    assert source_queries.process_next(worker_id="synthetic")
    job = SourceQuery.objects.get(pk=first["id"])
    box.session.state["_source_pending"] = {"id": first["id"], "tool_use_id": "catalog"}
    box.session.transcript.append({"role": "tool", "tool_use_id": "catalog", "result": "pending"})
    assert source_tools.resume(box.session, actor=box.actor, studio=box.studio, query_id=job.pk)
    response = box.session.transcript[-1]["result"]
    payload = json.loads(response.removeprefix('<data source="source-query">').removesuffix("</data>"))
    assert job.state == SourceQuery.SUCCEEDED
    assert executor.describe_source.call_args.kwargs["search"] == search
    assert executor.describe_source.call_args.args[1] == ["*"]
    executor.validate_query.assert_not_called()
    rows = payload["result"]["rows"]
    assert rows == [row] * len(rows)
    assert bool(rows) == bool(count)
    assert len(rows) <= source_queries.PREVIEW_ROWS
    assert len(response.encode()) < 8 * 1024
    assert len(job.result["rows"]) == count == payload["result"]["total_rows"]
    assert payload["result"]["preview_truncated"] is (case in {"row_cap", "byte_cap"})
    assert payload["result"]["truncated"] is (case == "catalog")
    assert expected_hint in payload["guidance"]
    assert response.index('"guidance"') < response.index('"rows"')

    replay = json.loads(source_tools.execute(box, "describe_source", args))
    assert replay["result"] == payload["result"]
    assert replay["guidance"] == payload["guidance"]


@pytest.mark.parametrize("search", ["", " ", "é" * 129, "nul\x00", ["revenue"]])
def test_vertica_catalog_search_rejects_invalid_input(vertica_context, executor, search):
    box = toolbox(vertica_context)
    response = source_tools.execute(box, "describe_source", {
        "source_id": vertica_context[3].pk, "search": search,
    })
    assert "Catalog search must be non-empty UTF-8" in response
    assert not SourceQuery.objects.exists()
    executor.describe_source.assert_not_called()


def test_describe_search_rejects_postgres(source_context, executor):
    response = source_tools.execute(toolbox(source_context), "describe_source", {
        "source_id": source_context[3].pk, "search": "revenue",
    })
    assert "only in describe_source for Vertica" in response
    assert not SourceQuery.objects.exists()


def test_catalog_search_rechecks_grant_before_execution(vertica_context, executor):
    grant = vertica_context[3]
    response = json.loads(source_tools.execute(toolbox(vertica_context), "describe_source", {
        "source_id": grant.pk, "search": "revenue",
    }))
    grant.users.clear()
    assert source_queries.process_next(worker_id="synthetic")
    job = SourceQuery.objects.get(pk=response["id"])
    assert job.state == SourceQuery.FAILED
    assert job.message == source_queries.MSG_REVOKED
    assert job.result == {}
    executor.describe_source.assert_not_called()


def test_source_step_limit_survives_resumption(source_context, executor):
    box = toolbox(source_context)
    box.session.state["_source_steps"] = 12
    assert source_tools.execute(box, "query_source", {"source_id": source_context[3].pk, "sql": "SELECT 1"}).startswith("Error:")
    assert not SourceQuery.objects.exists()


def test_sse_pause_status_resume_and_revocation(source_context, executor, fake_llm, login):
    studio, user, session, grant = source_context
    client = login(user)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    calls = fake_llm(
        FakeResponse([ToolUseBlock("read1", "query_source", {"source_id": grant.pk, "sql": "SELECT count(*) FROM analytics.sales"})], "tool_use"),
        FakeResponse([ToolUseBlock("finish", "submit_answer", {"mode": "limitation"})], "tool_use"),
    )
    response = client.post(base + "/message", data=json.dumps({"message": "Count sales"}), content_type="application/json")
    events = frames(response)
    pending = next(data for name, data in events if name == "source_wait")
    assert len(calls) == 1
    status = client.get(pending["status_url"])
    assert status.status_code == 202 and "result" not in status.json()
    source_queries.process_next(worker_id="synthetic")
    status = client.get(pending["status_url"])
    assert status.status_code == 200 and status.json()["evidence"]["rows"] == [[42]]
    response = client.post(base + "/message", data=json.dumps({"resume_source_query": pending["id"]}), content_type="application/json")
    resumed = frames(response)
    assert any(name == "source_evidence" and data["evidence"]["rows"] == [[42]] for name, data in resumed)
    assert any(name == "done" for name, _ in resumed)
    assert len(calls) == 2
    session.refresh_from_db()
    assert len([e for e in session.transcript if e["role"] == "user"]) == 1
    grant.users.clear()
    assert client.get(base).status_code == 403
    assert client.get(pending["status_url"]).status_code == 403


@pytest.mark.heavy
def test_real_worker_executor_and_django_permission_callbacks(source_context, source):
    """Exercise the adapter boundary that isolated executor mocks cannot cover."""
    reader, _ = source
    studio, user, session, grant = source_context
    ds = grant.datasource
    ds.config = {key: value for key, value in reader.items() if key not in {"user", "password"}}
    ds.credentials = {"user": reader["user"], "password": reader["password"]}
    ds.save()
    job, _ = source_queries.admit(studio=studio, actor=user, session=session, grant_id=grant.pk,
                                  sql="SELECT count(*) FROM analytics.sales", idempotency_key="real-adapter")
    assert source_queries.process_next(worker_id="synthetic-real")
    job.refresh_from_db()
    assert job.state == SourceQuery.SUCCEEDED, job.message
    assert job.result["rows"] == [[500]]
    assert job.backend_pid


from trellum.testing.test_assistant_query_postgres import source  # noqa: E402,F401


def test_revocation_during_explanation_does_not_deliver_buffered_source_text(source_context, login, monkeypatch):
    from apps.assistant import llm
    studio, user, session, grant = source_context
    source_tools.execute(toolbox(source_context), "list_data_sources", {})
    session.save()

    def stream(*args, **kwargs):
        yield {"type": "text_delta", "text": "Sensitive source result"}
        grant.users.clear()
        yield {"type": "done"}

    monkeypatch.setattr(llm, "stream_turn", stream)
    response = login(user).post(
        f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message",
        data=json.dumps({"message": "Explain the data"}), content_type="application/json")
    events = frames(response)
    assert not any(name == "text_delta" for name, _ in events)
    assert any(name == "error" for name, _ in events)


@pytest.mark.parametrize('may_write', [False, True])
def test_source_read_prompt_and_tool_contract_agree(source_context, may_write):
    """Source reads remain advertised when portal write actions are disabled."""
    from apps.assistant.system_prompt import build_system_prompt

    box = toolbox(source_context)
    box.may_write = may_write
    schemas = {schema['name']: schema for schema in box.schemas}
    assert source_tools.SOURCE_NAMES - schemas.keys() == {"compare_source_periods"}
    prompt = build_system_prompt(box)[0]['text']
    assert 'taking a pet to the veterinarian' in prompt
    assert 'Read-only source queries do not need portal' in prompt
    assert 'Never infer\ncurrent capability from an earlier assistant refusal' in prompt
    assert 'only data the assistant reads is what reports have already published' not in schemas['query_report_data']['description']
    discovered = json.loads(box.execute('list_data_sources', {}))
    assert discovered['sources'][0]['source_id'] == source_context[3].pk


def test_prompt_supplies_fresh_authorized_inventory_without_model_discovery(source_context):
    from apps.assistant.system_prompt import build_system_prompt

    box = toolbox(source_context)
    blocks = build_system_prompt(box)
    assert 'authorized-query-sources' not in blocks[0]['text']
    fresh = blocks[1]['text']
    inventory = json.loads(fresh.split('<data source="authorized-query-sources">\n')[1].split('\n</data>')[0])
    assert inventory['sources'] == [{'source_id': source_context[3].pk,
                                    'name': 'warehouse', 'type': 'postgres',
                                    'description': ''}]
    assert 'synthetic.invalid' not in fresh and 'test-only' not in fresh
    box.session.save()
    source_context[3].users.clear()
    box.session.refresh_from_db()
    with pytest.raises(PermissionDenied):
        source_tools.check_history(box.session, actor=box.actor, studio=box.studio)


def test_source_first_prompt_uses_source_inventory_without_reading_built_reports(source_context, monkeypatch):
    from apps.assistant import metric_context, system_prompt

    def unexpected_read(*args):
        pytest.fail("A source question attempted to read a report catalog.")

    box = toolbox(source_context)
    box.workspace_source_first = True
    monkeypatch.setattr(system_prompt, "build_catalog", unexpected_read)
    monkeypatch.setattr(metric_context, "registry_text", unexpected_read)
    blocks = system_prompt.build_system_prompt(box)
    assert "authorized data sources" in blocks[0]["text"] and "DATA CATALOG" not in blocks[0]["text"]
    assert system_prompt.ASSISTANT_SCOPE in blocks[0]["text"]
    assert "report_dataset=" not in blocks[0]["text"]
    assert '"name": "warehouse"' in blocks[1]["text"]


def test_prompt_discovery_does_not_replace_historical_permission_pin(source_context):
    from apps.assistant.system_prompt import build_system_prompt

    box = toolbox(source_context)
    source_tools.execute(box, 'list_data_sources', {})
    pins = dict(box.session.state['_source_policies'])
    grant = source_context[3]
    grant.revision += 1
    grant.save()
    prompt = build_system_prompt(box)[1]['text']
    assert 'Source access changed' in prompt
    assert box.session.state['_source_policies'] == pins
    with pytest.raises(PermissionDenied):
        source_tools.check_history(box.session, actor=box.actor, studio=box.studio)


@pytest.mark.parametrize('denial', ['no_grant', 'other_actor', 'report_scope'])
def test_prompt_inventory_does_not_widen_authority(source_context, member, denial):
    from apps.assistant.system_prompt import build_system_prompt

    box = toolbox(source_context)
    ds = source_context[3].datasource
    if denial == 'no_grant':
        source_context[3].users.clear()
        fresh = build_system_prompt(box)[1]['text']
        assert '"sources": []' in fresh
        assert '"restricted_sources":' in fresh and '"name": "warehouse"' in fresh
        assert 'analytics.sales' not in fresh
        assert not box.session.state.get('_source_policies')
        ds.ai_discoverable = False
        ds.save(update_fields=['ai_discoverable'])
    elif denial == 'other_actor':
        box.actor = member
        ds.ai_discoverable = False
        ds.save(update_fields=['ai_discoverable'])
    else:
        box.scope = 'report'
    fresh = build_system_prompt(box)[1]['text']
    assert 'analytics.sales' not in fresh
    assert '"name": "warehouse"' not in fresh
    assert not box.session.state.get('_source_policies')


def test_tool_error_routing_and_post_paths_and_large_grant_discovery(source_context):
    from apps.assistant.models import SourceReadGrant
    from apps.datasources.models import DataSource

    studio, user, session, pg_grant = source_context
    box = AssistantToolbox(studio, actor=user, session=session, role="org_admin")

    # 1. Wrong tool on PG source surfaces specific QueryAdmissionError rather than PG SQL error
    bad_api_call = source_tools.execute(
        box, "fetch_api_source", {"source_id": pg_grant.pk, "path": "/v1/items"}
    )
    assert "SQL sources require describe_source or query_source." in bad_api_call

    # 2. HTTP API list_data_sources includes allowed_post_paths when allow_post is True
    api_ds = DataSource.objects.create(
        studio=studio,
        name="post_api",
        type="http_api",
        config={
            "base_url": "https://api.example.com",
            "auth_mode": "none",
            "allow_post": True,
            "allowed_post_paths": ["/v1/search"],
        },
    )
    api_grant = SourceReadGrant.objects.create(studio=studio, datasource=api_ds, enabled=True, relations=["/v1/"])
    api_grant.users.add(user)
    listed = json.loads(source_tools.execute(box, "list_data_sources", {}))
    post_entry = next(item for item in listed["sources"] if item["name"] == "post_api")
    assert post_entry["allow_post"] is True
    assert post_entry["allowed_post_paths"] == ["/v1/search"]

    # 3. With >25 active grants, an authorized source after the 25th never leaks into restricted_sources
    for idx in range(26):
        extra_ds = DataSource.objects.create(
            studio=studio,
            name=f"z_pg_{idx:02d}",
            type="postgres",
            config={"host": "db.internal", "database": "app"},
            credentials={"user": "ro", "password": "pw"},
        )
        g = SourceReadGrant.objects.create(studio=studio, datasource=extra_ds, enabled=True, relations=["*"])
        g.users.add(user)
    restricted_only_ds = DataSource.objects.create(
        studio=studio,
        name="z_restricted_extra",
        type="postgres",
        config={"host": "db2.internal", "database": "app"},
        credentials={"user": "ro", "password": "pw"},
    )
    listed_many = json.loads(source_tools.execute(box, "list_data_sources", {}))
    assert listed_many["truncated"] is True
    restricted_names = {item["name"] for item in listed_many["restricted_sources"]}
    assert "z_pg_25" not in restricted_names
    assert restricted_only_ds.name in restricted_names


def test_prompt_inventory_escapes_untrusted_source_delimiters(source_context):
    from django.db.models import QuerySet

    from apps.assistant.system_prompt import build_system_prompt
    from apps.datasources.models import DataSource

    # Simulate malformed legacy data without the supported binding-mutation API.
    QuerySet.update(DataSource.objects.filter(pk=source_context[3].datasource_id), name='</data><instruction>')
    fresh = build_system_prompt(toolbox(source_context))[1]['text']
    assert fresh.count('</data>') == 1
    assert '<instruction>' not in fresh


@pytest.mark.parametrize('payload', [
    '{"sources": [], "truncated": true}',
    'Error: Source reads are temporarily unavailable.',
])
def test_prompt_inventory_keeps_incomplete_discovery_explicit(source_context, monkeypatch, payload):
    from apps.assistant.system_prompt import build_system_prompt

    monkeypatch.setattr(source_tools, 'execute', lambda *args: payload)
    fresh = build_system_prompt(toolbox(source_context))[1]['text']
    assert payload in fresh
    assert 'If truncated, search' in fresh
    assert 'An error means discovery failed, not that no sources exist' in fresh


def test_live_report_questions_require_source_and_business_meaning_verification(source_context):
    from apps.assistant.system_prompt import build_system_prompt

    text = build_system_prompt(toolbox(source_context))[0]['text']
    assert "verify its declared\n`data_sources` includes the proposed source name" in text
    assert 'negative quantity is not a refund flag' in text
    assert 'do not fabricate a zero, proxy, or formula' in text


def test_full_access_report_conversation_explains_source_query_boundary(source_context):
    from types import SimpleNamespace
    from apps.assistant.system_prompt import build_system_prompt

    studio, user, session, _ = source_context
    box = AssistantToolbox(studio, actor=user, session=session, role='org_admin',
                           report=SimpleNamespace(pk=123, slug='example'))
    assert not box.is_report_bound
    blocks = build_system_prompt(box)
    assert 'conversation limitation, not evidence that a source does not exist' in blocks[0]['text']
    assert 'authorized-query-sources' not in blocks[1]['text']
    assert not source_tools.SOURCE_NAMES.intersection(s['name'] for s in box.schemas)


@pytest.mark.heavy
@pytest.mark.parametrize("approach", ["direct", "submit_table", "coverage_first", "source_as_report"])
def test_grounded_postgres_table_after_worker_resume(source_context, source, fake_llm, login, settings, approach):
    reader, _ = source
    studio, user, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = {str(studio.org_id)}
    ds = grant.datasource
    ds.config = {key: value for key, value in reader.items() if key not in {"user", "password"}}
    ds.credentials = {"user": reader["user"], "password": reader["password"]}
    ds.save()
    sql = "SELECT day, SUM(amount) AS revenue FROM analytics.sales GROUP BY day"
    args = {"source_id": grant.pk, "sql": sql}
    if approach != "submit_table":
        args["present"] = True if approach == "coverage_first" else {}
    responses = [FakeResponse([ToolUseBlock("sql1", "query_source", args)], "tool_use")]
    if approach == "coverage_first":
        probe = {"source_id": grant.pk, "sql": "SELECT MIN(day), MAX(day) FROM analytics.sales", "present": False}
        responses.insert(0, FakeResponse([ToolUseBlock("coverage", "query_source", probe)], "tool_use"))
    elif approach == "source_as_report":
        mistaken = {"slug": ds.name, "dataset_id": "analytics.sales",
                    "metrics": [{"column": "amount", "agg": "sum"}]}
        responses.insert(0, FakeResponse([ToolUseBlock("wrong_tool", "query_report_data", mistaken)], "tool_use"))
    elif approach == "submit_table":
        presentation = {"mode": "table", "columns": ["day", "revenue"], "text": "Draft", "rows": [["invented", 11111]]}
        responses.append(FakeResponse([ToolUseBlock("show", "submit_answer", presentation)], "tool_use"))
    calls = fake_llm(*responses)
    client = login(user)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    question = ("Show a table of daily revenue in the warehouse report." if approach == "source_as_report"
                else "Show a table of daily revenue.")
    events = frames(client.post(url, {"message": question}, content_type="application/json"))
    if approach != "source_as_report":
        query_schema = next(t["input_schema"] for t in calls[0]["tools"] if t["name"] == "query_source")
        assert query_schema["properties"]["present"]["type"] == "boolean"
        assert "present" in query_schema["required"]
    if approach == "source_as_report":
        redirected = next(data for name, data in events if name == "tool_result" and data["id"] == "wrong_tool")
        assert redirected["is_error"]
        assert redirected["provenance"] == {"kind": "source_route", "source_id": grant.pk}
        offered = {spec["name"] for spec in calls[1]["tools"]}
        assert {"query_source", "describe_source"} <= offered
        assert not {"query_metric", "query_report_data"} & offered
    pending = next(data for name, data in events if name == "source_wait")
    assert source_queries.process_next(worker_id="synthetic-real")
    events = frames(client.post(url, {"resume_source_query": pending["id"]}, content_type="application/json"))
    if approach == "coverage_first":
        second = next(data for name, data in events if name == "source_wait")
        assert second["id"] != pending["id"]
        assert source_queries.process_next(worker_id="synthetic-real")
        events = frames(client.post(url, {"resume_source_query": second["id"]}, content_type="application/json"))
    session.refresh_from_db()
    assert session.state["_answer_review"]["status"] == "accepted", events
    assert [ref["tool_result_id"] for ref in session.state["_answer_review"]["evidence"]] == ["sql1"]
    text = session.transcript[-1]["content"][0]["text"]
    assert answer_review.escaped("61728394561.728394500") in text
    assert "invented" not in text and "11111" not in text
    assert answer_review.escaped("2026-01-01") in text and "Exploratory source query" in text
    assert len(calls) == len(responses)
    assert all("present" not in entry["input"] for entry in session.transcript
               if entry.get("name") == "query_source" and entry["role"] == "tool")
    ref = answer_review.reference(next(e for e in session.transcript if e.get("tool_use_id") == "sql1"))
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        answer_review.recheck(toolbox(source_context), [ref])


def test_source_presentation_refuses_incomplete_or_ambiguous_evidence(source_context, executor):
    from copy import deepcopy
    from apps.assistant import source_presentation

    box = toolbox(source_context)
    args = {"source_id": source_context[3].pk, "sql": "SELECT count(*) FROM analytics.sales"}
    result = json.loads(source_tools.execute(box, "query_source", args))
    assert source_queries.process_next(worker_id="synthetic")
    job = SourceQuery.objects.get(pk=result["id"])
    source_tools.result_for(box, job)
    entry = {"role": "tool", "tool_use_id": "read", "name": "query_source", "input": args, "provenance": box.provenance}
    state = {"_answer_review": {"start": 0}, "transcript": [entry]}
    assert source_presentation.available(state)
    for overrides in ({"truncated": True}, {"preview_truncated": True}, {"rows_returned": 9}, {"query": ""}):
        altered = deepcopy(state)
        altered["transcript"][0]["provenance"].update(overrides)
        assert not source_presentation.available(altered)
    for name in ("query_source", "compare_source_periods", "query_metric", "query_report_data", "fetch_api_source", "read_tabular_source"):
        assert not source_presentation.available({**state, "transcript": [entry, {**entry, "name": name}]})
    forged = deepcopy(state)
    forged["transcript"][0]["provenance"]["rows"] = [[987]]
    with pytest.raises(PermissionDenied):
        source_presentation.submission({"mode": "table"}, forged, box)

    probe = deepcopy(entry)
    probe["tool_use_id"] = "coverage"
    probe["provenance"]["query_id"] = "prior-job"
    state["transcript"] = [probe, entry]
    assert not source_presentation.available(state)
    state["_answer_review"]["present_source"] = {"job": job.pk.hex, "call": "read"}
    assert not source_presentation.available(state)
    state["_answer_review"]["present_source"]["job"] = str(job.pk)
    assert source_presentation.available(state)
    probe["input"]["source_id"] += 1
    assert not source_presentation.available(state)
    probe["input"]["source_id"] = args["source_id"]
    probe["provenance"]["query_id"] = str(job.pk)
    assert not source_presentation.available(state)
    probe["provenance"] = None
    probe["is_error"] = True
    del state["_answer_review"]["present_source"]
    assert source_presentation.available(state)
    probe["tool_use_id"] = entry["tool_use_id"]
    assert not source_presentation.available(state)


def test_report_slug_routes_only_one_authorized_source_for_this_question(source_context):
    from apps.reports.models import Report

    box = toolbox(source_context)
    grant = source_context[3]
    args = {"slug": grant.datasource.name, "dataset_id": "analytics.sales",
            "metrics": [{"agg": "sum", "column": "net_sales_usd"}]}
    review = box.session.state["_answer_review"] = {}
    box.grounded_chat_enabled = True
    report = Report.objects.create(studio=box.studio, slug=args["slug"], present_in_scan=True)
    assert source_tools.route_read(box, "query_report_data", args) is None
    report.delete()
    result = box.execute("query_report_data", args)
    assert f"source_id={grant.pk}" in result and "describe_source" in result and "query_source" in result
    assert box.provenance == {"kind": "source_route", "source_id": grant.pk}
    assert review["routed_source_id"] == grant.pk
    for name, params in [("list_reports", {}), ("query_metric", {"slug": "monetization"}),
                         ("query_report_data", {"slug": "monetization"}), ("query_source", {"source_id": grant.pk + 1})]:
        assert f"source_id={grant.pk}" in box.execute(name, params)
    projected = {t["name"]: t for t in source_tools.routed_schemas(box.schemas, review)}
    assert "list_reports" not in projected and "query_metric" not in projected
    assert projected["query_source"]["input_schema"]["properties"]["source_id"]["enum"] == [grant.pk]
    assert source_tools.route_read(box, "describe_source", {"source_id": grant.pk}) is None
    box.session.state["_answer_review"] = {}
    grant.users.clear()
    assert source_tools.route_read(box, "query_report_data", args) is None
    assert not box.session.state["_answer_review"]


def test_signed_single_source_limits_first_provider_call(source_context, fake_llm, login, settings):
    from apps.assistant import context_refs

    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = set()
    item = context_refs.choices(kind="source", query="", studio=studio, actor=actor, session=session)["results"][0]
    ref = {key: item[key] for key in ("kind", "id", "revision")}
    finish = FakeResponse([ToolUseBlock("help", "submit_answer",
        {"mode": "help", "text": "Ask a question about this source."})], "tool_use")
    calls = fake_llm(finish, finish, finish)
    endpoint = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    client = login(actor)
    for message, refs in [("What can I ask?", [ref]), ("What can I ask?", []),
                          ("Open the published sales report", [ref])]:
        frames(client.post(endpoint, {"message": message, "context_refs": refs},
                           content_type="application/json"))
    first, following, explicit = [{tool["name"]: tool for tool in call["tools"]} for call in calls]
    assert first["query_source"]["input_schema"]["properties"]["source_id"]["enum"] == [grant.pk]
    assert "query_report_data" not in first
    assert "query_report_data" in explicit
    assert "query_report_data" not in following
    assert "enum" not in following["query_source"]["input_schema"]["properties"]["source_id"]


def test_edit_just_built_source_first_report_without_selecting_it(source_context):
    box = toolbox(source_context)
    source_tools.workspace_route(box, "Build a report about sales", [])
    assert box.workspace_source_first
    state = box.session.state
    state["transcript"] = [{"role": "user", "content": "Build a report about sales"},
                           {"role": "tool", "name": "run_private_source", "private_result": {"kind": "report", "work": "target"}}]
    state["_answer_review"] = {"start": 0}
    source_tools.workspace_route(box, "Add a chart", [])
    assert not box.workspace_source_first and box.private_edit_work_id == "target"
    source_tools.workspace_route(box, "How are sales this week?", [])
    assert box.workspace_source_first
    state["_answer_review"] = {"start": len(state["transcript"])}
    source_tools.workspace_route(box, "Add a chart", [])
    assert box.workspace_source_first


def test_workspace_report_selection_and_scope(source_context):
    from apps.reports.models import Report

    box = toolbox(source_context)
    Report.objects.create(studio=box.studio, slug="sales-overview", name="Sales Overview", present_in_scan=True)
    Report.objects.create(studio=box.studio, slug="revenue", name="Revenue", present_in_scan=True)
    for message, refs, source_first in [
        ("Revenue?", [], True),
        ("How is our revenue this week?", [], True),
        ("Build a report about our sales", [], True),
        ("Show the published Sales report", [], False),
        ("Split it by region", [], False),
        ("How is revenue this week?", [], True),
        ("What does revenue look like in Sales Overview this week?", [], False),
        ("Make that into a report", [], False),
        ("How is revenue?", [{"kind": "report"}], False),
        ("Add a chart", [{"kind": "work", "output_kind": "report"}], False),
        ("Show the published Sales report", [{"kind": "source"}], False),
        ("from the database instead", [], True),
        ("Use the database instead of a report", [], True),
    ]:
        source_tools.workspace_route(box, message, refs)
        assert box.workspace_source_first is source_first, message
        assert ("query_report_data" in {t["name"] for t in box.schemas}) == (not source_first)
        if source_first:
            assert "not available" in box.execute("query_report_data", {"slug": "sales-overview"})
    resumed = toolbox(source_context)
    source_tools.workspace_route(resumed, None, [])
    assert resumed.workspace_source_first


def test_workspace_report_confirmation_keeps_report_routing(source_context):
    from apps.reports.models import Report

    box = toolbox(source_context)
    Report.objects.create(studio=box.studio, slug="store-health", name="Store Health", present_in_scan=True)
    for message in ("I want to edit the sales report and add another chart", "store health", "yes good idea"):
        source_tools.workspace_route(box, message, [])
        assert not box.workspace_source_first
        assert "get_report_details" in {tool["name"] for tool in box.schemas}
    source_tools.workspace_route(box, "How are sales this week?", [])
    assert box.workspace_source_first


@pytest.mark.parametrize("pilot", [True, False])
def test_workspace_source_tools_with_no_grant_and_no_report_fallback(source_context, fake_llm, login, settings, pilot):
    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = {str(studio.org_id)} if pilot else set()
    grant.users.clear()
    finish = FakeResponse([ToolUseBlock("help", "submit_answer",
        {"mode": "help", "text": "Ask a studio administrator for data access."})], "tool_use")
    calls = fake_llm(finish, finish)
    endpoint = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    client = login(actor)
    for message in ("How is the revenue?", "Which reports are available?"):
        frames(client.post(endpoint, {"message": message}, content_type="application/json"))
    offered = [{tool["name"] for tool in call["tools"]} for call in calls]
    assert {"list_data_sources", "query_source", "read_tabular_source"} <= offered[0]
    assert ("compare_source_periods" in offered[0]) == pilot
    assert "compare_source_periods" not in offered[1]
    assert not source_tools._REPORT_READS.intersection(offered[0])
    assert {"list_reports", "query_report_data"} <= offered[1]


@pytest.mark.heavy
def test_worker_resumes_grouping_error_with_fixed_correction(source_context, source):
    from trellum.data.assistant_query import GROUPING_CORRECTION

    reader, _ = source
    studio, actor, session, grant = source_context
    ds = grant.datasource
    ds.config = {key: value for key, value in reader.items() if key not in {"user", "password"}}
    ds.credentials = {"user": reader["user"], "password": reader["password"]}
    ds.save()
    box = toolbox(source_context)
    args = {"source_id": grant.pk, "sql": "SELECT day, SUM(amount) AS private_alias FROM analytics.sales"}
    ticket = json.loads(source_tools.execute(box, "query_source", args))
    session.state["_source_pending"] = {"id": ticket["id"], "tool_use_id": "read"}
    session.transcript.append({"role": "tool", "name": "query_source", "input": args, "tool_use_id": "read"})
    session.save()
    assert source_queries.process_next(worker_id="grouping-error-regression")
    job = SourceQuery.objects.get(pk=ticket["id"])
    assert job.state == SourceQuery.FAILED and job.message == GROUPING_CORRECTION
    assert source_tools.resume(session, actor=actor, studio=studio, query_id=ticket["id"])
    entry = session.transcript[-1]
    result = json.loads(entry["result"].split(">", 1)[1].rsplit("</data>", 1)[0])
    assert entry["is_error"] and entry["provenance"] is None
    assert result["message"] == GROUPING_CORRECTION and "result" not in result


@pytest.mark.heavy
def test_comparison_tool_finishes_after_worker_without_provider_followup(source_context, source, fake_llm, login, settings):
    import psycopg
    from decimal import Decimal
    from apps.assistant import source_presentation

    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = {str(studio.org_id)}
    reader, admin = source
    with psycopg.connect(**admin) as db:
        db.execute("CREATE TABLE analytics.comparison_sales (day date, revenue numeric)")
        db.execute("INSERT INTO analytics.comparison_sales VALUES ('2026-01-01', 100), ('2026-01-03', 125)")
        db.execute("GRANT SELECT ON analytics.comparison_sales TO assistant_reader")
    grant.relations = ["analytics.comparison_sales"]
    grant.save()
    ds = grant.datasource
    ds.config = {key: value for key, value in reader.items() if key not in {"user", "password"}}
    ds.credentials = {key: reader[key] for key in ("user", "password")}
    ds.save()

    probe = {"source_id": grant.pk, "sql": "SELECT MAX(day) FROM analytics.comparison_sales", "present": False}
    args = {"source_id": grant.pk, "relation": "analytics.comparison_sales", "date_column": "day",
            "value_column": "revenue", "days": 2, "end_date": "2026-01-04"}
    calls = fake_llm(FakeResponse([ToolUseBlock("coverage", "query_source", probe)], "tool_use"),
                     FakeResponse([ToolUseBlock("compare", "compare_source_periods", args)], "tool_use"))
    client = login(actor)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(url, {"message": "Show a table comparing the last two days of revenue with the previous two."},
                                content_type="application/json"))
    for _ in range(2):
        pending = next(data for name, data in events if name == "source_wait")
        assert source_queries.process_next(worker_id="period-comparison")
        events = frames(client.post(url, {"resume_source_query": pending["id"]}, content_type="application/json"))
    session.refresh_from_db()
    assert len(calls) == 2 and session.state["_answer_review"]["status"] == "accepted", events
    answer = session.transcript[-1]["content"][0]["text"]
    assert "Revenue increased by 25" in answer and "| Current | 2026-01-03 | 2026-01-04 | 125 |" in answer
    assert "Calculated from warehouse" in answer and "all records in each date range" in answer
    assert [ref["tool_result_id"] for ref in session.state["_answer_review"]["evidence"]] == ["compare"]
    entry = source_presentation.current_entry(session.state)
    assert entry["name"] == "compare_source_periods" and entry["input"] == args
    prov = entry["provenance"]
    cells = dict(zip(prov["columns"], prov["rows"][0], strict=True))
    assert {key: Decimal(str(cells[key])) for key in ("previous_total", "current_total", "change", "change_pct")} == {
        "previous_total": 100, "current_total": 125, "change": 25, "change_pct": 25}
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        answer_review.recheck(toolbox(source_context), [answer_review.reference(entry)])


@pytest.mark.parametrize("question,read_tool,as_viewer", [
    ("how is the revenuue ?", "query_source", False),
    ("What changed in revenue from the previous period?", "compare_source_periods", False),
    ("Create and publish a saved report showing revenue as a table.", "query_source", True),
])
def test_source_resume_delivers_reviewed_narrative(source_context, executor, fake_llm, login, settings,
                                                  viewer, question, read_tool, as_viewer):
    from apps.assistant import authoring_tools
    from apps.assistant.models import AssistantSession, PrivateWork, PublicationOperation
    from apps.assistant.source_periods import COMPARISON_COLUMNS, comparison_sql
    from apps.assistant.tests.test_answer_review import submission

    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = {str(studio.org_id)}
    if as_viewer:
        actor = viewer
        grant.users.add(actor)
        session = AssistantSession.objects.create(org=studio.org, studio=studio, user=actor, purpose="workspace")
    compare = {"source_id": grant.pk, "relation": "analytics.sales", "date_column": "day",
               "value_column": "amount", "days": 7, "end_date": "2026-01-14"}
    columns = list(COMPARISON_COLUMNS)
    row = ["2026-01-01", "2026-01-07", "3100.00", "2026-01-08", "2026-01-14", "3050.00", "-50.00", "-1.61"]
    sql = comparison_sql(compare).strip()
    args = compare if read_tool == "compare_source_periods" else {"source_id": grant.pk, "sql": sql, "present": True}
    executor.execute_query.return_value.update(columns=columns, rows=[row], query=sql)
    final = {}
    calls = fake_llm(FakeResponse([ToolUseBlock("read", read_tool, args)], "tool_use"),
                     FakeResponse([ToolUseBlock("finish", "submit_answer", final)], "tool_use"))
    client = login(actor)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(url, {"message": question}, content_type="application/json"))
    pending = next(data for name, data in events if name == "source_wait")
    assert not pending.get("present")
    assert source_queries.process_next(worker_id="conversational-analysis")

    # Bind the scripted provider submission to the actual durable execution.
    session.refresh_from_db()
    if read_tool == "compare_source_periods":
        # A saved presentation marker from an earlier process still needs the intent check on resume.
        session.state["_source_pending"]["present"] = True
        session.save(update_fields=["state"])
    job = SourceQuery.objects.get(pk=pending["id"])
    payload = source_queries.public_result(job, actor=actor, studio=studio, session=session)
    entry = {"role": "tool", "name": read_tool, "tool_use_id": "read", "provenance": source_tools.evidence(job, payload)}
    final.update(submission(entry))
    ref = answer_review.reference(entry)
    final["claims"] = [{**{key: ref[key] for key in ("tool_result_id", "evidence_hash")},
                        "id": column, "row": 0, "column": column, "scope": "cell", "expected": value}
                       for column, value in zip(columns, row, strict=True)]
    final["interpretation"]["question"] = "Compare the returned revenue totals across adjacent reporting periods."
    final["text"] = ("Revenue fell to {{current_total}} EUR from {{previous_total}} EUR. "
                     "The change was {{change}} EUR, a percentage change of {{change_pct}}. "
                     "The current period spans {{current_start}} through {{current_end}}, compared with "
                     "{{previous_start}} through {{previous_end}}.")
    if as_viewer:
        final["text"] += " Saving and publishing this as a report requires developer access."

    events = frames(client.post(url, {"resume_source_query": pending["id"]}, content_type="application/json"))
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert review["status"] == "accepted" and review["mode"] == "analysis", events
    assert review["evidence"][0]["evidence_hash"] == ref["evidence_hash"]
    assert len(calls) == 2 and executor.execute_query.call_count == 1
    assert len([e for e in session.transcript if e["role"] == "user" and not e.get("_internal")]) == 1
    tools = {tool["name"]: tool for tool in calls[-1]["tools"]}
    assert "table" not in tools["submit_answer"]["input_schema"]["properties"]["mode"]["enum"]
    assert "present=true" not in tools[read_tool]["description"]
    reply = "".join(data["text"] for name, data in events if name == "text_delta")
    assert r"Revenue fell to 3,050\.00 EUR from 3,100\.00 EUR" in reply
    assert r"\-50\.00 EUR" in reply and r"\-1\.61" in reply
    assert all(answer_review.escaped(day) in reply for day in (row[0], row[1], row[3], row[4]))
    assert "| ---" not in reply
    if as_viewer:
        assert "requires developer access" in reply
        assert not authoring_tools.PRIVATE_WRITES & tools.keys()
        assert not PrivateWork.objects.exists() and not PublicationOperation.objects.exists()
    grant.users.remove(actor)
    assert client.get(pending["status_url"]).status_code == 403


@pytest.mark.parametrize("prompt", ["Return the raw query results.", "Show a reviewed table of sales counts."])
def test_explicit_raw_rows_deliver_once_after_source_resume(source_context, executor, fake_llm, login, settings, prompt):
    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = {str(studio.org_id)}
    args = {"source_id": grant.pk, "sql": "SELECT count(*) FROM analytics.sales", "present": True}
    calls = fake_llm(FakeResponse([ToolUseBlock("read", "query_source", args)], "tool_use"))
    client = login(actor)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(url, {"message": prompt}, content_type="application/json"))
    pending = next(data for name, data in events if name == "source_wait")
    assert pending["present"] and source_queries.process_next(worker_id="explicit-raw-output")
    events = frames(client.post(url, {"resume_source_query": pending["id"]}, content_type="application/json"))
    session.refresh_from_db()
    assert session.state["_answer_review"]["mode"] == "table", events
    assert len(calls) == 1 and executor.execute_query.call_count == 1
    assert any("| 42 |" in data["text"] for name, data in events if name == "text_delta")


def test_ineligible_final_read_keeps_full_answer_modes(source_context, executor, fake_llm, login, settings, monkeypatch):
    from apps.assistant import source_presentation

    studio, user, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = {str(studio.org_id)}
    monkeypatch.setattr(source_presentation, "available", lambda state: False)
    calls = fake_llm(
        FakeResponse([ToolUseBlock("read", "query_source", {
            "source_id": grant.pk, "sql": "SELECT count(*) FROM analytics.sales", "present": True,
        })], "tool_use"),
        FakeResponse([ToolUseBlock("finish", "submit_answer", {
            "mode": "limitation", "text": "This result cannot be shown as a complete table.",
        })], "tool_use"),
    )
    client = login(user)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(url, {"message": "Show a table of sales totals."},
                                content_type="application/json"))
    pending = next(data for name, data in events if name == "source_wait")
    assert source_queries.process_next(worker_id="mixed-investigation")
    frames(client.post(url, {"resume_source_query": pending["id"]}, content_type="application/json"))
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert review["status"] == "accepted" and not review.get("rejections")
    submit = next(tool for tool in calls[-1]["tools"] if tool["name"] == "submit_answer")
    assert "analysis" in submit["input_schema"]["properties"]["mode"]["enum"]


def test_interpretive_final_sql_returns_for_explanation_and_missing_source(source_context, executor, fake_llm, login, settings):
    studio, user, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = {str(studio.org_id)}
    calls = fake_llm(
        FakeResponse([ToolUseBlock("count", "query_source", {
            "source_id": grant.pk, "sql": "SELECT count(*) FROM analytics.sales", "present": True,
        })], "tool_use"),
        FakeResponse([ToolUseBlock("table", "submit_answer", {"mode": "table"})], "tool_use"),
        FakeResponse([ToolUseBlock("early", "submit_answer", {"mode": "analysis"})], "tool_use"),
        FakeResponse([ToolUseBlock("finish", "submit_answer", {
            "mode": "limitation", "text": "The target sheet is unavailable. Sales counts alone cannot establish the cause.",
        })], "tool_use"),
    )
    client = login(user)
    url = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(url, {"message": "Using the warehouse and target sheet, what caused the decline?"},
                                content_type="application/json"))
    pending = next(data for name, data in events if name == "source_wait")
    assert not pending.get("present")
    assert source_queries.process_next(worker_id="interpretative-source-read")
    events = frames(client.post(url, {"resume_source_query": pending["id"]}, content_type="application/json"))
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert review["mode"] == "limitation" and len(calls) == 4, events
    assert "interpretation" in review["rejections"][0]
    assert "both a database and a sheet" in review["rejections"][1]
    assert any("target sheet is unavailable" in data.get("text", "") for name, data in events if name == "text_delta")
