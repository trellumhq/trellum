"""Shared assistant turn admission and event production."""
import json
import logging
import time
from datetime import datetime

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from . import budget as budget_mod, context_refs, llm, source_continuations, storage, turns
from .models import ProposedAction, infer_title
from .system_prompt import build_system_prompt
from .tools import AssistantToolbox

logger = logging.getLogger(__name__)


class TurnRefused(Exception):
    def __init__(self, payload, *, status, availability=False):
        super().__init__(payload["error"])
        self.payload = payload
        self.status = status
        self.availability = availability


def prepare_turn(session, *, studio, user, role, is_admin, message="", resume_id=None,
                 private_resume=None, context=None, page_context=None, reply_to=None,
                 request_id="", request_started=None, server_source=True):
    """Admit one turn and return its events under the session generation claim."""
    org = studio.org
    request_started = request_started if request_started is not None else time.monotonic()
    context = context or {}

    continuing = bool(resume_id or private_resume)
    active_ref = session.state.get('_turn_active_report_ref') if continuing else None
    try:
        supplied_refs = context_refs.validate(context.get('context_refs', []))
        if continuing and (supplied_refs or 'active_report' in context):
            raise TurnRefused({'error': 'Continuations cannot replace their context.'}, status=400)
        refs = session.state.get('_turn_context_refs', []) if continuing else supplied_refs
        if not continuing and 'active_report' in context:
            active, = context_refs.validate([context['active_report']])
            if active['kind'] != 'work' or 'revision' not in active:
                raise ValueError('The open report needs a versioned work reference.')
            active_ref = active['id']
            if active not in refs:
                refs = [*refs, active]
        resolved = context_refs.resolve(refs, studio=studio, actor=user, session=session)
        active_report = next((item for item in resolved if item['id'] == active_ref), None)
        if active_ref and (not active_report or active_report.get('output_kind') != 'report'):
            raise PermissionDenied
        # Missing client revisions mean "pin now", never "follow latest" at
        # later tool/delivery boundaries or a durable continuation.
        refs = [{key: item[key] for key in ('kind', 'id', 'revision')} for item in resolved]
    except ValueError as exc:
        raise TurnRefused({'error': str(exc)}, status=400)
    except PermissionDenied:
        if active_ref and not continuing:
            raise TurnRefused({'code': 'active_report_changed',
                'error': 'The open report or an attachment is unavailable or changed. Open the current report version and check your attachments.'},
                status=403)
        raise TurnRefused({'error': 'Conversation context is unavailable or changed.'}, status=403)
    if session.purpose != 'workspace' and continuing:
        raise TurnRefused({'error': 'Continue admitted private work from its workspace conversation.'}, status=403)
    if not message and not resume_id and not private_resume:
        raise TurnRefused({'error': "missing 'message'"}, status=400)
    if sum(bool(v) for v in (message, resume_id, private_resume)) != 1:
        raise TurnRefused({'error': 'Supply exactly one message or continuation identity.'}, status=400)
    if session.state.get('_private_run_continuing'):
        raise TurnRefused({'error': 'The provider continuation has an unconfirmed outcome; it cannot be replayed.',
            'code': 'continuation_unconfirmed'}, status=409)
    if session.state.get('_private_run_pending') and not private_resume:
        raise TurnRefused({'error': 'A private run continuation is outstanding.',
            'private_run_pending': session.state['_private_run_pending']}, status=409)
    from apps.assistant.source_tools import check_history
    try:
        check_history(session, actor=user, studio=studio)
    except PermissionDenied:
        raise TurnRefused({"error": "Source access changed. Start a new conversation with your current permissions."}, status=403)
    if session.state.get("_source_pending") and not resume_id:
        raise TurnRefused({"error": "A source read is still in progress.", "source_pending": session.state["_source_pending"]}, status=409)

    if resolved:
        # Labels and IDs are quoted data, never caller-authored evidence/instructions.
        page_context = (page_context or '') + '\nAttached context references (metadata only): ' + json.dumps(resolved)

    workspace = session.purpose == "workspace"
    ok, reason = llm.is_available(org, "workspace" if workspace else "chat")
    if not ok:
        raise TurnRefused({"error": reason}, status=503, availability=True)

    config = llm.LLMConfig.for_org(org)
    if config is None:  # raced with an admin disabling assistant
        raise TurnRefused({"error": "The AI assistant is disabled for this organization."}, status=503, availability=True)
    runtime = config.workspace_runtime if workspace else "trellum"
    allowed, reason = budget_mod.precheck(org, user, runtime=runtime)
    if not allowed:
        raise TurnRefused({"error": reason}, status=402)

    toolbox = AssistantToolbox(
        studio,
        share_report_source=config.share_report_source,
        actor=user,
        scope=session.scope,
        report=session.report,
        role=role, may_write=config.actions_enabled, session=session,
    )

    from . import table_reports
    if continuing:
        reply_to = next((e.get("reply_to") for e in reversed(session.transcript)
                         if e.get("role") == "user" and not e.get("_internal")), None)
    toolbox.reply_target = reply_to
    table_reports.pin_turn(toolbox, continuing=continuing)

    deadline_s = settings.ASSISTANT_TURN_DEADLINE_S
    deadline = time.monotonic() + deadline_s

    def remaining() -> float:
        return deadline - time.monotonic()

    def check_workspace_access():
        if workspace:
            authorize_dispatch()

    # One reply at a time per conversation. A conditional UPDATE is the
    # whole lock: it succeeds only when no other turn holds the row, and the
    # claim expires with the deadline so a dead worker cannot wedge it.
    from .authoring_access import remember
    try:
        claimed = turns.claim(session, deadline_s + 10)
    except storage.StorageError as exc:
        raise TurnRefused({'code': exc.code, 'error': str(exc)}, status=409)
    if not claimed:
        if session.proposals.filter(status=ProposedAction.APPROVED).exists():
            raise TurnRefused(
                {"error": "An approved action on this conversation has an unconfirmed outcome. Start a new conversation.",
                 "code": "action_unconfirmed"},
                status=409,
            )
        raise TurnRefused(
            {"error": "A reply is still streaming in another tab.", "code": "busy"}, status=409
        )
    pending = session.state.get("_source_pending") or {}
    if resume_id and pending.get("id") != str(resume_id):
        turns.release(session)
        raise TurnRefused({"error": "This source reply already moved on.", "code": "source_moved"}, status=409)
    if session.state.get("_source_continuing") and not session.state.get("_private_run_pending"):
        turns.release(session)
        raise TurnRefused({"error": source_continuations.UNCONFIRMED, "code": "continuation_unconfirmed"}, status=409)
    if not continuing:
        session.state.pop("_source_continuation_error", None)
        session.state['_turn_context_refs'] = refs
        if active_ref:
            session.state['_turn_active_report_ref'] = active_ref
        else:
            session.state.pop('_turn_active_report_ref', None)
    toolbox.context_refs = refs
    if len(resolved) == 1 and resolved[0]["kind"] == "source":
        toolbox.attached_source_id = resolved[0]["source_id"]
    dispatch_identity = llm._connection_identity(config, runtime=runtime)
    provider_identity = dispatch_identity if resume_id or (
        server_source and session.purpose == "workspace"
    ) else None

    def authorize_dispatch():
        if toolbox._access_error(force=True):
            raise PermissionDenied("Conversation access changed.")
        current = llm.LLMConfig.for_org(org)
        if (current is None or (workspace and current.workspace_runtime != runtime)
                or llm._connection_identity(current, runtime=runtime) != dispatch_identity):
            raise PermissionDenied("AI settings changed.")
        if runtime == "opencode" and not llm.opencode_ready(current)[0]:
            raise PermissionDenied("OpenCode model verification changed.")

    def checkpoint(*, release=False):
        turns.checkpoint(session, release=release,
            source_id=getattr(toolbox, "source_pending", None) if server_source and session.purpose == "workspace" else None,
            provider_identity=provider_identity)

    toolbox.checkpoint = checkpoint
    try:
        # Attachments become durable authorization dependencies before disclosure.
        context_refs.remember(toolbox, refs)
        remember(toolbox)
        check_history(session, actor=user, studio=studio)
    except storage.StorageError:
        turns.release(session)
        raise
    except PermissionDenied:
        turns.release(session)
        raise TurnRefused({"error": "Source access changed. Start a new conversation."}, status=403)
    if session.state.get('_private_run_continuing'):
        turns.release(session)
        raise TurnRefused({'error': 'The provider continuation cannot be replayed.',
            'code': 'continuation_unconfirmed'}, status=409)
    if session.state.get('_private_run_pending') and not private_resume:
        turns.release(session)
        raise TurnRefused({'error': 'A private run continuation is outstanding.'}, status=409)
    if private_resume:
        from .private_runs import resume as resume_private
        try:
            if not resume_private(session, actor=user, studio=studio,
                    run_uuid=private_resume, provider_identity=dispatch_identity):
                raise TurnRefused({'error': 'The private run is still running.'}, status=409)
            message = None
            toolbox.private_resume = True
        except TurnRefused:
            turns.release(session)
            raise
        except Exception as exc:
            turns.release(session)
            raise TurnRefused({'error': 'This private run cannot resume this conversation.'},
                status=403 if isinstance(exc, PermissionDenied) else 400)
    if not resume_id and not private_resume:
        if session.state.get("_source_pending"):
            turns.release(session)
            raise TurnRefused({"error": "A source read is still in progress.", "source_pending": session.state["_source_pending"]}, status=409)
        session.state["_source_steps"] = 0
        session.state["_question_clock"] = timezone.now().isoformat()
        if not session.transcript:
            session.title = infer_title(message)
    resumed_evidence = None
    if resume_id:
        try:
            if not source_continuations.consume(session, actor=user, studio=studio, query_id=resume_id,
                                                provider_identity=provider_identity, runtime=runtime):
                raise TurnRefused({"error": "The source read is still running."}, status=409)
            toolbox.durable_source_resume = bool(pending.get("server_owned"))
            message = None
            resumed_evidence = next((e.get("provenance") for e in reversed(session.transcript)
                                     if e.get("role") == "tool" and (e.get("provenance") or {}).get("query_id") == str(resume_id)), None)
        except source_continuations.Discard as exc:
            source_continuations.stop(session, query_id=resume_id, message=str(exc))
            turns.release(session)
            raise TurnRefused({"error": str(exc), "code": "source_stopped"}, status=409) from None
        except TurnRefused:
            turns.release(session)
            raise
        except Exception as exc:
            turns.release(session)
            # Never expose UUID parsing, SQL, or driver exceptions.
            raise TurnRefused({"error": "This source read cannot resume this conversation."}, status=403 if isinstance(exc, PermissionDenied) else 400)

    from apps.assistant.insights import TurnRecorder

    trigger = "private_resume" if private_resume else ("source_resume" if resume_id else "message")
    recorder = TurnRecorder(
        org=org,
        studio=studio,
        user=user,
        session=session,
        purpose=session.purpose or "legacy",
        trigger=trigger,
        provider=config.provider,
        model=config.model,
        runtime=runtime,
        request_id=request_id,
    )

    def events():
        # turn_start goes out BEFORE the prompt is assembled. Building it walks
        # every built report in the studio to refresh the data catalog, and
        # doing that above this generator meant the browser waited on it with
        # an idle connection and no way to show that anything was happening.
        completed = False
        failure = source_continuations.UNCONFIRMED
        try:
            yield {"type": "turn_start", "session_id": session.pk, "model": config.model,
                   "workspace_runtime": runtime}
            turns.check(session)
            check_workspace_access()
            if private_resume:
                check_history(session, actor=user, studio=studio)
                result = getattr(session, '_private_result_delivery', None)
                if result:
                    yield {'type': 'private_result', **result}
            if resumed_evidence:
                check_history(session, actor=user, studio=studio)
                yield {"type": "source_evidence", "evidence": resumed_evidence}
            answer_text = []
            answer_bytes = 0
            question_clock = session.state.get("_question_clock")
            from .source_tools import workspace_route
            workspace_route(toolbox, message, resolved, active_report=active_report)
            system_blocks = build_system_prompt(toolbox, now=datetime.fromisoformat(question_clock) if question_clock else None)
            turns.check(session)
            next_turn_check = time.monotonic() + 1.0
            for event in llm.stream_turn(
                config,
                session.state,
                message,
                toolbox=toolbox,
                system_blocks=system_blocks,
                page_context=page_context,
                reply_to=reply_to,
                max_tokens=settings.ASSISTANT_MAX_OUTPUT_TOKENS,
                remaining=remaining,
                deadline_s=deadline_s,
                recorder=recorder,
                authorize_dispatch=authorize_dispatch,
            ):
                if event.get("type") == "usage" and event.get("cost_delta_usd") is not None:
                    budget_mod.record(org, user, event["cost_delta_usd"])
                # Draft text is buffered, and keepalives disclose no content.
                # Bound progress checks by time, while checking every delivery
                # or tool boundary immediately. Tools and saves also fence
                # independently against the persisted generation.
                now = time.monotonic()
                if event.get("type") not in ("text_delta", "keepalive") or now >= next_turn_check:
                    turns.check(session)
                    context_refs.resolve(refs, studio=studio, actor=user, session=session)
                    next_turn_check = now + 1.0
                # Publish a complete server-rendered answer only at done.
                # Usage, source pauses and errors cannot flush partial text.
                if event.get("type") == "text_delta":
                    answer_bytes += len(event.get("text", "").encode())
                    if answer_bytes > 65536:
                        raise ValueError("Answer exceeds the delivery bound.")
                    answer_text.append(event)
                    continue
                if event.get("type") in ("usage", "done", "tool_use", "tool_result", "source_wait", "private_run_wait"):
                    check_workspace_access()
                    check_history(session, actor=user, studio=studio)
                if event.get("type") == "done":
                    completed = True
                    if answer_text:
                        recorder.first_table_ready(session.state.get("_answer_review") or {}, request_started)
                    for buffered in answer_text:
                        yield buffered
                    answer_text.clear()
                    answer_bytes = 0
                elif event.get("type") in ("error", "source_wait", "private_run_wait", "tool_use", "tool_result"):
                    answer_text.clear()
                    answer_bytes = 0
                if event.get("type") == "keepalive":
                    yield event
                    continue
                if event.get("type") == "error":
                    provider_kind = event.pop("_provider_kind", None)
                    if session.state.get("_source_continuing"):
                        failure = source_continuations.reply_failure(event.get("code"), provider_kind)
                recorder.observe(event)
                if event.get("type") == "error" and not is_admin:
                    event.pop("detail", None)
                yield event
                # Enforce the cap between tool-use iterations too: a single
                # user message can drive many API calls.
                if event.get("type") == "usage":
                    still_ok, why = budget_mod.precheck(org, user, runtime=runtime)
                    if not still_ok:
                        failure = why
                        recorder.record_error("budget", why)
                        yield {"type": "error", "code": "budget", "message": why}
                        break
        except storage.StorageError as exc:
            failure = str(exc)
            recorder.record_error(exc.code, str(exc))
            yield {'type': 'error', 'code': exc.code, 'message': str(exc)}
        except turns.StaleTurnError:
            msg = "This reply was stopped or superseded in another tab."
            recorder.record_error("turn_cancelled", msg)
            yield {"type": "error", "code": "turn_cancelled", "message": msg}
        except PermissionDenied:
            msg = "Conversation access or AI settings changed. Start a new conversation with your current permissions."
            failure = msg
            recorder.record_error("access_changed", msg)
            yield {"type": "error", "code": "access_changed", "message": msg}
        except Exception:  # provider exceptions can contain credentials or prompts
            logger.warning("assistant: turn failed (session %s)", session.pk)
            msg = "The assistant hit an unexpected error. Try again."
            recorder.record_error("unavailable", msg)
            yield {"type": "error", "code": "unavailable", "message": msg}
        finally:
            if session.state.pop("_source_continuing", None) and not completed:
                session.state["_source_continuation_error"] = failure
            try:
                checkpoint(release=True)
            except Exception:
                turns.release(session)
            recorder.finish(session_state=session.state)
        yield {
            "type": "turn_end",
            "session_id": session.pk,
            "updated_at": session.updated_at.timestamp() if session.updated_at else None,
        }

    return events()
