"""Authorized context discovery and a transcript-free report handoff."""
import json

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from apps.core import roles
from apps.core.http import json_body
from apps.core.permissions import require_studio_role
from . import context_refs
from .storage import StorageError
from .models import AssistantSession
from .views import _get_session, _session_only


def _response(data, status=200):
    if len(json.dumps(data, default=str).encode()) > 256 * 1024:
        data, status = {'error': 'Context choices exceed their byte limit. Narrow your search.'}, 400
    response = JsonResponse(data, status=status)
    response['Cache-Control'] = 'private, no-store'
    return response


@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def context(request, org_slug, studio_slug):
    raw = request.GET.get('conversation', '')
    from apps.core.choice_requests import choice_id
    identifier = choice_id(raw)
    if identifier is None:
        return _response({'error': 'A conversation is required.'}, 400)
    session = _get_session(request, identifier, metadata_only=True)
    query = request.GET.get('q', '').strip()
    if len(query) > 200 or '\x00' in query:
        return _response({'error': 'Search must be at most 200 characters.'}, 400)
    try:
        return _response(context_refs.choices(kind=request.GET.get('kind'), query=query,
            studio=request.studio, actor=request.user, session=session))
    except ValueError as exc:
        return _response({'error': str(exc)}, 400)
    except PermissionDenied:
        return _response({'error': context_refs.DENIED}, 403)


@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
@transaction.atomic
def handoff(request, org_slug, studio_slug, session_id):
    from .work import lock_scope
    lock_scope()
    session = _get_session(request, session_id, metadata_only=True)
    if session.purpose != 'report_qa' or not request.org_roles.has_full_studio_visibility(request.studio):
        raise Http404
    ref = json_body(request).get('report_ref')
    try:
        items = context_refs.resolve([ref], studio=request.studio, actor=request.user, session=session)
        if items[0]['kind'] != 'report':
            raise PermissionDenied
    except ValueError as exc:
        return _response({'error': str(exc)}, 400)
    except PermissionDenied:
        return _response({'error': context_refs.DENIED}, 403)
    from apps.reports.models import Report
    authorized = context_refs._reports(request.studio, request.user, session).values('pk')
    report = Report.objects.select_for_update().filter(pk=session.report_id, pk__in=authorized).first()
    if report is None or context_refs._report_revision(report) != items[0]['revision']:
        return _response({'error': context_refs.DENIED}, 403)
    from .admission import admit, ChatLimitReached
    try:
        conversation, created = admit(request, key=f'handoff:{session.pk}',
            purpose='workspace', scope='full', title='New conversation')
    except ChatLimitReached as exc:
        return exc.response()
    except StorageError as exc:
        return exc.response()
    if not created:
        return _response(conversation.to_full())
    from .authoring_access import report_pin
    conversation.authoring_context = {'version': 1, 'pins': [report_pin(report)], 'blocked': ''}
    conversation.state['_attached_context'] = [context_refs._report_item(report,
        studio=request.studio, actor=request.user, session=conversation)]
    conversation.save(update_fields=['state', 'authoring_context'])
    return _response(conversation.to_full(), 201)
