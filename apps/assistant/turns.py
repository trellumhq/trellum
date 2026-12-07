"""Conditional conversation writes under an expiring, one-use generation."""
from datetime import timedelta
import uuid

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import AssistantSession

STALE = "This conversation turn expired or was replaced. Its writes cannot be replayed."


class StaleTurnError(PermissionDenied):
    """Turn claim was cancelled, expired, or superseded."""


def identity(session):
    return {name: getattr(session, name) for name in (
        'pk', 'purpose', 'scope', 'report_id', 'user_id', 'org_id', 'studio_id')}


@transaction.atomic
def claim(session, seconds):
    from .work import lock_scope
    lock_scope()
    if session.proposals.filter(status="approved").exists():
        return False
    now, token = timezone.now(), uuid.uuid4()
    changed = AssistantSession.objects.filter(**identity(session)).filter(
        Q(in_flight_until__isnull=True) | Q(in_flight_until__lt=now)
    ).update(turn_token=token, in_flight_until=now + timedelta(seconds=seconds), updated_at=now)
    if not changed:
        return False
    session.refresh_from_db(fields=["state", "title", "turn_token", "in_flight_until", "authoring_context"])
    session._turn_token = token
    from . import storage
    recovered = storage.reconcile(session)
    storage.release(session, provider=True)
    if not recovered and not (session.state.get('_private_run_pending') or session.state.get('_source_pending')):
        storage.reserve(session, key='claim:' + str(token), binding=['claim'],
            ordinary=storage.FRAME_BYTES + 131072)
    return True


def owned(session):
    token = getattr(session, "_turn_token", None)
    return AssistantSession.objects.filter(**identity(session), turn_token=token,
        in_flight_until__gt=timezone.now()) if token else AssistantSession.objects.none()


def check(session):
    if not owned(session).exists():
        raise StaleTurnError(STALE)


def boundary(toolbox):
    session = getattr(toolbox, "session", None)
    if session is not None and getattr(session, "_turn_token", None):
        check(session)


@transaction.atomic
def checkpoint(session, *, release=False, source_id=None, provider_identity=None):
    from .work import lock_scope
    lock_scope()
    # A delayed request finally must never overwrite a committed private-run
    # acknowledgement. Admission owns the durable batch once it is accepted.
    durable = AssistantSession.objects.select_for_update().filter(pk=session.pk).values_list('state', flat=True).first() or {}
    pending = durable.get('_private_run_pending')
    if pending:
        from .private_run_models import PrivateRunContinuation
        if PrivateRunContinuation.objects.filter(run_id=pending['id'], consumed=False).exists():
            session.state.clear()
            session.state.update(durable)
    if not owned(session).exists():
        raise StaleTurnError(STALE)
    from . import storage
    if source_id and (durable.get("_source_pending") or {}).get("id") != source_id:
        from .source_continuations import arm
        arm(session, source_id, provider_identity)
    storage.write(session, title=session.title, release=release, recovery=True)
    storage.release(session, provider=True)


@transaction.atomic
def cancel(session):
    """Release an in-flight streaming turn owned by this session's user.

    Fences any still-running server turn immediately (its token no longer
    matches ``owned(session)`` so it cannot write or checkpoint), while
    leaving approved proposals and admitted source reads untouched.
    """
    from .work import lock_scope
    lock_scope()
    if session.proposals.filter(status="approved").exists():
        return False
    from .source_continuations import stop
    if stop(session):
        from . import storage
        storage.close_unadmitted_tools(session, submit_only=False)
        return True
    changed = AssistantSession.objects.filter(**identity(session)).filter(
        in_flight_until__isnull=False
    ).update(in_flight_until=None, turn_token=None, updated_at=timezone.now())
    if changed:
        session.refresh_from_db(fields=["state", "title", "turn_token", "in_flight_until", "authoring_context"])
        from . import storage
        storage.close_unadmitted_tools(session, submit_only=False)
        storage.release(session, provider=True)
    return bool(changed)


@transaction.atomic
def release(session):
    # No expiry condition: an expired owner may release its own claim, but
    # can never clear a replacement's token or save expired transcript state.
    token = getattr(session, "_turn_token", None)
    if not token:
        return
    from .work import lock_scope
    lock_scope()
    changed = AssistantSession.objects.filter(pk=session.pk, turn_token=token).update(
        in_flight_until=None, turn_token=None)
    if changed:
        from . import storage
        storage.release(session, provider=True)
