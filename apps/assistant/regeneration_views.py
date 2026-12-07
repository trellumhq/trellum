"""Cookie-session, CSRF-protected owned regeneration adapters."""
import uuid
from functools import wraps
from django.db import OperationalError, transaction
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from apps.core import roles
from apps.core.permissions import require_studio_role
from . import native_source, native_replacement, regeneration, work
from .preview_views import _private
from .review_views import _body, _context, _binding, VIEW_TTL
from .views import _session_only

SALT = 'assistant.explicit-native-replacement.v1'


def _safe(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except OperationalError:
            # Connection loss can hide a committed outcome. Never report a
            # definite refusal or invite another operation UUID here.
            return JsonResponse({'error': 'Outcome unconfirmed. Checking exact saved status is required; no request was repeated.'}, status=503)
    return _private(wrapped)


def identity(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise work.WorkError('Provide an operation UUID.') from None


def eligibility(request, result):
    replacement = result['snapshot'].get('schema') == 4
    eligible = replacement and result['status'] != 'stale' and result['confirmed'] and result['native_output_validated']
    return {'replacement': replacement, 'replacement_eligible': eligible,
            'replacement_token': signing.dumps(_binding(request, result, 'replace'), salt=SALT, compress=True) if eligible else None}


def prefix(request, session):
    return {'org_slug': request.org.slug, 'studio_slug': request.studio.slug, 'session_id': session.pk}


def import_payload(request, operation_id, ctx):
    try:
        row = native_source._owned(operation_id, ctx)
        if row.state in ('pending', 'running', 'success'):
            native_source._current(row, ctx)
        result = native_source.read(operation_id, **ctx)
    except work.WorkError as exc:
        row = native_source._owned(operation_id, ctx)
        retained = None
        if row.work_id:
            revision = work.WorkRevision.objects.filter(work_id=row.work_id).latest('number')
            work.read_revision(row.work_id, revision, **ctx)
            retained = str(row.work_id)
        expired = row.fresh_until is not None and row.fresh_until <= timezone.now()
        result = {
            'id': str(operation_id),
            'state': 'needs_input',
            'work': retained,
            'error_code': 'expired' if expired else 'target_changed',
            'reason': 'The imported repository snapshot expired. Start a fresh import.' if expired else str(exc),
        }
    result['operation_id'] = str(operation_id)
    result['status_url'] = reverse('assistant-regeneration-import-status', kwargs=prefix(request, ctx['session']) | {'operation_id': operation_id})
    result['conversation'] = ctx['session'].pk
    result['chat_url'] = reverse('studio-chat', kwargs={'org_slug': request.org.slug, 'studio_slug': request.studio.slug}) + '?conversation=' + str(ctx['session'].pk) + '&regeneration=' + str(operation_id)
    result['runtime_available'] = False  # Import is not execution authority.
    return result


@_safe
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
def handoff(request, org_slug, studio_slug, report_id):
    from apps.core.impersonation import is_impersonating
    from apps.core.report_access import visible_reports
    from apps.reports.models import Report
    from .admission import admit, ChatLimitReached
    from .storage import StorageError
    from apps.reports import quarantine
    if is_impersonating(request) or not request.org_roles.has_full_studio_visibility(request.studio):
        raise PermissionDenied
    body = _body(request, ('expected_receipt', 'operation_id'))
    identifier, receipt = identity(body['operation_id']), identity(body['expected_receipt'])
    report = visible_reports(request.user, Report.objects.filter(studio=request.studio), request=request).filter(pk=report_id).first()
    if report is None:
        raise Http404
    # Check source/action authority before admitting even an empty workspace.
    # The temporary context supplies no original-author private state.
    from .authoring_access import authorize, report_pin
    from apps.orgs.models import OrgAssistantConfig
    if not OrgAssistantConfig.objects.filter(org=request.org, enabled=True, actions_enabled=True).exists():
        raise PermissionDenied
    pins = authorize([report_pin(report, source=True), {'id': 'studio-source', 'policy': work.digest([report.studio_id, request.studio.org_id])}],
              studio=request.studio, actor=request.user, session=None)
    try:
        # Preserve destination-before-content lock order and commit the owned
        # chat and import together. A refused source must not consume a chat.
        with quarantine.safety_lock(request.studio.pk), transaction.atomic():
            native_source.lock_scope()
            title = 'Regenerate report' if report.data_expired_at else 'Edit ' + (report.name or report.slug)[:70]
            # The import creates private work before the first chat turn.
            session, _ = admit(request, key='native-regeneration:' + str(identifier), purpose='workspace',
                scope='full', title=title, authoring_context={'version': 1, 'pins': pins, 'blocked': ''})
            ctx = dict(studio=request.studio, actor=request.user, session=session)
            native_source.admit(report.pk, expected_receipt=receipt, operation_id=identifier, **ctx)
            result = import_payload(request, identifier, ctx)
    except (ChatLimitReached, StorageError) as exc:
        return exc.response()
    except quarantine.QuarantineBusy:
        raise work.WorkError('Report regeneration is busy. No new chat was created.') from None
    return JsonResponse(result, status=202)


@_safe
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def import_status(request, org_slug, studio_slug, session_id, operation_id):
    return JsonResponse(import_payload(request, operation_id, _context(request, session_id)))


@_safe
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def import_cancel(request, org_slug, studio_slug, session_id, operation_id):
    _body(request, ())
    ctx = _context(request, session_id)
    native_source.cancel(operation_id, **ctx)
    return JsonResponse(import_payload(request, operation_id, ctx))


@_safe
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
def prepare(request, org_slug, studio_slug, session_id, operation_id):
    body = _body(request, ('candidate', 'operation_id'))
    ctx = _context(request, session_id)
    row = regeneration.prepare(operation_id, candidate=identity(body['candidate']), operation_id=identity(body['operation_id']), **ctx)
    return JsonResponse(regeneration.read(row.pk, **ctx), status=202)


@_safe
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def preparation_status(request, org_slug, studio_slug, session_id, operation_id):
    return JsonResponse(regeneration.read(operation_id, **_context(request, session_id)))


@_safe
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def preparation_cancel(request, org_slug, studio_slug, session_id, operation_id):
    _body(request, ())
    regeneration.cancel(operation_id, **_context(request, session_id))
    return JsonResponse({'state': 'cancelled', 'operation_id': str(operation_id)})


@_safe
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
def replace(request, org_slug, studio_slug, session_id, review_id):
    body = _body(request, ('action', 'operation_id', 'digest', 'view_token'))
    ctx = _context(request, session_id)
    if body['action'] != 'use_repository_source_for_replacement':
        raise work.WorkError('Explicit repository source replacement approval is required.')
    try:
        if (type(body['view_token']) is not str or len(body['view_token']) > 2048 or
                signing.loads(body['view_token'], salt=SALT, max_age=VIEW_TTL) !=
                _binding(request, {'id': str(review_id), 'digest': body['digest']}, 'replace')):
            raise signing.BadSignature
    except signing.BadSignature:
        raise PermissionDenied(work.DENIED) from None
    row = native_replacement.admit(review_id, displayed_digest=body['digest'], operation_id=identity(body['operation_id']),
                                  browser={'session': request.session.session_key}, **ctx)
    return JsonResponse(native_replacement.read(row.pk, **ctx), status=202)


@_safe
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def replacement_status(request, org_slug, studio_slug, session_id, operation_id):
    return JsonResponse(native_replacement.read(operation_id, **_context(request, session_id)))


@_safe
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def replacement_cancel(request, org_slug, studio_slug, session_id, operation_id):
    _body(request, ())
    ctx = _context(request, session_id)
    native_replacement.cancel(operation_id, **ctx)
    return JsonResponse(native_replacement.read(operation_id, **ctx))


@_safe
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def handoff_status(request, org_slug, studio_slug, report_id, operation_id):
    from .native_replacement_models import NativeSourceImport
    row = NativeSourceImport.objects.select_related('session').filter(pk=operation_id,
        session__user=request.user, session__studio=request.studio).first()
    if row is None or row.request['report'] != report_id:
        raise Http404
    return JsonResponse(import_payload(request, operation_id, _context(request, row.session_id)))


@_safe
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def private_context(request, org_slug, studio_slug, session_id, work_id):
    from . import context_refs
    ctx = _context(request, session_id)
    source = work._work(work_id, ctx['studio'], ctx['actor'], ctx['session'])
    if set(request.GET) - {'preparation'} or len(request.GET.getlist('preparation')) > 1:
        raise work.WorkError('Invalid retained source selection.')
    if request.GET.get('preparation'):
        from . import private_preview
        job = private_preview._job(identity(request.GET['preparation']), ctx, allow_expired=True)
        if job.candidate.run.work_id != source.pk:
            raise PermissionDenied(work.DENIED)
        revision = work._revision(job.candidate.revision_id, source)
    else:
        revision = work.WorkRevision.objects.filter(work=source).latest('number')
    work.read_revision(source, revision, **ctx)  # Recheck all inherited pins; never strip revoked authority.
    item = context_refs._work_items(list(context_refs._works(**ctx).filter(pk=source.pk)), **ctx)[0]
    from .native_replacement_models import NativeSourceImport
    native = NativeSourceImport.objects.filter(work=source, session=ctx['session']).exists()
    prompt = ('Regenerate this unchanged repository report source using current data with an explicit source-only build. Do not edit source or mount snapshots for replacement. Ask me to repair missing source or parameters before running; after success prepare an exact replacement review.' if native else
        'Regenerate this retained work using current data. Keep the original revision and Keep identity. Request fresh authorized queries and create a new revision; ask me for any missing source or parameters before running.')
    prompt += ' Use retained source revision ' + str(revision.pk) + ' (version ' + str(revision.number) + '); do not move the original Keep pin.'
    return JsonResponse({'context': item, 'source_revision': str(revision.pk), 'prompt': prompt})
