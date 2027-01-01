"""Database-only run lifecycle. No executor is installed or invoked here.

Worker interfaces are INTERNAL, never HTTP/tool parameters. In particular,
``verify_stopped`` must be a trusted controller's bounded backend lookup for the
exact UUID, never a client boolean or a model assertion. An expired lease is not
termination evidence. Recovery requests a stop and never retries execution.
"""
from __future__ import annotations

import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.audit import audit_system
from . import work as sources
from .run_models import AgentExecutionReservation as Reservation, AgentRun as Run

ACCEPTED_TTL = timedelta(minutes=5)
LEASE_SECONDS = 30
RECOVERY_BATCH = 100
KINDS = {"analysis", "report", "repair"}


class RunError(ValueError):
    pass


class RunCapacityReached(RunError):
    pass


class _FencedOutput(Exception):
    pass


def _audit(run, event):
    audit_system("assistant.run_changed", org=run.org, execution_id=str(run.pk),
                 conversation_id=run.session_id, user_id=run.user_id,
                 state=run.state, event=event)


def _authorized(run, *, studio, actor, session):
    current, user, conversation = sources.context(studio=studio, actor=actor, session=session)
    try:
        fresh = Run.objects.select_related("org").get(
            pk=getattr(run, "pk", run), studio=current, user=user, session=conversation, org_id=current.org_id,
        )
    except (Run.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(sources.DENIED) from None
    from .private_run_models import PrivateRunContinuation
    if PrivateRunContinuation.objects.filter(run_id=fresh.pk).exists():
        from .private_runs import authority
        authority(studio=current, actor=user, session=conversation)
        if fresh.state in (Run.ACCEPTED, Run.RUNNING):
            pending = (conversation.state or {}).get('_private_run_pending') or {}
            if pending.get('id') != str(fresh.pk):
                raise PermissionDenied('The originating private continuation expired or was erased.')
    return fresh, current, user, conversation


def _input(run, current, user, conversation):
    from apps.studios.repository_readiness import repository_ready
    if not repository_ready(current):
        raise PermissionDenied("The studio repository is unavailable for saved work.")
    work = sources._work(run.work_id, current, user, conversation)
    revision = sources._revision(run.input_revision_id, work)
    if revision.source_hash != run.input_hash:
        raise PermissionDenied(sources.DENIED)
    sources.provenance_for((), inherited=revision.provenance, studio=current, actor=user, session=conversation)
    return revision


def _fence(run):
    run.lease_token, run.lease_expires_at = None, None


def _save_state(run):
    run.save(update_fields=["state", "lease_token", "lease_expires_at", "cancel_requested", "finished_at"])


def _expire_run(run, now):
    if run.state == Run.ACCEPTED:
        # Claim and recovery share the admission lock. No launch was possible.
        run.state = Run.FAILED
        Reservation.objects.filter(pk=run.pk, started=False).delete()
        run.finished_at = now
    else:
        run.state = Run.UNCONFIRMED
        Reservation.objects.filter(pk=run.pk).update(stop_requested=True)
    _fence(run)
    _save_state(run)
    _audit(run, "expired")


@transaction.atomic
def recover_expired(*, now=None):
    """Finite recovery; started reservations have no clock-based release."""
    sources.lock_scope()
    now = now or timezone.now()
    rows = list(Run.objects.select_for_update(skip_locked=True).filter(
        Q(state=Run.ACCEPTED, accepted_at__lte=now - ACCEPTED_TTL)
        | Q(state=Run.RUNNING, lease_expires_at__lte=now)
    ).order_by("accepted_at")[:RECOVERY_BATCH])
    for run in rows:
        _expire_run(run, now)
    return len(rows)


def admit_run(work, revision, *, kind, idempotency_key, studio, actor, session):
    """Internal admission returns (run, created); no queue consumer is implied.

    Runtime integration must gate its public POST on verified backend readiness.
    This module deliberately supplies no run POST, worker loop or default backend.
    """
    # Recovery must survive a rejected admission. Keep its transaction outside
    # the admission savepoint; a capacity error must not undo a stop request.
    recover_expired()
    return _admit_run(work, revision, kind=kind, idempotency_key=idempotency_key,
                      studio=studio, actor=actor, session=session)


@transaction.atomic
def _admit_run(work, revision, *, kind, idempotency_key, studio, actor, session):
    sources.lock_scope()
    from .purposes import require_workspace
    require_workspace(session)
    current, user, conversation = sources.context(studio=studio, actor=actor, session=session)
    sources.require_repository(current)
    if not isinstance(kind, str) or kind not in KINDS or not isinstance(idempotency_key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", idempotency_key):
        raise RunError("Provide a supported run kind and a valid request key.")
    fresh_work = sources._work(work, current, user, conversation)
    input_revision = sources._revision(revision, fresh_work)
    sources.provenance_for((), inherited=input_revision.provenance, studio=current, actor=user, session=conversation)
    fingerprint = sources.digest({"kind": kind, "revision": str(input_revision.pk), "hash": input_revision.source_hash, "work": str(fresh_work.pk)})
    existing = Run.objects.filter(session=conversation, idempotency_key=idempotency_key).first()
    if existing is not None:
        if existing.fingerprint != fingerprint:
            raise RunError("This request key was already used for another run.")
        return existing, False
    # Reservations count accepted work too. Orphan reservations still occupy all
    # their original scopes, even after content/account/tenant erasure.
    occupied = Reservation.objects.all()
    if occupied.filter(conversation_id=conversation.pk).exists():
        raise RunCapacityReached("This conversation already has an outstanding execution.")
    for rows, name, default in (
        (occupied.filter(organization_id=current.org_id), "ORG", 4),
        (occupied.filter(actor_id=user.pk), "ACTOR", 4),
        (occupied, "FLEET", 32),
    ):
        if rows.count() >= max(1, min(int(getattr(settings, f"TRELLUM_AGENT_RUN_{name}_PENDING_LIMIT", default)), 1024)):
            raise RunCapacityReached("Execution capacity is occupied; termination may still need confirmation.")
    # Bound durable request metadata as well as live executions. Deliberate work
    # discard/erasure is the only operation that drops its idempotency history.
    if Run.objects.filter(org_id=current.org_id).count() >= max(1, int(getattr(settings, "TRELLUM_AGENT_RUN_ORG_RECORD_LIMIT", 8192))):
        raise RunCapacityReached("Run history storage is full; discard unneeded work.")
    from .models import AssistantSession
    AssistantSession.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
    run = Run.objects.create(work=fresh_work, input_revision=input_revision, input_hash=input_revision.source_hash,
                             session=conversation, studio=current, org_id=current.org_id, user=user,
                             kind=kind, idempotency_key=idempotency_key, fingerprint=fingerprint)
    Reservation.objects.create(id=run.pk, organization_id=current.org_id, studio_id=current.pk,
                               actor_id=user.pk, conversation_id=conversation.pk)
    _audit(run, "accepted")
    return run, True


@transaction.atomic
def claim_run(run, *, studio, actor, session):
    """Persist a unique lease BEFORE any external start; never reclaims a run."""
    sources.lock_scope()
    fresh, current, user, conversation = _authorized(run, studio=studio, actor=actor, session=session)
    # A fleet recovery batch may not reach this run. Enforce the target's own
    # deadline under the admission lock before issuing any execution lease.
    now = timezone.now()
    if fresh.state == Run.ACCEPTED and fresh.accepted_at <= now - ACCEPTED_TTL:
        _expire_run(fresh, now)
        return None
    if fresh.state != Run.ACCEPTED or fresh.cancel_requested:
        return None
    _input(fresh, current, user, conversation)
    reservation = Reservation.objects.select_for_update().filter(pk=fresh.pk, started=False, stop_requested=False).first()
    if reservation is None:
        return None
    fresh.state, fresh.lease_token = Run.RUNNING, uuid.uuid4()
    fresh.lease_expires_at = timezone.now() + timedelta(seconds=LEASE_SECONDS)
    reservation.started, reservation.lease_token = True, fresh.lease_token
    reservation.save(update_fields=["started", "lease_token"])
    _save_state(fresh)
    _audit(fresh, "claimed")
    return fresh


def _live(run, lease_token):
    return (run.state == Run.RUNNING and not run.cancel_requested and run.lease_token is not None
            and str(run.lease_token) == str(lease_token) and run.lease_expires_at > timezone.now())


@transaction.atomic
def renew_lease(run, *, lease_token, studio, actor, session):
    sources.lock_scope()
    fresh, current, user, conversation = _authorized(run, studio=studio, actor=actor, session=session)
    if not _live(fresh, lease_token):
        return False
    try:
        _input(fresh, current, user, conversation)
    except PermissionDenied:
        _cancel(fresh)
        return False
    fresh.lease_expires_at = timezone.now() + timedelta(seconds=LEASE_SECONDS)
    fresh.save(update_fields=["lease_expires_at"])
    return True


def run_status(run, *, studio, actor, session):
    fresh, _, _, _ = _authorized(run, studio=studio, actor=actor, session=session)
    recover_expired()
    fresh.refresh_from_db()
    return {"id": str(fresh.pk), "state": fresh.state, "kind": fresh.kind,
            "input_revision": str(fresh.input_revision_id), "input_hash": fresh.input_hash,
            "cancel_requested": fresh.cancel_requested,
            "output_revision": str(fresh.output_revision_id) if fresh.output_revision_id else None}


def _cancel(run):
    if run.state not in (Run.ACCEPTED, Run.RUNNING, Run.UNCONFIRMED):
        return
    run.cancel_requested = True
    if run.state == Run.ACCEPTED:
        Reservation.objects.filter(pk=run.pk, started=False).delete()
        run.state, run.finished_at = Run.CANCELLED, timezone.now()
    else:
        Reservation.objects.filter(pk=run.pk).update(stop_requested=True)
        run.state = Run.UNCONFIRMED
    _fence(run)
    _save_state(run)
    _audit(run, "cancel_requested")


@transaction.atomic
def request_cancel(run, *, studio, actor, session):
    sources.lock_scope()
    fresh, _, _, _ = _authorized(run, studio=studio, actor=actor, session=session)
    _cancel(fresh)
    return {"id": str(fresh.pk), "state": fresh.state, "cancel_requested": fresh.cancel_requested}


def _confirmed(execution_id, verify_stopped):
    if not callable(verify_stopped):
        raise RunError("A trusted termination verifier is required.")
    # The controller adapter must positively establish this exact UUID stopped,
    # including an ambiguous start. Missing backend records alone are not proof.
    return verify_stopped(execution_id) is True


def finish_run(run, *, lease_token, state, verify_stopped, studio, actor, session,
               output_files=None, source_query_ids=(), candidate_output=None):
    """Current lease + authority + confirmed stop, then atomically admit output.

    Trusted orchestration supplies all accessed source-query evidence. Runtime
    outputs MUST enter through this interface, never ordinary append_revision.
    A changed work head is a conflict; completion never overwrites a later edit.
    """
    fresh, _, _, _ = _authorized(run, studio=studio, actor=actor, session=session)
    if state not in (Run.SUCCEEDED, Run.FAILED) or not _live(fresh, lease_token):
        return False
    # Termination evidence must be permanent for this identity. Check it before
    # taking database locks, then reload authority and the lease under the lock.
    if not _confirmed(fresh.pk, verify_stopped):
        return False
    return _finish_run(fresh.pk, lease_token=lease_token, state=state, studio=studio,
                       actor=actor, session=session, output_files=output_files,
                       source_query_ids=source_query_ids, candidate_output=candidate_output)


@transaction.atomic
def _finish_run(run, *, lease_token, state, studio, actor, session,
                output_files, source_query_ids, candidate_output=None):
    sources.lock_scope()
    fresh, current, user, conversation = _authorized(run, studio=studio, actor=actor, session=session)
    if state not in (Run.SUCCEEDED, Run.FAILED) or not _live(fresh, lease_token):
        return False
    try:
        _input(fresh, current, user, conversation)
    except PermissionDenied:
        _cancel(fresh)
        return False
    reservation = Reservation.objects.filter(pk=fresh.pk, started=True, lease_token=fresh.lease_token).first()
    if reservation is None:
        return False
    if candidate_output is not None and (state != Run.SUCCEEDED or output_files is not None):
        raise RunError("Candidates require a separate successful output admission.")
    if output_files is not None and state != Run.SUCCEEDED:
        raise RunError("Only successful completion may admit a source revision.")
    # A savepoint prevents an expired lease from committing an output revision
    # or its audit entry while returning a fenced result to the controller.
    try:
        with transaction.atomic():
            if candidate_output is not None:
                from .analysis_candidates import admit
                admit(fresh, candidate_output, studio=current, actor=user, session=conversation)
            if output_files is not None:
                output = sources.append_revision(
                    fresh.work_id, parent_revision=fresh.input_revision_id, files=output_files,
                    source_query_ids=source_query_ids, studio=current, actor=user, session=conversation,
                )
                fresh.output_revision = output
            if not _live(fresh, lease_token):
                raise _FencedOutput
            fresh.state, fresh.finished_at = state, timezone.now()
            _fence(fresh)
            _save_state(fresh)
            if output_files is not None:
                fresh.save(update_fields=["output_revision"])
            reservation.delete()
    except _FencedOutput:
        return False
    _audit(fresh, "finished")
    return True


def reconcile_stopped(execution_id, *, verify_stopped, lease_token=None):
    """Trusted controller-only cleanup, including reservations with no content.

    No actor exists after erasure. This interface has no user-facing route and
    returns no private content. Do not expose verifier selection to clients.
    """
    reservations = Reservation.objects.filter(pk=execution_id, started=True)
    if lease_token is not None:
        reservations = reservations.filter(lease_token=lease_token)
    reservation = reservations.first()
    if reservation is None or not _confirmed(reservation.pk, verify_stopped):
        return False
    return _reconcile_stopped(reservation.pk, reservation.lease_token)


@transaction.atomic
def _reconcile_stopped(execution_id, lease_token):
    sources.lock_scope()
    reservation = Reservation.objects.select_for_update().filter(
        pk=execution_id, started=True, lease_token=lease_token,
    ).first()
    if reservation is None:
        return False
    run = Run.objects.filter(pk=reservation.pk).first()
    if run is not None:
        run.state = Run.CANCELLED if run.cancel_requested else Run.FAILED
        run.finished_at = timezone.now()
        _fence(run)
        _save_state(run)
        _audit(run, "stop_confirmed")
    reservation.delete()
    if run is None:
        from .analysis_models import AnalysisExecutionReceipt
        AnalysisExecutionReceipt.objects.filter(pk=execution_id).delete()
    return True


def pending_stops(*, after=None):
    """Controller-only keyset scan; UUID cursor prevents orphan starvation.

    No private content is returned. Controllers must cycle from after=None when
    a page is exhausted, verify exact execution identities and use
    reconcile_stopped. A lost-lease reservation is never deleted by this scan.
    """
    rows = Reservation.objects.filter(started=True, stop_requested=True).order_by("id")
    if after is not None:
        rows = rows.filter(pk__gt=after)
    return list(rows.values("id", "lease_token")[:RECOVERY_BATCH])
