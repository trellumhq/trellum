"""Inactivity policy transitions; preparation and confirmation never erase data."""
from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.core.request_access import request_org_access
from .models import Organization


def _chat_lock(org_id):  # noqa: ARG001
    from apps.assistant.retention import _limits, _try_scope
    _limits()
    if not _try_scope():
        raise ValidationError('Chat maintenance is busy. The policy was not changed.')


def _chat_impact():
    from apps.assistant.models import RetentionImpact
    return RetentionImpact


def _chat_high(org, new):  # noqa: ARG001
    from apps.assistant.models import AssistantSession
    return {'high': AssistantSession.objects.order_by('-pk').values_list('pk', flat=True).first() or 0}


CHAT_SPEC = {
    'days_field': 'inactive_chat_days',
    'version_field': 'chat_retention_version',
    'pending_field': 'pending_chat_retention',
    'due_field': 'chat_retention_due_at',
    'setting_key': 'assistant_session_days',
    'label': 'inactivity',
    'title_label': 'Inactivity',
    'audit_action': 'assistant.config.update',
    'audit_section': 'inactivity',
    'ack_message': 'Acknowledge that additional eligible chats may be affected by this policy.',
    'impact_model': _chat_impact,
    'lock_fn': _chat_lock,
    'resolve_days': lambda days, operator: operator if days is None else days,
    'extra_impact_kwargs': _chat_high,
}


def validate_days(value, *, nullable=False, spec=CHAT_SPEC):
    if nullable and value is None:
        return None
    if type(value) is not int or not 0 <= value <= 36500:
        raise ValidationError(f"{spec['title_label']} days must be an integer from 0 to 36500, or inherit.")
    return value


def operator_days(spec=CHAT_SPEC):
    from django.conf import settings
    try:
        return validate_days(settings.RETENTION[spec['setting_key']], spec=spec)
    except (KeyError, TypeError):
        raise ValidationError(f"The operator {spec['label']} policy is invalid.") from None


def effective_days(org, spec=CHAT_SPEC):
    operator = operator_days(spec)  # Invalid operator context always fails closed.
    value = validate_days(getattr(org, spec['days_field']), nullable=True, spec=spec)
    return spec['resolve_days'](value, operator)


def version(org, spec=CHAT_SPEC):
    value = getattr(org, spec['version_field'])
    if value is None:
        return 0
    if type(value) is not int or value < 0:
        raise ValidationError(f"Invalid {spec['label']} policy version.")
    return value


def _admin(org, actor):
    current = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    if current is None or not request_org_access(SimpleNamespace(user=current), org).is_org_admin:
        raise PermissionDenied


def _binding(org, impact, spec=CHAT_SPEC):
    try:
        ok = (version(org, spec) == impact.policy_version and operator_days(spec) == impact.operator_days
              and effective_days(org, spec) == impact.old_days)
        extra = spec.get('extra_binding')
        return ok and (extra(org, impact) if extra else True)
    except ValidationError:
        return False


def current_preparation(org, actor, spec=CHAT_SPEC):
    """Return only the caller's latest usable preparation, without private content."""
    _admin(org, actor)
    try:
        current_version, operator, old = version(org, spec), operator_days(spec), effective_days(org, spec)
    except ValidationError:
        return None
    return (spec['impact_model']().objects.filter(
        org=org, actor=actor, policy_version=current_version, operator_days=operator,
        old_days=old, state__in=['accepted', 'running', 'ready'], expires_at__gt=timezone.now(),
    ).order_by('-created_at', '-pk').values_list('pk', flat=True).first())


def _advance(org, spec=CHAT_SPEC):
    pending = getattr(org, spec['pending_field'])
    if isinstance(pending, dict) and pending.get('impact'):
        try:
            spec['impact_model']().objects.filter(pk=pending['impact'], org=org, state='scheduled').update(state='canceled')
        except (ValidationError, ValueError, TypeError):
            pass
    setattr(org, spec['version_field'], version(org, spec) + 1)
    setattr(org, spec['pending_field'], None)
    setattr(org, spec['due_field'], None)
    org.save(update_fields=[spec['days_field'], spec['version_field'], spec['pending_field'], spec['due_field']])


def _audit_transition(org, event, spec=CHAT_SPEC, **metadata):
    from apps.core.audit import audit_system
    if audit_system(spec['audit_action'], org=org, section=spec['audit_section'], event=event, **metadata) is None:
        raise DatabaseError(f"{spec['title_label']} policy audit was not recorded.")


@transaction.atomic
def propose(*, org_id, actor, days, expected_version, spec=CHAT_SPEC):
    spec['lock_fn'](org_id)
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    validate_days(days, nullable=True, spec=spec)
    old, operator = effective_days(org, spec), operator_days(spec)
    if spec.get('check_ceiling') and operator and days and days > operator:
        raise ValidationError('Enter the operator ceiling or fewer days.')
    if type(expected_version) is not int or version(org, spec) != expected_version:
        raise ValidationError(f"{spec['title_label']} policy changed. Review the current policy.")
    new = spec['resolve_days'](days, operator)
    if spec.get('before_propose'):
        old = spec['before_propose'](org, days, old, new)
    # Zero is infinite protection, not the shortest window.
    reduction = spec['is_reduction'](org, old, new) if spec.get('is_reduction') else bool(new and (not old or new < old))
    if not reduction:
        setattr(org, spec['days_field'], days)
        _advance(org, spec)
        if spec.get('on_direct_save'):
            spec['on_direct_save'](org)
        return org, None
    now = timezone.now()
    Impact = spec['impact_model']()
    if Impact.objects.filter(org=org, policy_version=version(org, spec),
            operator_days=operator, old_days=old, state__in=['accepted', 'running'], expires_at__gt=now).exists():
        raise ValidationError('An impact estimate is already being prepared.')
    if Impact.objects.filter(org=org, expires_at__gt=now).count() >= 8:
        raise ValidationError('Too many recent estimates. Wait for an earlier estimate to expire before starting another.')
    extra = spec['extra_impact_kwargs'](org, new) if spec.get('extra_impact_kwargs') else {}
    return org, Impact.objects.create(
        org=org, actor=actor, proposed_days=days, policy_version=version(org, spec), old_days=old,
        operator_days=operator, created_at=now, expires_at=now + timedelta(hours=24),
        effective_at=now + timedelta(days=8), cutoff=now - timedelta(days=new), **extra,
    )


@transaction.atomic
def confirm(*, org_id, actor, impact_id, expected_version, acknowledge_partial=False, spec=CHAT_SPEC):
    spec['lock_fn'](org_id)
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    Impact = spec['impact_model']()
    impact = Impact.objects.select_for_update().get(pk=impact_id, org=org, actor=actor)
    now = timezone.now()
    if (impact.state != 'ready' or impact.expires_at <= now or not _binding(org, impact, spec)
            or type(expected_version) is not int or expected_version != version(org, spec)
            or impact.effective_at < now + timedelta(days=7)):
        raise ValidationError('This preparation expired or its policy context changed. Prepare a new estimate.')
    if (spec.get('require_ack') or impact.partial) and not acknowledge_partial:
        raise ValidationError(spec['ack_message'])
    if getattr(org, spec['pending_field']):
        _advance(org, spec)
    else:
        setattr(org, spec['version_field'], version(org, spec) + 1)
    setattr(org, spec['pending_field'], {
        'impact': str(impact.pk), 'version': version(org, spec),
        'days': impact.proposed_days, 'operator': impact.operator_days, 'old': impact.old_days,
        'effective_at': impact.effective_at.isoformat(), 'actor': actor.pk,
    })
    setattr(org, spec['due_field'], impact.effective_at)
    org.save(update_fields=[spec['version_field'], spec['pending_field'], spec['due_field']])
    impact.state = 'scheduled'
    impact.save(update_fields=['state'])
    return org


@transaction.atomic
def cancel(*, org_id, actor, expected_version, spec=CHAT_SPEC):
    spec['lock_fn'](org_id)
    org = Organization.objects.select_for_update().get(pk=org_id)
    _admin(org, actor)
    if type(expected_version) is not int or expected_version != version(org, spec):
        raise ValidationError(f"{spec['title_label']} policy changed. Review the current policy.")
    _advance(org, spec)
    return org


@transaction.atomic
def activate(org_id, spec=CHAT_SPEC):
    """A bounded coordinator call promotes one due policy, never runs a sweep."""
    if spec.get('cleanup_gated'):
        from django.conf import settings
        if not settings.CLEANUP_ENABLED:
            return False
    Impact = spec['impact_model']()
    spec['lock_fn'](org_id)
    org = Organization.objects.select_for_update(skip_locked=True).filter(pk=org_id).first()
    pending = getattr(org, spec['pending_field'], None) if org else None
    if not org or not pending:
        return False
    cancellation_reason = 'invalid_pending_policy'
    try:
        if set(pending) != {'impact', 'version', 'days', 'operator', 'old', 'effective_at', 'actor'}:
            raise ValueError
        effective = timezone.datetime.fromisoformat(pending['effective_at'])
        if timezone.is_naive(effective):
            raise ValueError
        impact = Impact.objects.get(pk=pending['impact'], org=org, state='scheduled')
        cancellation_reason = 'administrator_unavailable'
        actor = get_user_model().objects.get(pk=pending['actor'], is_active=True)
        _admin(org, actor)
        cancellation_reason = 'policy_context_changed'
        extra = spec.get('extra_binding')
        if (pending['version'] != version(org, spec) or pending['operator'] != operator_days(spec)
                or pending['old'] != effective_days(org, spec) or pending['days'] != impact.proposed_days
                or effective != impact.effective_at or pending['actor'] != impact.actor_id
                or (extra and not extra(org, impact))
                or pending['old'] != impact.old_days or pending['operator'] != impact.operator_days
                or version(org, spec) != impact.policy_version + 1
                or impact.effective_at < impact.created_at + timedelta(days=7)):
            raise ValueError
        validate_days(pending['days'], nullable=True, spec=spec)
    except (ValueError, TypeError, KeyError, ValidationError, PermissionDenied,
            Impact.DoesNotExist, get_user_model().DoesNotExist):
        _advance(org, spec)  # Conservative cancellation when context cannot be verified.
        _audit_transition(org, 'canceled', spec, reason=cancellation_reason)
        return False
    if effective > timezone.now():
        return False
    setattr(org, spec['days_field'], pending['days'])
    _advance(org, spec)
    if spec.get('on_activate'):
        spec['on_activate'](org)
    _audit_transition(org, 'activated', spec, days=getattr(org, spec['days_field']))
    impact.state = 'activated'
    impact.save(update_fields=['state'])
    return True
