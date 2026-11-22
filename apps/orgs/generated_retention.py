"""Generated-data policy transitions; preparation and confirmation never erase data."""
from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.core.request_access import request_org_access
from .models import Organization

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


def validate_days(value, *, nullable=False):
    if nullable and value is None:
        return None
    if type(value) is not int or not 0 <= value <= 36500:
        raise ValidationError('Generated-data days must be an integer from 0 to 36500, or inherit.')
    return value


def operator_days():
    from django.conf import settings
    try:
        return validate_days(settings.RETENTION['built_data_days'])
    except (KeyError, TypeError):
        raise ValidationError('The operator generated-data policy is invalid.') from None


def effective_days(org):
    operator = operator_days()  # Invalid operator context always fails closed.
    value = validate_days(org.retention_built_days, nullable=True)
    return resolve(value, operator)


def version(org):
    value = org.generated_retention_version
    if value is None:
        return 0
    if type(value) is not int or value < 0:
        raise ValidationError('Invalid generated-data policy version.')
    return value


def _admin(org, actor):
    current = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    request = SimpleNamespace(user=current)
    if current is None or not request_org_access(request, org).is_org_admin:
        raise PermissionDenied


def _binding(org, impact):
    try:
        return (version(org) == impact.policy_version and operator_days() == impact.operator_days
                and effective_days(org) == impact.old_days
                and org.retention_built_days == impact.old_chosen
                and org.generated_retention_activation == impact.old_activation)
    except ValidationError:
        return False


def current_preparation(org, actor):
    """Return only the caller's latest usable preparation, without private content."""
    from .models import GeneratedRetentionImpact
    _admin(org, actor)
    try:
        current_version, operator, old = version(org), operator_days(), effective_days(org)
    except ValidationError:
        return None
    return (GeneratedRetentionImpact.objects.filter(
        org=org, actor=actor, policy_version=current_version, operator_days=operator,
        old_days=old, state__in=['accepted', 'running', 'ready'], expires_at__gt=timezone.now(),
    ).order_by('-created_at', '-pk').values_list('pk', flat=True).first())


def _advance(org):
    from .models import GeneratedRetentionImpact
    if isinstance(org.pending_generated_retention, dict) and org.pending_generated_retention.get('impact'):
        try:
            GeneratedRetentionImpact.objects.filter(pk=org.pending_generated_retention['impact'], org=org, state='scheduled').update(state='canceled')
        except (ValidationError, ValueError, TypeError):
            pass
    org.generated_retention_version = version(org) + 1
    org.pending_generated_retention = None
    org.generated_retention_due_at = None
    org.save(update_fields=['retention_built_days', 'generated_retention_version', 'pending_generated_retention', 'generated_retention_due_at'])


@transaction.atomic
def propose(*, org_id, actor, days, expected_version):
    from .models import GeneratedRetentionImpact
    _lock_policy(org_id)
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    validate_days(days, nullable=True)
    old, operator = effective_days(org), operator_days()
    if operator and days and days > operator:
        raise ValidationError('Enter the operator ceiling or fewer days.')
    if type(expected_version) is not int or version(org) != expected_version:
        raise ValidationError('Generated-data policy changed. Review the current policy.')
    new = resolve(days, operator)
    # Preserve an existing legacy generation immediately when lengthening it.
    # Private coverage still needs its own estimate/notice; that preparation
    # binds the newly preserved legacy setting and revision.
    if not org.generated_retention_activation and old and new > old:
        org.retention_built_days = days
        _advance(org)
        old = effective_days(org)
    # Zero is infinite protection, not the shortest window.
    reduction = bool(new and (not org.generated_retention_activation or not old or new < old or not active_revision(org)))
    if not reduction:
        org.retention_built_days = days
        _advance(org)
        if org.generated_retention_activation:
            _record_activation(org)
        return org, None
    now = timezone.now()
    # Obsolete policy bindings must not block the next valid preparation.
    active = GeneratedRetentionImpact.objects.filter(org=org, policy_version=version(org),
        operator_days=operator, old_days=old, state__in=['accepted', 'running'], expires_at__gt=now).exists()
    if active:
        raise ValidationError('An impact estimate is already being prepared.')
    if GeneratedRetentionImpact.objects.filter(org=org, expires_at__gt=now).count() >= 8:
        raise ValidationError('Too many recent estimates. Wait for an earlier estimate to expire before starting another.')
    impact = GeneratedRetentionImpact.objects.create(org=org, actor=actor, proposed_days=days,
        policy_version=version(org), old_days=old, operator_days=operator, created_at=now,
        expires_at=now + timedelta(hours=24), effective_at=now + timedelta(days=8),
        cutoff=now - timedelta(days=new),
        old_activation=org.generated_retention_activation, old_chosen=org.retention_built_days)
    return org, impact


@transaction.atomic
def confirm(*, org_id, actor, impact_id, expected_version, acknowledge_partial=False):
    from .models import GeneratedRetentionImpact
    _lock_policy(org_id)
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    impact = GeneratedRetentionImpact.objects.select_for_update().get(pk=impact_id, org=org, actor=actor)
    now = timezone.now()
    if (impact.state != 'ready' or impact.expires_at <= now or not _binding(org, impact)
            or type(expected_version) is not int or expected_version != version(org) or impact.effective_at < now + timedelta(days=7)):
        raise ValidationError('This preparation expired or its policy context changed. Prepare a new estimate.')
    if not acknowledge_partial:
        raise ValidationError('Acknowledge that additional eligible generated results may be affected by this policy.')
    # A newly confirmed proposal supersedes an older pending envelope, with
    # its metadata receipt canceled rather than left permanently scheduled.
    if org.pending_generated_retention:
        _advance(org)
    else:
        org.generated_retention_version = version(org) + 1
    org.pending_generated_retention = {'impact': str(impact.pk), 'version': version(org),
        'days': impact.proposed_days, 'operator': impact.operator_days, 'old': impact.old_days,
        'effective_at': impact.effective_at.isoformat(), 'actor': actor.pk}
    org.generated_retention_due_at = impact.effective_at
    org.save(update_fields=['generated_retention_version', 'pending_generated_retention', 'generated_retention_due_at'])
    impact.state = 'scheduled'
    impact.save(update_fields=['state'])
    return org


@transaction.atomic
def cancel(*, org_id, actor, expected_version):
    _lock_policy(org_id)
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    if type(expected_version) is not int or expected_version != version(org):
        raise ValidationError('Generated-data policy changed. Review the current policy.')
    _advance(org)
    return org


@transaction.atomic
def activate(org_id):
    """A bounded coordinator call promotes one due policy, never runs a sweep."""
    from django.conf import settings
    if not settings.CLEANUP_ENABLED:
        return False
    from .models import GeneratedRetentionImpact
    _lock_policy(org_id)
    org = Organization.objects.select_for_update(skip_locked=True).filter(pk=org_id).first()
    if not org or not org.pending_generated_retention:
        return False
    pending = org.pending_generated_retention
    cancellation_reason = 'invalid_pending_policy'
    try:
        if set(pending) != {'impact', 'version', 'days', 'operator', 'old', 'effective_at', 'actor'}:
            raise ValueError
        effective = timezone.datetime.fromisoformat(pending['effective_at'])
        if timezone.is_naive(effective):
            raise ValueError
        impact = GeneratedRetentionImpact.objects.get(pk=pending['impact'], org=org, state='scheduled')
        cancellation_reason = 'administrator_unavailable'
        actor = get_user_model().objects.get(pk=pending['actor'], is_active=True)
        _admin(org, actor)
        cancellation_reason = 'policy_context_changed'
        if (pending['version'] != version(org) or pending['operator'] != operator_days()
                or pending['old'] != effective_days(org) or pending['days'] != impact.proposed_days
                or effective != impact.effective_at or pending['actor'] != impact.actor_id
                or org.retention_built_days != impact.old_chosen
                or org.generated_retention_activation != impact.old_activation
                or pending['old'] != impact.old_days or pending['operator'] != impact.operator_days
                or version(org) != impact.policy_version + 1
                or impact.effective_at < impact.created_at + timedelta(days=7)):
            raise ValueError
        validate_days(pending['days'], nullable=True)
    except (ValueError, TypeError, KeyError, ValidationError, PermissionDenied,
            GeneratedRetentionImpact.DoesNotExist, get_user_model().DoesNotExist):
        _advance(org)  # Conservative cancellation when context cannot be verified.
        _audit_transition(org, 'canceled', reason=cancellation_reason)
        return False
    if effective > timezone.now():
        return False
    org.retention_built_days = pending['days']
    _advance(org)
    _record_activation(org)
    _audit_transition(org, 'activated', days=org.retention_built_days)
    impact.state = 'activated'
    impact.save(update_fields=['state'])
    return True


def _audit_transition(org, event, **metadata):
    from apps.core.audit import audit_system
    if audit_system('org.retention_set', org=org, section='generated-data', event=event, **metadata) is None:
        raise DatabaseError('Generated-data policy audit was not recorded.')


def resolve(chosen, operator):
    return min(chosen, operator) if chosen and operator else chosen or operator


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


def _record_activation(org):
    org.generated_retention_activation = dict(scope=1, revision=version(org),
        days=effective_days(org), operator=operator_days(), chosen=org.retention_built_days,
        effective_at=timezone.now().isoformat())
    org.save(update_fields=['generated_retention_activation'])
