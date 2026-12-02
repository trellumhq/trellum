"""Current-admin, CSRF-protected policy mutations and metadata observations."""
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.assistant.models import RetentionImpact
from apps.core import roles
from apps.core.audit import audit
from apps.core.form_responses import settings_error, settings_success
from apps.core.permissions import require_org_role
from . import chat_retention as policy
from .forms import ChatRetentionForm


def _audit_change(request, org, **metadata):
    if audit(request, 'assistant.config.update', target=org, section='inactivity', **metadata) is None:
        raise DatabaseError('Inactivity policy audit was not recorded.')


CHAT_VIEW_SPEC = {
    'policy_mod': policy,
    'form_cls': ChatRetentionForm,
    'days_field': 'inactive_chat_days',
    'impact_model': RetentionImpact,
    'pending_field': 'pending_chat_retention',
    'refresh_key': 'chat-retention-summary',
    'status_url_name': 'org-chat-retention-status',
    'saved_message': 'Inactivity policy saved.',
    'scheduled_message': 'Shorter retention scheduled. No chats were deleted.',
    'canceled_message': 'Pending inactivity change canceled.',
    'unconfirmed_page': 'AI settings',
    'audit_fn': _audit_change,
    'effective_days_fn': lambda job: job.operator_days if job.proposed_days is None else job.proposed_days,
}


def _saved_policy(org, spec=CHAT_VIEW_SPEC):
    ver = spec['policy_mod'].version(org)
    return {'policy_version': ver, 'retention_pending': bool(getattr(org, spec['pending_field'])),
            'values': {'retention_version': ver}, 'refresh': [spec['refresh_key']]}


def _unconfirmed(request, spec=CHAT_VIEW_SPEC):
    # A connection failure may occur during commit. Never retry the mutation.
    return settings_error(
        request,
        f"The policy save outcome is unconfirmed. Reopen {spec['unconfirmed_page']} to check the current policy before saving again.",
        status=503,
    )


def observation(job, spec=CHAT_VIEW_SPEC):
    return {
        'id': str(job.pk), 'state': job.state, 'partial': job.partial,
        'examined': job.examined, 'summary': job.summary,
        'effective_at': job.effective_at.isoformat(), 'expires_at': job.expires_at.isoformat(),
        'proposed_days': job.proposed_days, 'effective_days': spec['effective_days_fn'](job),
        'old_days': job.old_days, 'operator_days': job.operator_days, 'retention_version': job.policy_version,
        'more_eligible_may_exist': job.partial, 'logical_bytes': None,
    }


def _run_change(request, org_slug, spec=CHAT_VIEW_SPEC):
    form = spec['form_cls'](request.POST)
    if not form.is_valid():
        return settings_error(request, form=form)
    try:
        with transaction.atomic():
            org, job = spec['policy_mod'].propose(
                org_id=request.org.pk, actor=request.user,
                days=form.cleaned_data[spec['days_field']],
                expected_version=form.cleaned_data['retention_version'],
            )
            if job is None:
                spec['audit_fn'](request, org, **({'event': 'saved'} if spec.get('audit_on_prepare') else {}),
                                 days=getattr(org, spec['days_field']))
            elif spec.get('audit_on_prepare'):
                spec['audit_fn'](request, org, event='prepared', days=getattr(org, spec['days_field']))
    except ValidationError as exc:
        return settings_error(request, ' '.join(exc.messages))
    except DatabaseError:
        return _unconfirmed(request, spec)
    if job:
        extra = _saved_policy(org, spec) if spec.get('saved_on_prepare') else {}
        response = settings_success(
            request, 'Preparing a read-only impact estimate.', **extra,
            impact=observation(job, spec), status_url=reverse(spec['status_url_name'], args=[org_slug, job.pk]),
        )
        response.status_code = 202
        return response
    return settings_success(request, spec['saved_message'], **_saved_policy(org, spec))


def _run_status(request, impact_id, spec=CHAT_VIEW_SPEC):
    spec['policy_mod']._admin(request.org, request.user)
    job = get_object_or_404(spec['impact_model'], pk=impact_id, org=request.org, actor=request.user)
    data = observation(job, spec)
    if job.expires_at <= timezone.now() and job.state not in ('scheduled', 'activated'):
        data['state'] = 'expired'
    elif not spec['policy_mod']._binding(request.org, job) and job.state not in ('scheduled', 'activated'):
        data['state'] = 'stale'
    response = JsonResponse(data)
    response['Cache-Control'] = 'private, no-store'
    return response


def _run_confirm(request, spec=CHAT_VIEW_SPEC):
    if spec.get('require_ack_checkbox') and request.POST.get('acknowledge_partial') != 'on':
        return settings_error(request, 'Confirm that you reviewed the impact and source/Keep notice.')
    try:
        with transaction.atomic():
            org = spec['policy_mod'].confirm(
                org_id=request.org.pk, actor=request.user,
                impact_id=request.POST.get('impact_id'),
                expected_version=int(request.POST.get('retention_version', '-1')),
                acknowledge_partial=request.POST.get('acknowledge_partial') == 'on',
            )
            spec['audit_fn'](request, org, event='scheduled', pending=getattr(org, spec['pending_field']))
    except (ValidationError, ValueError, spec['impact_model'].DoesNotExist):
        return settings_error(request, 'This estimate is unavailable or stale. Prepare a new estimate.')
    except DatabaseError:
        return _unconfirmed(request, spec)
    return settings_success(request, spec['scheduled_message'], **_saved_policy(org, spec))


def _run_cancel(request, spec=CHAT_VIEW_SPEC):
    try:
        with transaction.atomic():
            org = spec['policy_mod'].cancel(
                org_id=request.org.pk, actor=request.user,
                expected_version=int(request.POST.get('retention_version', '-1')),
            )
            spec['audit_fn'](request, org, event='canceled')
    except (ValueError, ValidationError):
        return settings_error(request, 'The policy changed. Review the current policy.')
    except DatabaseError:
        return _unconfirmed(request, spec)
    return settings_success(request, spec['canceled_message'], **_saved_policy(org, spec))


@require_POST
@require_org_role(roles.ORG_ADMIN)
def change(request, org_slug):
    return _run_change(request, org_slug)


@require_GET
@require_org_role(roles.ORG_ADMIN)
def status(request, org_slug, impact_id):  # noqa: ARG001
    return _run_status(request, impact_id)


@require_POST
@require_org_role(roles.ORG_ADMIN)
def confirm(request, org_slug):  # noqa: ARG001
    return _run_confirm(request)


@require_POST
@require_org_role(roles.ORG_ADMIN)
def cancel(request, org_slug):  # noqa: ARG001
    return _run_cancel(request)
