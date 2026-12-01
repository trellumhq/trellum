"""Cookie-session explicit publication; no remote IO in any handler."""
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.core import roles
from apps.core.permissions import require_studio_role
from . import publication_admission as admission, publication_operations as operations
from . import work
from .preview_views import _private
from .review_views import VIEW_TTL, _binding, _body, _context, _response
from .views import _session_only

SALT = 'assistant.explicit-repository-publication.v1'


def eligibility(request, result):
    snap = result['snapshot']
    schema = snap.get('schema')
    is_report = (
        schema == 3
        and snap['evidence'].get('build') == 'native_preview_source_only'
        and snap['evidence'].get('layout') == 'preserved_report_directory_v1'
        and snap['evidence'].get('extra_inputs') == 0
    )
    is_analysis = (
        schema == 5
        and snap['evidence'].get('build') == 'analysis_document_v1'
        and snap['evidence'].get('layout') == 'analysis_document_directory_v1'
        and snap.get('native_output', {}).get('contract') == 'installed_analysis_document_v1'
    )
    eligible = (
        result['status'] != 'stale' and result['confirmed'] and result['remote_base_verified']
        and result['native_output_validated'] and (is_report or is_analysis)
    )
    reason = '' if eligible else 'Publication requires current confirmed native validation and repository evidence.'
    if eligible:
        from apps.studios.models import StudioRepo
        from .publisher import _credential
        try:
            _credential(StudioRepo.objects.get(studio=request.studio))
        except (work.WorkError, StudioRepo.DoesNotExist):
            eligible, reason = False, 'Publication requires a supported repository with a configured HTTPS token.'
    return {'publication_eligible': eligible, 'publication_reason': reason,
        'publication_token': signing.dumps(_binding(request, result, 'publish'), salt=SALT, compress=True) if eligible else None}


def _verify(request, result, token):
    try:
        if type(token) is not str or len(token) > 2048:
            raise signing.BadSignature()
        if signing.loads(token, salt=SALT, max_age=VIEW_TTL) != _binding(request, result, 'publish'):
            raise signing.BadSignature()
    except signing.BadSignature:
        raise PermissionDenied(work.DENIED) from None


def payload(request, identity, ctx):
    result = operations.read(identity, **ctx)
    if result['state'] == 'succeeded':
        from . import native_activation_views
        from .native_activation_models import PrivatePublicationOutput
        active = native_activation_views.active_payload(request, identity, ctx)
        if active is not None:
            result['availability'] = active
        elif PrivatePublicationOutput.objects.filter(pk=identity).exists():
            result['availability'] = native_activation_views.payload(request, identity, ctx)
    result['status_url'] = reverse('assistant-publication-operation', kwargs={
        'org_slug': request.studio.org.slug, 'studio_slug': request.studio.slug,
        'session_id': ctx['session'].pk, 'operation_id': result['operation_id']})
    return result


@_private
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
def publish(request, org_slug, studio_slug, session_id, review_id):
    ctx = _context(request, session_id)
    body = _body(request, ('action', 'operation_id', 'digest', 'view_token'))
    if body['action'] != 'publish_to_repository' or type(body['digest']) is not str or len(body['digest']) != 64:
        raise work.WorkError('An explicit publication action and exact review digest are required.')
    identity = admission._identity(body['operation_id'])
    browser = {'session': request.session.session_key}
    _verify(request, {'id': str(review_id), 'digest': body['digest']}, body['view_token'])
    if operations.Operation.objects.filter(pk=identity).exists():
        operations.existing(identity, review_id, body['digest'], browser, ctx)
    else:
        # Admission rechecks source, actor, destination and consent inside its
        # own outer commit. It creates the queue in that same transaction.
        try:
            admission.admit(review_id, displayed_digest=body['digest'], identity=identity, _browser=browser, **ctx)
        except work.WorkError:
            raise
        except (ValueError, OperationalError):
            # Local admission has exited its owning transaction and locks.
            # Refuse safely; never expose driver/filesystem diagnostics or replay.
            raise work.WorkError('Repository publication admission is unavailable. No request was repeated.') from None
    return JsonResponse(payload(request, identity, ctx), status=202)


@_private
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def status(request, org_slug, studio_slug, session_id, operation_id):
    return _response(payload(request, operation_id, _context(request, session_id)), limit=4096)


@_private
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def cancel(request, org_slug, studio_slug, session_id, operation_id):
    _body(request, ())
    ctx = _context(request, session_id)
    operations.cancel(operation_id, **ctx)
    return _response(payload(request, operation_id, ctx), limit=4096)
