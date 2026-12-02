"""Durable, bounded capture evidence ingestion, canonicalization, and resolution."""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import logging
import re
import uuid
from datetime import timedelta
from urllib.parse import unquote, urlsplit

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from PIL import Image, ImageOps

from apps.core import roles
from apps.core.audit import audit_system
from apps.core.report_access import visible_reports
from apps.core.request_access import actor_studio_access
from trellum.analysis_capture import safe_name, safe_source_url, validate_capture, validate_png, validate_source

from . import authoring_access, work
from .document_models import RevisionCapture, WorkspaceCapture
from .models import AssistantSession
from .payload_tombstones import GeneratedDataExpired

logger = logging.getLogger(__name__)

MAX_SESSION_CAPTURES = 8
MAX_PNG_BYTES = 1024 * 1024
MAX_RAW_B64_CHARS = 1_500_000
MAX_SIDECAR_BYTES = 16 * 1024
MAX_IMAGE_DIMENSION = 4096
MAX_IMAGE_PIXELS = 8_000_000
MAX_FILTERS_JSON_BYTES = 4 * 1024
MAX_LABEL_LEN = 200
MAX_NOTE_LEN = 1000
PENDING_TTL = timedelta(minutes=5)
LEASE = timedelta(seconds=30)
ACTIVE = ('accepted', 'running')
ALLOWED_ORIGINS = ('live_report', 'private_chart', 'import')
ERROR = 'This capture is unavailable or its source access changed.'


def canonicalize_png_bytes(raw: bytes, *, prevalidated: bool = False) -> tuple[bytes, int, int]:
    """Decode, size-bound, and re-encode PNG bytes to strip ancillary/metadata chunks."""
    if not isinstance(raw, (bytes, bytearray)) or not 0 < len(raw) <= MAX_PNG_BYTES:
        raise work.WorkError('Capture PNG exceeds 1 MiB limit or is empty.')
    data = bytes(raw)
    if not prevalidated:
        try:
            validate_png(data, max_dimension=MAX_IMAGE_DIMENSION, max_pixels=MAX_IMAGE_PIXELS)
        except ValueError as exc:
            raise work.WorkError(str(exc)) from None

    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format != 'PNG':
                raise work.WorkError('Capture image must be a PNG file.')
            raw_w, raw_h = img.size
            if (
                not isinstance(raw_w, int) or not isinstance(raw_h, int)
                or raw_w <= 0 or raw_h <= 0
                or raw_w > MAX_IMAGE_DIMENSION or raw_h > MAX_IMAGE_DIMENSION
                or raw_w * raw_h > MAX_IMAGE_PIXELS
            ):
                raise work.WorkError('Capture PNG dimensions exceed allowed bounds.')
            img.load()
            normalized = ImageOps.exif_transpose(img)
            width, height = normalized.size
            if (
                not isinstance(width, int) or not isinstance(height, int)
                or width <= 0 or height <= 0
                or width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION
                or width * height > MAX_IMAGE_PIXELS
            ):
                raise work.WorkError('Capture PNG dimensions exceed allowed bounds.')
            mode = 'RGBA' if 'A' in normalized.getbands() else 'RGB'
            if normalized.mode != mode:
                normalized = normalized.convert(mode)
            out = io.BytesIO()
            normalized.save(out, format='PNG')
            canonical = out.getvalue()
    except Image.DecompressionBombError:
        raise work.WorkError('Capture PNG exceeds pixel decompression limit.') from None
    except work.WorkError:
        raise
    except Exception:
        raise work.WorkError('Capture image could not be decoded as a valid PNG.') from None

    if not 0 < len(canonical) <= MAX_PNG_BYTES:
        raise work.WorkError('Canonicalized capture PNG exceeds 1 MiB limit.')
    try:
        validate_png(canonical, max_dimension=MAX_IMAGE_DIMENSION, max_pixels=MAX_IMAGE_PIXELS)
    except ValueError as exc:
        raise work.WorkError(str(exc)) from None
    return canonical, width, height


def _require_author(studio, actor, session):
    current, user, conversation = work.context(studio=studio, actor=actor, session=session)
    from .purposes import require_workspace
    require_workspace(conversation)
    access = actor_studio_access(user, current, org=current.org)
    if not access.full or not roles.at_least(access.role, roles.DEVELOPER):
        raise PermissionDenied(ERROR)
    return current, user, conversation


def _sanitize_stem(value: str) -> str:
    return re.sub(r'[^a-zA-Z0-9_-]+', '-', (value or '').strip()).strip('_-').lower()[:64]


def _unique_stem(session_id, raw_hint: str, *, fallback: str = 'evidence') -> str:
    base_raw = _sanitize_stem(raw_hint) or _sanitize_stem(fallback) or 'evidence'
    try:
        base = safe_name(base_raw)
    except ValueError:
        fb = _sanitize_stem(fallback)
        try:
            base = safe_name(fb) if fb else 'evidence'
        except ValueError:
            base = 'evidence'
    existing = {
        s.casefold()
        for s in WorkspaceCapture.objects.filter(session_id=session_id).exclude(
            state__in=('failed', 'unconfirmed')
        ).values_list('stem_hint', flat=True)
        if s
    }
    if base.casefold() not in existing:
        return base
    for idx in range(2, 64):
        candidate = f'{base[:max(1, 64 - len(str(idx)) - 1)]}-{idx}'
        if candidate.casefold() not in existing:
            return candidate
    raise work.WorkLimitReached('Too many identically named captures in this conversation.')


def _decode_b64_png(b64_text: object) -> bytes:
    if not isinstance(b64_text, str) or not b64_text or len(b64_text) > MAX_RAW_B64_CHARS:
        raise work.WorkError('Capture PNG payload is missing or exceeds limit.')
    try:
        raw = base64.b64decode(b64_text, validate=True)
    except (ValueError, binascii.Error):
        raise work.WorkError('Capture image must be valid base64 PNG data.') from None
    if not 0 < len(raw) <= MAX_PNG_BYTES:
        raise work.WorkError('Capture PNG exceeds 1 MiB limit.')
    try:
        validate_png(raw, max_dimension=MAX_IMAGE_DIMENSION, max_pixels=MAX_IMAGE_PIXELS)
    except ValueError as exc:
        raise work.WorkError(str(exc)) from None
    return raw


def _bounded_filters(raw_filters: object) -> dict:
    if raw_filters is None:
        return {}
    if not isinstance(raw_filters, dict):
        raise work.WorkError('Capture filters must be a JSON object.')
    try:
        encoded = json.dumps(raw_filters, ensure_ascii=True, allow_nan=False).encode('utf-8')
    except (ValueError, TypeError):
        raise work.WorkError('Capture filter metadata must be valid finite JSON.') from None
    if len(encoded) > MAX_FILTERS_JSON_BYTES:
        raise work.WorkError('Capture filter metadata exceeds its size limit.')
    return raw_filters


def _clean_text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise work.WorkError(f'Capture {name} must be a string.')
    if '\x00' in value:
        raise work.WorkError(f'Capture {name} cannot contain NUL bytes.')
    try:
        value.encode('utf-8', errors='strict')
    except UnicodeError:
        raise work.WorkError(f'Capture {name} must be valid UTF-8 text.') from None
    return value


def _studio_report_url(raw_url: object, *, studio, report) -> str | None:
    if not raw_url:
        return None
    if not isinstance(raw_url, str):
        raise work.WorkError('Source URL must be a string.')
    try:
        url = safe_source_url(raw_url)
    except ValueError as exc:
        raise work.WorkError(str(exc)) from None
    path = unquote(urlsplit(url).path).rstrip('/')
    allowed = {
        f'/s/{studio.org.slug}/{studio.slug}/r/{report.slug}',
        f'/s/{studio.org.slug}/{studio.slug}/r/{report.slug}/index.html',
        f'/r/{report.slug}',
        f'/r/{report.slug}/index.html',
    }
    if path not in allowed:
        raise work.WorkError('Capture source_url must match the target studio report.')
    return url


def _iso_timestamp(value: object, *, default=None) -> str:
    if value is None or value == '':
        if default is not None:
            return default.isoformat()
        raise work.WorkError('Timestamp is required.')
    if not isinstance(value, str) or len(value) > 64:
        raise work.WorkError('Invalid timestamp.')
    return value


def _provenance_summary(row: WorkspaceCapture) -> dict:
    facts = row.origin_facts if isinstance(row.origin_facts, dict) else {}
    return {
        'origin': row.origin,
        'verified_origin': facts.get('verified_origin', row.origin),
        'user_supplied': bool(facts.get('user_supplied', False)),
        'report_slug': facts.get('report_slug'),
        'report_name': facts.get('report_name'),
        'component_id': facts.get('component_id'),
        'component_title': facts.get('component_title'),
        'badge': 'Imported · user supplied' if facts.get('user_supplied') else (
            'Draft chart' if row.origin == 'private_chart' else 'Live report'
        ),
    }


def _metadata_dict(row: WorkspaceCapture, *, bound_revs: set | None = None, studio=None, available: bool = True) -> dict:
    facts = row.origin_facts if isinstance(row.origin_facts, dict) else {}
    expired = row.data_expired_at is not None
    if not available:
        state = 'unavailable'
        message = ERROR
        summary = {'origin': row.origin, 'badge': 'Unavailable'}
        note = ''
    else:
        state = 'data_expired' if expired else row.state
        message = 'Generated data expired. Your source is saved.' if expired else row.message
        summary = _provenance_summary(row)
        note = str(facts.get('note') or '')
    prefix = ''
    if studio is not None:
        prefix = f'/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{row.session_id}'
    return {
        'id': str(row.pk),
        'operation_uuid': str(row.operation_uuid),
        'state': state,
        'origin': row.origin,
        'stem_hint': row.stem_hint,
        'label': row.label,
        'note': note,
        'message': message,
        'png_sha256': row.png_sha256,
        'png_byte_count': row.png_byte_count,
        'sidecar_byte_count': row.sidecar_byte_count,
        'width': facts.get('width'),
        'height': facts.get('height'),
        'created_at': row.created_at.isoformat(),
        'finished_at': row.finished_at.isoformat() if row.finished_at else None,
        'data_expired_at': row.data_expired_at.isoformat() if expired else None,
        'bound': row.pk in bound_revs if bound_revs is not None else RevisionCapture.objects.filter(capture_id=row.pk).exists(),
        'provenance_summary': summary,
        'image_url': f'{prefix}/captures/{row.pk}/image' if prefix and state == 'ready' else None,
        'status_url': f'{prefix}/captures/{row.pk}' if prefix else None,
    }


def admit(*, studio, actor, session, operation_uuid, origin, raw_payload, stem_hint='', label='', note=''):
    """Admit a new studio-authorized evidence capture into async canonicalization."""
    recover()
    current, user, conversation = _require_author(studio, actor, session)
    if origin not in ALLOWED_ORIGINS:
        raise work.WorkError('Unsupported capture origin.')
    try:
        op_id = uuid.UUID(str(operation_uuid))
    except (ValueError, TypeError, AttributeError):
        raise work.WorkError('Invalid capture operation UUID.') from None
    if not isinstance(raw_payload, dict):
        raise work.WorkError('Capture payload must be a JSON object.')
    if note is not None and not isinstance(note, str):
        raise work.WorkError('Capture note must be a string.')
    _clean_text(stem_hint or '', 'stem_hint')
    _clean_text(label or '', 'label')
    try:
        encoded_payload = json.dumps(raw_payload, ensure_ascii=True, allow_nan=False).encode('utf-8')
    except (ValueError, TypeError):
        raise work.WorkError('Capture payload must be valid finite JSON.') from None
    if len(encoded_payload) > 1_800_000:
        raise work.WorkError('Capture payload exceeds bounded upload size.')

    clean_note = _clean_text((note or '').replace('\x00', ''), 'note').strip()[:MAX_NOTE_LEN]
    digest_input = {'origin': origin, 'op': str(op_id), 'payload': raw_payload}
    if clean_note:
        digest_input['note'] = clean_note
    digest = work.digest(digest_input)
    now = timezone.now()

    from apps.reports.models import Report
    from .preview_models import PreparedPreview

    with transaction.atomic():
        work.lock_scope()
        existing = WorkspaceCapture.objects.filter(session=conversation, operation_uuid=op_id).first()
        if existing is not None:
            if existing.request_digest != digest:
                raise work.WorkError('Capture operation UUID was already used with a different payload.')
            return existing, False

        active_count = WorkspaceCapture.objects.filter(session=conversation).exclude(
            state__in=('failed', 'unconfirmed')
        ).count()
        if active_count >= MAX_SESSION_CAPTURES:
            raise work.WorkLimitReached(f'This conversation holds at most {MAX_SESSION_CAPTURES} captures; remove unused captures first.')

        if origin == 'live_report':
            slug = _clean_text(str(raw_payload.get('report_slug') or ''), 'report_slug').strip()
            comp_id = _clean_text(str(raw_payload.get('component_id') or ''), 'component_id').strip()[:120]
            comp_title = _clean_text(str(raw_payload.get('component_title') or comp_id or 'Chart'), 'component_title').strip()[:200]
            if not slug or not comp_id:
                raise work.WorkError('Live report capture requires report_slug and component_id.')
            report = visible_reports(user, Report.objects.filter(studio=current, slug=slug)).first()
            if report is None:
                raise PermissionDenied(ERROR)
            pins = [authoring_access.report_pin(report)]
            authoring_access.authorize(pins, studio=current, actor=user, session=conversation)
            raw_png = _decode_b64_png(raw_payload.get('png_base64'))
            filters = _bounded_filters(raw_payload.get('filters'))
            captured_at = _iso_timestamp(raw_payload.get('captured_at'), default=now)
            source_url = _studio_report_url(raw_payload.get('source_url'), studio=current, report=report)
            sidecar = {
                'report_slug': report.slug,
                'report_name': (report.name or report.slug)[:200],
                'url': source_url,
                'component_id': comp_id,
                'component_title': comp_title,
                'captured_at': captured_at,
                'source_built_at': report.last_built_at.isoformat() if report.last_built_at else None,
                'filters': filters,
            }
            origin_facts = {
                'verified_origin': 'live_report',
                'user_supplied': False,
                'report_id': report.pk,
                'report_slug': report.slug,
                'report_name': sidecar['report_name'],
                'component_id': comp_id,
                'component_title': comp_title,
                'sidecar_meta': sidecar,
            }
            default_label = f"{sidecar['report_name']} — {comp_title}"
            fallback_stem = comp_id

        elif origin == 'private_chart':
            try:
                work_id = uuid.UUID(str(raw_payload.get('work_id')))
                rev_id = uuid.UUID(str(raw_payload.get('revision_id')))
                prev_id = uuid.UUID(str(raw_payload.get('preview_id')))
            except (ValueError, TypeError, AttributeError):
                raise work.WorkError('Private chart capture requires valid work_id, revision_id, and preview_id.') from None
            comp_id = _clean_text(str(raw_payload.get('component_id') or ''), 'component_id').strip()[:120]
            comp_title = _clean_text(str(raw_payload.get('component_title') or comp_id or 'Draft chart'), 'component_title').strip()[:200]
            if not comp_id:
                raise work.WorkError('Private chart capture requires component_id.')
            preview = PreparedPreview.objects.select_related('revision', 'candidate').filter(
                pk=prev_id,
                revision_id=rev_id,
                revision__work_id=work_id,
                revision__work__studio=current,
                revision__work__user=user,
                revision__work__session=conversation,
            ).defer('content').first()
            if preview is None:
                raise PermissionDenied(ERROR)
            if preview.data_expired_at is not None or preview.candidate.data_expired_at is not None:
                raise GeneratedDataExpired()
            pins = authoring_access.merge(preview.revision.provenance, preview.candidate.provenance)
            authoring_access.authorize(pins, studio=current, actor=user, session=conversation)
            raw_png = _decode_b64_png(raw_payload.get('png_base64'))
            captured_at = _iso_timestamp(raw_payload.get('captured_at'), default=now)
            sidecar = {
                'report_slug': None,
                'report_name': (preview.title or 'Private report draft')[:200],
                'url': None,
                'component_id': comp_id,
                'component_title': comp_title,
                'captured_at': captured_at,
                'source_built_at': preview.created_at.isoformat(),
                'filters': _bounded_filters(raw_payload.get('filters')),
            }
            origin_facts = {
                'verified_origin': 'private_chart',
                'user_supplied': False,
                'work_id': str(work_id),
                'revision_id': str(rev_id),
                'revision_number': preview.revision.number,
                'preview_id': str(prev_id),
                'report_name': sidecar['report_name'],
                'component_id': comp_id,
                'component_title': comp_title,
                'sidecar_meta': sidecar,
            }
            default_label = f"{sidecar['report_name']} — {comp_title}"
            fallback_stem = comp_id

        else:
            # 'import' (.trellum-capture.json)
            try:
                raw_png, source = validate_capture(
                    raw_payload,
                    max_dimension=MAX_IMAGE_DIMENSION,
                    max_pixels=MAX_IMAGE_PIXELS,
                )
            except ValueError as exc:
                raise work.WorkError(str(exc)) from None
            if len(raw_png) > MAX_PNG_BYTES:
                raise work.WorkError('Imported capture PNG exceeds 1 MiB.')
            slug = str(source.get('report_slug') or '').strip()
            if not slug:
                raise work.WorkError('Imported capture must reference a report_slug in this studio.')
            report = visible_reports(user, Report.objects.filter(studio=current, slug=slug)).first()
            if report is None:
                raise work.WorkError('Imported capture must belong to an accessible report in this studio.')
            pins = [authoring_access.report_pin(report)]
            authoring_access.authorize(pins, studio=current, actor=user, session=conversation)
            sidecar = dict(source)
            sidecar['report_slug'] = report.slug
            sidecar['report_name'] = (source.get('report_name') or report.name or report.slug)[:200]
            sidecar['url'] = _studio_report_url(sidecar.get('url'), studio=current, report=report)
            sidecar['user_supplied'] = True
            origin_facts = {
                'verified_origin': 'import',
                'user_supplied': True,
                'report_id': report.pk,
                'report_slug': report.slug,
                'report_name': sidecar['report_name'],
                'component_id': sidecar.get('component_id'),
                'component_title': sidecar.get('component_title'),
                'sidecar_meta': sidecar,
            }
            comp_label = sidecar.get('component_title') or sidecar.get('component_id') or 'Evidence'
            default_label = f"{sidecar['report_name']} — {comp_label}"
            fallback_stem = str(sidecar.get('component_id') or report.slug)

        try:
            validate_source(sidecar)
        except ValueError as exc:
            raise work.WorkError(str(exc)) from None

        if clean_note:
            origin_facts['note'] = clean_note

        sidecar_json = json.dumps(sidecar, ensure_ascii=True, separators=(',', ':'), sort_keys=True)
        if len(sidecar_json.encode('utf-8')) > MAX_SIDECAR_BYTES:
            raise work.WorkError('Capture metadata exceeds 16 KiB.')

        stem = _unique_stem(conversation.pk, str(stem_hint or ''), fallback=fallback_stem)
        clean_label = str(label or default_label).strip()[:MAX_LABEL_LEN] or stem
        est_bytes = len(raw_png) + len(sidecar_json.encode('utf-8'))
        work._quota(conversation, current.org_id, est_bytes)

        row = WorkspaceCapture.objects.create(
            session=conversation,
            operation_uuid=op_id,
            request_digest=digest,
            origin=origin,
            state='accepted',
            stem_hint=stem,
            label=clean_label,
            payload={
                'raw_png_b64': base64.b64encode(raw_png).decode('ascii'),
                'sidecar': sidecar,
            },
            origin_facts=origin_facts,
            provenance=pins,
            byte_count=est_bytes,
            accepted_at=now,
        )
        audit_system(
            'assistant.work_changed',
            org=current.org,
            event='capture_accepted',
            conversation_id=conversation.pk,
            user_id=user.pk,
            capture_id=str(row.pk),
            origin=origin,
        )
        return row, True


def recover() -> int:
    """Transition expired captures to unconfirmed/failed without releasing leased bytes silently."""
    now = timezone.now()
    with transaction.atomic():
        work.lock_scope()
        stale = list(
            WorkspaceCapture.objects.filter(
                state='running',
                lease_expires_at__isnull=False,
                lease_expires_at__lte=now,
            ).defer('payload', 'origin_facts').order_by('accepted_at')[:100]
        )
        for row in stale:
            row.state = 'unconfirmed'
            row.payload = None
            row.message = 'Capture processing timed out before confirmation.'
            row.finished_at = now
            row.lease_token = None
            row.lease_expires_at = None
            row.save(update_fields=[
                'state', 'payload', 'message', 'finished_at', 'lease_token', 'lease_expires_at',
            ])
        expired = list(
            WorkspaceCapture.objects.filter(
                state='accepted',
                accepted_at__lte=now - PENDING_TTL,
            ).defer('payload', 'origin_facts').order_by('accepted_at')[:100]
        )
        for row in expired:
            row.state = 'failed'
            row.payload = None
            row.byte_count = 0
            row.retained_byte_count = 0
            row.message = 'Capture expired before processing started.'
            row.finished_at = now
            row.save(update_fields=[
                'state', 'payload', 'byte_count', 'retained_byte_count', 'message', 'finished_at',
            ])
    return len(stale) + len(expired)


@transaction.atomic
def _claim(identifier):
    work.lock_scope()
    now = timezone.now()
    row = WorkspaceCapture.objects.select_for_update(of=('self',), skip_locked=True).select_related(
        'session', 'session__studio', 'session__user'
    ).filter(pk=identifier).first()
    if row is None or row.state != 'accepted':
        return None
    if row.accepted_at <= now - PENDING_TTL:
        row.state = 'failed'
        row.message = 'Capture expired before processing started.'
        row.payload = None
        row.byte_count = 0
        row.retained_byte_count = 0
        row.finished_at = now
        row.save(update_fields=['state', 'message', 'payload', 'byte_count', 'retained_byte_count', 'finished_at'])
        return None
    token = uuid.uuid4()
    row.state = 'running'
    row.lease_token = token
    row.lease_expires_at = now + LEASE
    row.save(update_fields=['state', 'lease_token', 'lease_expires_at'])
    return row, token, dict(row.payload or {})


@transaction.atomic
def _finish(identifier, token, *, canonical_png=None, sidecar_json=None, width=None, height=None, error_msg=''):
    work.lock_scope()
    now = timezone.now()
    row = WorkspaceCapture.objects.select_for_update(of=('self',)).select_related(
        'session', 'session__studio', 'session__user'
    ).filter(
        pk=identifier, state='running', lease_token=token, lease_expires_at__gt=now
    ).first()
    if row is None:
        return False
    if canonical_png is None or sidecar_json is None:
        row.state = 'failed'
        row.message = (error_msg or 'Capture processing failed.')[:200]
        row.payload = None
        row.byte_count = 0
        row.retained_byte_count = 0
        row.finished_at = now
        row.lease_token = None
        row.lease_expires_at = None
        row.save(update_fields=[
            'state', 'message', 'payload', 'byte_count', 'retained_byte_count',
            'finished_at', 'lease_token', 'lease_expires_at',
        ])
        return True

    png_bytes = len(canonical_png)
    sidecar_bytes = len(sidecar_json.encode('utf-8'))
    exact_bytes = png_bytes + sidecar_bytes
    delta = max(0, exact_bytes - int(row.byte_count or 0))
    if delta:
        work._quota(row.session, row.session.org_id, delta)
    authoring_access.authorize(
        row.provenance or [],
        studio=row.session.studio,
        actor=row.session.user,
        session=row.session,
    )

    row.state = 'ready'
    row.message = ''
    row.payload = {
        'png_b64': base64.b64encode(canonical_png).decode('ascii'),
        'sidecar_json': sidecar_json,
        'width': width,
        'height': height,
    }
    facts = dict(row.origin_facts or {})
    facts.update(width=width, height=height)
    row.origin_facts = facts
    row.png_sha256 = hashlib.sha256(canonical_png).hexdigest()
    row.png_byte_count = png_bytes
    row.sidecar_sha256 = hashlib.sha256(sidecar_json.encode('utf-8')).hexdigest()
    row.sidecar_byte_count = sidecar_bytes
    row.byte_count = exact_bytes
    row.retained_byte_count = exact_bytes
    row.finished_at = now
    row.lease_token = None
    row.lease_expires_at = None
    row.save(update_fields=[
        'state', 'message', 'payload', 'origin_facts',
        'png_sha256', 'png_byte_count', 'sidecar_sha256', 'sidecar_byte_count',
        'byte_count', 'retained_byte_count', 'finished_at', 'lease_token', 'lease_expires_at',
    ])
    audit_system(
        'assistant.work_changed',
        org=row.session.studio.org,
        event='capture_ready',
        conversation_id=row.session_id,
        user_id=row.session.user_id,
        capture_id=str(row.pk),
    )
    return True


def run_once() -> bool:
    """Process one pending capture outside locks using bounded Pillow re-encoding."""
    recover()
    identifier = WorkspaceCapture.objects.filter(state='accepted').order_by('accepted_at').values_list('pk', flat=True).first()
    if identifier is None:
        return False
    claimed = _claim(identifier)
    if claimed is None:
        return True
    row, token, raw_payload = claimed
    try:
        raw_png = _decode_b64_png(raw_payload.get('raw_png_b64'))
        canonical_png, width, height = canonicalize_png_bytes(raw_png, prevalidated=True)
        sidecar = validate_source(raw_payload.get('sidecar'))
        sidecar_json = json.dumps(sidecar, ensure_ascii=True, separators=(',', ':'), sort_keys=True)
        if len(sidecar_json.encode('utf-8')) > MAX_SIDECAR_BYTES:
            raise work.WorkError('Capture metadata exceeds 16 KiB.')
        _finish(
            identifier,
            token,
            canonical_png=canonical_png,
            sidecar_json=sidecar_json,
            width=width,
            height=height,
        )
    except (PermissionDenied, work.WorkError, work.WorkLimitReached, ValueError) as exc:
        msg = ERROR if isinstance(exc, PermissionDenied) else str(exc)
        _finish(identifier, token, error_msg=msg)
    except Exception:
        logger.warning('Capture processing failed', extra={'capture_id': str(identifier)})
        _finish(identifier, token, error_msg='Capture processing failed.')
    return True


def _load_owned_capture(
    capture_id, *, studio, actor, session, check_access=True, load_payload=False
) -> WorkspaceCapture:
    current, user, conversation = work.context(studio=studio, actor=actor, session=session)
    try:
        cap_uuid = uuid.UUID(str(capture_id))
    except (ValueError, TypeError, AttributeError):
        raise PermissionDenied(ERROR) from None
    qs = WorkspaceCapture.objects.filter(
        pk=cap_uuid, session=conversation, session__studio=current, session__user=user
    )
    if not load_payload:
        qs = qs.defer('payload')
    row = qs.first()
    if row is None:
        raise PermissionDenied(ERROR)
    if check_access and row.provenance:
        authoring_access.authorize(row.provenance, studio=current, actor=user, session=conversation)
    return row


def status(capture_id, *, studio, actor, session) -> dict:
    recover()
    row = _load_owned_capture(capture_id, studio=studio, actor=actor, session=session, check_access=True)
    return _metadata_dict(row, studio=studio)


def list_captures(*, studio, actor, session, include_pins: bool = False):
    current, user, conversation = work.context(studio=studio, actor=actor, session=session)
    rows = list(WorkspaceCapture.objects.defer('payload').filter(session=conversation).order_by('created_at', 'pk')[:25])
    now = timezone.now()
    if any(
        (r.state == 'running' and r.lease_expires_at is not None and r.lease_expires_at <= now)
        or (r.state == 'accepted' and r.accepted_at <= now - PENDING_TTL)
        for r in rows
    ):
        recover()
        rows = list(WorkspaceCapture.objects.defer('payload').filter(session=conversation).order_by('created_at', 'pk')[:25])
    if not rows:
        return ([], []) if include_pins else []

    revoked_ids: set = set()
    all_pins = authoring_access.merge(*(r.provenance or [] for r in rows))
    available_pins = all_pins
    if all_pins:
        try:
            authoring_access.authorize(all_pins, studio=current, actor=user, session=conversation)
        except PermissionDenied:
            valid_pins = []
            for r in rows:
                row_pins = r.provenance or []
                if not row_pins:
                    continue
                try:
                    authoring_access.authorize(row_pins, studio=current, actor=user, session=conversation)
                    valid_pins.append(row_pins)
                except PermissionDenied:
                    revoked_ids.add(r.pk)
            available_pins = authoring_access.merge(*valid_pins) if valid_pins else []

    bound_ids = set(
        RevisionCapture.objects.filter(capture_id__in=[r.pk for r in rows]).values_list('capture_id', flat=True)
    )
    items = [
        _metadata_dict(r, bound_revs=bound_ids, studio=current, available=r.pk not in revoked_ids)
        for r in rows
    ]
    return (items, available_pins) if include_pins else items


@transaction.atomic
def delete_capture(capture_id, *, studio, actor, session) -> dict:
    _require_author(studio, actor, session)
    work.lock_scope()
    row = _load_owned_capture(capture_id, studio=studio, actor=actor, session=session, check_access=False)
    if RevisionCapture.objects.filter(capture_id=row.pk).exists():
        raise work.WorkError('Captures bound to saved analysis revisions cannot be deleted individually.')
    cap_id = str(row.pk)
    row.delete()
    audit_system(
        'assistant.work_changed',
        org=studio.org,
        event='capture_deleted',
        conversation_id=session.pk,
        user_id=actor.pk,
        capture_id=cap_id,
    )
    return {'deleted': True, 'id': cap_id}


def deliver_image(capture_id, *, studio, actor, session) -> bytes:
    row = _load_owned_capture(
        capture_id, studio=studio, actor=actor, session=session, check_access=True, load_payload=True
    )
    if row.data_expired_at is not None:
        raise GeneratedDataExpired()
    if row.state != 'ready' or not isinstance(row.payload, dict) or not row.payload.get('png_b64'):
        raise work.WorkError('Capture image is not ready.')
    return base64.b64decode(row.payload['png_b64'], validate=True)


def resolve_for_save(capture_ids, *, studio, actor, session) -> tuple[list[tuple[uuid.UUID, str]], list[dict], list[WorkspaceCapture]]:
    """Resolve and authorize selected capture IDs before saving an analysis_document revision."""
    current, user, conversation = _require_author(studio, actor, session)
    if not isinstance(capture_ids, (list, tuple)):
        raise work.WorkError('capture_ids must be a list of capture IDs.')
    if len(capture_ids) > MAX_SESSION_CAPTURES:
        raise work.WorkError(f'At most {MAX_SESSION_CAPTURES} captures may be attached to a revision.')
    unique_ids: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw_id in capture_ids:
        try:
            uid = uuid.UUID(str(raw_id))
        except (ValueError, TypeError, AttributeError):
            raise work.WorkError('capture_ids must contain valid UUIDs.') from None
        if uid not in seen:
            seen.add(uid)
            unique_ids.append(uid)
    if not unique_ids:
        return [], [], []
    rows = {
        row.pk: row
        for row in WorkspaceCapture.objects.defer('payload').filter(
            pk__in=unique_ids,
            session=conversation,
            session__studio=current,
            session__user=user,
        )
    }
    ordered: list[WorkspaceCapture] = []
    for uid in unique_ids:
        row = rows.get(uid)
        if row is None:
            raise PermissionDenied(ERROR)
        if row.data_expired_at is not None:
            raise GeneratedDataExpired()
        if row.state != 'ready':
            raise work.WorkError(f'Capture {row.stem_hint or uid} is not ready yet.')
        ordered.append(row)
    pins = authoring_access.merge(*(r.provenance or [] for r in ordered))
    if pins:
        authoring_access.authorize(pins, studio=current, actor=user, session=conversation)

    bindings: list[tuple[uuid.UUID, str]] = []
    seen_stems: set[str] = set()
    for row in ordered:
        try:
            stem = safe_name(row.stem_hint)
        except ValueError as exc:
            raise work.WorkError(str(exc)) from None
        if stem.casefold() in seen_stems:
            raise work.WorkError(f'Duplicate capture stem {stem} within one revision.')
        seen_stems.add(stem.casefold())
        bindings.append((row.pk, stem))
    return bindings, pins, ordered


def materialize_for_revision(revision, *, studio, actor, session, load_content: bool = True) -> dict[str, dict]:
    """Load and verify bound captures for an analysis_document revision."""
    current, user, conversation = work.context(studio=studio, actor=actor, session=session)
    bindings_qs = RevisionCapture.objects.filter(revision=revision).select_related('capture').order_by('stem')
    if not load_content:
        bindings_qs = bindings_qs.defer('capture__payload')
    bindings = list(bindings_qs)
    if not bindings:
        return {}
    pins = authoring_access.merge(*(b.capture.provenance or [] for b in bindings))
    if pins:
        authoring_access.authorize(pins, studio=current, actor=user, session=conversation)
    evidence: dict[str, dict] = {}
    for binding in bindings:
        cap = binding.capture
        if cap.session_id != conversation.pk:
            raise PermissionDenied(ERROR)
        if cap.data_expired_at is not None:
            raise GeneratedDataExpired()
        if cap.state != 'ready':
            raise work.WorkError('One or more bound captures are not ready.')
        entry = {
            'capture': cap,
            'stem': binding.stem,
            'png_sha256': cap.png_sha256,
            'sidecar_sha256': cap.sidecar_sha256,
            'png_byte_count': cap.png_byte_count,
            'sidecar_byte_count': cap.sidecar_byte_count,
            'provenance_summary': _provenance_summary(cap),
        }
        if load_content:
            payload = cap.payload if isinstance(cap.payload, dict) else {}
            png_b64 = payload.get('png_b64')
            sidecar_json = payload.get('sidecar_json')
            if not isinstance(png_b64, str) or not isinstance(sidecar_json, str):
                raise work.WorkError('Bound capture payload is missing.')
            raw_png = base64.b64decode(png_b64, validate=True)
            if hashlib.sha256(raw_png).hexdigest() != cap.png_sha256:
                raise work.WorkError('Bound capture image integrity check failed.')
            if hashlib.sha256(sidecar_json.encode('utf-8')).hexdigest() != cap.sidecar_sha256:
                raise work.WorkError('Bound capture metadata integrity check failed.')
            entry['png_base64'] = png_b64
            entry['sidecar_json'] = sidecar_json
            entry['png_bytes'] = raw_png
        evidence[binding.stem] = entry
    return evidence
