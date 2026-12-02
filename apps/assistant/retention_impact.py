"""Bounded read-only impact estimation. No transcript or graph materialization."""
from datetime import timedelta
from time import monotonic

from django.db import DatabaseError, models, transaction
from django.db.models import Exists, OuterRef
from django.db.models.expressions import RawSQL
from django.utils import timezone

from apps.orgs.chat_retention import _binding
from .models import AssistantSession, RetentionImpact, default_state
from .retention import MaintenanceDeadline, _budget, _limits, _protection
from .storage_models import ChatStorageLedger
from .work_models import PrivateWork


def measure_session_metadata(session, *, accounting_complete):
    """Use loaded measurements only; incomplete accounting stays unknown.

    Recovery transcript bytes are already part of storage_bytes. Receipt bytes
    include reservation metadata, but exclude unused reserved capacity. Neither
    field measures report files or physical disk space that cleanup may reclaim.
    """
    if not accounting_complete or session.storage_bytes is None:
        return None
    measured = session.storage_bytes + (session.storage_receipt_bytes or 0)
    if measured < 0:
        raise ValueError('Invalid metadata byte measurement.')
    return measured


def run_impact_tick(impact_id, *, model, binding_fn, process_page, budget_s_fn=None):
    """Shared leased page runner for read-only retention impact estimation."""
    start = monotonic()
    with transaction.atomic():
        _limits()
        job = model.objects.select_for_update(skip_locked=True).filter(pk=impact_id).first()
        now = timezone.now()
        if not job or job.state not in ('accepted', 'running') or job.lease_until and job.lease_until > now:
            return
        if job.expires_at <= now:
            job.state = 'expired'
            job.save(update_fields=['state'])
            return
        if job.examined >= 10000 or job.elapsed_ms >= 29800:
            job.state, job.partial, job.lease_until = 'ready', True, None
            job.save(update_fields=['state', 'partial', 'lease_until'])
            return
        job.state, job.lease_until = 'running', now + timedelta(seconds=10)
        job.save(update_fields=['state', 'lease_until'])
    try:
        budget_s = budget_s_fn(job) if budget_s_fn else 2
        with transaction.atomic(), _budget(start + budget_s):
            _limits()
            job = model.objects.select_for_update().select_related('org').get(pk=impact_id)
            if not binding_fn(job.org, job):
                job.state = 'stale'
            elif job.examined >= 10000 or job.elapsed_ms >= 30000:
                job.state, job.partial = 'ready', True
            else:
                process_page(job, start)
            job.lease_until = None
            job.save()
    except (DatabaseError, MaintenanceDeadline):
        # Read-only page rollback: charge failed time, retain cursor and retry
        # after lease expiry. No automatic replay of a mutation is involved.
        with transaction.atomic():
            _limits()
            job = model.objects.select_for_update().get(pk=impact_id)
            job.elapsed_ms += max(1, int((monotonic() - start) * 1000))
            if job.elapsed_ms >= 30000:
                job.partial, job.state = True, 'ready'
            job.save(update_fields=['elapsed_ms', 'partial', 'state'])


def _process_chat_page(job, start):
    accounting_complete = ChatStorageLedger.objects.filter(
        organization_id=job.org_id, complete=True).exists()
    rows = AssistantSession.objects.filter(org_id=job.org_id, pk__lte=job.high, updated_at__lt=job.cutoff)
    if job.after_at:
        rows = rows.filter(RawSQL(
            '("assistant_assistantsession"."updated_at", "assistant_assistantsession"."id") > (%s, %s)',
            [job.after_at, job.after_id], output_field=models.BooleanField()))
    rows = list(rows.order_by('updated_at', 'pk').annotate(
        has_kept=Exists(PrivateWork.objects.filter(session_id=OuterRef('pk'), kept_revision__isnull=False)),
        has_transcript=Exists(AssistantSession.objects.filter(pk=OuterRef('pk')).exclude(state=default_state())))
        .only('id', 'org_id', 'updated_at', 'turn_token', 'in_flight_until',
              'storage_bytes', 'storage_receipt_bytes')[:min(100, 10000 - job.examined) + 1])
    summary = dict(job.summary)
    used = 0
    for session in rows[:min(100, 10000 - job.examined)]:
        if monotonic() - start >= 1.7:
            break
        reason = _protection(session)
        category = ('preserve_or_defer' if reason else 'would_delete_chat' if not session.has_kept
                    else 'clear_transcript_keep_work' if session.has_transcript else 'preserve_kept_shell')
        summary[category] = summary.get(category, 0) + 1
        measured = measure_session_metadata(session, accounting_complete=accounting_complete)
        if measured is None:
            summary['unknown_byte_sessions'] = summary.get('unknown_byte_sessions', 0) + 1
        elif type(measured) is not int or measured < 0:
            raise ValueError('Invalid metadata byte measurement.')
        else:
            summary['known_logical_bytes'] = summary.get('known_logical_bytes', 0) + measured
            summary['known_byte_sessions'] = summary.get('known_byte_sessions', 0) + 1
        job.after_at, job.after_id = session.updated_at, session.pk
        used += 1
    job.examined += used
    job.elapsed_ms += max(1, int((monotonic() - start) * 1000))
    job.summary = summary
    complete = len(rows) <= used
    job.partial = not complete and (job.examined >= 10000 or job.elapsed_ms >= 30000)
    if complete or job.partial:
        job.state = 'ready'


def tick(impact_id):
    """One leased page, at most 100 identities / 2 seconds, 10k / 30s total."""
    run_impact_tick(
        impact_id, model=RetentionImpact, binding_fn=_binding, process_page=_process_chat_page,
        budget_s_fn=lambda job: min(2, (30000 - job.elapsed_ms) / 1000),
    )
