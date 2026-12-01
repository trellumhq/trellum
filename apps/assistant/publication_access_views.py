"""Private cookie-session reads of existing publication audience choices."""
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from apps.core import roles
from apps.core.choice_requests import (
    choice_id, choice_request_params, choice_response, search_page, selected_by_id, INLINE_CHOICE_LIMIT,
)
from apps.core.permissions import require_studio_role
from apps.core.report_access import selected_report_access_ready
from apps.core.request_access import request_org_access
from . import publication_access as access, work
from .preview_views import _private
from .review_views import _context, MAX_BODY
from .views import _session_only


def _admin(request):
    return request_org_access(request, request.studio.org).role_for(request.studio) == roles.ADMIN


@_private
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def metadata(request, org_slug, studio_slug, session_id):
    _context(request, session_id)
    if request.GET:
        raise work.WorkError('Invalid publication access request.')
    admin, ready = _admin(request), selected_report_access_ready()
    return JsonResponse({'can_assign_groups': admin,
        'default_audience': request.studio.default_report_audience,
        'default_analysis_audience': request.studio.default_analysis_audience,
        'selected_access_available': ready,
        'unavailable_reason': '' if ready else 'Selected report access is unavailable. Contact an administrator.',
        'groups_url': reverse('assistant-publication-access-groups', kwargs={'org_slug': org_slug,
            'studio_slug': studio_slug, 'session_id': session_id}) if admin and ready else None})


@_private
@require_studio_role(roles.ADMIN)
@require_http_methods(['GET', 'POST'])
@_session_only
def groups(request, org_slug, studio_slug, session_id):
    _context(request, session_id)
    if not _admin(request):
        raise PermissionDenied(work.DENIED)
    try:
        declared = int(request.META.get('CONTENT_LENGTH') or 0)
        if (declared > MAX_BODY or len(request.body) > MAX_BODY
                or len(request.META.get('QUERY_STRING', '').encode()) > MAX_BODY):
            raise ValueError()
        params = choice_request_params(request)
        keys = set(params.keys()) if request.method == 'GET' else set(params.values)
        if keys - {'q', 'page', 'selected'}:
            raise ValueError()
        query = params.get('q', '')
        selected = params.getlist('selected')
        if (len(query) > 200 or len(selected) > access.MAX_GRANTS
                or params.get('page', '1') != '1'
                or (request.method == 'GET' and any(len(params.getlist(k)) > 1 for k in ('q', 'page')))):
            raise ValueError()
    except (ValueError, TypeError):
        raise work.WorkError('Invalid bounded group choice request.') from None
    rows = access.eligible(request.studio) if selected_report_access_ready() else access.eligible(request.studio).none()
    rows = rows.values('pk', 'group__name')
    searchable = len(list(rows.values_list('pk', flat=True)[:INLINE_CHOICE_LIMIT + 1])) > INLINE_CHOICE_LIMIT
    page = search_page(rows, query.strip() if searchable else '', fields=('group__name',), page=1,
        size=25 if searchable else INLINE_CHOICE_LIMIT)
    # The shared single-choice resolver and the same ID validator for a batch
    # keep selected choices scoped, without one database query per selection.
    if len(selected) == 1:
        chosen = selected_by_id(rows, selected[0])
        selection = [chosen] if chosen else []
    else:
        selected_ids = {pk for value in selected if (pk := choice_id(value)) is not None}
        selection = list(rows.filter(pk__in=selected_ids))
    response = choice_response(page, lambda row: {'value': str(row['pk']), 'label': row['group__name']},
        selected=selection, pagination={'has_next': page.has_next(), 'searchable': searchable})
    if len(response.content) > 1024 * 1024:
        raise work.WorkError('Group choices exceed their response bound.')
    return response
