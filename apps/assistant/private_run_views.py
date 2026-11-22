"""Own full-studio session APIs. Status is a bounded database-only read."""
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from apps.core import roles
from apps.core.permissions import require_studio_role
from . import agent_runs, private_runs
from .preview_views import _private, _context
from .views import _session_only


@_private
@require_studio_role(roles.DEVELOPER)
@require_http_methods(['GET', 'POST'])
@_session_only
def run_status(request, org_slug, studio_slug, session_id, run_uuid):
    context = _context(request, session_id)
    payload = private_runs.status(run_uuid, **context)
    if request.method == 'POST':
        agent_runs.request_cancel(run_uuid, **context)
        payload = private_runs.status(run_uuid, **context)
    return JsonResponse(payload, status=202 if payload['state'] in ('accepted', 'running') else 200)
