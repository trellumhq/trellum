"""Versioned server-owned native validation evidence; no renderer execution."""
import json

from django.core.exceptions import ImproperlyConfigured, PermissionDenied

from . import preview_process, work
from .preview_models import PreparedPreview

CONTRACT = 'installed_native_validation_v1'


def renderer_identity():
    # Installation inspection is filesystem IO. Call before mutation locks.
    try:
        return preview_process.installation().fingerprint
    except preview_process.PreviewUnavailable:
        return None


def resolve(candidate, revision, binding, renderer, ctx, *, identifier=None, preparation=None, check_content=True):
    """Resolve exact durable success, not a candidate flag or a ready label.

    The fixed installed worker validates native input, reconstructs HTML and
    checks installed script hashes. Only its bounded successful return is
    recorded by private_preview._finish with this contract and content digest.
    Legacy nullable metadata is deliberately insufficient.
    """
    from .candidate_access import read_candidate
    _current, current_revision, _, current_binding, _ = read_candidate(candidate, **ctx, content=check_content,
        max_bytes=preview_process.MAX_INPUT, kind='report')
    if _current.data_expired_at is not None:
        from .payload_tombstones import GeneratedDataExpired
        raise GeneratedDataExpired()
    if str(current_revision.pk) != str(getattr(revision, 'pk', revision)) or current_binding != binding:
        raise work.WorkError('Validated native output candidate changed.')
    rows = PreparedPreview.objects.defer('content').select_related('preparation').filter(
        candidate=candidate, revision=revision, validation_contract=CONTRACT)
    if preparation is not None:
        rows = rows.filter(preparation_id=preparation)
    if identifier is not None:
        rows = rows.filter(pk=identifier)
    row = rows.order_by('-created_at', '-pk').first()
    if row is None or renderer is None:
        raise work.WorkError('Validated native output is unavailable.')
    if row.data_expired_at is not None:
        from .payload_tombstones import GeneratedDataExpired
        raise GeneratedDataExpired()
    job = row.preparation
    if not (job.state == 'ready' and job.finished_at is not None
            and job.candidate_id == row.candidate_id and row.binding == job.binding == binding
            and row.renderer == job.renderer == renderer
            and row.content_digest and 0 < row.byte_count <= preview_process.MAX_OUTPUT):
        raise work.WorkError('Validated native output changed.')
    if check_content:
        try:
            result = row.content
        except (ImproperlyConfigured, ValueError, TypeError):
            raise work.WorkError('Validated native output is unavailable.') from None
        if (len(json.dumps(result, ensure_ascii=True).encode()) != row.byte_count
                or work.digest(result) != row.content_digest):
            raise work.WorkError('Validated native output integrity check failed.')
    return {'contract': CONTRACT, 'output': str(row.pk), 'preparation': str(job.pk),
        'content_digest': row.content_digest, 'byte_count': row.byte_count,
        'candidate': str(row.candidate_id), 'revision': str(row.revision_id),
        'binding': binding, 'renderer': renderer}


def optional(candidate, revision, binding, renderer, ctx, *, preparation=None):
    try:
        return resolve(candidate, revision, binding, renderer, ctx, preparation=preparation)
    except (PermissionDenied, work.WorkError):
        return None


def for_candidate(candidate, renderer, ctx, *, preparation=None):
    if candidate is None:
        return None
    from .candidate_access import read_candidate
    row, revision, _, binding, _ = read_candidate(candidate, **ctx,
        max_bytes=preview_process.MAX_INPUT, kind='report')
    return optional(row, revision, binding, renderer, ctx, preparation=preparation)
