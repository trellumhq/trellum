"""One-use runner handoff for a checkpointed workspace source read."""
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.request_access import actor_studio_access

from . import source_queries, storage, turns, work
from .models import AssistantSession, SourceQuery

CANCELLED = "The source reply was stopped."
EXPIRED = "The source reply expired before it could continue."
UNCONFIRMED = "The explanation outcome is unconfirmed. It cannot be safely repeated."
UNAVAILABLE = "The source reply could not continue. Check your access and AI settings."


def reply_failure(code, provider_kind):
    """Only fixed messages may outlive the worker, even for an administrator."""
    if code == "provider":
        cause = {
            "connection": "The connection to the model failed after the data source step.",
            "protocol": "The model returned an incomplete or invalid reply after the data source step.",
            "tool_arguments": "The model omitted required information after the data source step.",
            "authentication": "The model provider rejected the connection credentials.",
            "quota": "The model provider reported an account usage limit.",
            "rate_limit": "The model provider limited requests after the data source step.",
            "unsupported": "The model provider could not accept the follow-up request.",
        }.get(provider_kind)
    else:
        cause = {
            "cut_off": "The model reply was cut off after the data source step.",
            "deadline": "The time limit expired after the data source step.",
            "turn_limit": "The assistant reached its step limit after the data source step.",
            "metering": "The model provider did not report the usage required for this request.",
        }.get(code)
    return f"{cause} {UNCONFIRMED}" if cause else UNCONFIRMED


def interrupted_query_id(session, *, actor, studio, in_flight):
    """Identify the completed SQL evidence to open after a cut-off explanation."""
    state = session.state
    if (session.purpose != "workspace" or in_flight
            or state.get("_source_continuation_error") != reply_failure("cut_off", None)
            or any(state.get(key) for key in ("_source_pending", "_source_continuing", "_continuation_error",
                                              "_private_run_pending", "_private_run_continuing"))):
        return None
    transcript = session.transcript
    start = state.get("_turn_start")
    if type(start) is not int or not max(0, len(transcript) - 200) <= start < len(transcript) - 1:
        return None
    turn = transcript[start:]
    if turn[0].get("role") != "user" or turn[0].get("_internal"):
        return None
    entry = turn[-1]
    if entry.get("_internal"):
        return None
    from . import answer_review, context_refs, source_presentation, source_tools
    ref = source_presentation.complete_reference(entry)
    if not ref or len(entry["provenance"]["columns"]) > 50:  # Existing chat evidence display limit.
        return None
    query_id = ref["context"]["query_id"]
    for previous in turn[1:-1]:
        if previous.get("role") == "user" and not previous.get("_internal"):
            return None
        if previous.get("role") == "tool" and (
                previous.get("tool_use_id") == ref["tool_result_id"]
                or (previous.get("provenance") or {}).get("query_id") == query_id):
            return None

    ctx = dict(actor=actor, studio=studio, session=session)
    try:
        context_refs.resolve(state.get("_turn_context_refs", []), **ctx)
        job = source_queries._authorized_job(query_id, **ctx)
        if job.kind != SourceQuery.QUERY or not job.finished_at or job.chat_resume_at is not None:
            return None
        payload = source_queries.public_result(job, observe=True, **ctx)
    except (PermissionDenied, ValueError):
        return None
    if payload["state"] != SourceQuery.SUCCEEDED or payload["cancel_requested"]:
        return None
    evidence = source_tools.evidence(job, payload)
    if evidence and answer_review.digest(evidence) == ref["evidence_hash"]:
        return str(job.pk)
    return None


def arm(session, query_id, provider_identity):
    """Called under the same lock and transaction as the pause checkpoint."""
    pending = session.state.get("_source_pending") or {}
    if pending.get("id") != query_id:
        return
    if SourceQuery.objects.filter(pk=query_id, session=session, user_id=session.user_id,
            studio_id=session.studio_id, org_id=session.org_id).update(chat_resume_at=timezone.now()):
        pending["server_owned"] = True
        session.state["_source_provider_identity"] = provider_identity
        session.state.pop("_source_continuing", None)


@transaction.atomic
def consume(session, *, actor, studio, query_id, provider_identity, runtime="trellum"):
    """Commit consumption under the generation claim before contacting a provider."""
    from .source_tools import resume

    work.lock_scope()
    turns.check(session)
    pending = session.state.get("_source_pending") or {}
    if not pending.get("server_owned"):
        # Older client-owned reads predate runtime selection and used Trellum.
        original = session.state.get("_source_provider_identity")
        if (original is None and runtime != "trellum") or (original is not None and original != provider_identity):
            raise PermissionDenied
        ready = resume(session, actor=actor, studio=studio, query_id=query_id)
        if ready:
            session.state.pop("_source_provider_identity", None)
        return ready
    job = SourceQuery.objects.only("kind", "state", "message", "finished_at", "cancel_requested", "chat_resume_at").get(
        pk=query_id, session=session, user=actor, studio=studio, org_id=studio.org_id,
    )
    if not job.chat_resume_at or session.state.get("_source_provider_identity") != provider_identity:
        raise PermissionDenied
    if job.state in SourceQuery.ACTIVE_STATES:
        return False
    if job.cancel_requested or job.state == SourceQuery.CANCELLED:
        raise Discard(CANCELLED)
    if job.state == SourceQuery.UNCONFIRMED and job.kind != SourceQuery.DESCRIBE:
        raise Discard(job.message or source_queries.MSG_UNCONFIRMED)
    if not job.finished_at or job.finished_at <= timezone.now() - source_queries.ACCEPTED_TTL:
        raise Discard(EXPIRED)
    if not resume(session, actor=actor, studio=studio, query_id=query_id):
        return False
    session.state.pop("_source_provider_identity", None)
    session.state["_source_continuing"] = str(query_id)
    SourceQuery.objects.filter(pk=query_id).update(chat_resume_at=None)
    turns.checkpoint(session)
    return True


class Discard(ValueError):
    """A queued result cannot enter the provider conversation."""


@transaction.atomic
def stop(session, *, query_id=None, message=CANCELLED, queued_at=None):
    """Close exactly the indicated waiting reply, or fence its active generation."""
    work.lock_scope()
    row = AssistantSession.objects.filter(**turns.identity(session)).first()
    if row is None:
        return False
    pending = row.state.get("_source_pending") or {}
    waiting = pending.get("id") if pending.get("server_owned") else None
    continuing = row.state.get("_source_continuing")
    if queued_at is not None:
        if row.in_flight_until and row.in_flight_until > timezone.now():
            return False
        mark = SourceQuery.objects.filter(pk=query_id, session=row, chat_resume_at=queued_at)
        if str(query_id) not in (pending.get("id"), continuing):
            # Older web processes can consume the pending read without retiring its queue mark.
            return bool(mark.update(chat_resume_at=None))
        if waiting != str(query_id) or continuing == str(query_id) or not mark.exists():
            return False
    target = waiting or continuing
    if not target or (query_id is not None and target != str(query_id)):
        return False
    if waiting:
        for entry in reversed(row.transcript):
            if entry.get("role") == "tool" and entry.get("tool_use_id") == pending["tool_use_id"]:
                entry.update(result=message, is_error=True)
                entry.pop("provenance", None)
                break
        row.state.pop("_source_pending")
        row.state.pop("_source_provider_identity", None)
        SourceQuery.objects.filter(pk=target, session=row, chat_resume_at__isnull=False).update(chat_resume_at=None)
    row.state.pop("_source_continuing", None)
    row.state["_source_continuation_error"] = message
    storage.write(row, release=True, recovery=True)
    storage.release(row, provider=True)
    return True


def process_next(*, pools=None):
    """Run at most one ready handoff. The turn claim is the provider lease."""
    from .chat_turn import TurnRefused, prepare_turn

    now = timezone.now()
    rows = SourceQuery.objects.filter(
        chat_resume_at__isnull=False, session__purpose="workspace",
    ).exclude(state__in=SourceQuery.ACTIVE_STATES).filter(
        Q(session__in_flight_until__isnull=True) | Q(session__in_flight_until__lte=now),
    )
    if pools:
        rows = rows.filter(studio__pool__in=pools)
    candidate = rows.order_by("chat_resume_at", "pk").values_list("pk", "session_id", "chat_resume_at").first()
    if candidate is None:
        return False
    query_id, session_id, queued_at = candidate
    session = AssistantSession.objects.select_related("studio__org", "user", "report").filter(pk=session_id).first()
    if session is None:
        return False
    if (session.state.get("_source_pending") or {}).get("id") != str(query_id):
        return stop(session, query_id=query_id, message=UNAVAILABLE, queued_at=queued_at)
    studio, actor = session.studio, session.user
    access = actor_studio_access(actor, studio)
    if not actor.is_active or not access.role or not access.full:
        return stop(session, query_id=query_id, message=UNAVAILABLE, queued_at=queued_at)
    try:
        events = prepare_turn(session, studio=studio, user=actor, role="org_admin" if access.is_org_admin else access.role,
                              is_admin=access.is_org_admin, resume_id=str(query_id),
                              request_id="source-resume:" + str(query_id))
    except TurnRefused as exc:
        if exc.payload.get("code") == "busy":
            return False
        if exc.payload.get("code") == "source_stopped":
            return True
        return stop(session, query_id=query_id, message=UNAVAILABLE, queued_at=queued_at)
    except storage.StorageError:
        return stop(session, query_id=query_id, message=UNAVAILABLE, queued_at=queued_at)
    for _ in events:
        pass
    return True
