"""Generated-data policy transitions; preparation and confirmation never erase data."""
from functools import partial

from django.core.exceptions import ValidationError
from django.db import connection
from django.utils import timezone

from . import chat_retention as shared

POLICY_LOCK_NAMESPACE = 0x4752544E


def _lock_policy(org_id):
    from apps.assistant.retention import _limits, _try_scope
    _limits()
    if not _try_scope():
        raise ValidationError('Generated-data maintenance is busy. The policy was not changed.')
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_xact_lock(%s, %s)', [POLICY_LOCK_NAMESPACE, org_id])
        if not cursor.fetchone()[0]:
            raise ValidationError('Generated-data maintenance is busy. The policy was not changed.')


def resolve(chosen, operator):
    return min(chosen, operator) if chosen and operator else chosen or operator


def _impact_model():
    from .models import GeneratedRetentionImpact
    return GeneratedRetentionImpact


def _before_propose(org, days, old, new):
    # Preserve an existing legacy generation immediately when lengthening it.
    if not org.generated_retention_activation and old and new > old:
        org.retention_built_days = days
        shared._advance(org, GENERATED_SPEC)
        return effective_days(org)
    return old


def _record_activation(org):
    org.generated_retention_activation = dict(scope=1, revision=version(org),
        days=effective_days(org), operator=operator_days(), chosen=org.retention_built_days,
        effective_at=timezone.now().isoformat())
    org.save(update_fields=['generated_retention_activation'])


GENERATED_SPEC = {
    'days_field': 'retention_built_days',
    'version_field': 'generated_retention_version',
    'pending_field': 'pending_generated_retention',
    'due_field': 'generated_retention_due_at',
    'setting_key': 'built_data_days',
    'label': 'generated-data',
    'title_label': 'Generated-data',
    'audit_action': 'org.retention_set',
    'audit_section': 'generated-data',
    'ack_message': 'Acknowledge that additional eligible generated results may be affected by this policy.',
    'impact_model': _impact_model,
    'lock_fn': _lock_policy,
    'resolve_days': resolve,
    'require_ack': True,
    'check_ceiling': True,
    'before_propose': _before_propose,
    'is_reduction': lambda org, old, new: bool(
        new and (not org.generated_retention_activation or not old or new < old or not active_revision(org))
    ),
    'on_direct_save': lambda org: _record_activation(org) if org.generated_retention_activation else None,
    'extra_binding': lambda org, impact: (
        org.retention_built_days == impact.old_chosen
        and org.generated_retention_activation == impact.old_activation
    ),
    'extra_impact_kwargs': lambda org, new: {
        'old_activation': org.generated_retention_activation,
        'old_chosen': org.retention_built_days,
    },
    'on_activate': _record_activation,
    'cleanup_gated': True,
}

validate_days = partial(shared.validate_days, spec=GENERATED_SPEC)
operator_days = partial(shared.operator_days, spec=GENERATED_SPEC)
effective_days = partial(shared.effective_days, spec=GENERATED_SPEC)
version = partial(shared.version, spec=GENERATED_SPEC)
_admin = shared._admin
_binding = partial(shared._binding, spec=GENERATED_SPEC)
current_preparation = partial(shared.current_preparation, spec=GENERATED_SPEC)
_advance = partial(shared._advance, spec=GENERATED_SPEC)
propose = partial(shared.propose, spec=GENERATED_SPEC)
confirm = partial(shared.confirm, spec=GENERATED_SPEC)
cancel = partial(shared.cancel, spec=GENERATED_SPEC)
activate = partial(shared.activate, spec=GENERATED_SPEC)


def active_revision(org):
    """Explicit scope v1; changed operator/settings fail closed pending new consent."""
    value = org.generated_retention_activation
    if not isinstance(value, dict) or set(value) != {'scope', 'revision', 'days', 'operator', 'chosen', 'effective_at'}:
        return None
    try:
        at = timezone.datetime.fromisoformat(value['effective_at'])
        if (value['scope'] != 1 or type(value['revision']) is not int
                or value['revision'] < 1 or value['revision'] > version(org) or value['operator'] != operator_days()
                or value['chosen'] != org.retention_built_days
                or value['days'] != resolve(value['chosen'], value['operator'])
                or not timezone.is_aware(at) or at > timezone.now()):
            return None
        validate_days(value['days'])
    except (ValueError, TypeError, ValidationError):
        return None
    return value
