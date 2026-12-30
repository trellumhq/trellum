"""Cookie-only save-and-activate HTTP adapters; no provider IO in requests."""
from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.core import roles
from apps.core.permissions import require_studio_role
from . import disclosure_approval as approval, publication_flows as flows, work
from .preview_views import _private
from .review_views import _body, _context, _response, _retry_local_contention
from .views import _session_only


def _url(request, ctx, name, **keys):
    return reverse(name, kwargs={'org_slug': request.studio.org.slug,
        'studio_slug': request.studio.slug, 'session_id': ctx['session'].pk, **keys})


def payload(request, identity, ctx):
    result = flows.read(identity, **ctx)
    result['status_url'] = _url(request, ctx, 'assistant-publication-flow', operation_id=identity)
    result['cancel_url'] = _url(request, ctx, 'assistant-publication-flow-cancel', operation_id=identity)
    content_kind = 'report'
    review_id = result.get('review_id')
    if review_id:
        from .review_models import SourceReview
        source_kind = (
            SourceReview.objects.filter(pk=review_id, work__studio=ctx['studio']).values_list(
                'revision__source_kind', flat=True
            ).first()
        )
        if source_kind == 'analysis_document':
            content_kind = 'analysis'
    if result['repository_saved']:
        from .native_activation_views import active_payload
        availability = active_payload(request, identity, ctx)
        if availability is None:
            from .native_activation_models import PrivatePublicationOutput
            if PrivatePublicationOutput.objects.filter(pk=identity).exists():
                from .native_activation_views import payload as activation_payload
                availability = activation_payload(request, identity, ctx)
            else:
                availability = {'state': 'unavailable', 'audience': None, 'hidden': False,
                    'expired': False, 'report_url': None, 'content_kind': content_kind,
                    'message': 'The saved report is not available in the portal.'}
        if availability.get('content_kind'):
            content_kind = availability['content_kind']
        result['availability'] = availability
        result['live'] = bool(availability and availability['state'] == 'activated'
            and availability['report_url'] and not availability.get('hidden', False) and not availability.get('expired', False))
        if result['live']:
            result['state'] = 'succeeded'
    result['content_kind'] = content_kind
    noun = 'analysis' if content_kind == 'analysis' else 'report'
    Noun = noun.capitalize()
    messages = {
        'queued': 'Publication is queued.',
        'checking': f'Checking the approved {noun}.',
        'publishing': f'Saving the approved {noun} files.',
        'activating': 'Making the analysis available.' if content_kind == 'analysis' else 'Making the saved report available.',
        'succeeded': f'{Noun} published.',
        'saved': f'{Noun} files saved. Portal availability is unfinished.',
        'unconfirmed': 'The repository outcome is unconfirmed. The save will not be repeated.',
        'refused': f'Publication could not proceed. Review the {noun} and current setup.',
        'expired': f'Publication approval expired. Review the {noun} again.',
        'cancelled': f'Publication stopped. Your private {noun} work is retained.',
    }
    result['message'] = messages[result['state']]
    return result


@_private
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def disclosure(request, org_slug, studio_slug, session_id, review_id):
    ctx = _context(request, session_id)
    result = approval.summary(review_id, browser=request.session.session_key, _allow_stale=True, **ctx)
    # Browser presentation only; preserve the immutable signed audience's types.
    result['audience'] = result['audience'] | {'grants': [str(pk) for pk in result['audience']['grants']]}
    from . import publication_admission as admission, output_evidence, publisher
    from apps.core.report_access import selected_report_access_ready
    from apps.studios.models import StudioRepo
    reason = ''
    try:
        publisher._credential(StudioRepo.objects.get(studio=ctx['studio']))
        # Full native validation, with legacy exact-file consent deliberately optional.
        admission._eligible(review_id, result['digest'], output_evidence.renderer_identity(),
            ctx, {}, validate=False)
        available = True
    except StudioRepo.DoesNotExist:
        available = False
        reason = 'Publishing is not set up yet: a studio administrator must configure a repository with GitHub publishing access. Your report and chat are kept.'
    except publisher.Refused:
        available = False
        reason = 'Publishing is not set up yet: a studio administrator must configure a supported GitHub connection with an HTTPS token or allow publishing through the GitHub App. Your report and chat are kept.'
    except PermissionDenied:
        available = False
        reason = 'Publishing is unavailable: you do not have permission to publish this report. Your report and chat are kept.'
    except work.WorkError as exc:
        available = False
        if result['audience']['audience'] == 'private' and not selected_report_access_ready():
            reason = 'Publishing is not set up yet: a studio administrator must enable scoped report access. Your report and chat are kept.'
        elif output_evidence.renderer_identity() is None:
            reason = 'Publishing is not set up yet: a studio administrator must configure the preview renderer. Your report and chat are kept.'
        elif 'HTTPS token' in str(exc):
            reason = 'Publishing is not set up yet: a studio administrator must configure a supported GitHub connection with an HTTPS token or allow publishing through the GitHub App. Your report and chat are kept.'
        else:
            reason = f'Publishing is not ready yet: {exc} Ask a studio administrator to check the report and repository setup. Your report and chat are kept.'
    result.update(dispatch_available=available,
        reason=reason,
        publish_url=_url(request, ctx, 'assistant-publish-report', review_id=review_id) if available else None)
    return _response(result, limit=8192)


@_private
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
@_retry_local_contention
def publish(request, org_slug, studio_slug, session_id, review_id):
    ctx = _context(request, session_id)
    body = _body(request, ('operation_id', 'approval_token', 'acknowledged', 'policy'))
    if type(body['approval_token']) is not str or len(body['approval_token']) > 2048:
        raise PermissionDenied(work.DENIED)
    try:
        row = flows.publish(review_id, identity=body['operation_id'], token=body['approval_token'],
            acknowledged=body['acknowledged'], policy=body['policy'], browser=request.session.session_key, **ctx)
    except work.WorkError:
        raise
    except (OperationalError, ValueError):
        raise work.WorkError('Publication admission is unavailable. No request was repeated.') from None
    response = _response(payload(request, row.pk, ctx), limit=8192)
    response.status_code = 202
    return response


@_private
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def status(request, org_slug, studio_slug, session_id, operation_id):
    ctx = _context(request, session_id)
    return _response(payload(request, operation_id, ctx), limit=8192)


@_private
@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
@_retry_local_contention
def cancel(request, org_slug, studio_slug, session_id, operation_id):
    _body(request, ())
    ctx = _context(request, session_id)
    flows.read(operation_id, **ctx)
    flows.operations.cancel(operation_id, **ctx)
    return _response(payload(request, operation_id, ctx), limit=8192)


@_private
@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def current(request, org_slug, studio_slug, session_id, work_id):
    ctx = _context(request, session_id)
    result = flows.current(work_id, **ctx)
    return _response({'operation': payload(request, result['operation_id'], ctx) if result else None}, limit=8192)
