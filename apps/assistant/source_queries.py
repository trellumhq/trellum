"""Durable source reads: transactional admission, fenced execution and delivery.

External execution belongs exclusively to a dedicated worker slot. Expired
running work is never retried. Its capacity remains reserved for a further
bounded connection/statement deadline, even after recovery records uncertainty.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import timedelta

logger = logging.getLogger(__name__)

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection, connections, transaction
from django.db.models import Q
from django.utils import timezone

from apps.assistant.models import SourceQuery as Job, SourceExecutionReservation as Reservation
from apps.assistant.source_access import DENIED, effective_relations, eligible_context, policy_fingerprint, resolve_grant, resolved_fields

ACCEPTED_TTL = timedelta(minutes=5)
KEY_RETENTION = timedelta(hours=24)
LEASE_SECONDS = 30
# Includes bounded DNS/connection setup, server statement timeout (10s), and
# cancellation/transport margin. Recovery holds capacity beyond the lost lease.
UNCERTAINTY_HOLD = timedelta(seconds=30)
ADMISSION_LOCK_NAMESPACE = 0x53524351
MAX_SQL_BYTES = 16384
MAX_QUERY_ROWS = 5000
MAX_DESCRIBE_ROWS = 2000
MAX_RESULT_BYTES = 2 * 1024 * 1024
PREVIEW_ROWS = 50
PREVIEW_BYTES = 56 * 1024
VERTICA_CATALOG_PREVIEW_BYTES = 7 * 1024
RECOVERY_BATCH = 100
MSG_EXPIRED = "No worker picked up the source read in time."
MSG_UNCONFIRMED = "The worker stopped before confirming the source read outcome."
MSG_FAILED = "The source read could not be completed."
MSG_REVOKED = "Source read access changed; the result is unavailable."


class QueryAdmissionError(ValueError):
    """A safe, fixed-message invalid request or idempotency conflict."""


class PendingLimitReached(Exception):
    def __init__(self, scope):
        self.scope = scope
        self.retry_after = 5
        super().__init__("Source query capacity is currently occupied.")


def _executor():
    # The framework remains independent of Django and owns SQL parsing/IO.
    from trellum.data import assistant_query
    return assistant_query


def sql_executor(source_type):
    # Keep PostgreSQL's existing executor and its cancellation guarantees intact.
    if source_type == "postgres":
        return _executor()
    from trellum.data.assistant_sql import executor_for
    return executor_for(source_type)


def _sql_connection_info(datasource, fields):
    if datasource.type in ("sqlite", "duckdb"):
        keys = {"path"}
    elif datasource.type == "postgres":
        keys = {"host", "port", "database", "user", "password", "sslmode", "tls_mode", "tls_ca_cert"}
    else:
        keys = {"host", "port", "database", "user", "password", "sslmode", "tlsmode",
                "tls_mode", "tls_ca_cert",
                "account", "warehouse", "schema", "catalog", "http_path", "access_token",
                "project", "credentials_json", "secure", "path"}
    info = {key: value for key, value in fields.items() if key in keys}
    if datasource.type in ("sqlite", "duckdb"):
        from apps.datasources.materialize import resolve_path
        info["path"] = str(resolve_path(datasource, str(info.get("path") or "")))
    return info


def _http_executor():
    from trellum.data import assistant_http_api
    return assistant_http_api


def _tabular_executor():
    from trellum.data import assistant_tabular
    return assistant_tabular


def _failure_reason(exc, *, outcome_state, revoked):
    """Classify a failed source read into a safe fixed category for logging."""
    if revoked or isinstance(exc, PermissionDenied):
        return "revoked"
    if outcome_state == Job.CANCELLED:
        return "cancelled"
    if outcome_state == Job.UNCONFIRMED:
        return "unconfirmed"
    name = type(exc).__name__
    if name in ("ApiRequestRejected", "TabularRequestRejected", "QueryRejected"):
        return "rejected"
    if name in ("ApiExecutionError", "TabularExecutionError", "QueryExecutionError"):
        msg = str(exc).lower()
        if "deadline" in msg or "timed out" in msg or "timeout" in msg:
            return "timeout"
        return "execution_error"
    return "unexpected_error"


def _audit(job, event):
    from apps.core.audit import audit_system

    audit_system(
        "assistant.source_accepted" if event == "accepted" else "assistant.source_finished", org=job.org,
        outcome="failure" if job.state in (Job.FAILED, Job.UNCONFIRMED) else "success",
        query_id=str(job.pk), user_id=job.user_id, studio_id=job.studio_id,
        grant_id=job.grant_id, kind=job.kind, state=job.state,
    )


def _limit(name, default):
    return max(1, min(int(getattr(settings, name, default)), 1024))


def _occupied(now):
    return Job.objects.filter(
        Q(state__in=Job.ACTIVE_STATES)
        | Q(state=Job.UNCONFIRMED, lease_expires_at__gt=now)
    )


def _orphan_reservations(now):
    return Reservation.objects.filter(expires_at__gt=now).exclude(pk__in=_occupied(now).values("pk"))


def recover_expired(now=None):
    """Bound each tick, skip locked claims and never rerun uncertain work."""
    now = now or timezone.now()
    completed = []
    with transaction.atomic():
        from .work import lock_scope
        lock_scope()
        expired = list(Reservation.objects.filter(expires_at__lte=now).values_list("pk", flat=True)[:RECOVERY_BATCH])
        Reservation.objects.filter(pk__in=expired).delete()
        rows = (Job.objects.select_for_update(skip_locked=True, of=("self",))
                .filter(Q(state=Job.ACCEPTED, accepted_at__lt=now - ACCEPTED_TTL)
                        | Q(state=Job.RUNNING, lease_expires_at__lte=now))
                .select_related("org").order_by("accepted_at")[:RECOVERY_BATCH])
        for job in rows:
            if job.state == Job.ACCEPTED:
                job.state, job.message = Job.FAILED, MSG_EXPIRED
            else:
                job.state, job.message = Job.UNCONFIRMED, MSG_UNCONFIRMED
                job.lease_expires_at = max(now, job.lease_expires_at) + UNCERTAINTY_HOLD
            job.finished_at, job.lease_token, job.result = now, None, {}
            job.save(update_fields=["state", "message", "finished_at", "lease_token", "lease_expires_at", "result"])
            completed.append(job)
        # Bounded key retention cleanup, independent of transcript retention.
        old = list(Job.objects.filter(accepted_at__lt=now - KEY_RETENTION)
                   .exclude(state__in=Job.ACTIVE_STATES).exclude(idempotency_key="")
                   .order_by("accepted_at").values_list("pk", flat=True)[:RECOVERY_BATCH])
        Job.objects.filter(pk__in=old).update(idempotency_key="")
    for job in completed:
        logger.warning(
            "source_query expired query_id=%s session=%s kind=%s state=%s",
            job.pk, job.session_id, job.kind, job.state,
        )
        _audit(job, "finished")
    return len(completed)


def admit(*, studio, actor, session, grant_id, sql="", kind="query", search=None,
          day_lookup=None, suggest_day_lookup=False, idempotency_key):
    """Return (job, created), never perform external IO on the request thread."""
    from .purposes import require_workspace
    require_workspace(session)
    if (not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 80
            or any(not (c.isascii() and (c.isalnum() or c in "-_.:")) for c in idempotency_key)):
        raise QueryAdmissionError("Provide a valid source query request key.")
    if kind not in (Job.QUERY, Job.DESCRIBE, Job.API, Job.TABULAR) or not isinstance(sql, str) or len(sql.encode()) > MAX_SQL_BYTES:
        raise QueryAdmissionError("The source query request is invalid or too large.")
    if kind == Job.DESCRIBE and sql:
        raise QueryAdmissionError("Source description does not accept SQL.")
    with transaction.atomic():
        from .work import lock_scope
        lock_scope()
        if connection.vendor != "postgresql":
            raise QueryAdmissionError("Source query admission requires PostgreSQL.")
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, 0)", [ADMISSION_LOCK_NAMESPACE])
        recover_expired()
        from . import turns
        if getattr(session, '_turn_token', None):
            turns.check(session)
        current, user, conversation = eligible_context(studio, actor, session=session)
        grant = resolve_grant(current, user, grant_id, session=conversation)
        if search is not None:
            if kind != Job.DESCRIBE or grant.datasource.type != "vertica":
                raise QueryAdmissionError("Catalog search is available only in describe_source for Vertica sources.")
            from trellum.data.assistant_query import QueryRejected
            from trellum.data.assistant_sql import validate_catalog_search

            try:
                validate_catalog_search(search)
            except QueryRejected as exc:
                raise QueryAdmissionError(str(exc)) from None
        if day_lookup is not None:
            if kind != Job.QUERY or sql or grant.datasource.type != "vertica":
                raise QueryAdmissionError("Use day_lookup without sql on an authorized Vertica source.")
            from .source_day_lookup import lookup_sql

            try:
                sql = lookup_sql(day_lookup)
            except ValueError as exc:
                raise QueryAdmissionError(str(exc)) from None
        elif suggest_day_lookup and kind == Job.QUERY and grant.datasource.type == "vertica":
            from .source_day_lookup import correction

            hint = correction(sql, session.state, grant.datasource.name)
            if hint:
                raise QueryAdmissionError(hint)
        allowed_targets = effective_relations(grant)
        from apps.assistant.source_models import TABULAR_TYPES
        if grant.datasource.type == "http_api":
            if kind != Job.API:
                raise QueryAdmissionError("HTTP API sources require fetch_api_source requests.")
            from apps.datasources.models import credential_binding_mismatch
            from apps.datasources.status import declaration_for

            mismatch = credential_binding_mismatch(declaration_for(grant.datasource, studio=current), grant.datasource)
            if mismatch:
                raise QueryAdmissionError(mismatch)
            fields = resolved_fields(grant.datasource, current)
            http_exec = _http_executor()
            auth_mode, auth_param = (
                http_exec.validate_auth(fields)
                if hasattr(http_exec, "validate_auth")
                else (str(fields.get("auth_mode") or "none").strip().lower(), str(fields.get("auth_param") or "").strip())
            )
            normalized = http_exec.validate_request_spec(
                sql, allowed_targets,
                allow_post=http_exec.parse_bool(fields.get("allow_post"), default=False),
                allowed_post_paths=fields.get("allowed_post_paths"),
                auth_mode=auth_mode,
                auth_param=auth_param,
            )
        elif grant.datasource.type in TABULAR_TYPES:
            if kind == Job.DESCRIBE:
                normalized = ""
            elif kind == Job.TABULAR:
                normalized = _tabular_executor().validate_tabular_request(
                    sql, allowed_targets, max_rows=MAX_QUERY_ROWS,
                )
            else:
                raise QueryAdmissionError("File, Google Sheets, and OneDrive sources require describe_source or read_tabular_source.")
        else:
            if kind in (Job.API, Job.TABULAR):
                raise QueryAdmissionError("SQL sources require describe_source or query_source.")
            if kind == Job.QUERY:
                normalized = sql_executor(grant.datasource.type).validate_query(sql, allowed_targets)
            else:
                # The request text stores a literal search term for DESCRIBE jobs.
                normalized = search or ""
        if len(normalized.encode()) > MAX_SQL_BYTES:
            raise QueryAdmissionError("The source query request is invalid or too large.")
        fingerprint = policy_fingerprint(grant)
        now = timezone.now()
        scope = Job.objects.filter(user=user, session=conversation, idempotency_key=idempotency_key)
        existing = scope.first()
        if existing is not None:
            if existing.state not in Job.ACTIVE_STATES and existing.accepted_at < now - KEY_RETENTION:
                scope.update(idempotency_key="")
            else:
                if (existing.grant_id != grant.pk or existing.kind != kind
                        or existing.sql != normalized or existing.policy_fingerprint != fingerprint):
                    raise QueryAdmissionError("This request key was already used for another source read.")
                return existing, False
        occupied = _occupied(now)
        if occupied.filter(session=conversation).exclude(state=Job.UNCONFIRMED, kind=Job.DESCRIBE).exists():
            raise PendingLimitReached("session")
        reservations = _orphan_reservations(now)
        if occupied.filter(org_id=current.org_id).count() + reservations.filter(organization_id=current.org_id).count() >= _limit("TRELLUM_SOURCE_QUERY_ORG_PENDING_LIMIT", 4):
            raise PendingLimitReached("org")
        if occupied.count() + reservations.count() >= _limit("TRELLUM_SOURCE_QUERY_FLEET_PENDING_LIMIT", 32):
            raise PendingLimitReached("fleet")
        from . import storage
        storage.preflight_effect(conversation, future_nodes=45000)
        storage.source_admission(conversation, key=idempotency_key, grant_id=grant.pk,
            kind=kind, sql=normalized, fingerprint=fingerprint)
        job = Job.objects.create(
            org_id=current.org_id, studio=current, user=user, session=conversation,
            grant=grant, kind=kind, sql=normalized, policy_fingerprint=fingerprint,
            idempotency_key=idempotency_key, message="Source read scheduled.",
        )
        from .models import AssistantSession
        AssistantSession.objects.filter(pk=conversation.pk).update(updated_at=now)
        _audit(job, "accepted")
        return job, True


def _authorized_job(job, *, actor, studio, session):
    """Never deliver fields from the caller's possibly stale model instance."""
    current, user, conversation = eligible_context(studio, actor, session=session)
    try:
        fresh = Job.objects.defer("result", "sql", "session__state", "session__authoring_context").select_related("studio__org", "user", "session", "org").get(
            pk=getattr(job, "pk", job), user=user, studio=current, session=conversation, org_id=current.org_id,
        )
    except (Job.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(DENIED) from None
    grant = resolve_grant(current, user, fresh.grant_id, session=conversation)
    if policy_fingerprint(grant) != fresh.policy_fingerprint:
        raise PermissionDenied(MSG_REVOKED)
    fresh.grant = grant
    return fresh


def _preview_result(result, *, kind, vertica_catalog=False):
    """Build a bounded LLM/UI preview while preserving full snapshots in DB."""
    if not isinstance(result, dict) or not isinstance(result.get("rows"), list):
        return result
    all_rows = result["rows"]
    total_rows = len(all_rows)
    row_cap = MAX_DESCRIBE_ROWS if kind == Job.DESCRIBE and not vertica_catalog else PREVIEW_ROWS
    byte_cap = VERTICA_CATALOG_PREVIEW_BYTES if vertica_catalog else PREVIEW_BYTES
    base = {
        "columns": result.get("columns", []),
        "rows": [],
        "truncated": bool(result.get("truncated", False)),
        "elapsed_ms": result.get("elapsed_ms", 0),
        "query": result.get("query", ""),
        "executed_at": result.get("executed_at", ""),
        "total_rows": total_rows,
        "preview_truncated": False,
        "snapshot_available": kind in (Job.QUERY, Job.API, Job.TABULAR),
    }
    used = len(json.dumps(base, allow_nan=False).encode("utf-8"))
    preview_rows = []
    for row in all_rows[:row_cap]:
        row_size = len(json.dumps(row, allow_nan=False).encode("utf-8")) + (2 if preview_rows else 0)
        if used + row_size > byte_cap:
            break
        used += row_size
        preview_rows.append(row)
    base["rows"] = preview_rows
    base["preview_truncated"] = len(preview_rows) < total_rows
    return base


def public_result(job, *, actor, studio, session, observe=False):
    if not observe:
        recover_expired()
    fresh = _authorized_job(job, actor=actor, studio=studio, session=session)
    payload = {"id": str(fresh.pk), "state": fresh.state, "kind": fresh.kind,
               "message": fresh.message, "cancel_requested": fresh.cancel_requested}
    if fresh.state == Job.SUCCEEDED:
        if fresh.result_expired_at is None:
            # Authority precedes payload hydration, but expiry can race the
            # metadata read. Fetch the result and its tombstone in one snapshot.
            try:
                fresh.refresh_from_db(fields=['result', 'result_expired_at',
                                              'result_digest', 'result_byte_count'])
            except Job.DoesNotExist:
                raise PermissionDenied(DENIED) from None
        if fresh.result_expired_at is not None:
            payload.update(data_expired=True, result_expired_at=fresh.result_expired_at.isoformat(),
                           result_digest=fresh.result_digest, result_byte_count=fresh.result_byte_count,
                           message='Generated query data expired. Its recipe is saved where referenced by source.')
        else:
            vertica_catalog = fresh.kind == Job.DESCRIBE and fresh.grant.datasource.type == "vertica"
            result = _preview_result(fresh.result, kind=fresh.kind, vertica_catalog=vertica_catalog)
            if vertica_catalog:
                if result.get("truncated") or result.get("preview_truncated"):
                    guidance = (
                        "Catalog metadata is partial. Call describe_source again with a narrower search "
                        "using a relevant word or qualified relation name."
                    )
                elif not result.get("rows"):
                    guidance = (
                        "No catalog metadata matched. Retry describe_source with a single meaningful "
                        "word, such as revenue, or a known qualified relation name."
                    )
                else:
                    from .source_day_lookup import catalog_lookup

                    guidance = (
                        "A column match may show only matching fields. Search for the selected qualified "
                        "relation name to inspect its columns when needed fields are missing."
                    )
                    lookup = catalog_lookup(result, session.state, fresh.grant.datasource.name) if not observe else None
                    if lookup is not None:
                        guidance = (
                            "For the requested single day and stored measure, call query_source alone with "
                            "suggested_query_source if this is the intended relation. Omit sql. Trellum "
                            "checks the date and row count and formats the exact amount."
                        )
                        payload["suggested_query_source"] = {"source_id": fresh.grant_id, "day_lookup": lookup}
                payload["guidance"] = guidance
            payload["result"] = result
    if not observe and (
        fresh.state in (Job.SUCCEEDED, Job.FAILED, Job.CANCELLED)
        or (fresh.state == Job.UNCONFIRMED and fresh.kind == Job.DESCRIBE)
    ):
        from . import storage
        storage.release(session)
    return payload


def request_cancel(job, *, actor, studio, session):
    fresh = _authorized_job(job, actor=actor, studio=studio, session=session)
    # Row locking serializes cancellation with result publication.
    with transaction.atomic():
        from .work import lock_scope
        lock_scope()
        fresh = Job.objects.select_for_update().select_related("org").get(pk=fresh.pk)
        if fresh.state == Job.ACCEPTED:
            fresh.state, fresh.finished_at = Job.CANCELLED, timezone.now()
            fresh.message = "Source read cancelled before execution."
            fresh.cancel_requested = True
            fresh.save(update_fields=["state", "finished_at", "message", "cancel_requested"])
            _audit(fresh, "finished")
        elif fresh.state == Job.RUNNING:
            fresh.cancel_requested = True
            fresh.save(update_fields=["cancel_requested"])
        else:
            from .source_continuations import stop
            stop(session, query_id=fresh.pk)
    return public_result(fresh, actor=actor, studio=studio, session=session)


def _current_grant(job):
    grant = resolve_grant(job.studio, job.user, job.grant_id, session=job.session)
    if policy_fingerprint(grant) != job.policy_fingerprint:
        raise PermissionDenied(MSG_REVOKED)
    return grant


def _finish(job, state, message, result=None):
    with transaction.atomic():
        from .work import lock_scope
        lock_scope()
        # Remote completion is independent of whether the conversation/source
        # still exists. Unknown outcomes retain their fixed safety reservation.
        if state != Job.UNCONFIRMED:
            Reservation.objects.filter(pk=job.pk, lease_token=job.lease_token).delete()
        fresh = Job.objects.select_for_update().filter(pk=job.pk, state=Job.RUNNING, lease_token=job.lease_token).first()
        if fresh is None or fresh.lease_expires_at <= timezone.now():
            return False
        if state == Job.SUCCEEDED:
            try:
                _current_grant(job)
            except PermissionDenied:
                state, message, result = Job.FAILED, MSG_REVOKED, {}
            if fresh.cancel_requested:
                # Successful execution confirms that remote SQL finished. A late
                # cancel can safely discard its output without claiming a kill.
                state, message, result = Job.CANCELLED, "Source read finished; its result was discarded.", {}
        fresh.state, fresh.message, fresh.result = state, (message or "")[:200], result or {}
        fresh.finished_at, fresh.lease_token = timezone.now(), None
        if state != Job.UNCONFIRMED:
            fresh.lease_expires_at = None
        else:
            fresh.lease_expires_at = timezone.now() + UNCERTAINTY_HOLD
        fresh.save(update_fields=["state", "message", "result", "finished_at", "lease_token", "lease_expires_at"])
    _audit(fresh, "finished")
    return True


def _bounded_result(result):
    """Defense in depth against an executor violating the scalar/byte contract."""
    allowed = {"columns", "rows", "truncated", "elapsed_ms", "query", "executed_at"}
    if not isinstance(result, dict) or set(result) != allowed:
        raise ValueError("Invalid result")
    if (not isinstance(result["columns"], list) or len(result["columns"]) > 200
            or any(not isinstance(c, str) for c in result["columns"])
            or not isinstance(result["rows"], list) or len(result["rows"]) > MAX_QUERY_ROWS
            or type(result["truncated"]) is not bool
            or type(result["elapsed_ms"]) is not int
            or not isinstance(result["query"], str) or not isinstance(result["executed_at"], str)):
        raise ValueError("Invalid result")
    for row in result["rows"]:
        if (not isinstance(row, list) or len(row) != len(result["columns"])
                or any(type(v) not in (str, int, float, bool, type(None)) for v in row)):
            raise ValueError("Invalid result")
    if len(json.dumps(result, allow_nan=False).encode()) > MAX_RESULT_BYTES:
        raise ValueError("Invalid result")
    return result


def process_next(*, worker_id, pools=None):
    """Claim one query under a lease, execute once, and fence publication."""
    recover_expired()
    with transaction.atomic():
        from .work import lock_scope
        lock_scope()
        candidates = Job.objects.select_for_update(skip_locked=True, of=("self",)).filter(
            state=Job.ACCEPTED, accepted_at__gte=timezone.now() - ACCEPTED_TTL,
        )
        if pools:
            candidates = candidates.filter(studio__pool__in=pools)
        job = candidates.select_related("studio__org", "user", "session", "org").order_by("accepted_at").first()
        if job is None:
            return False
        job.state, job.started_at = Job.RUNNING, timezone.now()
        job.lease_token = uuid.uuid4()
        job.lease_expires_at = job.started_at + timedelta(seconds=LEASE_SECONDS)
        job.worker_id = str(worker_id)[:100]
        job.save(update_fields=["state", "started_at", "lease_token", "lease_expires_at", "worker_id"])
        Reservation.objects.create(id=job.pk, organization_id=job.org_id, lease_token=job.lease_token,
                                   expires_at=job.started_at + timedelta(seconds=2 * LEASE_SECONDS) + UNCERTAINTY_HOLD)

    owner_thread = threading.get_ident()
    last_check = 0.0
    last_heartbeat = 0.0
    stopped = False
    revoked = False

    def cancelled():
        nonlocal last_check, last_heartbeat, stopped, revoked
        if stopped:
            return True
        if time.monotonic() - last_check < 0.25:
            return False
        last_check = time.monotonic()
        try:
            current = Job.objects.filter(pk=job.pk, state=Job.RUNNING, lease_token=job.lease_token).first()
            if current is None or current.cancel_requested or current.lease_expires_at <= timezone.now():
                stopped = True
            else:
                try:
                    _current_grant(job)
                except PermissionDenied:
                    revoked = True
                    stopped = True
                    return True
                if time.monotonic() - last_heartbeat >= 1:
                    # A bounded heartbeat cannot extend a stuck query forever.
                    ceiling = job.started_at + timedelta(seconds=2 * LEASE_SECONDS)
                    if not Job.objects.filter(
                        pk=job.pk, state=Job.RUNNING, lease_token=job.lease_token,
                        cancel_requested=False, lease_expires_at__gt=timezone.now(),
                    ).update(lease_expires_at=min(ceiling, timezone.now() + timedelta(seconds=LEASE_SECONDS))):
                        stopped = True
                    last_heartbeat = time.monotonic()
            return stopped
        except Exception:
            # A failed policy read stops external work; no raw errors are stored.
            stopped = True
            return True
        finally:
            if threading.get_ident() != owner_thread:
                connections.close_all()

    def record_started(backend_pid):
        nonlocal last_check
        last_check = 0.0  # Always recheck authority immediately before user SQL.
        if cancelled():
            raise PermissionDenied(DENIED)
        if not Job.objects.filter(
            pk=job.pk, state=Job.RUNNING, lease_token=job.lease_token,
            cancel_requested=False, lease_expires_at__gt=timezone.now(),
        ).update(backend_pid=int(backend_pid) if backend_pid is not None else None):
            raise PermissionDenied(DENIED)

    def on_started(backend_pid):
        try:
            record_started(backend_pid)
        finally:
            if threading.get_ident() != owner_thread:
                connections.close_all()

    attempted = completed = False
    source_engine = "unknown"
    try:
        grant = _current_grant(job)
        source_engine = grant.datasource.type
        if job.kind == Job.DESCRIBE and job.sql and source_engine != "vertica":
            raise PermissionDenied(DENIED)
        allowed_targets = effective_relations(grant)
        if cancelled():
            if revoked:
                _finish(job, Job.FAILED, MSG_REVOKED)
            else:
                _finish(job, Job.CANCELLED, "Source read cancelled before execution.")
            return True
        from apps.assistant.source_models import TABULAR_TYPES
        fields = resolved_fields(grant.datasource, grant.studio)
        if job.kind == Job.API:
            if grant.datasource.type != "http_api":
                raise PermissionDenied(DENIED)
            from apps.datasources.models import credential_binding_mismatch
            from apps.datasources.status import declaration_for

            if credential_binding_mismatch(declaration_for(grant.datasource, studio=grant.studio), grant.datasource):
                raise PermissionDenied(MSG_REVOKED)
            http_exec = _http_executor()
            allow_post = http_exec.parse_bool(fields.get("allow_post"), default=False)
            auth_mode, auth_param = (
                http_exec.validate_auth(fields)
                if hasattr(http_exec, "validate_auth")
                else (str(fields.get("auth_mode") or "none").strip().lower(), str(fields.get("auth_param") or "").strip())
            )
            normalized = http_exec.validate_request_spec(
                job.sql, allowed_targets,
                allow_post=allow_post,
                allowed_post_paths=fields.get("allowed_post_paths"),
                auth_mode=auth_mode,
                auth_param=auth_param,
            )
            if normalized != job.sql:
                raise PermissionDenied(MSG_REVOKED)
            info = {k: v for k, v in fields.items() if k in {
                "base_url", "auth_mode", "auth_param", "allow_post", "allowed_post_paths", "access_token", "user", "password",
            }}
            info["allow_post"] = allow_post
            info["auth_mode"] = auth_mode
            info["auth_param"] = auth_param
            attempted = True
            result = http_exec.execute_api_request(
                info, job.sql, allowed_targets,
                timeout_seconds=15, max_rows=MAX_QUERY_ROWS, max_bytes=MAX_RESULT_BYTES,
                cancelled=cancelled,
            )
            completed = True
            _finish(job, Job.SUCCEEDED, "Source read completed.", _bounded_result(result))
        elif grant.datasource.type in TABULAR_TYPES:
            if job.kind not in (Job.DESCRIBE, Job.TABULAR):
                raise PermissionDenied(DENIED)
            tab_exec = _tabular_executor()
            if job.kind == Job.TABULAR:
                normalized = tab_exec.validate_tabular_request(job.sql, allowed_targets, max_rows=MAX_QUERY_ROWS)
                if normalized != job.sql:
                    raise PermissionDenied(MSG_REVOKED)
            info = {}
            if grant.datasource.type == "file":
                from apps.datasources.materialize import resolve_path
                try:
                    info["resolved_path"] = str(resolve_path(grant.datasource, str(fields.get("path") or "")))
                except ValueError:
                    raise PermissionDenied(DENIED) from None
            elif grant.datasource.type == "google_sheets":
                # Portal workers NEVER read host credentials_path files or fall back to host ADC.
                info = {k: v for k, v in fields.items() if k in {"path", "credentials_json"}}
            elif grant.datasource.type == "onedrive":
                info = {k: v for k, v in fields.items() if k in {"tenant_id", "client_id", "client_secret", "site_url", "path"}}
            attempted = True
            if job.kind == Job.DESCRIBE:
                result = tab_exec.describe_tabular_source(
                    grant.datasource.type, info, allowed_targets,
                    source_label=grant.datasource.name, timeout_seconds=30,
                    max_bytes=MAX_RESULT_BYTES, cancelled=cancelled,
                    allow_credentials_path=False, allow_adc=False,
                )
            else:
                result = tab_exec.execute_tabular_request(
                    grant.datasource.type, info, job.sql, allowed_targets,
                    source_label=grant.datasource.name, timeout_seconds=30,
                    max_rows=MAX_QUERY_ROWS, max_bytes=MAX_RESULT_BYTES, cancelled=cancelled,
                    allow_credentials_path=False, allow_adc=False,
                )
            completed = True
            _finish(job, Job.SUCCEEDED, "Source read completed.", _bounded_result(result))
        else:
            if job.kind == Job.TABULAR:
                raise PermissionDenied(DENIED)
            executor = sql_executor(grant.datasource.type)
            if job.kind == Job.QUERY:
                normalized = executor.validate_query(job.sql, allowed_targets)
                if normalized != job.sql:
                    raise PermissionDenied(MSG_REVOKED)
            from .source_models import SQL_SOURCE_TYPES
            if grant.datasource.type not in SQL_SOURCE_TYPES or any(v for k, v in fields.items() if k.startswith("ssh_")):
                raise PermissionDenied(DENIED)
            info = _sql_connection_info(grant.datasource, fields)
            max_rows = MAX_DESCRIBE_ROWS if job.kind == Job.DESCRIBE else MAX_QUERY_ROWS
            kwargs = {"timeout_seconds": 25, "max_rows": max_rows, "max_bytes": MAX_RESULT_BYTES,
                      "cancelled": cancelled, "on_started": on_started}
            attempted = True
            if job.kind == Job.DESCRIBE:
                if job.sql:
                    kwargs["search"] = job.sql
                result = executor.describe_source(info, allowed_targets, **kwargs)
            else:
                result = executor.execute_query(info, job.sql, allowed_targets, **kwargs)
            completed = True
            _finish(job, Job.SUCCEEDED, "Source read completed.", _bounded_result(result))
    except PermissionDenied:
        _finish(job, Job.FAILED, MSG_REVOKED)
    except Exception as exc:
        from trellum.data.assistant_http_api import ApiExecutionError, ApiRequestRejected
        from trellum.data.assistant_tabular import TabularExecutionError, TabularRequestRejected
        outcome_state = Job.FAILED
        if isinstance(exc, (ApiRequestRejected, TabularRequestRejected)):
            _finish(job, Job.FAILED, str(exc))
        elif isinstance(exc, (ApiExecutionError, TabularExecutionError)) and exc.confirmed:
            if exc.cancelled and revoked:
                _finish(job, Job.FAILED, MSG_REVOKED)
            else:
                outcome_state = Job.CANCELLED if exc.cancelled else Job.FAILED
                _finish(job, outcome_state, str(exc))
        else:
            try:
                from trellum.data.assistant_query import QueryExecutionError, QueryRejected
            except ImportError:
                QueryExecutionError = QueryRejected = ()
            if isinstance(exc, QueryRejected):
                _finish(job, Job.FAILED, str(exc))
            elif isinstance(exc, QueryExecutionError) and exc.confirmed:
                if exc.cancelled and revoked:
                    _finish(job, Job.FAILED, MSG_REVOKED)
                else:
                    outcome_state = Job.CANCELLED if exc.cancelled else Job.FAILED
                    _finish(job, outcome_state, str(exc))
            else:
                outcome_state = Job.UNCONFIRMED if attempted and not completed else Job.FAILED
                _finish(job, outcome_state, MSG_FAILED)
        # Log only safe metadata (never exception text, SQL, data, or credentials).
        logger.warning(
            "source_query failed query_id=%s session=%s engine=%s kind=%s state=%s reason=%s error_class=%s confirmed=%s",
            job.pk, job.session_id, source_engine, job.kind, outcome_state,
            _failure_reason(exc, outcome_state=outcome_state, revoked=revoked),
            type(exc).__name__, bool(getattr(exc, "confirmed", False)),
        )
    return True


class SourceQueryThread:
    """A dedicated slot; source reads never occupy report-build claim slots."""

    def __init__(self, worker_id, pools):
        self.worker_id, self.pools = worker_id, list(pools or [])
        self.shutdown = threading.Event()
        from .source_continuations import process_next as continue_chat
        self.thread = threading.Thread(target=self.run, name="assistant-source-queries", daemon=True,
                                       args=(lambda: process_next(worker_id=self.worker_id, pools=self.pools),))
        self.continuation_thread = threading.Thread(target=self.run, name="assistant-source-continuations",
                                                    daemon=True, args=(lambda: continue_chat(pools=self.pools),))

    def start(self):
        self.thread.start()
        self.continuation_thread.start()

    def is_alive(self):
        return self.thread.is_alive() and self.continuation_thread.is_alive()

    def stop(self):
        self.shutdown.set()
        # The executor enforces connection and statement deadlines independently.
        self.thread.join(timeout=20)
        self.continuation_thread.join(timeout=20)

    def run(self, step):
        try:
            while not self.shutdown.is_set():
                close_old_connections()
                try:
                    worked = step()
                except Exception:
                    worked = False  # durable lease recovery handles interrupted work
                finally:
                    connections.close_all()
                if not worked:
                    self.shutdown.wait(0.25)
        finally:
            connections.close_all()


def start_for_worker(*, is_runner, pools, worker_id):
    if not is_runner:
        return None
    thread = SourceQueryThread(worker_id, pools)
    thread.start()
    return thread
