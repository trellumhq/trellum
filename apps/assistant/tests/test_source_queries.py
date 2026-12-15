"""Synthetic PostgreSQL admission and mocked external execution."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connections
from django.utils import timezone

from apps.assistant import source_queries as service
from apps.assistant.models import AssistantSession, SourceQuery as Job
from apps.assistant.tests.test_source_access import source_context  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def executor(monkeypatch):
    result = {"columns": ["total"], "rows": [[42]], "truncated": False, "elapsed_ms": 1,
              "query": "SELECT count(*) FROM analytics.sales", "executed_at": "2026-11-01T12:00:00+00:00"}
    mock = SimpleNamespace(validate_query=Mock(side_effect=lambda sql, relations: sql.strip()),
                           execute_query=Mock(return_value=result), describe_source=Mock(return_value=result))
    monkeypatch.setattr(service, "_executor", lambda: mock)
    return mock


def admit(ctx, key="key", sql="SELECT count(*) FROM analytics.sales", kind="query", session=None):
    studio, user, conversation, grant = ctx
    return service.admit(studio=studio, actor=user, session=session or conversation, grant_id=grant.pk,
                         sql=sql, kind=kind, idempotency_key=key)


def public(job, ctx):
    return service.public_result(job, studio=ctx[0], actor=ctx[1], session=ctx[2])


def cancel(job, ctx):
    return service.request_cancel(job, studio=ctx[0], actor=ctx[1], session=ctx[2])


def test_idempotency_and_sql_validation(source_context, executor):
    job, created = admit(source_context)
    assert created
    same, created = admit(source_context)
    assert same.pk == job.pk and not created
    with pytest.raises(service.QueryAdmissionError, match="another source read"):
        admit(source_context, sql="SELECT 2 FROM analytics.sales")
    with pytest.raises(service.PendingLimitReached) as exc:
        admit(source_context, key="other")
    assert exc.value.scope == "session"
    executor.validate_query.assert_called()
    executor.execute_query.assert_not_called()


@pytest.mark.parametrize("key,sql,kind", [("", "SELECT 1", "query"), ("k" * 81, "SELECT 1", "query"), ("a b", "SELECT 1", "query"), ("key", "x" * 16385, "query"), ("key", "SELECT 1", "describe"), ("key", "", "unknown")])
def test_invalid_admission(source_context, executor, key, sql, kind):
    with pytest.raises(service.QueryAdmissionError):
        admit(source_context, key, sql, kind)
    assert not Job.objects.exists()


def test_worker_success_and_fresh_delivery(source_context, executor):
    job, _ = admit(source_context)
    assert public(job, source_context)["state"] == Job.ACCEPTED
    assert "result" not in public(job, source_context)
    assert service.process_next(worker_id="synthetic-worker")
    payload = public(job, source_context)
    assert payload["state"] == Job.SUCCEEDED and payload["result"]["rows"] == [[42]]
    assert executor.validate_query.call_count == 2
    _, kwargs = executor.execute_query.call_args
    assert kwargs["timeout_seconds"] == 25 and kwargs["max_rows"] == service.MAX_QUERY_ROWS and kwargs["max_bytes"] == service.MAX_RESULT_BYTES
    info = executor.execute_query.call_args.args[0]
    assert "connect_timeout" not in info
    assert not service.process_next(worker_id="other")
    source_context[3].users.clear()
    with pytest.raises(PermissionDenied):
        public(job, source_context)


def test_describe_uses_trusted_executor_path(source_context, executor):
    job, _ = admit(source_context, sql="", kind="describe")
    service.process_next(worker_id="worker")
    executor.validate_query.assert_not_called()
    executor.execute_query.assert_not_called()
    assert executor.describe_source.call_args.args[1] == ["*"]
    assert public(job, source_context)["state"] == Job.SUCCEEDED


def test_expiry_between_authorization_and_payload_read_is_not_an_empty_success(source_context, executor, monkeypatch):
    from django.db import transaction
    from apps.assistant import storage, work

    job, _ = admit(source_context)
    assert service.process_next(worker_id='synthetic-worker')
    job.refresh_from_db()
    storage.release(source_context[2], provider=True)
    original = service._authorized_job

    def expire_after_authorization(*args, **kwargs):
        authorized = original(*args, **kwargs)
        assert authorized.result_expired_at is None
        assert 'result' in authorized.get_deferred_fields()
        # Deterministically interleave the sanctioned erase between the two
        # reads. No thread scheduling or sleeps are needed to expose the race.
        with transaction.atomic():
            work.lock_scope()
            assert Job.objects.all()._erase_generated_result(identity=job.pk,
                expired_at=timezone.now(), digest=job.result_digest,
                byte_count=job.result_byte_count) == 1
        return authorized

    monkeypatch.setattr(service, '_authorized_job', expire_after_authorization)
    payload = public(job, source_context)
    assert payload['state'] == Job.SUCCEEDED
    assert payload.get('data_expired') is True and 'result' not in payload
    assert payload['result_digest'] == job.result_digest
    assert payload['result_byte_count'] == job.result_byte_count


@pytest.mark.parametrize("stage", ["before", "during", "delivery"])
def test_revocation_and_config_changes(source_context, executor, stage, assistant_config):
    job, _ = admit(source_context)

    def revoke(*args, **kwargs):
        type(assistant_config).objects.filter(pk=assistant_config.pk).update(config_revision=99)
        assert kwargs["cancelled"]()
        return executor.describe_source.return_value

    if stage == "before":
        source_context[3].users.clear()
    elif stage == "during":
        executor.execute_query.side_effect = revoke
    service.process_next(worker_id="worker")
    if stage == "before":
        executor.execute_query.assert_not_called()
    if stage == "delivery":
        type(assistant_config).objects.filter(pk=assistant_config.pk).update(config_revision=99)
    with pytest.raises(PermissionDenied):
        public(job, source_context)
    job.refresh_from_db()
    if stage != "delivery":
        assert job.result == {}


def test_cancel_accepted_and_running(source_context, executor):
    job, _ = admit(source_context)
    assert cancel(job, source_context)["state"] == Job.CANCELLED
    assert not service.process_next(worker_id="worker")
    second, _ = admit(source_context, key="second")

    def execute(*args, **kwargs):
        kwargs["on_started"](12345)
        state = cancel(second, source_context)
        assert state["state"] == Job.RUNNING and state["cancel_requested"]
        return executor.describe_source.return_value

    executor.execute_query.side_effect = execute
    service.process_next(worker_id="worker")
    second.refresh_from_db()
    assert second.state == Job.CANCELLED and second.backend_pid == 12345 and not second.result


def test_executor_error_is_safe_and_holds_capacity(source_context, executor, settings):
    settings.TRELLUM_CHAT_SESSION_RECOVERY_BYTES = 8 * 1024 * 1024
    job, _ = admit(source_context)
    executor.execute_query.side_effect = RuntimeError("password=secret SELECT private FROM hidden")
    service.process_next(worker_id="worker")
    job.refresh_from_db()
    assert job.state == Job.UNCONFIRMED and job.result == {}
    assert "secret" not in job.message and "private" not in job.message
    with pytest.raises(service.PendingLimitReached):
        admit(source_context, key="second")
    Job.objects.filter(pk=job.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    from apps.assistant.storage import StorageError
    # Lease expiry is not factual stop evidence. The independent byte closure
    # allowance remains held and cannot be spent on a second admission.
    with pytest.raises(StorageError):
        admit(source_context, key="second")
    assert executor.execute_query.call_count == 1


def test_recovery_ttl_and_no_lease_replay(source_context, executor):
    job, _ = admit(source_context)
    Job.objects.filter(pk=job.pk).update(accepted_at=timezone.now() - service.ACCEPTED_TTL - timedelta(seconds=1))
    assert service.recover_expired() == 1
    assert public(job, source_context)["state"] == Job.FAILED
    second, _ = admit(source_context, key="second")
    Job.objects.filter(pk=second.pk).update(state=Job.RUNNING, lease_expires_at=timezone.now() - timedelta(seconds=1))
    assert service.recover_expired() == 1
    assert public(second, source_context)["state"] == Job.UNCONFIRMED
    assert not service.process_next(worker_id="worker")
    executor.execute_query.assert_not_called()


def test_stale_lease_cannot_publish(source_context, executor):
    job, _ = admit(source_context)

    def execute(*args, **kwargs):
        Job.objects.filter(pk=job.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        service.recover_expired()
        return executor.describe_source.return_value

    executor.execute_query.side_effect = execute
    service.process_next(worker_id="worker")
    assert public(job, source_context)["state"] == Job.UNCONFIRMED
    job.refresh_from_db()
    assert not job.result


def test_results_and_ownership_are_bounded(source_context, executor, member):
    job, _ = admit(source_context)
    executor.execute_query.return_value["rows"] = [["x" * (service.MAX_RESULT_BYTES + 1)]]
    service.process_next(worker_id="worker")
    job.refresh_from_db()
    assert job.state == Job.FAILED and not job.result
    with pytest.raises(PermissionDenied):
        service.public_result(job, actor=member, studio=source_context[0], session=source_context[2])


def test_large_query_preserves_full_snapshot_with_compact_preview(source_context, executor):
    import json as _json
    from apps.assistant import query_recipes, source_tools

    rows = [[i, f"2026-10-{(i % 28) + 1:02d}", "US", "organic", i * 10.5, i % 7, i % 3, i % 5, i % 11, i % 13, i % 17, i % 19, i % 23, i % 29]
            for i in range(5000)]
    cols = [f"c{i}" for i in range(14)]
    executor.execute_query.return_value = {
        "columns": cols, "rows": rows, "truncated": False, "elapsed_ms": 12,
        "query": "SELECT * FROM analytics.sales", "executed_at": "2026-11-01T12:00:00+00:00",
    }
    job, _ = admit(source_context)
    assert service.process_next(worker_id="worker")
    job.refresh_from_db()
    assert job.state == Job.SUCCEEDED
    assert len(job.result["rows"]) == 5000
    snap = _json.loads(query_recipes.snapshot_bytes(job.result))
    assert len(snap["rows"]) == 5000

    payload = public(job, source_context)
    res = payload["result"]
    assert len(res["rows"]) == service.PREVIEW_ROWS
    assert res["total_rows"] == 5000
    assert res["preview_truncated"] is True
    assert res["truncated"] is False
    assert res["snapshot_available"] is True

    ev = source_tools.evidence(job, payload)
    assert ev["rows_returned"] == 5000
    assert len(ev["rows"]) == service.PREVIEW_ROWS
    assert ev["preview_truncated"] is True

    # Describe keeps all columns (up to MAX_DESCRIBE_ROWS) visible to the model.
    desc_rows = [["analytics", "sales", f"col_{i}", "text", "YES"] for i in range(120)]
    executor.describe_source.return_value = {
        "columns": ["table_schema", "table_name", "column_name", "data_type", "is_nullable"],
        "rows": desc_rows, "truncated": False, "elapsed_ms": 3,
        "query": "DESCRIBE", "executed_at": "2026-11-01T12:00:00+00:00",
    }
    djob, _ = admit(source_context, key="desc-120", sql="", kind="describe")
    assert service.process_next(worker_id="worker")
    dpayload = public(djob, source_context)
    assert len(dpayload["result"]["rows"]) == 120
    assert dpayload["result"]["preview_truncated"] is False


def test_pending_limits_pool_and_retention(source_context, executor, settings):
    studio, user, _, _ = source_context
    job, _ = admit(source_context)
    assert not service.process_next(worker_id="wrong-pool", pools=["large"])
    settings.TRELLUM_SOURCE_QUERY_ORG_PENDING_LIMIT = 1
    other_session = AssistantSession.objects.create(org=studio.org, studio=studio, user=user, purpose="workspace")
    with pytest.raises(service.PendingLimitReached) as exc:
        admit(source_context, "second", session=other_session)
    assert exc.value.scope == "org"
    settings.TRELLUM_SOURCE_QUERY_ORG_PENDING_LIMIT = 4
    settings.TRELLUM_SOURCE_QUERY_FLEET_PENDING_LIMIT = 1
    with pytest.raises(service.PendingLimitReached) as exc:
        admit(source_context, "second", session=other_session)
    assert exc.value.scope == "fleet"
    Job.objects.filter(pk=job.pk).update(state=Job.SUCCEEDED, accepted_at=timezone.now() - service.KEY_RETENTION - timedelta(seconds=1), result={"old": "data"})
    replacement, created = admit(source_context)
    assert created and replacement.pk != job.pk
    job.refresh_from_db()
    assert job.idempotency_key == "" and job.result == {"old": "data"}


def test_audit_does_not_store_sql_credentials_or_data(source_context, executor):
    from apps.core.models import AuditLog
    admit(source_context)
    service.process_next(worker_id="worker")
    entries = list(AuditLog.objects.filter(action__startswith="assistant.source_").values_list("metadata", flat=True))
    assert len(entries) == 2
    assert all("sql" not in entry and "result" not in entry for entry in entries)
    assert "test-only" not in str(entries)


@pytest.mark.django_db(transaction=True)
def test_concurrent_admission_is_atomic(source_context, executor):
    from threading import Barrier
    barrier = Barrier(2)

    def submit(key):
        try:
            barrier.wait(timeout=5)
            try:
                return admit(source_context, key)[0].pk
            except service.PendingLimitReached:
                return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["a", "b"]))
    assert sum(r is not None for r in results) == 1
    assert Job.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_two_workers_claim_once(source_context, executor):
    admit(source_context)
    from threading import Barrier
    barrier = Barrier(2)

    def run(worker):
        try:
            barrier.wait(timeout=5)
            return service.process_next(worker_id=worker)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, ["a", "b"])) == [False, True]
    assert executor.execute_query.call_count == 1


@pytest.mark.django_db(transaction=True)
def test_worker_service_lifecycle(source_context, executor):
    from threading import Event
    completed = Event()
    real_finish = service._finish

    def finish(*args, **kwargs):
        value = real_finish(*args, **kwargs)
        completed.set()
        return value

    from unittest.mock import patch
    admit(source_context)
    assert service.start_for_worker(is_runner=False, pools=[], worker_id="coordinator") is None
    with patch.object(service, "_finish", side_effect=finish):
        thread = service.start_for_worker(is_runner=True, pools=[], worker_id="worker")
        try:
            assert completed.wait(5)
        finally:
            thread.stop()
    assert not thread.is_alive()
    assert Job.objects.get().state == Job.SUCCEEDED


def test_on_started_rechecks_revocation_before_sql(source_context, executor):
    job, _ = admit(source_context)

    def execute(*args, **kwargs):
        source_context[3].users.clear()
        kwargs["on_started"](12345)
        pytest.fail("Revoked source SQL must not execute")

    executor.execute_query.side_effect = execute
    service.process_next(worker_id="worker")
    job.refresh_from_db()
    assert job.state == Job.FAILED and job.backend_pid is None and not job.result


def test_invalid_query_identifier_is_safely_denied(source_context):
    with pytest.raises(PermissionDenied):
        public("not-a-uuid", source_context)


@pytest.mark.parametrize("confirmed,cancelled,expected", [(True, True, Job.CANCELLED), (True, False, Job.FAILED), (False, False, Job.UNCONFIRMED)])
def test_executor_completion_classification(source_context, executor, confirmed, cancelled, expected):
    from trellum.data.assistant_query import QueryExecutionError
    job, _ = admit(source_context)
    executor.execute_query.side_effect = QueryExecutionError("Safe outcome.", confirmed=confirmed, cancelled=cancelled)
    service.process_next(worker_id="worker")
    job.refresh_from_db()
    assert job.state == expected


def test_mid_turn_grant_revocation_records_failed_and_audit(source_context, executor, monkeypatch):
    from apps.core.models import AuditLog
    from trellum.data.assistant_query import QueryExecutionError

    clock = [100.0]
    monkeypatch.setattr(service.time, "monotonic", lambda: clock[0])
    job, _ = admit(source_context)

    def revoke_during_run(*args, **kwargs):
        source_context[3].users.clear()
        clock[0] += 1.0
        assert kwargs["cancelled"]() is True
        raise QueryExecutionError("Query cancelled.", confirmed=True, cancelled=True)

    executor.execute_query.side_effect = revoke_during_run
    assert service.process_next(worker_id="worker") is True
    job.refresh_from_db()
    assert job.state == Job.FAILED
    assert job.message == service.MSG_REVOKED
    entry = AuditLog.objects.filter(action="assistant.source_finished").order_by("-id").first()
    assert entry is not None and entry.outcome == "failure"
    assert entry.metadata["query_id"] == str(job.pk)


def test_finish_truncates_overlong_message(source_context, executor):
    from trellum.data.assistant_query import QueryRejected

    job, _ = admit(source_context)
    executor.execute_query.side_effect = QueryRejected("x" * 350)
    assert service.process_next(worker_id="worker") is True
    job.refresh_from_db()
    assert job.state == Job.FAILED
    assert len(job.message) == 200
    assert job.result == {}


def test_source_query_failure_logs_safe_warning_without_secrets(source_context, executor, caplog):
    import logging

    job, _ = admit(source_context)
    executor.execute_query.side_effect = RuntimeError("password=top-secret-value SELECT * FROM private")
    with caplog.at_level(logging.WARNING, logger="apps.assistant.source_queries"):
        assert service.process_next(worker_id="worker") is True
    job.refresh_from_db()
    assert job.state == Job.UNCONFIRMED
    assert job.message == service.MSG_FAILED
    warnings = [r.getMessage() for r in caplog.records if "source_query failed" in r.getMessage()]
    assert len(warnings) == 1
    assert f"query_id={job.pk}" in warnings[0]
    assert "engine=postgres" in warnings[0]
    assert "reason=unconfirmed" in warnings[0]
    assert "error_class=RuntimeError" in warnings[0]
    assert "top-secret-value" not in warnings[0]
    assert "SELECT *" not in warnings[0]


@pytest.mark.parametrize("confirmed,cancelled,message,expected_reason", [
    (True, False, "Vertica query exceeded its deadline.", "timeout"),
    (True, False, "Vertica query failed.", "execution_error"),
    (True, True, "Vertica returned a terminal cancellation response.", "cancelled"),
    (False, False, "Remote completion is unconfirmed.", "unconfirmed"),
])
def test_source_query_failure_logs_safe_reason_categories(
    source_context, executor, caplog, confirmed, cancelled, message, expected_reason,
):
    import logging
    from trellum.data.assistant_query import QueryExecutionError

    job, _ = admit(source_context, key=f"reason-{expected_reason}")
    executor.execute_query.side_effect = QueryExecutionError(message, confirmed=confirmed, cancelled=cancelled)
    with caplog.at_level(logging.WARNING, logger="apps.assistant.source_queries"):
        assert service.process_next(worker_id="worker") is True
    warnings = [r.getMessage() for r in caplog.records if "source_query failed" in r.getMessage()]
    assert len(warnings) == 1
    assert f"reason={expected_reason}" in warnings[0]
    assert message not in warnings[0]
