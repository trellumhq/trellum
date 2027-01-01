"""Synthetic execution identities only; no process or backend is started."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connections
from django.utils import timezone

from apps.assistant import agent_runs as runs, work
from apps.assistant.models import AgentRun, AgentExecutionReservation as Reservation, AssistantSession
from apps.assistant.tests.test_private_work import ctx, create, succeeded_query  # noqa: F401
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.orgs import personal_data

pytestmark = pytest.mark.django_db


@pytest.fixture
def admitted(ctx):
    w, r = create(ctx)
    run, created = runs.admit_run(w, r, kind="analysis", idempotency_key="one", **ctx)
    assert created
    return w, r, run


def claim(admitted, ctx):
    result = runs.claim_run(admitted[2], **ctx)
    assert result is not None
    return result


def finish(run, ctx, **kwargs):
    return runs.finish_run(run, lease_token=kwargs.pop("lease_token", run.lease_token),
                           state=kwargs.pop("state", "succeeded"),
                           verify_stopped=kwargs.pop("verify_stopped", lambda execution: execution == run.pk), **ctx, **kwargs)


def test_admission_idempotency_and_input_identity(ctx, admitted):
    w, r, run = admitted
    same, created = runs.admit_run(w, r, kind="analysis", idempotency_key="one", **ctx)
    assert same.pk == run.pk and not created and run.input_hash == r.source_hash
    with pytest.raises(runs.RunError, match="already used"):
        runs.admit_run(w, r, kind="repair", idempotency_key="one", **ctx)
    with pytest.raises(runs.RunCapacityReached):
        runs.admit_run(w, r, kind="analysis", idempotency_key="two", **ctx)
    run.input_hash = "x"
    with pytest.raises(ValidationError):
        run.save()


def test_claim_heartbeat_and_confirmed_success(ctx, admitted):
    run = claim(admitted, ctx)
    assert Reservation.objects.get(pk=run.pk).started
    assert runs.claim_run(run, **ctx) is None
    assert not runs.renew_lease(run, lease_token=uuid.uuid4(), **ctx)
    assert runs.renew_lease(run, lease_token=run.lease_token, **ctx)
    verifier = Mock(return_value=False)
    assert not finish(run, ctx, verify_stopped=verifier)
    verifier.assert_called_once_with(run.pk)
    assert Reservation.objects.filter(pk=run.pk).exists()
    assert finish(run, ctx)
    assert not Reservation.objects.exists()
    assert runs.run_status(run, **ctx)["state"] == "succeeded"
    assert not finish(run, ctx)


def test_running_cancel_fences_before_stop(ctx, admitted):
    run = claim(admitted, ctx)
    status = runs.request_cancel(run, **ctx)
    assert status["state"] == "unconfirmed" and status["cancel_requested"]
    assert Reservation.objects.get(pk=run.pk).stop_requested
    assert runs.pending_stops() == [{"id": run.pk, "lease_token": run.lease_token}]
    assert runs.pending_stops(after=run.pk) == []
    assert not runs.renew_lease(run, lease_token=run.lease_token, **ctx)
    verifier = Mock(return_value=True)
    assert not finish(run, ctx, verify_stopped=verifier)
    verifier.assert_not_called()
    assert not runs.reconcile_stopped(run.pk, verify_stopped=lambda execution: False)
    assert Reservation.objects.exists()
    assert runs.reconcile_stopped(run.pk, verify_stopped=lambda execution: execution == run.pk)
    assert runs.run_status(run, **ctx)["state"] == "cancelled"
    assert not Reservation.objects.exists()


def test_accepted_cancel_needs_no_remote_stop(ctx, admitted):
    run = admitted[2]
    assert runs.request_cancel(run, **ctx)["state"] == "cancelled"
    assert runs.claim_run(run, **ctx) is None
    assert not Reservation.objects.exists()


def test_accepted_ttl_fails_without_replay(ctx, admitted):
    run = admitted[2]
    # Immutable admission times are advanced through recovery's explicit clock.
    runs.recover_expired(now=timezone.now() + runs.ACCEPTED_TTL + timedelta(seconds=1))
    assert runs.run_status(run, **ctx)["state"] == "failed"
    assert runs.claim_run(run, **ctx) is None
    assert not Reservation.objects.exists()
    assert not runs.admit_run(admitted[0], admitted[1], kind="analysis", idempotency_key="one", **ctx)[1]


def test_claim_enforces_target_deadline_beyond_recovery_batch(ctx, admitted, monkeypatch):
    other_scope = ctx | {"session": AssistantSession.objects.create(
        user=ctx["actor"], studio=ctx["studio"], org=ctx["studio"].org, purpose="workspace")}
    w, r = create(other_scope)
    target, _ = runs.admit_run(w, r, kind="analysis", idempotency_key="other", **other_scope)
    deadline = timezone.now() + runs.ACCEPTED_TTL + timedelta(seconds=1)
    monkeypatch.setattr(runs, "RECOVERY_BATCH", 1)
    monkeypatch.setattr(runs.timezone, "now", lambda: deadline)

    assert runs.claim_run(target, **other_scope) is None
    target.refresh_from_db()
    assert target.state == AgentRun.FAILED and target.lease_token is None
    assert not Reservation.objects.filter(pk=target.pk).exists()


def test_rejected_admission_preserves_expired_execution_stop(ctx, admitted):
    run = claim(admitted, ctx)
    AgentRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    with pytest.raises(runs.RunCapacityReached):
        runs.admit_run(admitted[0], admitted[1], kind="analysis", idempotency_key="two", **ctx)

    run.refresh_from_db()
    assert run.state == AgentRun.UNCONFIRMED and run.lease_token is None
    assert Reservation.objects.get(pk=run.pk).stop_requested
    assert runs.pending_stops() == [{"id": run.pk, "lease_token": Reservation.objects.get(pk=run.pk).lease_token}]


def test_lease_expiry_never_releases_or_replays(ctx, admitted):
    run = claim(admitted, ctx)
    AgentRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    assert not finish(run, ctx)
    runs.recover_expired()
    assert runs.run_status(run, **ctx)["state"] == "unconfirmed"
    assert Reservation.objects.get().stop_requested
    assert runs.claim_run(run, **ctx) is None
    runs.recover_expired(now=timezone.now() + timedelta(days=365))
    assert Reservation.objects.exists()
    with pytest.raises(runs.RunCapacityReached):
        runs.admit_run(admitted[0], admitted[1], kind="analysis", idempotency_key="two", **ctx)
    assert runs.reconcile_stopped(run.pk, verify_stopped=lambda execution: execution == run.pk)
    assert runs.run_status(run, **ctx)["state"] == "failed"


@pytest.mark.parametrize("scope", ["work", "session", "user", "org", "personal_data"])
def test_reservation_outlives_erasure(ctx, admitted, scope, rf, settings):
    run = claim(admitted, ctx)
    if scope == "work":
        work.discard_work(admitted[0], **ctx)
    elif scope == "session":
        ctx["session"].delete()
    elif scope == "user":
        ctx["actor"].delete()
    elif scope == "org":
        ctx["studio"].org.delete()
    else:
        request = rf.post("/")
        request.user = ctx["actor"]
        personal_data.erase(request, ctx["actor"], ctx["studio"].org)
    assert not AgentRun.objects.filter(pk=run.pk).exists()
    reservation = Reservation.objects.get(pk=run.pk)
    assert reservation.started and reservation.stop_requested
    assert not runs.reconcile_stopped(uuid.uuid4(), verify_stopped=lambda execution: True)
    assert Reservation.objects.exists()
    assert not runs.reconcile_stopped(run.pk, verify_stopped=lambda execution: False)
    assert runs.reconcile_stopped(run.pk, verify_stopped=lambda execution: execution == run.pk)
    assert not Reservation.objects.exists()


def test_unstarted_erasure_releases_capacity(ctx, admitted):
    work.discard_work(admitted[0], **ctx)
    assert not Reservation.objects.exists()


def test_orphan_fleet_capacity_remains_occupied(ctx, admitted, settings):
    run = claim(admitted, ctx)
    work.discard_work(admitted[0], **ctx)
    ctx["session"] = AssistantSession.objects.create(
        user=ctx["actor"], studio=ctx["studio"], org=ctx["studio"].org, purpose="workspace")
    settings.TRELLUM_AGENT_RUN_FLEET_PENDING_LIMIT = 1
    w, r = create(ctx)
    with pytest.raises(runs.RunCapacityReached):
        runs.admit_run(w, r, kind="analysis", idempotency_key="new", **ctx)
    assert runs.reconcile_stopped(run.pk, verify_stopped=lambda execution: execution == run.pk)
    assert runs.admit_run(w, r, kind="analysis", idempotency_key="new", **ctx)[1]


@pytest.mark.parametrize("change", ["other_user", "other_chat", "other_studio", "inactive"])
def test_run_services_recheck_private_scope(ctx, admitted, member, other_studio, change):
    run = claim(admitted, ctx)
    if change == "other_user":
        ctx = ctx | {"actor": member}
    elif change == "other_chat":
        ctx = ctx | {"session": AssistantSession.objects.create(
            user=ctx["actor"], studio=ctx["studio"], org=ctx["studio"].org, purpose="workspace")}
    elif change == "other_studio":
        ctx = ctx | {"studio": other_studio}
    else:
        type(ctx["actor"]).objects.filter(pk=ctx["actor"].pk).update(is_active=False)
    for call in (lambda: runs.run_status(run, **ctx), lambda: runs.request_cancel(run, **ctx),
                 lambda: runs.renew_lease(run, lease_token=run.lease_token, **ctx),
                 lambda: finish(run, ctx), lambda: runs.claim_run(run, **ctx),
                 lambda: runs.admit_run(admitted[0], admitted[1], kind="analysis", idempotency_key="x", **ctx)):
        with pytest.raises(PermissionDenied):
            call()


def test_source_revocation_prevents_claim_renew_and_completion(source_context):
    studio, actor, session, grant = source_context
    ctx = {"studio": studio, "actor": actor, "session": session}
    query = succeeded_query(ctx, grant)
    w, r = create(ctx, source_query_ids=[query.pk])
    run, _ = runs.admit_run(w, r, kind="analysis", idempotency_key="one", **ctx)
    claimed = runs.claim_run(run, **ctx)
    grant.users.clear()
    assert not runs.renew_lease(run, lease_token=claimed.lease_token, **ctx)
    assert not finish(claimed, ctx)
    assert Reservation.objects.get().stop_requested
    assert runs.request_cancel(run, **ctx)["state"] == "unconfirmed"


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_concurrent_admission_enforces_one_execution_and_org_bound(studio, org_admin, settings):
    settings.TRELLUM_AGENT_RUN_ORG_PENDING_LIMIT = 2
    contexts = []
    inputs = []
    for _ in range(4):
        conversation = AssistantSession.objects.create(studio=studio, org=studio.org, user=org_admin, purpose="workspace")
        scope = {"studio": studio, "actor": org_admin, "session": conversation}
        w, r = create(scope)
        contexts.append(scope)
        inputs.append((w, r))

    def attempt(index):
        try:
            scope, (w, r) = contexts[index], inputs[index]
            return runs.admit_run(w, r, kind="analysis", idempotency_key="same", **scope)[0].pk
        except runs.RunCapacityReached:
            return None
        finally:
            connections.close_all()

    # Repeated same-chat calls must collapse, while other chats share the limit.
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, [0, 0, 0, 0, 1, 2, 3, 3]))
    assert len({r for r in results if r is not None}) == 2
    assert Reservation.objects.count() == 2
    assert AgentRun.objects.count() == 2
    assert AgentRun.objects.filter(session=contexts[0]["session"]).count() <= 1


def test_completion_atomically_pins_immutable_output(ctx, admitted):
    run = claim(admitted, ctx)
    output_files = [{"path": "result.py", "content": "answer = 42\n"}]
    assert finish(run, ctx, output_files=output_files)
    status = runs.run_status(run, **ctx)
    assert status["state"] == "succeeded" and status["output_revision"]
    payload = work.read_revision(admitted[0], status["output_revision"], **ctx)
    assert payload["files"] == output_files
    from apps.assistant.models import WorkRevision
    output = WorkRevision.objects.get(pk=status["output_revision"])
    assert output.parent_id == admitted[1].pk
    run.refresh_from_db()
    assert run.input_hash == admitted[1].source_hash
    assert not Reservation.objects.exists()


def test_cancelled_run_cannot_append_output(ctx, admitted):
    run = claim(admitted, ctx)
    runs.request_cancel(run, **ctx)
    assert not finish(run, ctx, output_files=[{"path": "late.py", "content": "late"}])
    assert admitted[0].revisions.count() == 1
    assert Reservation.objects.exists()


def test_cancellation_during_stop_verification_fences_output(ctx, admitted):
    run = claim(admitted, ctx)

    def verify_then_cancel(execution_id):
        assert execution_id == run.pk
        runs.request_cancel(run, **ctx)
        return True

    assert not finish(run, ctx, verify_stopped=verify_then_cancel,
                      output_files=[{"path": "late.py", "content": "late"}])
    assert admitted[0].revisions.count() == 1
    assert Reservation.objects.get(pk=run.pk).stop_requested


@pytest.mark.django_db(transaction=True)
def test_stop_verification_holds_no_database_transaction(ctx, admitted):
    from django.db import connection
    run = claim(admitted, ctx)

    def verify(execution_id):
        assert execution_id == run.pk
        assert not connection.in_atomic_block
        return True

    assert finish(run, ctx, verify_stopped=verify)
    w, r = create(ctx)
    pending, _ = runs.admit_run(w, r, kind="analysis", idempotency_key="stop", **ctx)
    run = runs.claim_run(pending, **ctx)
    runs.request_cancel(run, **ctx)
    assert not runs.reconcile_stopped(run.pk, lease_token=uuid.uuid4(), verify_stopped=verify)

    def verify_after_replacement(execution_id):
        assert verify(execution_id)
        Reservation.objects.filter(pk=run.pk).update(lease_token=uuid.uuid4())
        return True

    assert not runs.reconcile_stopped(run.pk, lease_token=run.lease_token, verify_stopped=verify_after_replacement)
    assert Reservation.objects.filter(pk=run.pk).exists()
    assert runs.reconcile_stopped(run.pk, verify_stopped=verify)


def test_completion_preserves_a_concurrent_owner_edit(ctx, admitted):
    run = claim(admitted, ctx)
    edited = work.append_revision(admitted[0], parent_revision=admitted[1],
                                   files=[{"path": "edit.py", "content": "owner edit"}], **ctx)
    with pytest.raises(work.WorkError, match="latest"):
        finish(run, ctx, output_files=[{"path": "late.py", "content": "late"}])
    assert admitted[0].revisions.count() == 2
    assert work.read_revision(admitted[0], edited, **ctx)["files"][0]["content"] == "owner edit"
    assert Reservation.objects.exists()


def test_lease_expiring_during_output_admission_rolls_back_output(ctx, admitted, monkeypatch):
    from apps.core.models import AuditLog
    run = claim(admitted, ctx)
    current = [timezone.now()]
    monkeypatch.setattr(runs.timezone, "now", lambda: current[0])
    append = work.append_revision
    def append_then_expire(*args, **kwargs):
        revision = append(*args, **kwargs)
        current[0] += timedelta(seconds=runs.LEASE_SECONDS + 1)
        return revision
    monkeypatch.setattr(work, "append_revision", append_then_expire)
    assert not finish(run, ctx, output_files=[{"path": "late.py", "content": "late"}])
    assert admitted[0].revisions.count() == 1
    run.refresh_from_db()
    assert run.state == AgentRun.RUNNING and run.output_revision_id is None
    assert Reservation.objects.exists()
    assert AuditLog.objects.filter(action="assistant.work_changed").count() == 1


def test_output_inherits_and_unions_trusted_input_evidence(source_context):
    studio, actor, session, grant = source_context
    scope = {"studio": studio, "actor": actor, "session": session}
    q1, q2 = succeeded_query(scope, grant), succeeded_query(scope, grant)
    w, r = create(scope, source_query_ids=[q1.pk])
    run, _ = runs.admit_run(w, r, kind="analysis", idempotency_key="one", **scope)
    claimed = runs.claim_run(run, **scope)
    assert finish(claimed, scope, output_files=[{"path": "result.py", "content": "answer = 42"}], source_query_ids=[q2.pk])
    run.refresh_from_db()
    assert {p["id"] for p in run.output_revision.provenance} == {str(q1.pk), str(q2.pk)}
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        work.read_revision(w, run.output_revision_id, **scope)
