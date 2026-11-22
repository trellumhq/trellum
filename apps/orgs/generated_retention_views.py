"""Current-admin, CSRF-protected policy mutations and metadata observations."""
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_POST, require_GET
from apps.core import roles
from apps.core.audit import audit
from apps.core.permissions import require_org_role
from apps.core.form_responses import settings_success, settings_error
from .models import GeneratedRetentionImpact
from . import generated_retention as policy
from .forms import GeneratedRetentionForm


def _audit_change(request, org, **metadata):
    if audit(request, 'org.retention_set', target=org, section='generated data', **metadata) is None:
        raise DatabaseError('Generated-data policy audit was not recorded.')


def _saved_policy(org):
    return {'policy_version': policy.version(org), 'retention_pending': bool(org.pending_generated_retention),
        'values': {'retention_version': policy.version(org)}, 'refresh': ['retention-built']}


def _unconfirmed(request):
    # A connection failure may occur during commit. Never retry the mutation.
    return settings_error(request, 'The policy save outcome is unconfirmed. Reopen Data retention to check the current policy before saving again.', status=503)


def observation(job):
    return {'id': str(job.pk), 'state': job.state, 'partial': job.partial,
        'examined': job.examined, 'summary': job.summary,
        'effective_at': job.effective_at.isoformat(), 'expires_at': job.expires_at.isoformat(),
        'proposed_days': job.proposed_days, 'effective_days': policy.resolve(job.proposed_days, job.operator_days),
        'old_days': job.old_days, 'operator_days': job.operator_days, 'retention_version': job.policy_version,
        'more_eligible_may_exist': job.partial, 'logical_bytes': None}


@require_POST
@require_org_role(roles.ORG_ADMIN)
def change(request, org_slug):
    form = GeneratedRetentionForm(request.POST)
    if not form.is_valid():
        return settings_error(request, form=form)
    try:
        with transaction.atomic():
            org, job = policy.propose(org_id=request.org.pk, actor=request.user,
                days=form.cleaned_data['retention_built_days'], expected_version=form.cleaned_data['retention_version'])
            _audit_change(request, org, event='prepared' if job else 'saved', days=org.retention_built_days)
    except ValidationError as exc:
        return settings_error(request, ' '.join(exc.messages))
    except DatabaseError:
        return _unconfirmed(request)
    if job:
        response = settings_success(request, 'Preparing a read-only impact estimate.',
            **_saved_policy(org), impact=observation(job), status_url=reverse('org-generated-retention-status', args=[org_slug, job.pk]))
        response.status_code = 202
        return response
    return settings_success(request, 'Generated-data policy saved.', **_saved_policy(org))


@require_GET
@require_org_role(roles.ORG_ADMIN)
def status(request, org_slug, impact_id):
    from django.shortcuts import get_object_or_404
    from django.utils import timezone
    policy._admin(request.org, request.user)
    job = get_object_or_404(GeneratedRetentionImpact, pk=impact_id, org=request.org, actor=request.user)
    data = observation(job)
    if job.expires_at <= timezone.now() and job.state not in ('scheduled', 'activated'):
        data['state'] = 'expired'
    elif not policy._binding(request.org, job) and job.state not in ('scheduled', 'activated'):
        data['state'] = 'stale'
    response = JsonResponse(data)
    response['Cache-Control'] = 'private, no-store'
    return response


@require_POST
@require_org_role(roles.ORG_ADMIN)
def confirm(request, org_slug):
    if request.POST.get('acknowledge_partial') != 'on':
        return settings_error(request, 'Confirm that you reviewed the impact and source/Keep notice.')
    try:
        with transaction.atomic():
            org = policy.confirm(org_id=request.org.pk, actor=request.user,
                impact_id=request.POST.get('impact_id'), expected_version=int(request.POST.get('retention_version', '-1')),
                acknowledge_partial=request.POST.get('acknowledge_partial') == 'on')
            _audit_change(request, org, event='scheduled', pending=org.pending_generated_retention)
    except (ValidationError, ValueError, GeneratedRetentionImpact.DoesNotExist):
        return settings_error(request, 'This estimate is unavailable or stale. Prepare a new estimate.')
    except DatabaseError:
        return _unconfirmed(request)
    return settings_success(request, 'Shorter retention scheduled. No data was deleted.',
        **_saved_policy(org))


@require_POST
@require_org_role(roles.ORG_ADMIN)
def cancel(request, org_slug):
    try:
        with transaction.atomic():
            org = policy.cancel(org_id=request.org.pk, actor=request.user,
                expected_version=int(request.POST.get('retention_version', '-1')))
            _audit_change(request, org, event='canceled')
    except (ValueError, ValidationError):
        return settings_error(request, 'The policy changed. Review the current policy.')
    except DatabaseError:
        return _unconfirmed(request)
    return settings_success(request, 'Pending generated data change canceled.',
        **_saved_policy(org))
