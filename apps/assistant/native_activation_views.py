"""Browser-bound explicit report availability; never an agent/tool action."""
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.core import roles
from apps.core.permissions import require_studio_role
from . import native_activation as activation, work, source_review as reviews
from .preview_views import _private
from .review_views import _body, _context, VIEW_TTL
from .views import _session_only

SALT = 'assistant.explicit-report-availability.v1'


def _binding(request, row, attempt):
    return {'action': 'make_available_in_portal', 'actor': request.user.pk,
        'browser': work.digest({'session': request.session.session_key}),
        'studio': request.studio.pk, 'receipt': str(row.pk), 'evidence': row.digest,
        'commit': attempt.observed_commit}


def active_payload(request, identity, ctx):
    """Studio outcome survives private review/staging erasure; never admission."""
    from apps.core.report_access import can_view_report
    from apps.reports.native_models import NativeReportArtifact
    artifact = NativeReportArtifact.objects.defer('content').select_related('report__studio__org').filter(
        receipt_identity=identity, report__studio=ctx['studio']).first()
    if artifact is None:
        return None
    report = artifact.report
    available = artifact.byte_count > 0 and report.data_expired_at is None
    can_open = can_view_report(request.user, report, request=request)
    return {'state': 'activated' if available else 'payload_removed', 'eligible': False, 'token': None,
        'audience': report.audience, 'hidden': report.is_hidden, 'expired': report.is_expired,
        'content_kind': report.kind,
        'message': ('Built-data retention removed this frozen version. Rebuild and replacement are unavailable.'
            if not available else '' if can_open else 'Your current report access does not allow opening this report.'),
        'report_url': reverse('report-page', kwargs={'org_slug': request.org.slug,
            'studio_slug': request.studio.slug, 'slug': report.slug})
            if can_open else None,
        'status_url': reverse('assistant-publication-operation', kwargs={'org_slug': request.org.slug,
            'studio_slug': request.studio.slug, 'session_id': ctx['session'].pk, 'operation_id': str(identity)})}


def payload(request, identity, ctx):
    row, op = activation.read(identity, **ctx)
    result = {'state': op.state if op else 'unavailable', 'eligible': False, 'token': None,
        'audience': row.audience, 'message': '', 'report_url': None,
        'status_url': reverse('assistant-publication-operation', kwargs={
            'org_slug': request.org.slug, 'studio_slug': request.studio.slug,
            'session_id': ctx['session'].pk, 'operation_id': str(identity)})}
    if op:
        result['operation_id'] = str(op.pk)
        if op.state == 'activated':
            active = active_payload(request, identity, ctx)
            if active is not None:
                return {**active, 'operation_id': str(op.pk)}
            result['state'] = 'removed'
            result['message'] = 'This report was removed. It cannot be made available again.'
        return result
    try:
        _, _, attempt = activation.validate(row, reviews._context(ctx), activation.output_evidence.renderer_identity())
        result.update(state='ready', eligible=True, token=signing.dumps(_binding(request, row, attempt), salt=SALT, compress=True))
    except (PermissionDenied, work.WorkError):
        result['message'] = 'Report availability requires the original valid review, current access, unchanged source and a matching installed renderer.'
    return result


@_private
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
def create(request, org_slug, studio_slug, session_id, operation_id):
    ctx = _context(request, session_id)
    body = _body(request, ('action', 'view_token'))
    row = activation.owned(operation_id, ctx)
    from .publisher_models import PublicationAttempt
    attempt = PublicationAttempt.objects.get(pk=row.pk)
    try:
        if (body['action'] != 'make_available_in_portal' or type(body['view_token']) is not str
                or len(body['view_token']) > 2048
                or signing.loads(body['view_token'], salt=SALT, max_age=VIEW_TTL) != _binding(request, row, attempt)):
            raise signing.BadSignature
    except signing.BadSignature:
        raise PermissionDenied(work.DENIED) from None
    activation.admit(operation_id, browser={'session': request.session.session_key}, **ctx)
    return JsonResponse(payload(request, operation_id, ctx), status=202)


@_private
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def cancel(request, org_slug, studio_slug, session_id, operation_id):
    _body(request, ())
    ctx = _context(request, session_id)
    cancelled = activation.cancel(operation_id, **ctx)
    return JsonResponse({'state': 'cancelled'} if cancelled else payload(request, operation_id, ctx))
