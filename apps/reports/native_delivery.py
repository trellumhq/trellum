"""Authenticated delivery for an exactly resolved frozen native registration."""
import json

from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from apps.core import roles
from apps.core.permissions import require_studio_role
from apps.core.report_access import can_view_report
from apps.assistant.views import _availability_reason, _session_only
from apps.assistant import output_evidence, work
from .native_models import NativeReportArtifact


def _authorize(request, report):
    if getattr(request, 'api_key', None) is not None or not can_view_report(request.user, report, request=request):
        raise PermissionDenied


def _headers(response):
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Referrer-Policy'] = 'no-referrer'
    return response


def host(request, report):
    _authorize(request, report)
    from apps.assistant.native_frame import frame_policy, layout_asset
    from apps.assistant.preview_process import installation, PreviewUnavailable
    from apps.core.request_access import request_org_access
    org_access = request_org_access(request, request.org)
    access = org_access.studio_access(request.studio)
    context = {'report': report, 'native_frame_layout': layout_asset()}
    if access.full and access.role == roles.ADMIN:
        context['access_url'] = reverse('report-access', kwargs={'org_slug': request.org.slug,
            'studio_slug': request.studio.slug, 'slug': report.slug})
    if report.data_expired_at is not None and report.kind == report.KIND_ANALYSIS:
        context['regeneration_reason'] = 'This analysis preview expired. Repository source is retained.'
    elif report.kind != report.KIND_ANALYSIS and (report.data_expired_at is not None or
            access.full and access.role in (roles.DEVELOPER, roles.ADMIN)):
        from apps.assistant import authoring_access
        from apps.core.impersonation import is_impersonating
        from apps.orgs.models import OrgAssistantConfig
        context['regeneration_reason'] = 'Ask a studio developer.'
        try:
            if not access.full or access.role not in (roles.DEVELOPER, roles.ADMIN):
                raise PermissionDenied
            if is_impersonating(request):
                context['regeneration_reason'] = 'Open your own session to regenerate this report.'
                raise PermissionDenied
            config = OrgAssistantConfig.objects.filter(org=request.org).values('enabled', 'actions_enabled').first()
            if config is None or not config['enabled']:
                reason = ('The AI assistant is not configured for this organization.' if config is None
                          else 'The AI assistant is disabled for this organization.')
                context['regeneration_reason'] = _availability_reason(reason, can_configure=org_access.is_org_admin)
            elif not config['actions_enabled']:
                context['regeneration_reason'] = ('Report authoring is disabled in AI settings.'
                    if org_access.is_org_admin else 'Report authoring is disabled. Contact an organization admin.')
            else:
                context['regeneration_reason'] = ('Report source access is unavailable. Review AI settings.'
                    if org_access.is_org_admin else 'Report source access is unavailable. Contact an organization admin.')
            if org_access.is_org_admin:
                context['regeneration_settings_url'] = reverse('org-assistant', kwargs={'org_slug': request.org.slug})
            if config is None or not config['enabled'] or not config['actions_enabled']:
                raise PermissionDenied
            authoring_access.authorize([authoring_access.report_pin(report, source=True),
                {'id': 'studio-source', 'policy': work.digest([report.studio_id, request.studio.org_id])}],
                studio=request.studio, actor=request.user, session=None)
            context['regeneration_reason'] = 'This report version is unavailable for regeneration.'
            context.pop('regeneration_settings_url', None)
            artifact = NativeReportArtifact.objects.defer('content').get(report=report)
            context.update(regeneration_receipt=str(artifact.receipt_identity), regeneration_url=reverse(
                'assistant-regeneration-handoff', kwargs={'org_slug': request.org.slug,
                'studio_slug': request.studio.slug, 'report_id': report.pk}))
        except (PermissionDenied, NativeReportArtifact.DoesNotExist):
            pass
    response = _headers(render(request, 'reports/native_report.html', context | {
        'native_content_url': reverse('report-native-content', kwargs={'org_slug': request.org.slug,
            'studio_slug': request.studio.slug, 'slug': report.slug})}))
    try:
        installed = installation()
        scripts = (
            installed.document_scripts
            if report.kind == report.KIND_ANALYSIS and installed.document_scripts
            else installed.scripts
        )
        frame_policy(response, scripts)
    except PreviewUnavailable:
        pass
    return response


@require_studio_role(roles.VIEWER)
@require_http_methods(['GET', 'HEAD'])
@_session_only
def content(request, org_slug, studio_slug, slug):
    from .views import _get_report
    report = _get_report(request, slug)
    _authorize(request, report)
    artifact = NativeReportArtifact.objects.defer('content').filter(report=report).first()
    if artifact is None:
        raise Http404
    renderer = output_evidence.renderer_identity()
    max_bytes = 8 * 1024 * 1024 if report.kind == report.KIND_ANALYSIS else 16 * 1024 * 1024
    if (not renderer or renderer != artifact.renderer or not 0 < artifact.byte_count <= max_bytes
            or report.data_expired_at is not None):
        return _headers(JsonResponse({'error': 'This report version is unavailable.'}, status=409))
    if request.method == 'HEAD':
        return _headers(HttpResponse(content_type='application/json'))
    try:
        value = artifact.content
        valid = (len(json.dumps(value, ensure_ascii=True).encode()) == artifact.byte_count
                 and work.digest(value) == artifact.content_digest)
    except (ImproperlyConfigured, ValueError, TypeError, NativeReportArtifact.DoesNotExist):
        valid = False
    if not valid:
        return _headers(JsonResponse({'error': 'This report version is unavailable.'}, status=409))
    return _headers(JsonResponse(value))
