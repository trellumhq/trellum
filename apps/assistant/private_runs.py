"""Private execution admission and exact provider continuation. No guest reads."""
import copy
import json
import re
import uuid

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.urls import reverse

from . import agent_runs as runs, authoring_access, private_runtime, turns, work
from .authoring_models import PrivateInvocation
from .models import AssistantSession, AgentRun
from .private_run_models import PrivateRunContinuation as Continuation


def authority(*, studio, actor, session):
    from apps.core import roles
    from apps.core.request_access import actor_studio_access
    from apps.orgs.models import OrgAssistantConfig
    from .actions import rank
    current, user, conversation = work.context(studio=studio, actor=actor, session=session)
    config = OrgAssistantConfig.objects.filter(org_id=current.org_id, enabled=True, actions_enabled=True).first()
    if config is None or rank(actor_studio_access(user, current).role) < rank(roles.DEVELOPER):
        raise PermissionDenied('Private execution requires current developer and action authority.')
    return current, user, conversation


def descriptor(run, studio, session):
    run_id = getattr(run, 'pk', run)
    return {'id': str(run_id), 'status_url': reverse('studio-assistant-private-run', kwargs={
        'org_slug': studio.org.slug, 'studio_slug': studio.slug,
        'session_id': session.pk, 'run_uuid': run_id})}


def _input(toolbox, args):
    from .authoring_tools import _context, _snapshot_bounds
    from .query_recipes import selection
    context = _context(toolbox, write=True)
    pins = authoring_access.inherited(toolbox)
    source = work._work(args['work_id'], context['studio'], context['actor'], context['session'])
    revision = work._revision(args['revision_id'], source)
    payload = work.read_revision(source, revision, **context)
    if work.source_kind(payload['files']) != args['kind']:
        raise work.WorkError('Run kind does not match the exact source revision.')
    if work.WorkRevision.objects.filter(work=source, number__gt=revision.number).exists():
        raise work.WorkError('The work changed; select its latest exact revision.')
    authoring_access.authorize(authoring_access.merge(pins, revision.provenance), **context)
    _snapshot_bounds(selection(revision.snapshot_query_ids, revision.provenance), context)
    return context, source, revision


def admit(toolbox, args, *, runtime=None):
    context, source, revision = _input(toolbox, args)
    old = PrivateInvocation.objects.filter(session=toolbox.session,
        generation=toolbox.session._turn_token,
        response_identity=getattr(toolbox, 'response_identity', ''),
        call_identity=getattr(toolbox, 'call_identity', '')).first()
    if old is not None and old.tool == 'run_private_source':
        normalized = dict(work_id=str(source.pk), revision_id=str(revision.pk), kind=args['kind'])
        if old.tool != 'run_private_source' or old.argument_hash != work.digest({'tool': 'run_private_source', 'arguments': normalized}):
            raise work.WorkError('This invocation identity was already used with different arguments.')
        durable = AssistantSession.objects.values_list('state', flat=True).get(pk=toolbox.session.pk)
        toolbox.session.state.clear()
        toolbox.session.state.update(durable)
        return old.result
    runtime = runtime if runtime is not None else private_runtime.get_runtime()
    from .storage import tool_admission
    if runtime is not None:
        if old is not None:
            raise work.WorkError('This invocation identity was already used with different arguments.')
        tool_admission(toolbox, 'run_private_source', args)
    if runtime is None or not runtime.prepare_revision(source, revision, args['kind'], **context):
        reason, message = private_runtime.unavailable_reason(runtime)
        return {'status': 'analysis_unavailable', 'reason': reason, 'accepted': False, 'executed': False,
                'message': message}
    # Cleanup is committed independently of any rejected admission savepoint.
    runs.recover_expired()
    result = _admit(toolbox, args)
    durable = AssistantSession.objects.values_list('state', flat=True).get(pk=toolbox.session.pk)
    toolbox.session.state.clear()
    toolbox.session.state.update(durable)
    return result


@transaction.atomic
def _admit(toolbox, args):
    work.lock_scope()
    saved = AssistantSession.objects.select_for_update().get(pk=toolbox.session.pk)
    context, source, revision = _input(toolbox, args)
    response, call = toolbox.response_identity, toolbox.call_identity
    if not isinstance(response, str) or not re.fullmatch('[a-f0-9]{64}', response) or not isinstance(call, str) or not 1 <= len(call) <= 200:
        raise work.WorkError('Execution requires a saved provider response and call identity.')
    normalized = dict(work_id=str(source.pk), revision_id=str(revision.pk), kind=args['kind'])
    argument_hash = work.digest({'tool': 'run_private_source', 'arguments': normalized})
    identity = dict(session=toolbox.session, generation=toolbox.session._turn_token,
                    response_identity=response, call_identity=call)
    old = PrivateInvocation.objects.filter(**identity).first()
    if old:
        if old.tool != 'run_private_source' or old.argument_hash != argument_hash:
            raise work.WorkError('This invocation identity was already used with different arguments.')
        return old.result
    from .private_results import MAX_RESULTS
    if len(saved.state.get('_private_results', [])) >= MAX_RESULTS:
        raise work.WorkLimitReached('This conversation reached its private result limit. Start a new conversation.')
    if saved.state.get('_source_pending') or saved.state.get('_private_run_pending'):
        raise work.WorkError('This conversation already has a pending continuation.')
    transcript = copy.deepcopy(saved.transcript)
    assistant = next((e for e in reversed(transcript) if e.get('role') == 'assistant'), {})
    if (assistant.get('role') != 'assistant' or assistant.get('_response_identity') != response
            or assistant.get('_generation') != str(toolbox.session._turn_token)):
        raise work.WorkError('The exact assistant response must be saved before admission.')
    blocks = assistant.get('content', [])
    calls = [b for b in blocks if b.get('type') == 'tool_use']
    target = next((b for b in calls if b.get('id') == call), None)
    if target is None or target.get('name') != 'run_private_source' or target.get('input') != args:
        raise work.WorkError('The saved provider call does not match execution arguments.')
    provider = saved.state.get('_provider', {}).get('identity')
    if not isinstance(provider, str) or len(provider) != 64:
        raise work.WorkError('The original provider identity is unavailable.')
    if PrivateInvocation.objects.filter(session=toolbox.session).count() >= 512 or PrivateInvocation.objects.filter(session__org_id=source.org_id).count() >= 8192:
        raise work.WorkLimitReached('Private invocation history is full.')
    from .storage import tool_admission
    tool_admission(toolbox, 'run_private_source', args)
    key = work.digest([str(identity['generation']), response, call])
    run, _ = runs._admit_run(source, revision, kind=args['kind'], idempotency_key=key, **context)
    result = {'status': 'accepted', 'accepted': True, 'executed': False,
              'run_id': str(run.pk), 'work_id': str(source.pk), 'revision_id': str(revision.pk), 'kind': run.kind}
    invocation = PrivateInvocation.objects.create(**identity, tool='run_private_source',
        expected_revision=revision.pk, argument_hash=argument_hash, result=result)
    Continuation.objects.create(run=run, invocation=invocation, provider_identity=provider)
    # Preserve results from earlier calls in this batch. Close every remaining
    # call now, atomically with acceptance, including after a lost tool ack.
    state = copy.deepcopy(saved.state)
    state.setdefault('_provider', {'identity': provider, 'messages': {}})
    transcript = state['transcript']
    origin_index = next(i for i,e in enumerate(transcript) if e.get('_response_identity') == response)
    answered = {e.get('tool_use_id') for e in transcript[origin_index + 1:] if e.get('role') == 'tool'}
    if call in answered:
        raise work.WorkError('This saved provider call already has a completed response.')
    for block in calls:
        if block['id'] in answered:
            continue
        is_target = block['id'] == call
        transcript.append({'role': 'tool', 'tool_use_id': block['id'], 'name': block['name'],
            'input': block['input'] if is_target else {},
            'result': json.dumps(result) if is_target else 'Not executed: deferred until the private run completes; request again if needed.',
            'is_error': not is_target})
    state.pop('_continuation_error', None)
    state.pop('_source_continuing', None)
    state['_private_run_pending'] = descriptor(run, toolbox.studio, toolbox.session)
    saved.state = state
    saved._turn_token = toolbox.session._turn_token
    turns.checkpoint(saved)
    return result


def status(run_uuid, **context):
    authority(**context)
    run, current, user, conversation = runs._authorized(run_uuid, **context)
    runs._input(run, current, user, conversation)
    return {'id': str(run.pk), 'state': run.state, 'kind': run.kind,
            'work_id': str(run.work_id), 'revision_id': str(run.input_revision_id),
            'cancel_requested': run.cancel_requested}


def resume(session, *, actor, studio, run_uuid, provider_identity):
    # Installation hashing precedes DB locks and any admission mutation.
    renderer = None
    from . import preview_process
    if AgentRun.objects.filter(pk=run_uuid, session=session, state=AgentRun.SUCCEEDED, kind='report').exists():
        try:
            renderer = preview_process.installation().fingerprint
        except preview_process.PreviewUnavailable:
            pass
    return _resume(session, actor=actor, studio=studio, run_uuid=run_uuid,
                   provider_identity=provider_identity, renderer=renderer)


@transaction.atomic
def _resume(session, *, actor, studio, run_uuid, provider_identity, renderer=None):
    work.lock_scope()
    AssistantSession.objects.select_for_update().get(pk=session.pk)
    turns.check(session)
    context = dict(studio=studio, actor=actor, session=session)
    payload = status(run_uuid, **context)
    pending = session.state.get('_private_run_pending')
    row = Continuation.objects.select_related('invocation', 'run').get(run_id=run_uuid, run__session=session)
    if not pending or pending['id'] != str(run_uuid) or row.consumed:
        raise work.WorkError('This run is not the outstanding continuation.')
    if row.provider_identity != provider_identity or session.state.get('_provider', {}).get('identity') != provider_identity:
        raise PermissionDenied('The original provider identity changed.')
    run = row.run
    normalized = dict(work_id=str(run.work_id), revision_id=str(run.input_revision_id), kind=run.kind)
    invocation = row.invocation
    if (invocation.session_id != session.pk or invocation.tool != 'run_private_source'
            or invocation.expected_revision != run.input_revision_id
            or invocation.argument_hash != work.digest({'tool': 'run_private_source', 'arguments': normalized})
            or invocation.result.get('run_id') != str(run.pk)
            or any(invocation.result.get(k) != v for k, v in normalized.items())):
        raise PermissionDenied('The immutable run acknowledgement does not match this continuation.')
    if run.state in (AgentRun.ACCEPTED, AgentRun.RUNNING):
        return False
    source = work._work(run.work_id, studio, actor, session)
    if work.WorkRevision.objects.filter(work=source, number__gt=run.input_revision.number).exists():
        raise PermissionDenied('The private source changed.')
    if run.state == AgentRun.SUCCEEDED:
        from . import preview_process
        from .candidate_access import read_candidate
        candidate_id = run.candidates.values_list('pk', flat=True).get()
        candidate, revision, source, binding, _ = read_candidate(candidate_id,
            content=False, max_bytes=preview_process.MAX_INPUT if run.kind == 'report' else 2 * 1024 * 1024, kind=run.kind, **context)
        payload.update(candidate_id=str(candidate.pk), candidate_binding=binding,
            content_sha256=candidate.manifest[0]['sha256'],
            status='candidate_reference', validated=False,
            message='Execution produced an unvalidated private candidate reference; analysis and report delivery require separate authorization and validation.')
    else:
        payload.update(status=run.state, validated=False)
        if run.state == AgentRun.FAILED:
            from .analysis_models import AnalysisExecutionReceipt
            rec_row = AnalysisExecutionReceipt.objects.filter(pk=run.pk).values('receipt').first()
            diag = str((rec_row or {}).get('receipt', {}).get('diagnostic') or '')[:240]
            if diag:
                payload.update(diagnostic=diag, message='Private build failed: ' + diag)
    transcript = session.transcript
    response = next((e for e in transcript if e.get('_response_identity') == row.invocation.response_identity), None)
    if response is not None and response.get('_generation') != str(invocation.generation):
        raise PermissionDenied('The saved provider generation changed.')
    if response is None:
        raise work.WorkError('The original assistant response is unavailable.')
    calls = [b for b in response.get('content', []) if b.get('type') == 'tool_use'
             and b.get('id') == invocation.call_identity]
    if len(calls) != 1 or calls[0].get('name') != invocation.tool:
        raise PermissionDenied('The saved provider call identity changed.')
    try:
        saved_args = calls[0]['input']
        saved_normalized = dict(work_id=str(uuid.UUID(saved_args['work_id'])),
            revision_id=str(uuid.UUID(saved_args['revision_id'])), kind=saved_args['kind'])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise PermissionDenied('The saved provider arguments changed.') from None
    if saved_normalized != normalized:
        raise PermissionDenied('The saved provider arguments changed.')
    entry = next((e for e in transcript[transcript.index(response)+1:]
        if e.get('role') == 'tool' and e.get('tool_use_id') == row.invocation.call_identity), None)
    if entry is None:
        raise work.WorkError('The original tool response is unavailable.')
    if run.state == AgentRun.SUCCEEDED:
        from . import private_results, private_preview
        ref = private_results.reference(candidate, revision, source, binding)
        if run.kind == 'analysis':
            private_results.read(ref, **context)
            payload.update(status='analysis_result', validated=True,
                           message='Typed exploratory observations are available through server evidence references.')
        elif renderer is not None:
            try:
                job = private_preview._admit(candidate.pk,
                    idempotency_key='chat-run:' + str(run.pk), renderer=renderer, **context)
            except work.WorkLimitReached as exc:
                payload.update(status='preview_unavailable', message=str(exc))
            else:
                payload.update(status='preview_preparing', preparation=str(job.pk),
                               message='Native preparation admitted; validated delivery is still pending.')
        else:
            payload.update(status='preview_unavailable', message='Native preview preparation is unavailable.')
        private_results.remember(session, ref)
        entry['private_result'] = private_results.descriptor(ref, studio=studio, session=session)
        entry['private_result']['status'] = payload['status']
        if 'preparation' in payload:
            entry['private_result'].update(preparation=payload['preparation'],
                                          revision_number=revision.number)
    entry.update(result='<data source="private-run">' + json.dumps(payload) + '</data>',
                 is_error=run.state != AgentRun.SUCCEEDED)
    # Request-local delivery is tied to this exact resumed entry, including
    # terminal failures that must not redisplay an earlier successful result.
    session._private_result_delivery = entry.get('private_result')
    session.state.pop('_private_run_pending')
    session.state['_private_run_continuing'] = str(run.pk)
    row.consumed = True
    row.save(update_fields=['consumed'])
    turns.checkpoint(session)
    return True


def process_next(*, runtime=None):
    """One bounded worker tick; absent runtime does nothing, including cleanup."""
    runtime = runtime if runtime is not None else private_runtime.get_runtime()
    if runtime is None:
        return None
    runtime.recover()
    row = Continuation.objects.select_related('run__studio__org', 'run__user', 'run__session').filter(
        run__state=AgentRun.ACCEPTED).order_by('run__accepted_at').first()
    if row is None:
        return None
    run = row.run
    context = dict(studio=run.studio, actor=run.user, session=run.session)
    try:
        fresh, current, user, conversation = runs._authorized(run, **context)
        revision = runs._input(fresh, current, user, conversation)
        if work.WorkRevision.objects.filter(work_id=fresh.work_id, number__gt=revision.number).exists():
            raise PermissionDenied('The private source changed before dispatch.')
        return runtime.run_once(run, **context)
    except PermissionDenied:
        with transaction.atomic():
            work.lock_scope()
            fresh = AgentRun.objects.select_for_update().filter(pk=run.pk).first()
            if fresh is not None:
                runs._cancel(fresh)
        return None
