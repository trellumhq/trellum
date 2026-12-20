"""The runner resumes workspace source reads without a browser."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from django.db import connections
from django.utils import timezone

from apps.assistant import llm, source_continuations, source_queries
from apps.assistant.chat_turn import prepare_turn
from apps.assistant.insights_models import AssistantTurnLog
from apps.assistant.models import AssistantSession, LlmUsage, SourceQuery
from apps.assistant.tests.test_answer_review import submission, submit_response
from apps.assistant.tests.test_message_sse import frames
from apps.assistant.tests.test_private_work import expire_query_result
from apps.assistant.tests.test_provider_runtime import response, tool
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.transport import TransportError
from apps.orgs.models import OrgMembership

pytestmark = pytest.mark.django_db(transaction=True)
QUESTION = "how is the revenuue ?"


def begin(ctx, login):
    studio, actor, session, _ = ctx
    client = login(actor)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    events = frames(client.post(base + "/message", {"message": QUESTION}, content_type="application/json"))
    pending = next(event for kind, event in events if kind == "source_wait")
    assert pending["server_owned"] is True
    assert SourceQuery.objects.get(pk=pending["id"]).chat_resume_at is not None
    return client, base, pending


def source_call(grant, *, name="query_source", call_id="read"):
    args = {"source_id": grant.pk}
    if name == "query_source":
        args.update(sql="SELECT count(*) FROM analytics.sales", present=True)
    return response([tool(args, name=name, id=call_id)])


def test_repeated_reads_finish_without_browser(source_context, executor, settings, login, monkeypatch):
    studio, _, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio.org_id)]
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            yield source_call(grant, name="describe_source", call_id="describe")
        elif len(calls) == 2:
            yield source_call(grant, call_id="initial")
        elif len(calls) == 3:
            yield source_call(grant, call_id="comparison")
        else:
            yield response([{"type": "text", "text": "Total sales count is 42."}])

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    client, base, pending = begin(source_context, login)
    ids = {pending["id"]}
    for index in range(3):
        assert source_queries.process_next(worker_id="test")
        assert source_continuations.process_next()
        session.refresh_from_db()
        if index < 2:
            pending = session.state["_source_pending"]
            assert pending["server_owned"] and pending["id"] not in ids
            ids.add(pending["id"])
    assert not source_continuations.process_next()
    assert len(calls) == 4
    resumed = AssistantTurnLog.objects.filter(session=session, trigger="source_resume")
    assert resumed.count() == 3
    assert len(set(resumed.values_list("request_id", flat=True))) == 3
    assert all(value.startswith("source-resume:") for value in resumed.values_list("request_id", flat=True))
    assert executor.describe_source.call_count == 1
    assert executor.execute_query.call_count == 2
    detail = client.get(base).json()
    assert not detail["source_pending"] and not detail["in_flight"]
    assert [entry["content"] for entry in detail["transcript"] if entry["role"] == "user"] == [QUESTION]
    assert "42" in detail["transcript"][-1]["content"][0]["text"]


@pytest.mark.parametrize("change", ["grant", "role", "cancel_read", "cancel_reply", "expire", "budget"])
def test_worker_rechecks_boundaries_before_provider(source_context, executor, login, monkeypatch, change):
    studio, user, session, grant = source_context
    calls = []

    def provider(*args, **kwargs):
        calls.append(1)
        assert len(calls) == 1, "Continuing would dispatch a provider call"
        yield source_call(grant)

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    client, base, pending = begin(source_context, login)
    if change != "cancel_read":
        assert source_queries.process_next(worker_id="test")
    if change == "grant":
        grant.users.clear()
    elif change == "role":
        OrgMembership.objects.filter(org=studio.org, user=user).delete()
    elif change == "cancel_read":
        assert client.post(pending["status_url"]).json()["state"] == SourceQuery.CANCELLED
    elif change == "cancel_reply":
        assert client.post(base + "/message", {"cancel_turn": True}, content_type="application/json").json()["cancelled"]
    elif change == "expire":
        SourceQuery.objects.filter(pk=pending["id"]).update(
            finished_at=timezone.now() - source_queries.ACCEPTED_TTL - timedelta(seconds=1))
    else:
        monkeypatch.setattr("apps.assistant.budget.precheck", lambda *args, **kwargs: (False, "Budget exhausted."))
    assert source_continuations.process_next() is (change != "cancel_reply")
    assert not source_continuations.process_next()
    assert calls == [1]
    session.refresh_from_db()
    assert not session.state.get("_source_pending")
    assert session.state["_source_continuation_error"]


@pytest.mark.parametrize("cancel", [False, True])
def test_manual_resume_and_cancel_race_worker_claim(source_context, executor, login, monkeypatch, cancel):
    _, _, session, grant = source_context
    calls = []
    entered, finish = Event(), Event()

    def provider(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            yield source_call(grant)
            return
        entered.set()
        assert finish.wait(10)
        yield response([{"type": "text", "text": "Could not confirm revenue."}])

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    client, base, pending = begin(source_context, login)
    assert source_queries.process_next(worker_id="test")

    def worker():
        try:
            return source_continuations.process_next()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        try:
            assert entered.wait(10)
            manual = client.post(base + "/message", {"resume_source_query": pending["id"]},
                                 content_type="application/json")
            assert manual.status_code == 409 and manual.json()["code"] == "busy"
            if cancel:
                assert client.post(base + "/message", {"cancel_turn": True},
                                   content_type="application/json").json()["cancelled"]
        finally:
            finish.set()
        assert future.result(timeout=10)
    assert not source_continuations.process_next()
    assert len(calls) == 2
    session.refresh_from_db()
    assert bool(session.state.get("_source_continuation_error")) is cancel
    assert not session.state.get("_source_pending")
    assert not session.in_flight_until


@pytest.mark.parametrize("failure", ["server", "crash", "connection", "protocol"])
def test_unknown_provider_outcome_does_not_replay(source_context, executor, login, monkeypatch, failure):
    studio, user, session, grant = source_context
    calls = []

    def provider(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            yield source_call(grant)
        else:
            raise TransportError(failure, "private provider detail")

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    client, base, pending = begin(source_context, login)
    assert source_queries.process_next(worker_id="test")
    if failure == "crash":
        session.refresh_from_db()
        prepare_turn(session, studio=studio, user=user, role="org_admin", is_admin=True, resume_id=pending["id"])
        # Simulate the runner disappearing just after the durable consume.
        AssistantSession.objects.filter(pk=session.pk).update(in_flight_until=timezone.now() - timedelta(seconds=1))
        detail = client.get(base).json()
        assert detail["continuation_interrupted"]
    else:
        assert source_continuations.process_next()
        detail = client.get(base).json()
        message = detail["source_continuation_error"]
        assert message.endswith(source_continuations.UNCONFIRMED)
        assert "private provider detail" not in message and "synthetic.invalid" not in message
        if failure == "server":
            assert message == source_continuations.UNCONFIRMED
        elif failure == "connection":
            assert message.startswith("The connection to the model failed after the data source step.")
        else:
            assert "incomplete or invalid reply" in message
    assert detail["interrupted_source_query_id"] is None
    assert not source_continuations.process_next()
    late = client.post(base + "/message", {"resume_source_query": pending["id"]}, content_type="application/json")
    assert late.status_code == 409
    assert len(calls) == (1 if failure == "crash" else 2)


@pytest.mark.parametrize("current", ["successful", "describe", "failed", "truncated", "expired", "revoked", "superseded"])
def test_cut_off_explanation_exposes_only_the_current_authorized_sql_result(
    source_context, executor, login, monkeypatch, current,
):
    from trellum.data.assistant_query import QueryExecutionError

    studio, actor, session, grant = source_context
    calls = []
    partial = "Partial explanation from the provider"
    malformed = "<tool_call><invalid-arguments/></tool_call>"
    followup = "A separate question"
    if current == "failed":
        executor.execute_query.side_effect = [
            executor.execute_query.return_value,
            QueryExecutionError("The synthetic read failed.", confirmed=True, cancelled=False),
        ]
    elif current == "truncated":
        complete = executor.execute_query.return_value
        executor.execute_query.side_effect = [complete, {**complete, "truncated": True}]

    def provider(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            yield source_call(grant, call_id="earlier")
        elif len(calls) == 2:
            name = "describe_source" if current == "describe" else "query_source"
            yield source_call(grant, name=name, call_id="current")
        elif len(calls) == 3:
            yield {"type": "text_delta", "text": partial}
            raise TransportError("protocol", malformed)
        elif current == "superseded":
            yield response([{"type": "text", "text": "A complete reply."}])

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    client, base, earlier = begin(source_context, login)
    assert source_queries.process_next(worker_id="test")
    assert source_continuations.process_next()

    before = client.get(base + "?status=1").json()
    query_id = before["source_pending"]["id"]
    assert query_id != earlier["id"]
    assert source_queries.process_next(worker_id="test")
    known_cost = LlmUsage.user_month_total(studio.org, actor)
    assert known_cost > 0
    assert source_continuations.process_next()
    assert not source_continuations.process_next()
    assert not source_queries.process_next(worker_id="test")
    assert len(calls) == 3
    assert SourceQuery.objects.filter(session=session).count() == 2
    assert executor.execute_query.call_count == (1 if current == "describe" else 2)
    assert LlmUsage.user_month_total(studio.org, actor) == known_cost

    job = SourceQuery.objects.get(pk=query_id)
    assert job.chat_resume_at is None
    log = AssistantTurnLog.objects.get(session=session, request_id=f"source-resume:{query_id}")
    assert log.outcome == AssistantTurnLog.ERROR and log.error_code == "cut_off"
    session.refresh_from_db()
    assert session.usage["cost_usd"] is None
    assert not session.in_flight_until and not session.state.get("_source_pending")
    assert [entry["content"] for entry in session.transcript if entry["role"] == "user"] == [QUESTION]
    assert partial not in str(session.state) and malformed not in str(session.state)
    evidence = [entry["provenance"] for entry in session.transcript
                if (entry.get("provenance") or {}).get("kind") == "source_query"]
    expected_ids = [earlier["id"]] + ([] if current in {"describe", "failed"} else [query_id])
    assert [entry["query_id"] for entry in evidence] == expected_ids

    late = client.post(base + "/message", {"resume_source_query": query_id}, content_type="application/json")
    assert late.status_code == 409
    assert len(calls) == 3
    if current == "expired":
        expire_query_result(job)
    elif current == "revoked":
        grant.users.clear()
    elif current == "superseded":
        reply = client.post(base + "/message", {"message": followup}, content_type="application/json")
        assert any(kind == "done" for kind, _ in frames(reply))

    detail = client.get(base)
    poll = client.get(base + "?status=1")
    if current == "revoked":
        assert detail.status_code == poll.status_code == 403
        assert query_id not in detail.content.decode()
        return
    assert detail.status_code == poll.status_code == 200
    assert set(poll.json()) == set(before)
    assert "interrupted_source_query_id" not in poll.json() and "transcript" not in poll.json()
    data = detail.json()
    if current != "superseded":
        assert data["source_continuation_error"] == poll.json()["source_continuation_error"] == (
            "The model reply was cut off after the data source step. "
            "The explanation outcome is unconfirmed. It cannot be safely repeated."
        )
    assert data["interrupted_source_query_id"] == (query_id if current == "successful" else None)
    if current == "successful":
        assert data["transcript"] == session.visible_transcript


def test_unconfirmed_describe_recovers_while_unconfirmed_query_still_discards(source_context, executor, settings, login, monkeypatch):
    """Worker lease expiry on read-only describe_source resumes with guidance instead of aborting chat."""
    studio, _, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio.org_id)]
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            yield source_call(grant, name="describe_source", call_id="desc-1")
        elif len(calls) == 2:
            # Verify the UNCONFIRMED describe error and recovery guidance reached the assistant.
            err_entry = next(e for e in reversed(messages) if e.get("tool_use_id") == "desc-1")
            assert err_entry["is_error"] is True
            assert source_queries.MSG_UNCONFIRMED in err_entry["result"]
            assert "Schema discovery did not complete" in err_entry["result"]
            # Immediately retry describe_source (must not be blocked by the 30s session UNCERTAINTY_HOLD).
            yield source_call(grant, name="describe_source", call_id="desc-2")
        elif len(calls) == 3:
            yield source_call(grant, name="query_source", call_id="query-1")
        else:
            yield response([{"type": "text", "text": "Total sales count is 42."}])

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    client, base, pending = begin(source_context, login)
    # Simulate the worker dying mid-describe so recover_expired() marks it UNCONFIRMED with MSG_UNCONFIRMED.
    SourceQuery.objects.filter(pk=pending["id"]).update(
        state=SourceQuery.RUNNING,
        started_at=timezone.now() - timedelta(seconds=60),
        lease_expires_at=timezone.now() - timedelta(seconds=1),
    )
    assert source_queries.recover_expired() == 1
    job = SourceQuery.objects.get(pk=pending["id"])
    assert job.state == SourceQuery.UNCONFIRMED and job.message == source_queries.MSG_UNCONFIRMED

    # Continuation must resume (not Discard) so the assistant retries describe_source and finishes.
    assert source_continuations.process_next()
    session.refresh_from_db()
    assert not session.state.get("_source_continuation_error")
    assert session.state["_source_pending"]["tool_use_id"] == "desc-2"

    # Run retry describe + query + final answer to completion.
    assert source_queries.process_next(worker_id="test")
    assert source_continuations.process_next()
    assert source_queries.process_next(worker_id="test")
    assert source_continuations.process_next()
    session.refresh_from_db()
    assert not session.state.get("_source_continuation_error")
    assert "42" in session.transcript[-1]["content"][0]["text"]
    assert len(calls) == 4

    # Contrast: an UNCONFIRMED data query must STILL discard and record _source_continuation_error.
    session2 = AssistantSession.objects.create(
        org=studio.org, studio=studio, user=source_context[1], purpose="workspace", title="query-unconfirmed",
    )
    qcalls = []

    def qprovider(*args, **kwargs):
        qcalls.append(1)
        assert len(qcalls) == 1
        yield source_call(grant, name="query_source", call_id="q-unc")

    monkeypatch.setattr(llm, "_adapter", lambda name: qprovider)
    base2 = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session2.pk}"
    ev2 = frames(client.post(base2 + "/message", {"message": QUESTION}, content_type="application/json"))
    p2 = next(e for k, e in ev2 if k == "source_wait")
    SourceQuery.objects.filter(pk=p2["id"]).update(
        state=SourceQuery.RUNNING,
        started_at=timezone.now() - timedelta(seconds=60),
        lease_expires_at=timezone.now() - timedelta(seconds=1),
    )
    assert source_queries.recover_expired() == 1
    assert source_continuations.process_next()
    session2.refresh_from_db()
    assert session2.state["_source_continuation_error"] == source_queries.MSG_UNCONFIRMED
    assert qcalls == [1]


def test_followup_query_timeout_degrades_promptly_with_derived_claims(source_context, executor, settings, login, monkeypatch):
    """When a follow-up query times out after revenue rows are already fetched, deliver figures + derived change promptly."""
    from trellum.data.assistant_query import QueryExecutionError

    studio, _, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio.org_id)]
    first_result = {
        "columns": ["report_date", "gross_revenue"],
        "rows": [["2026-12-13", 130019.26], ["2026-12-12", 166810.94]],
        "truncated": False,
        "elapsed_ms": 120,
        "query": "SELECT report_date, gross_revenue FROM analytics.sales",
        "executed_at": "2026-12-14T09:33:00+00:00",
    }
    executor.execute_query.side_effect = [
        first_result,
        QueryExecutionError("Vertica query exceeded its deadline.", confirmed=True, cancelled=False),
    ]
    calls = []

    def provider(config, messages, system, schemas, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            yield source_call(grant, name="query_source", call_id="rev-q")
        elif len(calls) == 2:
            yield source_call(grant, name="query_source", call_id="cmp-q")
        else:
            timeout_entry = next(e for e in reversed(messages) if e.get("tool_use_id") == "cmp-q")
            assert timeout_entry["is_error"] is True
            assert "This follow-up query timed out" in timeout_entry["result"]
            yield response([{"type": "text", "text": "Gross revenue was 130,019.26 vs 166,810.94 (-36,791.68, -22.06%). The follow-up query timed out."}])

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    client, base, _ = begin(source_context, login)
    for _ in range(2):
        assert source_queries.process_next(worker_id="test")
        assert source_continuations.process_next()
    session.refresh_from_db()
    assert not session.state.get("_source_continuation_error")
    detail = client.get(base).json()
    final_text = detail["transcript"][-1]["content"][0]["text"]
    assert "130,019.26" in final_text
    assert "-36,791.68" in final_text
    assert "-22.06%" in final_text


def test_reply_failure_reports_turn_limit_clearly():
    msg = source_continuations.reply_failure("turn_limit", None)
    assert "step limit" in msg
    assert msg.endswith(source_continuations.UNCONFIRMED)
