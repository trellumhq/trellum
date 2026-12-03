"""Bounded, resumable age maintenance. Explicit erasure remains separate.

Lock order: existing publication installation lock (when applicable), work
advisory lock, conversation row, subordinate rows. No external IO here.
Counters describe conversation/root work outcomes, never cascade row totals.
Logical byte measurements are unavailable until transcript accounting exists.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import timedelta
from time import monotonic

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, models, transaction
from django.db.models.functions import Cast, Coalesce
from django.db.models import F, Func, Sum, Value
from django.db.models.expressions import RawSQL
from django.utils import timezone

from .models import AssistantSession, ProposedAction, SourceQuery, default_state
from .work import LOCK_NAMESPACE, WorkError, digest as work_digest
from .work_models import PrivateWork

MAX_GRAPH_STORAGE_BYTES = 32 * 1024 * 1024


@dataclass
class SweepPage:
    scanned_sessions: int = 0
    deleted_chats: int = 0
    cleared_transcripts: int = 0
    removed_private_work: int = 0
    protected_kept: int = 0
    deferred_active: int = 0
    deferred_uncertain: int = 0
    deferred_busy: int = 0
    deferred_oversized: int = 0
    deferred_recipe: int = 0
    unchanged_shells: int = 0
    renewed: int = 0
    cleared_source_snapshots: int = 0
    cursor: dict | None = None
    complete: bool = False
    dry_run: bool = False
    elapsed_ms: int = 0
    logical_bytes_freed: int | None = None
    failure_code: str = ''

    def as_dict(self):
        return asdict(self)


def effective_retention_days(*, org_id=None):
    """Resolve current organization policy; invalid values refuse cleanup."""
    from apps.orgs.chat_retention import operator_days, effective_days
    from apps.orgs.models import Organization
    from django.core.exceptions import ValidationError
    try:
        return operator_days() if org_id is None else effective_days(Organization.objects.get(pk=org_id))
    except ValidationError as exc:
        raise ValueError('Invalid assistant inactivity policy.') from exc



class MaintenanceDeadline(Exception):
    pass


@contextmanager
def _budget(end):
    def execute(execute, sql, params, many, context):
        # Recovery must remain possible after a timed-out statement. Issuing a
        # SET in an aborted transaction would prevent SAVEPOINT rollback.
        if sql.lstrip().upper().startswith(('ROLLBACK TO SAVEPOINT', 'RELEASE SAVEPOINT')):
            return execute(sql, params, many, context)
        remaining = int((end - monotonic()) * 1000)
        if remaining <= 0:
            raise MaintenanceDeadline()
        # A QuerySet iterator owns a named server cursor, which cannot declare
        # SET as its query. Use a separate raw control cursor, avoiding wrapper
        # recursion without replacing the iterator's result set.
        with connection.connection.cursor() as control:
            control.execute("SET LOCAL statement_timeout = %s", [min(1000, remaining)])
        return execute(sql, params, many, context)
    with connection.execute_wrapper(execute):
        yield


def _limits():
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '100ms'")
        cursor.execute("SET LOCAL statement_timeout = '1000ms'")


def _try_scope():
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_xact_lock(%s, 0)', [LOCK_NAMESPACE])
        return cursor.fetchone()[0]


def _graph_fits(session_id, budget):
    """Bound every reverse-FK edge the ORM collector can visit, including hidden
    and SET_NULL edges. Read identities only, with a shared row/edge budget.
    Oversized legacy graphs are deferred intact, never revision-pruned.
    """
    pending = [(AssistantSession, [session_id])]
    seen = {}
    used = 0
    storage_bytes = 0
    while pending:  # at most budget distinct nodes; no table-wide traversal
        model, ids = pending.pop()
        fresh = set(ids) - seen.setdefault(model, set())
        if not fresh:
            continue
        seen[model].update(fresh)
        used += len(fresh)
        if used > budget:
            return False
        # Storage size is a safety bound for collector materialization, not a
        # logical-byte accounting or disk-reclamation measurement.
        expressions = [Coalesce(Func(Cast(F(f.name), models.TextField()),
                       function='octet_length', output_field=models.BigIntegerField()), Value(0), output_field=models.BigIntegerField())
                       for f in model._meta.concrete_fields
                       if isinstance(f, (models.TextField, models.JSONField))]
        if expressions:
            size = expressions[0]
            for expression in expressions[1:]:
                size = size + expression
            storage_bytes += model._base_manager.filter(pk__in=fresh).aggregate(n=Sum(size))['n'] or 0
            if storage_bytes > MAX_GRAPH_STORAGE_BYTES:
                return False
        for relation in model._meta.get_fields(include_hidden=True):
            if not relation.auto_created or not relation.one_to_many and not relation.one_to_one:
                continue
            field = relation.field
            child = relation.related_model
            rows = list(child._base_manager.filter(**{field.attname + '__in': fresh})
                        .order_by('pk').values_list('pk', flat=True)[:budget - used + 1])
            # Bound edge fanout too, even when multiple paths share child rows.
            used += len(rows)
            if used > budget:
                return False
            if field.remote_field.on_delete is models.CASCADE:
                pending.append((child, rows))
    return True


def _protection(session):
    from .run_models import AgentRun, AgentExecutionReservation
    from .source_models import SourceExecutionReservation
    from .preview_models import PreviewPreparation, PreviewReservation
    from .document_models import DocumentPreviewPreparation, WorkspaceCapture
    from .private_run_models import PrivateRunContinuation
    from .remote_verify_models import RemoteVerification, RemoteVerificationSlot
    from .review_preparation_models import ReviewPreparation
    from .publication_operation_models import PublicationOperation
    from .native_activation_models import NativeActivationOperation
    from .native_replacement_models import NativeSourceImport, NativeReplacementOperation
    from .publication_models import PublicationIntent
    from .publisher_models import PublicationAttempt, PublicationSlot

    sid = session.pk
    # An expired generation or independent started reservation is not factual
    # proof that a provider/process stopped. Age maintenance never releases it.
    if session.turn_token or session.in_flight_until:
        return 'deferred_active' if session.in_flight_until and session.in_flight_until > timezone.now() else 'deferred_uncertain'
    queries = SourceQuery.objects.filter(session_id=sid)
    runs = AgentRun.objects.filter(session_id=sid)
    previews = PreviewPreparation.objects.filter(candidate__run__session_id=sid)
    doc_previews = DocumentPreviewPreparation.objects.filter(revision__work__session_id=sid)
    captures = WorkspaceCapture.objects.filter(session_id=sid)
    if (queries.filter(state='unconfirmed').exists() or runs.filter(state='unconfirmed').exists()
            or previews.filter(state='unconfirmed').exists()
            or doc_previews.filter(state='unconfirmed').exists()
            or captures.filter(state='unconfirmed').exists()
            or SourceExecutionReservation.objects.filter(pk__in=queries.values('pk')).exists()
            or AgentExecutionReservation.objects.filter(conversation_id=sid, started=True).exists()
            or PreviewReservation.objects.filter(conversation_id=sid, started=True).exists()):
        return 'deferred_uncertain'
    if (queries.filter(state__in=SourceQuery.ACTIVE_STATES).exists()
            or runs.filter(state__in=('accepted', 'running')).exists()
            or previews.filter(state__in=('accepted', 'running')).exists()
            or doc_previews.filter(state__in=('accepted', 'running')).exists()
            or captures.filter(state__in=('accepted', 'running')).exists()
            or PrivateRunContinuation.objects.filter(run__session_id=sid, consumed=False).exists()
            or ProposedAction.objects.filter(session_id=sid, status=ProposedAction.APPROVED).exists()):
        return 'deferred_active'
    # Pending acknowledgement/provider continuation is protected independently
    # of worker state. Do not load transcripts to discover these markers.
    if AssistantSession.objects.filter(pk=sid, state__has_any_keys=[
            '_private_run_pending', '_private_run_continuing', '_source_pending']).exists():
        return 'deferred_uncertain'
    native_imports = NativeSourceImport.objects.filter(session_id=sid)
    verifications = RemoteVerification.objects.filter(work__session_id=sid)
    operations = PublicationOperation.objects.filter(work__session_id=sid)
    intents = PublicationIntent.objects.filter(review__work__session_id=sid)
    attempts = PublicationAttempt.objects.filter(pk__in=intents.values('pk'))
    if (RemoteVerificationSlot.objects.filter(verification__in=native_imports.values('pk')).exists()
            or RemoteVerificationSlot.objects.filter(verification__in=verifications.values('pk')).exists()
            or PublicationSlot.objects.filter(operation__in=operations.values('pk')).exists()
            or attempts.filter(state__in=('dispatching', 'unconfirmed')).exists()
            or operations.filter(state__in=('unconfirmed', 'unconfirmed_done')).exists()):
        return 'deferred_uncertain'
    from .regeneration_models import RegenerationPreparation
    if (RegenerationPreparation.objects.filter(source_import__session_id=sid, state='pending').exists()
            or native_imports.filter(state__in=('pending', 'running')).exists()
            or NativeReplacementOperation.objects.filter(review__work__session_id=sid, state='accepted').exists()
            or verifications.filter(state__in=('pending', 'running')).exists()
            or ReviewPreparation.objects.filter(work__session_id=sid, state='pending').exists()
            or operations.filter(state__in=('queued', 'checking', 'publishing')).exists()
            or attempts.filter(state__in=('prepared', 'checking')).exists()
            or NativeActivationOperation.objects.filter(output__review__work__session_id=sid, state='accepted').exists()):
        return 'deferred_active'
    from .storage_models import ChatStorageReservation
    if ChatStorageReservation.objects.filter(session_id=sid, recovery_bytes__gt=0).exclude(
            call_id='').exclude(call_id__startswith='proposal:').exclude(call_id__startswith='decision:').exists():
        return 'deferred_uncertain'
    return None


def _candidate(sid, cutoff, max_children, dry_run, end):
    """Return committed counters only. A timeout rolls back the whole candidate."""
    with transaction.atomic(), _budget(end):
        _limits()
        if not _try_scope():
            return {'deferred_busy': 1}
        session = AssistantSession.objects.select_for_update(skip_locked=True).defer('state', 'authoring_context').filter(pk=sid).first()
        if session is None:
            return {'deferred_busy': 1}
        days = effective_retention_days(org_id=session.org_id)
        if not days or session.updated_at >= min(cutoff, timezone.now() - timedelta(days=days)):
            return {'renewed': 1}
        reason = _protection(session)
        if reason:
            return {reason: 1}
        if not _graph_fits(sid, max_children):
            return {'deferred_oversized': 1}
        works = PrivateWork.objects.filter(session_id=sid)
        kept = works.filter(kept_revision__isnull=False).exists()
        if not kept:
            if not dry_run:
                session.delete()
            return {'deleted_chats': 1}
        changes = {'protected_kept': 1}
        unrelated = works.filter(kept_revision__isnull=True)
        count = unrelated.count()  # graph already proved bounded
        changes['removed_private_work'] = count
        transcript = AssistantSession.objects.filter(pk=sid).exclude(state=default_state())
        changes['cleared_transcripts'] = int(transcript.exists())
        snapshots = SourceQuery.objects.filter(session_id=sid, accepted_at__lt=cutoff).exclude(
            state__in=(*SourceQuery.ACTIVE_STATES, SourceQuery.UNCONFIRMED)).filter(
                ~models.Q(state=SourceQuery.SUCCEEDED) | models.Q(finished_at__lt=cutoff)).exclude(sql='', result={})
        changes['cleared_source_snapshots'] = snapshots.count()
        changes['unchanged_shells'] = int(not count and not changes['cleared_transcripts'] and not changes['cleared_source_snapshots'])
        if not dry_run:
            # Preserve every surviving revision's recipes before any SQL clear.
            # The graph and transaction budget above bound this legacy repair.
            from .query_recipes import preserve_revision
            from .work_models import WorkRevision
            for revision in WorkRevision.objects.filter(work__in=works.filter(kept_revision__isnull=False)).defer('content').select_related('work'):
                preserve_revision(revision.work, revision, studio=session.studio,
                                  actor=session.user, session=session)
            if not _graph_fits(sid, max_children):
                raise WorkError('Preserved recipe graph exceeds the retention bound.')
            unrelated.delete()
            if changes['cleared_transcripts']:
                from . import storage
                storage.write(session, state=default_state(), activity=False)
            for snapshot in snapshots:
                fields = ['sql']
                if snapshot.state == SourceQuery.SUCCEEDED and snapshot.result:
                    # Preserve original evidence and exact Chat ledger deltas.
                    # Unknown completion clocks cannot be inferred from age.
                    if snapshot.finished_at is None:
                        raise WorkError('Source completion age is unknown.')
                    from .generated_data_retention import result_size
                    if (snapshot.result_digest not in (None, work_digest(snapshot.result))
                            or snapshot.result_byte_count not in (None, result_size(snapshot.result))):
                        raise WorkError('Source result evidence changed.')
                    SourceQuery.objects.all()._erase_generated_result(identity=snapshot.pk,
                        expired_at=timezone.now(), digest=work_digest(snapshot.result),
                        byte_count=result_size(snapshot.result))
                    snapshot.refresh_from_db()
                elif snapshot.state != SourceQuery.SUCCEEDED:
                    # Terminal failures can retain legacy partial results.
                    # Clear them through receipt accounting without inventing
                    # a successful-result expiry witness.
                    snapshot.result = {}
                    fields.append('result')
                snapshot.sql = ''
                snapshot.save(update_fields=fields)
        return changes


def sweep_chat_retention(*, cursor=None, max_sessions=100, max_children=512,
                         deadline_seconds=2, dry_run=False):
    """One bounded page; counters on dry runs mean *would*, under concurrent writes.

    Cursor is an internal durable metadata value, not a public bearer token.
    Busy/oversized/protected rows advance it and are revisited next sweep.
    """
    if (type(max_sessions) is not int or not 1 <= max_sessions <= 100
            or type(max_children) is not int or not 1 <= max_children <= 512
            or not 0 < deadline_seconds <= 2):
        raise ValueError('Invalid assistant sweep bounds.')
    start = monotonic()
    page = SweepPage(dry_run=dry_run)
    days = effective_retention_days()
    if not days:
        from apps.orgs.models import Organization
        with transaction.atomic(), _budget(start + deadline_seconds):
            _limits()
            overrides = Organization.objects.filter(inactive_chat_days__isnull=False).exclude(inactive_chat_days=0).exists()
        if not overrides:
            page.complete = True
            return page
    now = timezone.now()
    # Candidate selection must cover every finite organization override,
    # including those shorter than an inherited/off operator policy. The
    # composite activity index and keyset LIMIT bound each page; each locked
    # candidate resolves its actual current window before any mutation.
    cutoff = now - timedelta(days=1)
    after = 0
    after_at = None
    with transaction.atomic(), _budget(start + deadline_seconds):
        _limits()
        high = AssistantSession.objects.order_by('-pk').values_list('pk', flat=True).first() or 0
        if cursor is not None:
            if (not isinstance(cursor, dict) or set(cursor) != {'after', 'after_at', 'high', 'cutoff'}
                    or any(type(cursor[k]) is not int or cursor[k] < 0 for k in ('after', 'high'))):
                raise ValueError('Invalid assistant sweep cursor.')
            after, high = cursor['after'], cursor['high']
            after_at = timezone.datetime.fromisoformat(cursor['after_at']) if cursor['after_at'] else None
            cutoff = timezone.datetime.fromisoformat(cursor['cutoff'])
            if (timezone.is_naive(cutoff) or after > high or cutoff > now
                    or after_at is not None and (timezone.is_naive(after_at) or after_at > cutoff)):
                raise ValueError('Invalid assistant sweep cursor.')
        rows = AssistantSession.objects.filter(updated_at__lt=cutoff, pk__lte=high)
        if after_at is not None:
            # A tuple comparison supplies the composite index's start bound;
            # an OR filter can rescan earlier protected shells on every page.
            rows = rows.filter(RawSQL(
                '("assistant_assistantsession"."updated_at", "assistant_assistantsession"."id") > (%s, %s)',
                [after_at, after], output_field=models.BooleanField()))
        ids = list(rows.order_by('updated_at', 'pk').values_list('updated_at', 'pk')[:max_sessions + 1])
    for activity, sid in ids[:max_sessions]:
        if monotonic() - start >= deadline_seconds:
            break
        try:
            changes = _candidate(sid, cutoff, max_children, dry_run, start + deadline_seconds)
        except (PermissionDenied, WorkError):
            changes = {'deferred_recipe': 1}
        except MaintenanceDeadline:
            changes = {'deferred_busy': 1}
        except DatabaseError as exc:
            code = getattr(exc.__cause__, 'sqlstate', None) or getattr(exc.__cause__, 'pgcode', None)
            if code not in ('55P03', '57014', '40P01'):
                raise
            changes = {'deferred_busy': 1}
        for key, value in changes.items():
            setattr(page, key, getattr(page, key) + value)
        page.scanned_sessions += 1
        after, after_at = sid, activity
    page.complete = len(ids) <= max_sessions and page.scanned_sessions == len(ids)
    page.cursor = None if page.complete else {'after': after, 'after_at': after_at.isoformat() if after_at else None, 'high': high, 'cutoff': cutoff.isoformat()}
    page.elapsed_ms = int((monotonic() - start) * 1000)
    return page


def _run_retention(*, dry_run=False):
    """Compatibility/command adapter with target-specific resumable health."""
    from apps.core.models import OpsState
    with transaction.atomic():
        _limits()
        prior = OpsState.objects.filter(key='cleanup_assistant').first()
    payload = prior.payload if prior else {}
    try:
        page = sweep_chat_retention(cursor=None if dry_run else payload.get('cursor'), dry_run=dry_run)
    except Exception as exc:
        if not dry_run:
            with transaction.atomic():
                _limits()
                OpsState.record('cleanup_assistant', ok=False, **{
                    **payload, 'failure_code': type(exc).__name__, 'failed_at': timezone.now().isoformat()})
        raise
    if not dry_run:
        data = page.as_dict()
        deferred = sum(getattr(page, k) for k in ('deferred_active', 'deferred_uncertain', 'deferred_busy', 'deferred_oversized'))
        previous_deferred = int(payload.get('sweep_deferred', 0)) if payload.get('cursor') else 0
        data['sweep_deferred'] = previous_deferred + deferred
        data['last_completed_at'] = (timezone.now().isoformat() if page.complete else payload.get('last_completed_at'))
        data['sweep_started_at'] = payload.get('sweep_started_at') if payload.get('cursor') else timezone.now().isoformat()
        with transaction.atomic():
            _limits()
            OpsState.record('cleanup_assistant', ok=not data['sweep_deferred'], **data)
    return page


def coordinator_tick():
    """One restartable bounded unit per 30-second coordinator interval.

    Rotate activation, impact preparation and cleanup; due activation is a separate
    tick so scheduling or promotion never invokes deletion in its call chain.
    The coordinator's existing database lease prevents parallel coordinators.
    """
    from .models import RetentionImpact
    from .retention_impact import tick
    from apps.orgs.models import Organization
    from apps.orgs.chat_retention import activate
    from apps.core.models import OpsState
    now = timezone.now()
    with transaction.atomic():
        _limits()
        expired = list(RetentionImpact.objects.filter(expires_at__lt=now-timedelta(days=30))
            .exclude(state='scheduled').order_by('expires_at').values_list('pk', flat=True)[:100])
        RetentionImpact.objects.filter(pk__in=expired).delete()
        progress = OpsState.objects.filter(key='assistant_retention_coordinator').first()
        phase = ((progress.payload.get('phase', 0) if progress else 0) + 1) % 3
        OpsState.record('assistant_retention_coordinator', phase=phase, progressed_at=now.isoformat())
        due = Organization.objects.filter(chat_retention_due_at__lte=now).order_by(
            'chat_retention_due_at', 'pk').values_list('pk', flat=True).first() if phase == 1 else None
        job = RetentionImpact.objects.filter(state__in=['accepted', 'running']).filter(
            models.Q(lease_until__isnull=True) | models.Q(lease_until__lte=now)
        ).order_by('created_at').values_list('pk', flat=True).first() if phase == 2 else None
    if due:
        activate(due)
    elif job:
        tick(job)
    else:
        run_retention()



def run_retention(*, dry_run=False):
    """Session lease serializes nightly/manual/coordinator cursor writers.

    PostgreSQL releases this lock on process/connection loss. No transaction
    spans multiple candidate mutations and no loop runs more than one page.
    """
    if dry_run:
        return _run_retention(dry_run=True)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s, 315)', [LOCK_NAMESPACE])
        acquired = cursor.fetchone()[0]
    if not acquired:
        return SweepPage(failure_code='coordinator_busy')
    try:
        return _run_retention()
    finally:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s, 315)', [LOCK_NAMESPACE])
