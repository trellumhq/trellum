"""Session-only JSON and bounded PNG image views for Analysis captures and document previews."""
from functools import wraps

from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, JsonResponse
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from apps.core import roles
from apps.core.http import json_body
from apps.core.permissions import require_studio_role

from . import document_captures, document_preview, work
from .payload_tombstones import GeneratedDataExpired
from .preview_process import PreviewUnavailable
from .preview_views import _context
from .views import _session_only


def _doc_endpoint(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            response = view(request, *args, **kwargs)
        except Http404:
            response = JsonResponse({'error': 'Analysis resource not found.'}, status=404)
        except PermissionDenied:
            response = JsonResponse({'error': document_captures.ERROR}, status=403)
        except GeneratedDataExpired as exc:
            response = JsonResponse({'error': str(exc)}, status=409)
        except work.WorkLimitReached as exc:
            response = JsonResponse({'error': str(exc)}, status=429)
        except (work.WorkError, PreviewUnavailable) as exc:
            response = JsonResponse({'error': str(exc)}, status=409)
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response
    return wrapped


def _doc_context(request, session_id):
    return _context(request, session_id)


@_doc_endpoint
@require_studio_role(roles.DEVELOPER)
@require_http_methods(['GET', 'POST'])
@_session_only
def captures(request, org_slug, studio_slug, session_id):
    ctx = _doc_context(request, session_id)
    if request.method == 'GET':
        return JsonResponse({'captures': document_captures.list_captures(**ctx)})
    if len(request.body) > 2_000_000:
        return JsonResponse({'error': 'Capture upload exceeds size limit.'}, status=400)
    body = json_body(request)
    if not isinstance(body, dict):
        return JsonResponse({'error': 'Invalid capture request body.'}, status=400)
    row, _ = document_captures.admit(
        **ctx,
        operation_uuid=body.get('operation_uuid'),
        origin=body.get('origin'),
        raw_payload=body.get('payload'),
        stem_hint=str(body.get('stem_hint') or ''),
        label=str(body.get('label') or ''),
        note=body.get('note'),
    )
    payload = document_captures.status(row.pk, **ctx)
    return JsonResponse(payload, status=202 if payload['state'] in document_captures.ACTIVE else 200)


@_doc_endpoint
@require_studio_role(roles.DEVELOPER)
@require_http_methods(['GET', 'DELETE'])
@_session_only
def capture_detail(request, org_slug, studio_slug, session_id, capture_id):
    if request.method == 'DELETE':
        from .purposes import require_workspace
        ctx = _context(request, session_id)
        require_workspace(ctx['session'])
        return JsonResponse(document_captures.delete_capture(capture_id, **ctx))
    ctx = _doc_context(request, session_id)
    payload = document_captures.status(capture_id, **ctx)
    return JsonResponse(payload, status=202 if payload['state'] in document_captures.ACTIVE else 200)


@_doc_endpoint
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def capture_image(request, org_slug, studio_slug, session_id, capture_id):
    from .models import AssistantSession
    if not request.org_roles.has_full_studio_visibility(request.studio):
        raise Http404
    session = AssistantSession.objects.defer('state').filter(
        pk=session_id,
        user=request.user,
        org=request.org,
        studio=request.studio,
        scope=AssistantSession.SCOPE_FULL,
        report__isnull=True,
        purpose='workspace',
    ).first()
    if session is None:
        raise Http404
    raw_png = document_captures.deliver_image(capture_id, studio=request.studio, actor=request.user, session=session)
    response = HttpResponse(raw_png, content_type='image/png')
    response['Content-Disposition'] = 'inline'
    return response


@_doc_endpoint
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
def prepare(request, org_slug, studio_slug, session_id, work_id, revision_id):
    ctx = _doc_context(request, session_id)
    if len(request.body) > 1024:
        return JsonResponse({'error': 'Preparation request exceeds its limit.'}, status=400)
    job = document_preview.admit(
        work_id,
        revision_id,
        idempotency_key=json_body(request).get('idempotency_key'),
        **ctx,
    )
    return JsonResponse(
        {
            'id': str(job.pk),
            'state': job.state,
            'status_url': request.path.split('/work/')[0] + '/document-preparations/' + str(job.pk),
        },
        status=202,
    )


@_doc_endpoint
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def preparation_status(request, org_slug, studio_slug, session_id, preparation_id):
    ctx = _doc_context(request, session_id)
    payload = document_preview.status(preparation_id, **ctx)
    payload['status_url'] = request.path
    preview_id = payload.get('preview_id')
    base = request.path.split('/document-preparations/')[0]
    payload['content_url'] = f'{base}/document-previews/{preview_id}/content' if payload['state'] == 'ready' and preview_id else None
    return JsonResponse(payload, status=202 if payload['state'] in document_preview.ACTIVE else 200)


@_doc_endpoint
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def preview_content(request, org_slug, studio_slug, session_id, preview_id):
    ctx = _doc_context(request, session_id)
    return JsonResponse(document_preview.deliver(preview_id, **ctx))


@_doc_endpoint
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
def keep(request, org_slug, studio_slug, session_id, preparation_id):
    ctx = _doc_context(request, session_id)
    return JsonResponse(document_preview.keep(preparation_id, **ctx))


@_doc_endpoint
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
def cancel(request, org_slug, studio_slug, session_id, preparation_id):
    ctx = _doc_context(request, session_id)
    return JsonResponse(document_preview.cancel(preparation_id, **ctx))
