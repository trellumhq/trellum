"""Inactivity policy transitions; preparation and confirmation never erase data."""
from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.core.request_access import request_org_access
from .models import Organization


def validate_days(value, *, nullable=False):
    if nullable and value is None:
        return None
    if type(value) is not int or not 0 <= value <= 36500:
        raise ValidationError('Inactivity days must be an integer from 0 to 36500, or inherit.')
    return value


def operator_days():
    from django.conf import settings
    try:
        return validate_days(settings.RETENTION['assistant_session_days'])
    except (KeyError, TypeError):
        raise ValidationError('The operator inactivity policy is invalid.') from None


def effective_days(org):
    operator = operator_days()  # Invalid operator context always fails closed.
    value = validate_days(org.inactive_chat_days, nullable=True)
    return operator if value is None else value


def version(org):
    value = org.chat_retention_version
    if value is None:
        return 0
    if type(value) is not int or value < 0:
        raise ValidationError('Invalid inactivity policy version.')
    return value


def _admin(org, actor):
    current = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    request = SimpleNamespace(user=current)
    if current is None or not request_org_access(request, org).is_org_admin:
        raise PermissionDenied


def _binding(org, impact):
    try:
        return (version(org) == impact.policy_version and operator_days() == impact.operator_days
                and effective_days(org) == impact.old_days)
    except ValidationError:
        return False


def current_preparation(org, actor):
    """Return only the caller's latest usable preparation, without chat content."""
    from apps.assistant.models import RetentionImpact
    _admin(org, actor)
    try:
        current_version, operator, old = version(org), operator_days(), effective_days(org)
    except ValidationError:
        return None
    return (RetentionImpact.objects.filter(
        org=org, actor=actor, policy_version=current_version, operator_days=operator,
        old_days=old, state__in=['accepted', 'running', 'ready'], expires_at__gt=timezone.now(),
    ).order_by('-created_at', '-pk').values_list('pk', flat=True).first())


def _advance(org):
    from apps.assistant.models import RetentionImpact
    if isinstance(org.pending_chat_retention, dict) and org.pending_chat_retention.get('impact'):
        try:
            RetentionImpact.objects.filter(pk=org.pending_chat_retention['impact'], org=org, state='scheduled').update(state='canceled')
        except (ValidationError, ValueError, TypeError):
            pass
    org.chat_retention_version = version(org) + 1
    org.pending_chat_retention = None
    org.chat_retention_due_at = None
    org.save(update_fields=['inactive_chat_days', 'chat_retention_version', 'pending_chat_retention', 'chat_retention_due_at'])


@transaction.atomic
def propose(*, org_id, actor, days, expected_version):
    from apps.assistant.models import AssistantSession, RetentionImpact
    from apps.assistant.retention import _limits
    _limits()
    from apps.assistant.retention import _try_scope
    if not _try_scope():
        raise ValidationError('Chat maintenance is busy. The policy was not changed.')
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    validate_days(days, nullable=True)
    old, operator = effective_days(org), operator_days()
    if type(expected_version) is not int or version(org) != expected_version:
        raise ValidationError('Inactivity policy changed. Review the current policy.')
    new = operator if days is None else days
    # Zero is infinite protection, not the shortest window.
    reduction = bool(new and (not old or new < old))
    if not reduction:
        org.inactive_chat_days = days
        _advance(org)
        return org, None
    now = timezone.now()
    # Obsolete policy bindings must not block the next valid preparation.
    active = RetentionImpact.objects.filter(org=org, policy_version=version(org),
        operator_days=operator, old_days=old, state__in=['accepted', 'running'], expires_at__gt=now).exists()
    if active:
        raise ValidationError('An impact estimate is already being prepared.')
    if RetentionImpact.objects.filter(org=org, expires_at__gt=now).count() >= 8:
        raise ValidationError('Too many recent estimates. Wait for an earlier estimate to expire before starting another.')
    impact = RetentionImpact.objects.create(org=org, actor=actor, proposed_days=days,
        policy_version=version(org), old_days=old, operator_days=operator, created_at=now,
        expires_at=now + timedelta(hours=24), effective_at=now + timedelta(days=8),
        cutoff=now - timedelta(days=new),
        high=AssistantSession.objects.order_by('-pk').values_list('pk', flat=True).first() or 0)
    return org, impact


@transaction.atomic
def confirm(*, org_id, actor, impact_id, expected_version, acknowledge_partial=False):
    from apps.assistant.models import RetentionImpact
    from apps.assistant.retention import _limits
    _limits()
    from apps.assistant.retention import _try_scope
    if not _try_scope():
        raise ValidationError('Chat maintenance is busy. The policy was not changed.')
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    impact = RetentionImpact.objects.select_for_update().get(pk=impact_id, org=org, actor=actor)
    now = timezone.now()
    if (impact.state != 'ready' or impact.expires_at <= now or not _binding(org, impact)
            or expected_version != version(org) or impact.effective_at < now + timedelta(days=7)):
        raise ValidationError('This preparation expired or its policy context changed. Prepare a new estimate.')
    if impact.partial and not acknowledge_partial:
        raise ValidationError('Acknowledge that additional eligible chats may be affected by this policy.')
    # A newly confirmed proposal supersedes an older pending envelope, with
    # its metadata receipt canceled rather than left permanently scheduled.
    if org.pending_chat_retention:
        _advance(org)
    else:
        org.chat_retention_version = version(org) + 1
    org.pending_chat_retention = {'impact': str(impact.pk), 'version': version(org),
        'days': impact.proposed_days, 'operator': impact.operator_days, 'old': impact.old_days,
        'effective_at': impact.effective_at.isoformat(), 'actor': actor.pk}
    org.chat_retention_due_at = impact.effective_at
    org.save(update_fields=['chat_retention_version', 'pending_chat_retention', 'chat_retention_due_at'])
    impact.state = 'scheduled'
    impact.save(update_fields=['state'])
    return org


@transaction.atomic
def cancel(*, org_id, actor, expected_version):
    from apps.assistant.retention import _limits
    _limits()
    from apps.assistant.retention import _try_scope
    if not _try_scope():
        raise ValidationError('Chat maintenance is busy. The policy was not changed.')
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    if expected_version != version(org):
        raise ValidationError('Inactivity policy changed. Review the current policy.')
    _advance(org)
    return org


@transaction.atomic
def activate(org_id):
    """A bounded coordinator call promotes one due policy, never runs a sweep."""
    from apps.assistant.models import RetentionImpact
    from apps.assistant.retention import _limits
    _limits()
    from apps.assistant.retention import _try_scope
    if not _try_scope():
        raise ValidationError('Chat maintenance is busy. The policy was not changed.')
    org = Organization.objects.select_for_update(skip_locked=True).filter(pk=org_id).first()
    if not org or not org.pending_chat_retention:
        return False
    pending = org.pending_chat_retention
    cancellation_reason = 'invalid_pending_policy'
    try:
        if set(pending) != {'impact', 'version', 'days', 'operator', 'old', 'effective_at', 'actor'}:
            raise ValueError
        effective = timezone.datetime.fromisoformat(pending['effective_at'])
        if timezone.is_naive(effective):
            raise ValueError
        impact = RetentionImpact.objects.get(pk=pending['impact'], org=org, state='scheduled')
        cancellation_reason = 'administrator_unavailable'
        actor = get_user_model().objects.get(pk=pending['actor'], is_active=True)
        _admin(org, actor)
        cancellation_reason = 'policy_context_changed'
        if (pending['version'] != version(org) or pending['operator'] != operator_days()
                or pending['old'] != effective_days(org) or pending['days'] != impact.proposed_days
                or effective != impact.effective_at or pending['actor'] != impact.actor_id
                or pending['old'] != impact.old_days or pending['operator'] != impact.operator_days
                or version(org) != impact.policy_version + 1
                or impact.effective_at < impact.created_at + timedelta(days=7)):
            raise ValueError
        validate_days(pending['days'], nullable=True)
    except (ValueError, TypeError, KeyError, ValidationError, PermissionDenied,
            RetentionImpact.DoesNotExist, get_user_model().DoesNotExist):
        _advance(org)  # Conservative cancellation when context cannot be verified.
        _audit_transition(org, 'canceled', reason=cancellation_reason)
        return False
    if effective > timezone.now():
        return False
    org.inactive_chat_days = pending['days']
    _advance(org)
    _audit_transition(org, 'activated', days=org.inactive_chat_days)
    impact.state = 'activated'
    impact.save(update_fields=['state'])
    return True


def _audit_transition(org, event, **metadata):
    from apps.core.audit import audit_system
    if audit_system('assistant.config.update', org=org, section='inactivity', event=event, **metadata) is None:
        raise DatabaseError('Inactivity policy audit was not recorded.')
