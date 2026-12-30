"""Durable private native preparation. Candidate content has no delivery API."""
from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import close_old_connections, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from apps.core import roles
from apps.core.request_access import actor_studio_access

from . import preview_process as process
from . import work
from .analysis_models import AnalysisCandidate
from .payload_tombstones import GeneratedDataExpired
from .preview_models import PreparedPreview as Output
from .preview_models import PreviewPreparation as Job
from .preview_models import PreviewReservation as Slot
from .work_models import PrivateWork, WorkRevision

ACTIVE = ('accepted', 'running')
PENDING_TTL = timedelta(minutes=5)
LEASE = timedelta(seconds=35)  # greater than the hard 25-second process deadline
ERROR = 'This private report is unavailable or its source policy changed.'
EXPIRED_PREPARATION = 'Preview preparation expired. Start a new preparation.'
logger = logging.getLogger(__name__)


class RendererChanged(work.WorkError):
    pass


class DeveloperRequired(PermissionDenied):
    pass


def _check(condition):
    if not condition:
        raise PermissionDenied(ERROR)


def _require_developer(studio, actor):
    if not roles.at_least(actor_studio_access(actor, studio).role, roles.DEVELOPER):
        raise DeveloperRequired("Preparing or keeping a report requires developer access.")


def _audit_job(job, event):
    source = PrivateWork.objects.select_related('org').filter(runs__candidates__preparations=job).first()
    if source is not None:
        work._audit(source, event, preparation_id=str(job.pk))


def _candidate(identifier, *, studio, actor, session, content=False, allow_expired=False):
    from .candidate_access import read_candidate
    try:
        result = read_candidate(identifier, studio=studio, actor=actor, session=session,
                                content=content, max_bytes=process.MAX_INPUT, kind='report')
        if result[0].data_expired_at is not None and not allow_expired:
            raise GeneratedDataExpired()
        _check(result[1].source_kind != 'analysis')
        return result
    except PermissionDenied:
        raise PermissionDenied(ERROR) from None


@transaction.atomic
def recover_jobs(
    model,
    *,
    pending_ttl,
    audit_fn=None,
    audit_event='preview_expired',
    stale_message=EXPIRED_PREPARATION,
    expired_message=None,
):
    work.lock_scope()
    now = timezone.now()
    rows = list(model.objects.filter(
        Q(state='accepted', accepted_at__lte=now - pending_ttl)
        | Q(state='running', lease_expires_at__isnull=False, lease_expires_at__lte=now)
    ).order_by('accepted_at')[:100])
    for job in rows:
        expired_accepted = job.state == 'accepted'
        job.state = 'failed' if expired_accepted else 'unconfirmed'
        job.message = (expired_message or stale_message) if expired_accepted else stale_message
        job.finished_at = now
        job.save(update_fields=['state', 'message', 'finished_at'])
        if audit_fn is not None:
            audit_fn(job, audit_event)
        if expired_accepted:
            Slot.objects.filter(pk=job.pk, started=False).delete()
        # A started slot is released only by the owner after process reaping.
    return len(rows)


def check_slot_capacity(session_id, org_id):
    for rows, ceiling in (
        (Slot.objects.filter(conversation_id=session_id), 2),
        (Slot.objects.filter(organization_id=org_id), 4),
        (Slot.objects.all(), 16),
    ):
        if rows.count() >= ceiling:
            raise work.WorkLimitReached('Private preview capacity is occupied.')


@transaction.atomic
def fail_job(model, identifier, message, *, lease_token=None, unconfirmed=False,
             audit_fn=None, audit_event='preview_failed'):
    work.lock_scope()
    rows = model.objects.filter(pk=identifier, state__in=ACTIVE)
    rows = rows.filter(lease_token=lease_token) if lease_token else rows.filter(state='accepted')
    job = rows.first()
    if job is not None:
        rows.update(state='unconfirmed' if unconfirmed else 'failed', message=message[:200], finished_at=timezone.now())
        if audit_fn is not None:
            audit_fn(job, audit_event)
    Slot.objects.filter(pk=identifier, started=False).delete()


def cancel_job(job, *, audit_fn=None, audit_event='preview_cancelled'):
    """Caller owns the private mutation lock and has resolved the exact job."""
    if job.state in (*ACTIVE, 'ready'):
        job.state, job.finished_at = 'cancelled', timezone.now()
        job.save(update_fields=['state', 'finished_at'])
        if audit_fn is not None:
            audit_fn(job, audit_event)
        Slot.objects.filter(pk=job.pk, started=False).delete()
    return {'id': str(job.pk), 'state': job.state}


def recover():
    return recover_jobs(Job, pending_ttl=PENDING_TTL, audit_fn=_audit_job)


def admit(candidate, *, idempotency_key, studio, actor, session, replace_preparation=None):
    _require_developer(studio, actor)
    recover()  # never roll recovery back with a rejected admission
    _candidate(candidate, studio=studio, actor=actor, session=session)
    installed = process.installation()  # filesystem IO outside DB locks
    return _admit(candidate, idempotency_key=idempotency_key, renderer=installed.fingerprint,
                  studio=studio, actor=actor, session=session, replace_preparation=replace_preparation)


@transaction.atomic
def _admit(candidate, *, idempotency_key, renderer, studio, actor, session, replace_preparation=None):
    work.lock_scope()
    _require_developer(studio, actor)
    candidate, revision, source, binding, _ = _candidate(candidate, studio=studio, actor=actor, session=session)
    work.require_repository(studio)
    if type(idempotency_key) is not str or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', idempotency_key):
        raise work.WorkError('Provide a valid preparation request key.')
    if replace_preparation is not None:
        previous = Job.objects.filter(pk=replace_preparation, candidate=candidate, state='ready', binding=binding).first()
        current_candidate = AnalysisCandidate.objects.filter(run__work=source, run__state='succeeded').order_by(
            '-created_at', '-pk').values_list('pk', flat=True).first()
        latest_revision = WorkRevision.objects.filter(work=source).order_by('-number').values_list('pk', flat=True).first()
        if (previous is None or previous.renderer == renderer or candidate.pk != current_candidate
                or revision.pk != latest_revision or not Output.objects.filter(
                    preparation=previous, candidate=candidate, revision=revision, binding=binding,
                    renderer=previous.renderer, data_expired_at__isnull=True,
                ).exclude(pk=source.kept_preview_id).exists()):
            raise work.WorkError('This preview can no longer be prepared automatically.')
    old = Job.objects.filter(candidate=candidate, idempotency_key=idempotency_key).first()
    if old:
        if old.binding != binding or old.renderer != renderer:
            raise work.WorkError('This request key belongs to an older preparation. Start a new preparation.')
        return old
    if Job.objects.filter(candidate__run__org_id=studio.org_id).count() >= 8192:
        raise work.WorkLimitReached('Private preparation history is full; discard unneeded work.')
    check_slot_capacity(session.pk, studio.org_id)
    # Bound the render by the storage available when the job is admitted.
    output_limit = min(process.MAX_OUTPUT, work._quota(session, studio.org_id, 1))
    job = Job.objects.create(candidate=candidate, idempotency_key=idempotency_key, binding=binding, renderer=renderer)
    Slot.objects.create(id=job.pk, organization_id=studio.org_id, conversation_id=session.pk,
                        reserved_bytes=output_limit)
    work._audit(source, 'preview_accepted', preparation_id=str(job.pk))
    return job


@transaction.atomic
def _claim(identifier):
    work.lock_scope()
    job = Job.objects.select_related('candidate__run__studio', 'candidate__run__user', 'candidate__run__session').defer(
        'candidate__content', 'candidate__build_request_witness', 'candidate__run__session__state').filter(pk=identifier).first()
    if job is None or job.state != 'accepted' or job.accepted_at <= timezone.now() - PENDING_TTL:
        return None
    run = job.candidate.run
    _require_developer(run.studio, run.user)
    context = {'studio': run.studio, 'actor': run.user, 'session': run.session}
    _, _, _, binding, payload = _candidate(job.candidate_id, content=True, **context)
    _check(binding == job.binding)
    token = uuid.uuid4()
    if not Slot.objects.filter(pk=job.pk, started=False).update(started=True, lease_token=token):
        return None
    reserved_bytes = Slot.objects.values_list('reserved_bytes', flat=True).get(pk=job.pk)
    output_limit = process.MAX_OUTPUT if reserved_bytes is None else reserved_bytes
    job.state, job.lease_token, job.lease_expires_at = 'running', token, timezone.now() + LEASE
    job.save(update_fields=['state', 'lease_token', 'lease_expires_at'])
    return job, context, payload, output_limit


def _live(job, context):
    from apps.studios.repository_readiness import repository_ready
    if not repository_ready(context["studio"]):
        return False
    fresh = Job.objects.filter(pk=job.pk, state='running', lease_token=job.lease_token,
                               lease_expires_at__gt=timezone.now()).first()
    if fresh is None:
        return False
    _require_developer(context['studio'], context['actor'])
    _, _, _, binding, _ = _candidate(fresh.candidate_id, **context)
    return fresh.binding == binding


def _finish(job, context, result, message='', *, output_limit):
    # Serialize/hash the bounded document before taking the private mutation lock.
    size = len(json.dumps(result, ensure_ascii=True).encode()) if result is not None else 0
    if size > output_limit:
        raise work.WorkLimitReached('The prepared report exceeds its output limit.')
    digest = work.digest(result) if result is not None else None
    return _finish_prepared(job, context, result, message, size, digest)


@transaction.atomic
def _finish_prepared(job, context, result, message, size, digest):
    work.lock_scope()
    fresh = Job.objects.filter(pk=job.pk, state='running', lease_token=job.lease_token,
                               lease_expires_at__gt=timezone.now()).first()
    if fresh is None:
        return False
    _require_developer(context['studio'], context['actor'])
    candidate, revision, source, binding, _ = _candidate(fresh.candidate_id, **context)
    _check(binding == fresh.binding)
    if result is not None:
        work._quota(context['session'], context['studio'].org_id, size, preview_reservation=job.pk)
        from .output_evidence import CONTRACT
        Output.objects.create(validation_contract=CONTRACT, content_digest=digest, preparation=fresh, candidate=candidate, revision=revision,
            binding=binding, renderer=fresh.renderer, title=result['title'], content=result, byte_count=size, retained_byte_count=size)
    fresh.state, fresh.message, fresh.finished_at = ('ready' if result is not None else 'failed'), message[:200], timezone.now()
    fresh.save(update_fields=['state', 'message', 'finished_at'])
    work._audit(source, 'preview_' + fresh.state, preparation_id=str(job.pk))
    return True


def _failed(identifier, message, *, lease_token=None, unconfirmed=False):
    return fail_job(Job, identifier, message, lease_token=lease_token, unconfirmed=unconfirmed, audit_fn=_audit_job)


def run_once():
    """One fixed consumer step. Never runs generated code or analysis work."""
    recover()
    identifier = Job.objects.filter(state='accepted').order_by('accepted_at').values_list('pk', flat=True).first()
    if identifier is None:
        return False
    claimed = None
    supervision = process.Supervision()
    try:
        installed = process.installation()
        claimed = _claim(identifier)
        if claimed is None:
            return True
        job, context, payload, output_limit = claimed
        if job.renderer != installed.fingerprint:
            raise process.PreviewUnavailable('The installed renderer changed. Start a new preparation.')
        result = process.render(payload, installed, alive=lambda: _live(job, context), supervision=supervision,
                                max_output=output_limit)
        # Rehash installed identity outside the transaction. Never bless output
        # prepared across an upgrade. Delivery independently repeats this check.
        if process.installation().fingerprint != job.renderer:
            raise process.PreviewUnavailable('The installed renderer changed. Start a new preparation.')
        _finish(job, context, result, output_limit=output_limit)
    except (PermissionDenied, work.WorkError, process.PreviewUnavailable) as exc:
        message = ERROR if isinstance(exc, PermissionDenied) else str(exc)
        _failed(identifier, message, lease_token=claimed[0].lease_token if claimed else None,
                unconfirmed=supervision.may_be_running)
    except Exception:
        logger.warning('Private preview preparation failed', extra={'preparation_id': str(identifier)})
        _failed(identifier, 'Private preview preparation failed.',
                lease_token=claimed[0].lease_token if claimed else None, unconfirmed=supervision.may_be_running)
    finally:
        if claimed is not None and not supervision.may_be_running:
            # An attempted spawn retains capacity unless its exact supervisor
            # was reaped. Termination failures cannot release the slot merely
            # because render() raised. Erasure does not remove this reservation.
            Slot.objects.filter(pk=identifier, lease_token=claimed[0].lease_token).delete()
    return True


def _job(identifier, context, *, allow_expired=False):
    try:
        job = Job.objects.get(pk=identifier)
    except (Job.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(ERROR) from None
    candidate, revision, _, binding, _ = _candidate(job.candidate_id, allow_expired=allow_expired, **context)
    _check(job.binding == binding)
    job.candidate = candidate  # cache only the already authorized metadata row
    job._source_revision = revision
    return job


def status(identifier, **context):
    job = _job(identifier, context, allow_expired=True)
    output = Output.objects.defer('content').filter(preparation=job).first()
    expired_at = job.candidate.data_expired_at or (output.data_expired_at if output is not None else None)
    state, message = job.state, job.message
    now = timezone.now()
    if expired_at is not None:
        state, message = 'data_expired', 'Generated data expired. Your source is saved.'
    elif state == 'accepted' and job.accepted_at <= now - PENDING_TTL:
        state, message = 'failed', EXPIRED_PREPARATION
    elif state == 'running' and job.lease_expires_at is not None and job.lease_expires_at <= now:
        state, message = 'unconfirmed', EXPIRED_PREPARATION
    return {'id': str(job.pk), 'state': state, 'message': message,
            'work_id': str(job._source_revision.work_id),
            'candidate': str(job.candidate_id),
            'generated_at': job.candidate.created_at.isoformat(),
            'data_expired_at': expired_at.isoformat() if expired_at is not None else None}


def _neighbouring_previews(revision, renderer, context):
    """Return only authorized IDs. Each version must still pass delivery on open."""
    outputs = Output.objects.filter(
        revision__work_id=revision.work_id, renderer=renderer, preparation__state="ready",
        data_expired_at__isnull=True, candidate__data_expired_at__isnull=True,
    )
    versions = {}
    for key, query, order in (
        ("previous", outputs.filter(revision__number__lt=revision.number), "-revision__number"),
        ("next", outputs.filter(revision__number__gt=revision.number), "revision__number"),
    ):
        row = query.order_by(order, "-created_at", "-pk").values(
            "revision_id", "preparation_id", "binding", "candidate_id").first()
        if not row:
            continue
        try:
            job = _job(row["preparation_id"], context)
        except (PermissionDenied, work.WorkError, GeneratedDataExpired):
            continue
        other = job._source_revision
        if (job.renderer == renderer and job.binding == row["binding"] and job.state == "ready"
                and job.candidate_id == row["candidate_id"] and other.pk == row["revision_id"]
                and other.work_id == revision.work_id):
            versions[key] = {"preparation": str(job.pk), "number": other.number}
    return versions


def deliver(identifier, **context):
    job = _job(identifier, context)
    renderer = process.installation().fingerprint
    _check(job.state == 'ready')
    if renderer != job.renderer:
        raise RendererChanged('The installed renderer changed. Prepare this report again.')
    row = Output.objects.defer('content').get(preparation=job)
    if row.data_expired_at is not None:
        raise GeneratedDataExpired()
    _check(row.binding == job.binding and row.renderer == renderer and row.candidate_id == job.candidate_id
           and row.revision_id == job._source_revision.pk and 0 < row.byte_count <= process.MAX_OUTPUT)
    result = row.content
    if result is None:
        raise GeneratedDataExpired()
    if len(json.dumps(result, ensure_ascii=True).encode()) > process.MAX_OUTPUT:
        raise work.WorkError('The prepared report exceeds its output limit.')
    if row.content_digest is not None and work.digest(result) != row.content_digest:
        raise work.WorkError('Prepared report integrity check failed.')
    return {**result, 'id': str(row.pk), 'revision': str(row.revision_id),
            'versions': _neighbouring_previews(job._source_revision, renderer, context),
            'revision_number': job._source_revision.number, 'candidate': str(row.candidate_id), 'preparation': str(job.pk)}


def keep(identifier, **context):
    # Authorization/tombstones precede installation IO; mutation rechecks them.
    _require_developer(context['studio'], context['actor'])
    _job(identifier, context)
    renderer = process.installation().fingerprint
    return _keep(identifier, renderer, context)


@transaction.atomic
def _keep(identifier, renderer, context):
    work.lock_scope()
    _require_developer(context['studio'], context['actor'])
    job = _job(identifier, context)
    work.require_repository(context["studio"])
    _check(job.state == 'ready' and job.renderer == renderer)
    row = Output.objects.defer('content').get(preparation=job)
    if row.data_expired_at is not None:
        raise GeneratedDataExpired()
    candidate, revision, source, binding, _ = _candidate(job.candidate_id, **context)
    _check(row.binding == binding and row.renderer == renderer and row.revision_id == revision.pk
           and row.candidate_id == candidate.pk)
    source.kept_revision, source.kept_preview = revision, row
    source.save(update_fields=['kept_revision', 'kept_preview'])
    work._audit(source, 'preview_kept', preview_id=str(row.pk), revision_id=str(revision.pk))
    return {'kept_preview': str(row.pk), 'kept_revision': str(revision.pk)}


@transaction.atomic
def cancel(identifier, **context):
    work.lock_scope()
    return _cancel_job(_job(identifier, context, allow_expired=True))


def _cancel_job(job):
    return cancel_job(job, audit_fn=_audit_job)


def overview(*, studio, actor, session, page=1):
    current, user, conversation = work.context(studio=studio, actor=actor, session=session)
    from .analysis_models import AnalysisExecutionReceipt
    from .document_models import DocumentPreviewPreparation, PreparedDocumentPreview, RevisionCapture
    from .review_models import SourceReview
    from .run_models import AgentRun
    review = SourceReview.objects.filter(work_id=OuterRef('pk')).order_by('-created_at', '-pk')
    output = Output.objects.filter(candidate__run__work_id=OuterRef('pk')).order_by('-created_at', '-pk')
    candidate = AnalysisCandidate.objects.filter(run__work_id=OuterRef('pk'), run__state='succeeded').order_by('-created_at', '-pk')
    latest_run = AgentRun.objects.filter(work_id=OuterRef('pk')).order_by('-accepted_at', '-pk')
    # Only admitted, unexpired work sustains read-only metadata reconciliation.
    pending = Job.objects.filter(candidate_id=OuterRef('candidate'), state__in=ACTIVE,
                                accepted_at__gt=timezone.now() - PENDING_TTL).order_by('-accepted_at', '-pk')
    doc_output = PreparedDocumentPreview.objects.filter(revision__work_id=OuterRef('pk')).order_by('-created_at', '-pk')
    doc_pending = DocumentPreviewPreparation.objects.filter(
        revision__work_id=OuterRef('pk'), state__in=ACTIVE, accepted_at__gt=timezone.now() - PENDING_TTL
    ).order_by('-accepted_at', '-pk')
    latest = WorkRevision.objects.filter(work_id=OuterRef('pk')).order_by('-number')
    rows = PrivateWork.objects.filter(studio=current, user=user, session=conversation).annotate(
        candidate=Subquery(candidate.values('pk')[:1]),
        candidate_expired_at=Subquery(candidate.values('data_expired_at')[:1]),
        generated_at=Subquery(candidate.values('created_at')[:1]),
        pending_preparation=Subquery(pending.values('pk')[:1]),
        latest_review=Subquery(review.values('pk')[:1]),
        _source_kind=Subquery(latest.values('source_kind')[:1]),
        _candidate_kind=Subquery(candidate.values('run__kind')[:1]),
        title=Subquery(output.values('title')[:1]), preparation=Subquery(output.values('preparation_id')[:1]),
        preview_revision=Subquery(output.values('revision_id')[:1]),
        preview_number=Subquery(output.values('revision__number')[:1]),
        preview_candidate=Subquery(output.values('candidate_id')[:1]),
        preview_expired_at=Subquery(output.values('data_expired_at')[:1]),
        latest_revision=Subquery(latest.values('pk')[:1]),
        latest_number=Subquery(latest.values('number')[:1]),
        _latest_run_id=Subquery(latest_run.values('pk')[:1]),
        latest_run_state=Subquery(latest_run.values('state')[:1]),
        kept_number=Subquery(
            WorkRevision.objects.filter(pk=OuterRef('kept_revision_id')).values('number')[:1]),
        kept_preparation=Subquery(Output.objects.filter(pk=OuterRef('kept_preview_id')).values('preparation_id')[:1]),
        kept_expired_at=Subquery(Output.objects.filter(pk=OuterRef('kept_preview_id')).values('data_expired_at')[:1]),
        doc_title=Subquery(doc_output.values('title')[:1]),
        doc_format=Subquery(doc_output.values('document_format')[:1]),
        doc_preparation=Subquery(doc_output.values('preparation_id')[:1]),
        doc_preview_id=Subquery(doc_output.values('pk')[:1]),
        doc_preview_revision=Subquery(doc_output.values('revision_id')[:1]),
        doc_preview_number=Subquery(doc_output.values('revision__number')[:1]),
        doc_preview_expired_at=Subquery(doc_output.values('data_expired_at')[:1]),
        doc_generated_at=Subquery(doc_output.values('created_at')[:1]),
        doc_pending_preparation=Subquery(doc_pending.values('pk')[:1]),
        doc_kept_preparation=Subquery(PreparedDocumentPreview.objects.filter(pk=OuterRef('kept_document_preview_id')).values('preparation_id')[:1]),
        doc_kept_expired_at=Subquery(PreparedDocumentPreview.objects.filter(pk=OuterRef('kept_document_preview_id')).values('data_expired_at')[:1]),
        _preview_pins=Subquery(output.values('candidate__provenance')[:1]),
        _candidate_pins=Subquery(candidate.values('provenance')[:1]),
        _latest_pins=Subquery(latest.values('provenance')[:1]),
        _kept_pins=Subquery(Output.objects.filter(pk=OuterRef('kept_preview_id')).values('candidate__provenance')[:1]),
        _doc_pins=Subquery(doc_output.values('revision__provenance')[:1]),
        _kept_doc_pins=Subquery(PreparedDocumentPreview.objects.filter(pk=OuterRef('kept_document_preview_id')).values('revision__provenance')[:1]),
    ).order_by('-created_at', '-pk').values('id', 'title', 'candidate', 'preparation', 'pending_preparation', 'kept_preparation', '_source_kind', '_candidate_kind',
        'latest_revision', 'latest_number', '_latest_run_id', 'latest_run_state', 'latest_review', 'kept_revision_id', 'kept_preview_id', 'kept_document_preview_id', 'kept_number',
        'preview_revision', 'preview_number', 'preview_candidate', 'candidate_expired_at', 'preview_expired_at', 'kept_expired_at', 'generated_at',
        'doc_title', 'doc_format', 'doc_preparation', 'doc_preview_id', 'doc_preview_revision', 'doc_preview_number',
        'doc_preview_expired_at', 'doc_generated_at', 'doc_pending_preparation', 'doc_kept_preparation', 'doc_kept_expired_at',
        '_preview_pins', '_candidate_pins', '_latest_pins', '_kept_pins', '_doc_pins', '_kept_doc_pins')
    result = Paginator(rows, 25).get_page(str(page) if len(str(page)) <= 10 else '1')
    records = list(result.object_list)
    from .authoring_access import MAX_PINS
    pins = {}
    for row in records:
        for key in ('_preview_pins', '_candidate_pins', '_latest_pins', '_kept_pins', '_doc_pins', '_kept_doc_pins'):
            lineage = row.pop(key) or []
            _check(type(lineage) is list and len(lineage) <= MAX_PINS)
            for pin in lineage:
                _check(type(pin) is dict and set(pin) == {'id', 'policy'}
                       and type(pin['id']) is str and type(pin['policy']) is str)
                _check(pin['id'] not in pins or pins[pin['id']] == pin['policy'])
                pins[pin['id']] = pin['policy']
    _overview_authority(pins, studio=current, actor=user, session=conversation)
    from copy import copy
    from .models import AssistantSession
    from .private_results import check_history, descriptor
    # Hydrate only the bounded reference array, never a growing transcript for
    # the selected-chat metadata region. Receipt/policy checks still run fresh.
    references = AssistantSession.objects.values_list('state___private_results', flat=True).get(pk=session.pk) or []
    selected = copy(session)
    selected.state = {'_private_results': references}
    check_history(selected, studio=current, actor=user)
    disclosed = {ref['work']: ref for ref in references}
    doc_rev_ids = [r['latest_revision'] for r in records if r.get('_source_kind') == 'analysis_document' and r.get('latest_revision')]
    expired_cap_revs = (
        set(RevisionCapture.objects.filter(revision_id__in=doc_rev_ids, capture__data_expired_at__isnull=False).values_list('revision_id', flat=True))
        if doc_rev_ids else set()
    )
    failed_run_ids = [
        r['_latest_run_id'] for r in records
        if r.get('_latest_run_id') and r.get('latest_run_state') == AgentRun.FAILED
    ]
    failed_diagnostics = {}
    if failed_run_ids:
        for pk, rec in AnalysisExecutionReceipt.objects.filter(pk__in=failed_run_ids).values_list('pk', 'receipt'):
            diag = str((rec or {}).get('diagnostic') or '').strip()[:240]
            if diag:
                failed_diagnostics[pk] = diag
    for row in records:
        latest_run_id = row.pop('_latest_run_id')
        row['latest_run_diagnostic'] = failed_diagnostics.get(latest_run_id, '') if latest_run_id else ''
        source_kind, candidate_kind = row.pop('_source_kind'), row.pop('_candidate_kind')
        row['output_kind'] = source_kind or candidate_kind or 'source'
        doc_fields = {
            'title': row.pop('doc_title'),
            'document_format': row.pop('doc_format'),
            'preparation': row.pop('doc_preparation'),
            'document_preview_id': row.pop('doc_preview_id'),
            'preview_revision': row.pop('doc_preview_revision'),
            'preview_number': row.pop('doc_preview_number'),
            'preview_expired_at': row.pop('doc_preview_expired_at'),
            'generated_at': row.pop('doc_generated_at'),
            'pending_preparation': row.pop('doc_pending_preparation'),
            'kept_preparation': row.pop('doc_kept_preparation'),
            'kept_expired_at': row.pop('doc_kept_expired_at'),
        }
        if row['output_kind'] == 'analysis_document':
            fmt = doc_fields['document_format'] or 'article'
            row.update(doc_fields)
            row['document_format'] = fmt
            row['capture_expired'] = row.get('latest_revision') in expired_cap_revs
            default_label = 'Presentation' if fmt == 'presentation' else 'Analysis draft'
            row['label'] = (row['title'] or default_label + ' · ' + str(row['id'])[:8])[:200]
        else:
            row['label'] = (row['title'] or {'analysis': 'Analysis', 'report': 'Report draft'}.get(row['output_kind'], 'Source')
                            + ' · ' + str(row['id'])[:8])[:200]
        row['conversation'] = conversation.pk
        ref = disclosed.get(str(row['id']))
        row['result_url'] = (descriptor(ref, studio=current, session=conversation)['result_url']
                             if ref and ref['kind'] == 'analysis' and row['output_kind'] == 'analysis' else None)
    result.object_list = records
    return result


def _overview_authority(pins, *, studio, actor, session):
    """Authorize one SQL page's metadata without decrypting private content.

    At most 25 rows × six bounded immutable lineages. Queries and grant
    memberships are fetched in bulk; source result/transcript blobs stay deferred.
    """
    from .authoring_access import MAX_PINS, authorize
    authorize([{'id': key, 'policy': value} for key, value in pins.items()],
              studio=studio, actor=actor, session=session, limit=25 * 6 * MAX_PINS)


class PreviewThread(threading.Thread):
    def __init__(self):
        super().__init__(name='private-preview', daemon=True)
        self.shutdown = threading.Event()

    def stop(self):
        self.shutdown.set()
        self.join(timeout=process.TIMEOUT + 5)

    def run(self):
        from . import document_captures, document_preview
        while not self.shutdown.is_set():
            close_old_connections()
            worked = False
            try:
                worked = run_once()
                if document_captures.run_once():
                    worked = True
                if document_preview.run_once():
                    worked = True
            except Exception:
                logger.exception('Private preview worker tick failed')
            finally:
                close_old_connections()
            if not worked:
                self.shutdown.wait(2)


def start_for_worker(*, is_runner):
    if not is_runner:
        return None
    thread = PreviewThread()
    thread.start()
    return thread
