"""Current-admin, CSRF-protected policy mutations and metadata observations."""
from functools import partial

from django.db import DatabaseError
from django.views.decorators.http import require_GET, require_POST

from apps.core import roles
from apps.core.audit import audit
from apps.core.permissions import require_org_role
from . import chat_retention_views as shared
from . import generated_retention as policy
from .forms import GeneratedRetentionForm
from .models import GeneratedRetentionImpact


def _audit_change(request, org, **metadata):
    if audit(request, 'org.retention_set', target=org, section='generated data', **metadata) is None:
        raise DatabaseError('Generated-data policy audit was not recorded.')


GENERATED_VIEW_SPEC = {
    'policy_mod': policy,
    'form_cls': GeneratedRetentionForm,
    'days_field': 'retention_built_days',
    'impact_model': GeneratedRetentionImpact,
    'pending_field': 'pending_generated_retention',
    'refresh_key': 'retention-built',
    'status_url_name': 'org-generated-retention-status',
    'saved_message': 'Generated-data policy saved.',
    'scheduled_message': 'Shorter retention scheduled. No data was deleted.',
    'canceled_message': 'Pending generated data change canceled.',
    'unconfirmed_page': 'Data retention',
    'audit_fn': _audit_change,
    'effective_days_fn': lambda job: policy.resolve(job.proposed_days, job.operator_days),
    'audit_on_prepare': True,
    'saved_on_prepare': True,
    'require_ack_checkbox': True,
}

observation = partial(shared.observation, spec=GENERATED_VIEW_SPEC)


@require_POST
@require_org_role(roles.ORG_ADMIN)
def change(request, org_slug):
    return shared._run_change(request, org_slug, GENERATED_VIEW_SPEC)


@require_GET
@require_org_role(roles.ORG_ADMIN)
def status(request, org_slug, impact_id):
    return shared._run_status(request, impact_id, GENERATED_VIEW_SPEC)


@require_POST
@require_org_role(roles.ORG_ADMIN)
def confirm(request, org_slug):
    return shared._run_confirm(request, GENERATED_VIEW_SPEC)


@require_POST
@require_org_role(roles.ORG_ADMIN)
def cancel(request, org_slug):
    return shared._run_cancel(request, GENERATED_VIEW_SPEC)
