"""Session-only JSON adapters. Never serve executable report HTML."""
from functools import wraps
from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from apps.core import roles
from apps.core.http import json_body
from apps.core.permissions import require_studio_role
from . import private_preview as previews, work
from .preview_process import PreviewUnavailable
from .views import _session_only, _get_session
from .workspace_views import _require_full


def _private(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            response = view(request, *args, **kwargs)
        except Http404:
            response = JsonResponse({'error': 'Private report not found.'}, status=404)
        except previews.DeveloperRequired as exc:
            response = JsonResponse({'error': str(exc), 'code': 'developer_required'}, status=403)
        except PermissionDenied:
            response = JsonResponse({'error': previews.ERROR}, status=403)
        except work.WorkLimitReached as exc:
            response = JsonResponse({'error': str(exc)}, status=429)
        except previews.RendererChanged as exc:
            response = JsonResponse({'error': str(exc), 'code': 'renderer_changed'}, status=409)
        except (work.WorkError, PreviewUnavailable) as exc:
            response = JsonResponse({'error': str(exc)}, status=409)
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response
    return wrapped


def _context(request, session_id):
    _require_full(request)
    session = _get_session(request, session_id, metadata_only=True)
    if session.scope != 'full' or session.report_id or session.purpose not in (None, 'workspace'):
        raise Http404
    cleanup = (request.path.endswith(('/discard', '/cancel', '/cancel-availability'))
               or getattr(request.resolver_match, 'url_name', None) == 'studio-assistant-private-run')
    if request.method != 'GET' and not cleanup:
        from .purposes import require_workspace
        require_workspace(session)
    return {'studio': request.studio, 'actor': request.user, 'session': session}


@_private
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def overview(request, org_slug, studio_slug, session_id):
    from . import private_runtime
    context = _context(request, session_id)
    rows = previews.overview(**context, page=request.GET.get('page', '1'))
    return JsonResponse({'work': list(rows.object_list), 'page': rows.number,
                         'has_next': rows.has_next(), 'has_previous': rows.has_previous(),
                         'private_execution': private_runtime.availability()})


@_private
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def prepare(request, org_slug, studio_slug, session_id, candidate_id):
    context = _context(request, session_id)
    if len(request.body) > 1024:
        return JsonResponse({'error': 'Preparation request exceeds its limit.'}, status=400)
    data = json_body(request)
    previous = None
    if 'replace_preparation' in data:
        try:
            previous = UUID(data['replace_preparation'])
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({'error': 'Invalid preparation to replace.'}, status=400)
    job = previews.admit(candidate_id, idempotency_key=data.get('idempotency_key'), replace_preparation=previous, **context)
    prefix = request.path.split('/candidates/')[0]
    return JsonResponse({'id': str(job.pk), 'state': job.state, 'status_url': prefix + '/previews/' + str(job.pk)}, status=202)


@_private
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def status(request, org_slug, studio_slug, session_id, preparation_id):
    payload = previews.status(preparation_id, **_context(request, session_id))
    payload['status_url'] = request.path
    payload['content_url'] = request.path + '/content' if payload['state'] == 'ready' else None
    return JsonResponse(payload, status=202 if payload['state'] in previews.ACTIVE else 200)


@_private
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def content(request, org_slug, studio_slug, session_id, preparation_id):
    return JsonResponse(previews.deliver(preparation_id, **_context(request, session_id)))


@_private
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def keep(request, org_slug, studio_slug, session_id, preparation_id):
    return JsonResponse(previews.keep(preparation_id, **_context(request, session_id)))


@_private
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def cancel(request, org_slug, studio_slug, session_id, preparation_id):
    return JsonResponse(previews.cancel(preparation_id, **_context(request, session_id)))


@_private
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def discard(request, org_slug, studio_slug, session_id, work_id):
    work.discard_work(work_id, **_context(request, session_id))
    return JsonResponse({'discarded': True})


@_private
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def analysis_result(request, org_slug, studio_slug, session_id, candidate_id):
    from . import private_results
    from .source_tools import check_history
    context = _context(request, session_id)
    session = context['session']
    check_history(session, studio=request.studio, actor=request.user)
    ref = next((r for r in session.state.get('_private_results', [])
                if r['candidate'] == str(candidate_id)), None)
    if ref is None:
        raise PermissionDenied(private_results.ERROR)
    return JsonResponse(private_results.read(ref, **context)['data'],
                        json_dumps_params={'ensure_ascii': True, 'allow_nan': False, 'separators': (',', ':')})
