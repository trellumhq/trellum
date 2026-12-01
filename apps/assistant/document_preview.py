"""Durable isolated preparation and delivery for native Analysis document drafts."""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import authoring_access, document_captures, document_source
from . import preview_process as process
from . import work
from .document_models import DocumentPreviewPreparation, PreparedDocumentPreview, RevisionCapture
from .payload_tombstones import GeneratedDataExpired
from .preview_models import PreviewReservation as Slot
from .work_models import WorkRevision

logger = logging.getLogger(__name__)

VALIDATION_CONTRACT = 'installed_analysis_document_v1'
MAX_INPUT = process.MAX_DOCUMENT_INPUT
MAX_OUTPUT = process.MAX_DOCUMENT_OUTPUT
ACTIVE = ('accepted', 'running')
PENDING_TTL = timedelta(minutes=5)
LEASE = timedelta(seconds=35)
ERROR = 'This analysis draft is unavailable or its source access changed.'


def _check(condition, message=ERROR):
    if not condition:
        raise work.WorkError(message)


def _doc_revision(
    work_id,
    revision_id,
    *,
    allow_expired=False,
    check_content=False,
    studio,
    actor,
    session,
):
    current, user, conversation = work.context(studio=studio, actor=actor, session=session)
    try:
        rev_uuid = uuid.UUID(str(revision_id))
        work_uuid = uuid.UUID(str(work_id)) if work_id is not None else None
    except (ValueError, TypeError, AttributeError):
        raise PermissionDenied(ERROR) from None

    qs = WorkRevision.objects.select_related('work').filter(
        pk=rev_uuid,
        work__studio=current,
        work__user=user,
        work__session=conversation,
    )
    if work_uuid is not None:
        qs = qs.filter(work_id=work_uuid)
    revision = qs.first()
    if revision is None or revision.source_kind != 'analysis_document':
        raise PermissionDenied(ERROR)

    work.provenance_for((), inherited=revision.provenance, studio=current, actor=user, session=conversation)

    bindings_qs = RevisionCapture.objects.filter(revision=revision).select_related('capture').order_by('stem')
    if not check_content:
        bindings_qs = bindings_qs.defer('capture__payload')
    bindings = list(bindings_qs)
    if bindings:
        cap_pins = authoring_access.merge(*(b.capture.provenance or [] for b in bindings))
        if cap_pins:
            authoring_access.authorize(cap_pins, studio=current, actor=user, session=conversation)
    expired = False
    for binding_row in bindings:
        cap = binding_row.capture
        if cap.session_id != conversation.pk:
            raise PermissionDenied(ERROR)
        if cap.data_expired_at is not None:
            expired = True
            if not allow_expired:
                raise GeneratedDataExpired()
        elif cap.state != 'ready':
            raise work.WorkError('One or more bound captures are not ready.')

    capture_pairs = [(b.stem, b.capture) for b in bindings]
    meta = document_source.validate_analysis_document(revision.content, captures=capture_pairs)
    binding_digest = document_source.document_binding(revision.content, captures=capture_pairs)

    evidence_map = None
    if check_content:
        evidence_map = document_captures.materialize_for_revision(
            revision,
            studio=current,
            actor=user,
            session=conversation,
            load_content=True,
        )
    return revision, revision.work, bindings, meta, binding_digest, evidence_map, expired


def admit(work_id, revision_id, *, idempotency_key, studio, actor, session):
    """Admit one exact analysis_document revision for isolated bwrap rendering."""
    if not idempotency_key or type(idempotency_key) is not str or not re.fullmatch(r'[A-Za-z0-9._:-]{1,80}', idempotency_key):
        raise work.WorkError('A valid preparation key is required.')
    from .purposes import require_workspace
    require_workspace(session)
    _doc_revision(work_id, revision_id, studio=studio, actor=actor, session=session)
    installed = process.installation()
    if not installed.document_scripts:
        raise process.PreviewUnavailable('Installed preview runtime lacks analysis document support.')
    return _admit(
        work_id,
        revision_id,
        idempotency_key=idempotency_key,
        renderer=installed.fingerprint,
        studio=studio,
        actor=actor,
        session=session,
    )


@transaction.atomic
def _admit(work_id, revision_id, *, idempotency_key, renderer, studio, actor, session):
    work.lock_scope()
    from .purposes import require_workspace
    require_workspace(session)
    revision, source, _, _, binding, _, _ = _doc_revision(
        work_id, revision_id, studio=studio, actor=actor, session=session
    )
    existing = DocumentPreviewPreparation.objects.filter(revision=revision, idempotency_key=idempotency_key).first()
    if existing is not None:
        _check(existing.binding == binding and existing.renderer == renderer)
        return existing
    if DocumentPreviewPreparation.objects.filter(revision__work__studio=studio).count() >= 8192:
        raise work.WorkLimitReached('Private preparation history is full; discard unneeded work.')
    for rows, ceiling in (
        (Slot.objects.filter(conversation_id=session.pk), 2),
        (Slot.objects.filter(organization_id=studio.org_id), 4),
        (Slot.objects.all(), 16),
    ):
        if rows.count() >= ceiling:
            raise work.WorkLimitReached('Private preview capacity is occupied.')
    work._quota(session, studio.org_id, MAX_OUTPUT)
    job = DocumentPreviewPreparation.objects.create(
        revision=revision,
        idempotency_key=idempotency_key,
        binding=binding,
        renderer=renderer,
    )
    Slot.objects.create(
        id=job.pk,
        organization_id=studio.org_id,
        conversation_id=session.pk,
        reserved_bytes=MAX_OUTPUT,
    )
    work._audit(source, 'document_preview_accepted', preparation_id=str(job.pk), revision_id=str(revision.pk))
    return job


@transaction.atomic
def _claim(identifier):
    work.lock_scope()
    job = DocumentPreviewPreparation.objects.select_related(
        'revision__work__studio', 'revision__work__user', 'revision__work__session'
    ).filter(pk=identifier).first()
    if job is None or job.state != 'accepted' or job.accepted_at <= timezone.now() - PENDING_TTL:
        return None
    source = job.revision.work
    context = {'studio': source.studio, 'actor': source.user, 'session': source.session}
    revision, _, _, meta, binding, evidence_map, _ = _doc_revision(
        source.pk, job.revision_id, check_content=True, **context
    )
    _check(binding == job.binding)
    envelope = {
        'kind': 'analysis_document',
        'version': 1,
        'slug': meta['slug'],
        'files': revision.content,
        'evidence': {
            stem: {'png_base64': item['png_base64'], 'sidecar_json': item['sidecar_json']}
            for stem, item in (evidence_map or {}).items()
        },
    }
    payload_bytes = json.dumps(envelope, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    token = uuid.uuid4()
    if not Slot.objects.filter(pk=job.pk, started=False).update(started=True, lease_token=token):
        return None
    job.state = 'running'
    job.lease_token = token
    job.lease_expires_at = timezone.now() + LEASE
    job.save(update_fields=['state', 'lease_token', 'lease_expires_at'])
    return job, context, payload_bytes, meta['format']


def _live(job, context):
    fresh = DocumentPreviewPreparation.objects.select_related('revision__work').filter(
        pk=job.pk, state='running', lease_token=job.lease_token, lease_expires_at__gt=timezone.now()
    ).first()
    if fresh is None:
        return False
    _, _, _, _, binding, _, _ = _doc_revision(fresh.revision.work_id, fresh.revision_id, **context)
    return fresh.binding == binding


def _finish(job, context, result, *, document_format='article', message=''):
    encoded = json.dumps(result, ensure_ascii=True).encode('utf-8') if result is not None else b''
    size = len(encoded)
    if result is not None and size > MAX_OUTPUT:
        raise work.WorkLimitReached('The prepared analysis exceeds its 8 MiB output limit.')
    digest = work.digest(result) if result is not None else None
    return _finish_prepared(job, context, result, document_format, message, size, digest)


@transaction.atomic
def _finish_prepared(job, context, result, document_format, message, size, digest):
    work.lock_scope()
    fresh = DocumentPreviewPreparation.objects.select_related('revision__work').filter(
        pk=job.pk, state='running', lease_token=job.lease_token, lease_expires_at__gt=timezone.now()
    ).first()
    if fresh is None:
        return False
    revision, source, _, _, binding, _, _ = _doc_revision(
        fresh.revision.work_id, fresh.revision_id, **context
    )
    _check(binding == fresh.binding)
    if result is not None:
        work._quota(context['session'], context['studio'].org_id, size, preview_reservation=job.pk)
        PreparedDocumentPreview.objects.create(
            preparation=fresh,
            revision=revision,
            binding=binding,
            renderer=fresh.renderer,
            validation_contract=VALIDATION_CONTRACT,
            content_digest=digest,
            title=result['title'],
            document_format=document_format,
            content=result,
            byte_count=size,
            retained_byte_count=size,
        )
    fresh.state = 'ready' if result is not None else 'failed'
    fresh.message = message[:200]
    fresh.finished_at = timezone.now()
    fresh.save(update_fields=['state', 'message', 'finished_at'])
    work._audit(source, 'document_preview_' + fresh.state, preparation_id=str(job.pk), revision_id=str(revision.pk))
    return True


def _audit_job(job, event):
    fresh = DocumentPreviewPreparation.objects.select_related('revision__work').filter(pk=job.pk).first()
    if fresh is not None:
        work._audit(fresh.revision.work, event, preparation_id=str(fresh.pk))


@transaction.atomic
def _failed(identifier, message, *, lease_token=None, unconfirmed=False):
    work.lock_scope()
    rows = DocumentPreviewPreparation.objects.filter(pk=identifier, state__in=ACTIVE)
    rows = rows.filter(lease_token=lease_token) if lease_token else rows.filter(state='accepted')
    job = rows.first()
    if job is not None:
        rows.update(state='unconfirmed' if unconfirmed else 'failed', message=message[:200], finished_at=timezone.now())
        _audit_job(job, 'document_preview_failed')
    Slot.objects.filter(pk=identifier, started=False).delete()


def recover() -> int:
    """Transition expired leased document preview jobs to unconfirmed."""
    now = timezone.now()
    with transaction.atomic():
        work.lock_scope()
        stale = list(
            DocumentPreviewPreparation.objects.filter(
                state='running',
                lease_expires_at__isnull=False,
                lease_expires_at__lte=now,
            ).values_list('pk', flat=True)[:100]
        )
        if stale:
            DocumentPreviewPreparation.objects.filter(pk__in=stale, state='running').update(
                state='unconfirmed',
                message='Preview preparation timed out before confirmation.',
                finished_at=now,
            )
        expired = list(
            DocumentPreviewPreparation.objects.filter(
                state='accepted',
                accepted_at__lte=now - PENDING_TTL,
            ).values_list('pk', flat=True)[:100]
        )
        if expired:
            DocumentPreviewPreparation.objects.filter(pk__in=expired, state='accepted').update(
                state='failed',
                message='Preview preparation expired before starting.',
                finished_at=now,
            )
            Slot.objects.filter(pk__in=expired, started=False).delete()
    return len(stale) + len(expired)


def run_once() -> bool:
    """Render one pending analysis_document inside the isolated bwrap worker."""
    recover()
    identifier = DocumentPreviewPreparation.objects.filter(
        state='accepted'
    ).order_by('accepted_at').values_list('pk', flat=True).first()
    if identifier is None:
        return False
    claimed = None
    supervision = process.Supervision()
    try:
        installed = process.installation()
        if not installed.document_scripts:
            raise process.PreviewUnavailable('Installed preview runtime lacks analysis document support.')
        claimed = _claim(identifier)
        if claimed is None:
            return True
        job, context, payload_bytes, doc_fmt = claimed
        if job.renderer != installed.fingerprint:
            raise process.PreviewUnavailable('The installed renderer changed. Start a new preparation.')
        result = process.render(
            payload_bytes,
            installed,
            alive=lambda: _live(job, context),
            supervision=supervision,
            max_input=MAX_INPUT,
            max_output=MAX_OUTPUT,
        )
        if process.installation().fingerprint != job.renderer:
            raise process.PreviewUnavailable('The installed renderer changed. Start a new preparation.')
        _finish(job, context, result, document_format=doc_fmt)
    except (PermissionDenied, work.WorkError, process.PreviewUnavailable) as exc:
        message = ERROR if isinstance(exc, PermissionDenied) else str(exc)
        _failed(
            identifier,
            message,
            lease_token=claimed[0].lease_token if claimed else None,
            unconfirmed=supervision.may_be_running,
        )
    except Exception:
        logger.warning('Document preview preparation failed', extra={'preparation_id': str(identifier)})
        _failed(
            identifier,
            'Analysis document preview preparation failed.',
            lease_token=claimed[0].lease_token if claimed else None,
            unconfirmed=supervision.may_be_running,
        )
    finally:
        if claimed is not None and not supervision.may_be_running:
            Slot.objects.filter(pk=identifier, lease_token=claimed[0].lease_token).delete()
    return True


def _job(identifier, context, *, allow_expired=False):
    try:
        job_uuid = uuid.UUID(str(identifier))
    except (ValueError, TypeError, AttributeError):
        raise PermissionDenied(ERROR) from None
    job = DocumentPreviewPreparation.objects.select_related('revision__work').filter(pk=job_uuid).first()
    if job is None:
        raise PermissionDenied(ERROR)
    revision, source, _, meta, binding, _, cap_expired = _doc_revision(
        job.revision.work_id, job.revision_id, allow_expired=allow_expired, **context
    )
    _check(job.binding == binding)
    job._source_revision = revision
    job._source_work = source
    job._doc_meta = meta
    job._capture_expired = cap_expired
    return job


def status(identifier, **context):
    recover()
    job = _job(identifier, context, allow_expired=True)
    output = PreparedDocumentPreview.objects.defer('content').filter(preparation=job).first()
    expired = bool(job._capture_expired or (output is not None and output.data_expired_at is not None))
    expired_at = None
    if output is not None and output.data_expired_at is not None:
        expired_at = output.data_expired_at.isoformat()
    elif job._capture_expired:
        expired_cap = RevisionCapture.objects.filter(
            revision=job._source_revision, capture__data_expired_at__isnull=False
        ).values_list('capture__data_expired_at', flat=True).first()
        if expired_cap is not None:
            expired_at = expired_cap.isoformat()
    return {
        'id': str(job.pk),
        'state': 'data_expired' if expired else job.state,
        'message': 'Generated data expired. Your source is saved.' if expired else job.message,
        'work_id': str(job._source_work.pk),
        'revision_id': str(job.revision_id),
        'document_format': job._doc_meta['format'],
        'preview_id': str(output.pk) if output is not None else None,
        'generated_at': output.created_at.isoformat() if output is not None else None,
        'data_expired_at': expired_at,
    }


def deliver(identifier, **context):
    """Return validated HTML envelope JSON for a PreparedDocumentPreview (or its preparation)."""
    try:
        uid = uuid.UUID(str(identifier))
    except (ValueError, TypeError, AttributeError):
        raise PermissionDenied(ERROR) from None
    row = PreparedDocumentPreview.objects.defer('content').filter(
        Q(pk=uid) | Q(preparation_id=uid)
    ).first()
    if row is None:
        raise PermissionDenied(ERROR)
    job = _job(row.preparation_id, context)
    installed = process.installation()
    renderer = installed.fingerprint
    _check(job.state == 'ready' and bool(installed.document_scripts))
    if renderer != job.renderer or renderer != row.renderer:
        raise work.WorkError('The installed renderer changed. Prepare this analysis again.')
    if row.data_expired_at is not None:
        raise GeneratedDataExpired()
    _check(
        row.binding == job.binding
        and row.revision_id == job._source_revision.pk
        and row.validation_contract == VALIDATION_CONTRACT
        and 0 < row.byte_count <= MAX_OUTPUT
    )
    result = row.content
    if result is None:
        raise GeneratedDataExpired()
    if len(json.dumps(result, ensure_ascii=True).encode('utf-8')) > MAX_OUTPUT:
        raise work.WorkError('The prepared analysis exceeds its output limit.')
    if work.digest(result) != row.content_digest:
        raise work.WorkError('Prepared analysis integrity check failed.')
    return {
        **result,
        'id': str(row.pk),
        'revision': str(row.revision_id),
        'revision_number': job._source_revision.number,
        'preparation': str(job.pk),
        'document_format': row.document_format,
    }


def keep(identifier, **context):
    _job(identifier, context)
    installed = process.installation()
    if not installed.document_scripts:
        raise process.PreviewUnavailable('Installed preview runtime lacks analysis document support.')
    return _keep(identifier, installed.fingerprint, context)


@transaction.atomic
def _keep(identifier, renderer, context):
    work.lock_scope()
    job = _job(identifier, context)
    _check(job.state == 'ready' and job.renderer == renderer)
    row = PreparedDocumentPreview.objects.defer('content').get(preparation=job)
    if row.data_expired_at is not None:
        raise GeneratedDataExpired()
    revision, source, _, _, binding, _, _ = _doc_revision(
        job.revision.work_id, job.revision_id, **context
    )
    _check(row.binding == binding and row.renderer == renderer and row.revision_id == revision.pk)
    source.kept_revision = revision
    source.kept_preview = None
    source.kept_document_preview = row
    source.save(update_fields=['kept_revision', 'kept_preview', 'kept_document_preview'])
    work._audit(source, 'document_preview_kept', preview_id=str(row.pk), revision_id=str(revision.pk))
    return {'kept_document_preview': str(row.pk), 'kept_revision': str(revision.pk)}


@transaction.atomic
def cancel(identifier, **context):
    work.lock_scope()
    job = _job(identifier, context, allow_expired=True)
    return _cancel_job(job)


def _cancel_job(job):
    """Caller owns the private mutation lock and has resolved the exact job."""
    if job.state in (*ACTIVE, 'ready'):
        job.state = 'cancelled'
        job.finished_at = timezone.now()
        job.save(update_fields=['state', 'finished_at'])
        _audit_job(job, 'document_preview_cancelled')
        Slot.objects.filter(pk=job.pk, started=False).delete()
    return {'id': str(job.pk), 'state': job.state}
