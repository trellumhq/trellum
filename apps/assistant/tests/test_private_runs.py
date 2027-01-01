"""Synthetic server lifecycle. No generated source is executed on the host."""
import copy
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.utils import timezone

from apps.assistant import private_runs as service, turns, work, llm
from apps.assistant.models import AgentRun, AgentExecutionReservation as Reservation, AssistantSession
from apps.assistant.authoring_models import PrivateInvocation
from apps.assistant.private_run_models import PrivateRunContinuation as Continuation
from apps.assistant.tests.test_private_authoring import box, ctx, create, edit, FILES  # noqa: F401
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.test_source_access import ready_source_context as source_context  # noqa: F401
from apps.orgs.models import OrgAssistantConfig

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def prepared(box, monkeypatch):
    from apps.assistant import private_runtime
    with monkeypatch.context() as mp:
        mp.setattr(private_runtime, 'get_runtime', lambda: object())
        saved = create(box, [{'path': 'analysis.py', 'content': 'print("synthetic")'}])
    args = {k: saved[k] for k in ('work_id', 'revision_id')}
    args['kind'] = 'analysis'
    box.response_identity, box.call_identity = work.digest(['response']), 'run-call'
    box.session.state.update(_provider={'identity': 'a' * 64, 'messages': {'0': {'signed': 'synthetic'}}},
        _continuation_error=True)
    box.session.transcript.append({'role': 'assistant', '_response_identity': box.response_identity, '_generation': str(box.session._turn_token),
        'content': [{'type': 'tool_use', 'id': box.call_identity, 'name': 'run_private_source', 'input': args},
                    {'type': 'tool_use', 'id': 'later-write', 'name': 'create_private_source', 'input': {'files': FILES}}]})
    turns.checkpoint(box.session)
    return box, args


def admit(prepared, runtime=None):
    box, args = prepared
    runtime = runtime or Mock(prepare_revision=Mock(return_value=True))
    return service.admit(box, args, runtime=runtime)


def test_default_absence_does_not_admit_or_dispatch(prepared):
    box, args = prepared
    result = service.admit(box, args)
    assert result['status'] == 'analysis_unavailable'
    assert not AgentRun.objects.exists() and not Reservation.objects.exists() and not Continuation.objects.exists()
    assert service.process_next() is None
    box.session.refresh_from_db()
    assert '_private_run_pending' not in box.session.state


def test_run_preflight_checks_selected_snapshots_and_all_inherited_access(source_context, assistant_config):
    from apps.assistant import authoring_access
    from apps.assistant.tests.test_private_authoring import make_box
    from apps.assistant.tests.test_private_work import succeeded_query, expire_query_result

    studio, actor, session, grant = source_context
    assistant_config.actions_enabled = True
    assistant_config.save(update_fields=['actions_enabled'])
    box = make_box(studio, actor, session)
    context = ctx(box)
    old = succeeded_query(context, grant)
    source, first = work.create_work(files=[{'path': 'analysis.py', 'content': 'print(1)'}],
                                     source_query_ids=[old.pk], **context)
    current = succeeded_query(context, grant)
    revision = work.append_revision(source, parent_revision=first,
        files=[{'path': 'analysis.py', 'content': f'open("snapshots/{current.pk}.json")'}],
        source_query_ids=[current.pk], **context)
    authoring_access.remember(box, revision.provenance)
    expire_query_result(old)
    args = {'work_id': str(source.pk), 'revision_id': str(revision.pk), 'kind': 'analysis'}
    runtime = Mock(prepare_revision=Mock(return_value=False))

    assert service.admit(box, args, runtime=runtime)['status'] == 'analysis_unavailable'
    runtime.prepare_revision.assert_called_once()
    assert not AgentRun.objects.exists()

    expire_query_result(current, clear_sql=False)
    with pytest.raises(work.WorkError, match='Needs input'):
        service.admit(box, args, runtime=runtime)
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        service.admit(box, args, runtime=runtime)
    runtime.prepare_revision.assert_called_once()


def test_atomic_ack_batch_closure_crash_and_reconciliation(prepared):
    box, args = prepared
    runtime = Mock(prepare_revision=Mock(return_value=True))
    result = admit(prepared, runtime=runtime)
    # Simulate loss of the entire tool/request thread before ordinary checkpoint.
    saved = AssistantSession.objects.get(pk=box.session.pk)
    assert saved.state['_private_run_pending']['id'] == result['run_id']
    entries = saved.transcript[-2:]
    assert [e['tool_use_id'] for e in entries] == ['run-call', 'later-write']
    assert 'deferred' in entries[1]['result'] and entries[1]['is_error']
    assert json.loads(entries[0]['result']) == result
    assert saved.state['_provider']['messages']['0']['signed'] == 'synthetic'
    assert '_continuation_error' not in saved.state
    assert admit(prepared, runtime=runtime) == result
    runtime.prepare_revision.assert_called_once()
    assert AgentRun.objects.count() == Reservation.objects.count() == Continuation.objects.count() == 1
    assert PrivateInvocation.objects.filter(tool='run_private_source').get().result == result


def test_rollback_ack_failure_preserves_no_admission(prepared, monkeypatch):
    monkeypatch.setattr(Continuation.objects, 'create', Mock(side_effect=RuntimeError('crash')))
    with pytest.raises(RuntimeError):
        admit(prepared)
    assert not AgentRun.objects.exists() and not Reservation.objects.exists()
    assert not PrivateInvocation.objects.filter(tool='run_private_source').exists()
    prepared[0].session.refresh_from_db()
    assert '_private_run_pending' not in prepared[0].session.state


def test_conflicting_identity_and_saved_call_rejected(prepared):
    box, args = prepared
    admit(prepared)
    with pytest.raises(work.WorkError):
        service._admit(box, {**args, 'kind': 'report'})
    assert AgentRun.objects.count() == 1


def test_unsaved_response_rejected(prepared):
    box, args = prepared
    box.response_identity = 'b' * 64
    with pytest.raises(work.WorkError, match='saved'):
        admit(prepared)
    assert not AgentRun.objects.exists()


def test_stale_finally_cannot_erase_ack(prepared):
    box, args = prepared
    stale = copy.deepcopy(box.session.state)
    admit(prepared)
    box.session.state = stale
    turns.checkpoint(box.session)
    box.session.refresh_from_db()
    assert '_private_run_pending' in box.session.state
    assert box.session.transcript[-1]['tool_use_id'] == 'later-write'


def test_stale_revision_and_kind_rejected(prepared, monkeypatch):
    from apps.assistant import private_runtime
    box, args = prepared
    with pytest.raises(work.WorkError, match='kind'):
        service.admit(box, {**args, 'kind': 'report'})
    with monkeypatch.context() as mp:
        mp.setattr(private_runtime, 'get_runtime', lambda: object())
        edit(box, args, [{'path': 'analysis.py', 'content': 'print(2)'}])
    with pytest.raises(work.WorkError, match='latest'):
        service.admit(box, args)
    assert not AgentRun.objects.exists()


def test_preparation_outside_lock_and_no_admission_when_unavailable(prepared):
    from django.db import connection
    def prepare(*a, **kw):
        assert not connection.in_atomic_block
        return False
    runtime = Mock(prepare_revision=prepare)
    assert admit(prepared, runtime)['accepted'] is False
    assert not AgentRun.objects.exists()


def terminal(prepared, state=AgentRun.CANCELLED):
    result = admit(prepared)
    run = AgentRun.objects.get(pk=result['run_id'])
    if state == AgentRun.CANCELLED:
        from apps.assistant.agent_runs import request_cancel
        request_cancel(run, **ctx(prepared[0]))
    else:
        AgentRun.objects.filter(pk=run.pk).update(state=state)
    return run


@pytest.mark.parametrize('state', [AgentRun.CANCELLED, AgentRun.FAILED, AgentRun.UNCONFIRMED])
def test_terminal_resume_exact_tool_no_user_and_no_replay(prepared, state):
    box, args = prepared
    run = terminal(prepared, state)
    before = len(box.session.transcript)
    assert service.resume(box.session, actor=box.actor, studio=box.studio, run_uuid=run.pk, provider_identity='a'*64)
    assert len(box.session.transcript) == before
    assert box.session._private_result_delivery is None
    payload = json.loads(box.session.transcript[-2]['result'].split('>', 1)[1].rsplit('<', 1)[0])
    assert payload['state'] == state and payload['validated'] is False
    assert payload['work_id'] == args['work_id'] and payload['revision_id'] == args['revision_id']
    assert '_private_run_pending' not in box.session.state
    with pytest.raises(work.WorkError):
        service.resume(box.session, actor=box.actor, studio=box.studio, run_uuid=run.pk, provider_identity='a'*64)


def test_provider_identity_change_denies_resume(prepared):
    box, _ = prepared
    run = terminal(prepared)
    with pytest.raises(PermissionDenied):
        service.resume(box.session, actor=box.actor, studio=box.studio, run_uuid=run.pk, provider_identity='b'*64)
    assert not Continuation.objects.get().consumed


def test_status_never_prepares_or_dispatches(prepared, monkeypatch):
    box, _ = prepared
    result = admit(prepared)
    runtime = Mock()
    monkeypatch.setattr(service.private_runtime, 'get_runtime', lambda: runtime)
    for _ in range(3):
        assert service.status(result['run_id'], **ctx(box))['state'] == 'accepted'
    assert not runtime.mock_calls


def test_real_controller_worker_and_candidate_reference(prepared, backend):
    box, args = prepared
    controller, wire, observer = backend
    from trellum.analysis_results import export_analysis_result
    wire.output = export_analysis_result([{'label': 'Synthetic', 'columns': ['value'], 'rows': [[42]]}])
    result = admit(prepared, controller)
    assert result['accepted']
    assert service.process_next(runtime=controller).code == 'succeeded'
    assert service.process_next(runtime=controller) is None
    assert service.resume(box.session, actor=box.actor, studio=box.studio,
        run_uuid=result['run_id'], provider_identity='a'*64)
    payload = json.loads(box.session.transcript[-2]['result'].split('>', 1)[1].rsplit('<', 1)[0])
    assert payload['status'] == 'analysis_result' and payload['validated'] is True
    assert len(payload['candidate_binding']) == 64 and payload['candidate_id']
    assert not any(k in payload for k in ('content', 'rows', 'logs', 'receipt'))


def test_worker_rechecks_action_policy_and_cancels_without_start(prepared):
    box, _ = prepared
    result = admit(prepared)
    OrgAssistantConfig.objects.filter(org=box.studio.org).update(actions_enabled=False)
    controller = Mock()
    assert service.process_next(runtime=controller) is None
    controller.run_once.assert_not_called()
    assert AgentRun.objects.get(pk=result['run_id']).state == AgentRun.CANCELLED
    assert not Reservation.objects.exists()


def test_cross_chat_status_denied(prepared):
    box, _ = prepared
    result = admit(prepared)
    other = AssistantSession.objects.create(user=box.actor, studio=box.studio, org=box.studio.org)
    with pytest.raises(PermissionDenied):
        service.status(result['run_id'], studio=box.studio, actor=box.actor, session=other)


def test_pending_source_excludes_run(prepared):
    box, _ = prepared
    box.session.state['_source_pending'] = {'id': str(uuid.uuid4())}
    turns.checkpoint(box.session)
    with pytest.raises(work.WorkError, match='pending'):
        admit(prepared)
    assert not AgentRun.objects.exists()

from apps.assistant.tests.test_message_sse import fake_llm, FakeResponse, TextBlock, ToolUseBlock, frames  # noqa: E402,F401


def endpoint(box):
    return f'/s/{box.studio.org.slug}/{box.studio.slug}/api/assistant/sessions/{box.session.pk}'


def test_sse_real_admission_batch_pause_and_resume(prepared, fake_llm, login, monkeypatch):
    box, args = prepared
    # Start a fresh real HTTP turn with the already saved exact source.
    box.session.state = {'transcript': [], 'usage': {}}
    turns.checkpoint(box.session, release=True)
    runtime = Mock(prepare_revision=Mock(return_value=True))
    monkeypatch.setattr(service.private_runtime, 'get_runtime', lambda: runtime)
    calls = fake_llm(
        FakeResponse([ToolUseBlock('run1', 'run_private_source', args),
            ToolUseBlock('deferred', 'create_private_source', {'files': FILES})], 'tool_use'),
        FakeResponse([TextBlock('The private run was cancelled.')]))
    client = login(box.actor)
    url = endpoint(box)
    events = frames(client.post(url+'/message', data=json.dumps({'message': 'Run this exact source'}), content_type='application/json'))
    pending = next(e for name,e in events if name == 'private_run_wait')
    assert len(calls) == 1 and AgentRun.objects.count() == 1
    assert PrivateInvocation.objects.filter(tool='create_private_source').count() == 1  # initial source only
    assert client.get(url).json()['private_run_pending']['id'] == pending['id']
    assert client.get(pending['status_url']).status_code == 202
    assert client.post(url+'/message', data=json.dumps({'message': 'Replace pending'}), content_type='application/json').status_code == 409
    for _ in range(2):
        assert client.post(pending['status_url']).json()['state'] == 'cancelled'
    events = frames(client.post(url+'/message', data=json.dumps({'resume_private_run': pending['id']}), content_type='application/json'))
    assert len(calls) == 2 and any(name == 'done' for name,e in events)
    assert client.post(url+'/message', data=json.dumps({'resume_private_run': pending['id']}), content_type='application/json').status_code == 400
    assert len(calls) == 2
    box.session.refresh_from_db()
    assert sum(e.get('role') == 'user' for e in box.session.transcript) == 1
    assert '_private_run_continuing' not in box.session.state


@pytest.mark.parametrize('method', ['get', 'post'])
def test_status_routes_session_actor_key_and_scope_denial(prepared, login, client, selected_viewer, method):
    from apps.accounts.models import ApiKey
    box, _ = prepared
    result = admit(prepared)
    url = service.descriptor(AgentRun.objects.get(pk=result['run_id']), box.studio, box.session)['status_url']
    owner = login(box.actor)
    response = getattr(owner, method)(url, HTTP_X_TRELLUM_CHAT_ACTOR=str(box.actor.pk))
    assert response.status_code in (200, 202) and response['Cache-Control'] == 'private, no-store'
    assert getattr(owner, method)(url, HTTP_X_TRELLUM_CHAT_ACTOR='other').status_code == 403
    _, secret = ApiKey.mint(user=box.actor, org=box.studio.org, name='synthetic', scopes=ApiKey.READ_WRITE)
    assert getattr(client, method)(url, HTTP_AUTHORIZATION='Bearer '+secret).status_code == 403
    assert getattr(login(selected_viewer), method)(url).status_code in (403, 404)


def test_cancel_csrf_and_cross_user(prepared, login, member):
    from django.test import Client
    box, _ = prepared
    result = admit(prepared)
    url = service.descriptor(AgentRun.objects.get(pk=result['run_id']), box.studio, box.session)['status_url']
    client = Client(enforce_csrf_checks=True)
    client.force_login(box.actor)
    assert client.post(url).status_code == 403
    assert login(member).get(url).status_code == 404
    assert AgentRun.objects.get().state == 'accepted'


def test_resume_ambiguous_and_cross_chat_http(prepared, login):
    box, _ = prepared
    run = terminal(prepared)
    turns.release(box.session)
    client = login(box.actor)
    url = endpoint(box)+'/message'
    for body in ({'message':'x', 'resume_private_run':str(run.pk)},
                 {'resume_source_query':str(uuid.uuid4()), 'resume_private_run':str(run.pk)}):
        assert client.post(url, data=json.dumps(body), content_type='application/json').status_code == 400
    other = AssistantSession.objects.create(user=box.actor, org=box.studio.org, studio=box.studio, purpose='workspace')
    response = client.post(endpoint(box).replace('/'+str(box.session.pk), '/'+str(other.pk))+'/message',
        data=json.dumps({'resume_private_run':str(run.pk)}), content_type='application/json')
    assert response.status_code in (400, 403)
    assert not Continuation.objects.get().consumed


def test_resume_crash_marker_blocks_new_input_without_repeating_provider(prepared, login):
    box, _ = prepared
    run = terminal(prepared)
    assert service.resume(box.session, actor=box.actor, studio=box.studio, run_uuid=run.pk, provider_identity='a'*64)
    turns.release(box.session)
    # Crash after claiming the provider continuation. Outcome may be unknown;
    # do not repeat it or silently append a user message.
    response = login(box.actor).post(endpoint(box)+'/message',
        data=json.dumps({'message':'new question'}), content_type='application/json')
    assert response.status_code == 409 and response.json()['code'] == 'continuation_unconfirmed'


def test_admission_checkpoint_failure_rolls_back_memory_and_db(prepared, monkeypatch):
    box, _ = prepared
    original = copy.deepcopy(box.session.state)
    monkeypatch.setattr(turns, 'checkpoint', Mock(side_effect=RuntimeError('checkpoint failed')))
    with pytest.raises(RuntimeError):
        admit(prepared)
    assert box.session.state == original and not AgentRun.objects.exists()


@pytest.mark.heavy
def test_two_concurrent_resume_claims_consume_once(prepared):
    from threading import Barrier
    box, _ = prepared
    run = terminal(prepared)
    gate = Barrier(2)
    def resume(_):
        try:
            session = AssistantSession.objects.get(pk=box.session.pk)
            session._turn_token = box.session._turn_token
            gate.wait(timeout=10)
            try:
                return service.resume(session, actor=box.actor, studio=box.studio, run_uuid=run.pk, provider_identity='a'*64)
            except work.WorkError:
                return False
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(resume, (1,2))) == [False, True]
    assert Continuation.objects.get().consumed


@pytest.mark.heavy
def test_two_workers_start_one_real_controller_attempt(prepared, backend):
    from threading import Barrier
    box, _ = prepared
    controller, wire, observer = backend
    from trellum.analysis_results import export_analysis_result
    wire.output = export_analysis_result([{'label': 'Synthetic', 'columns': ['value'], 'rows': [[42]]}])
    result = admit(prepared, controller)
    gate = Barrier(2)
    def process(_):
        try:
            gate.wait(timeout=10)
            return service.process_next(runtime=controller)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(process, (1,2)))
    assert AgentRun.objects.get().state == AgentRun.SUCCEEDED
    from apps.assistant.tests.test_analysis_controller import calls
    assert len(calls(wire, 'POST', '/sandboxes')) == 1

@pytest.mark.parametrize('change', ['cancel', 'action-revoke'])
def test_started_worker_fences_revocation_and_cleanup(prepared, backend, change):
    from asgiref.sync import sync_to_async
    import httpx
    from apps.assistant import agent_runs
    from apps.assistant.models import AnalysisCandidate
    box, _ = prepared
    controller, wire, observer = backend
    from trellum.analysis_results import export_analysis_result
    wire.output = export_analysis_result([{'label': 'Synthetic', 'columns': ['value'], 'rows': [[42]]}])
    result = admit(prepared, controller)
    original = wire.__call__
    async def changed(request):
        response = await original(request)
        if request.method == 'POST' and request.url.path == '/v1/sandboxes':
            def mutate():
                if change == 'cancel':
                    agent_runs.request_cancel(result['run_id'], **ctx(box))
                else:
                    OrgAssistantConfig.objects.filter(org=box.studio.org).update(actions_enabled=False)
            await sync_to_async(mutate)()
        return response
    controller._transport = httpx.MockTransport(changed)
    assert service.process_next(runtime=controller).code == 'analysis_unconfirmed'
    from apps.assistant.tests.test_analysis_controller import calls
    assert len(calls(wire, 'POST', '/v1/sandboxes')) == 1
    assert not calls(wire, 'POST', '/files/upload') and not AnalysisCandidate.objects.exists()
    controller.recover()  # cleanup does not require restored action authority
    assert not Reservation.objects.exists()


def test_source_policy_revoke_stops_queued_run(source_context, assistant_config):
    from apps.assistant.tests.test_private_authoring import make_box
    from apps.assistant.tests.test_private_work import succeeded_query, expire_query_result
    studio, actor, session, grant = source_context
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, actor, session)
    query = succeeded_query(ctx(box), grant)
    saved = work.create_work(files=[{'path':'analysis.py','content':'# synthetic'}], source_query_ids=[str(query.pk)], **ctx(box))
    args = {'work_id':str(saved[0].pk), 'revision_id':str(saved[1].pk), 'kind':'analysis'}
    box.session.state.update(_provider={'identity':'a'*64,'messages':{}}, _continuation_error=True)
    box.session.transcript.append({'role':'assistant','_response_identity':box.response_identity,'_generation':str(box.session._turn_token),
        'content':[{'type':'tool_use','id':box.call_identity,'name':'run_private_source','input':args}]})
    turns.checkpoint(box.session)
    result = service.admit(box,args,runtime=Mock(prepare_revision=Mock(return_value=True)))
    grant.users.clear()
    # Default controller will refuse execution; directly prove fresh source
    # authority in the production controller's first request preparation too.
    with pytest.raises(PermissionDenied):
        service.status(result['run_id'], **ctx(box))
    with pytest.raises(PermissionDenied):
        from apps.assistant.agent_runs import claim_run
        claim_run(result['run_id'], **ctx(box))
    assert not Reservation.objects.get().started
    runtime = Mock()
    assert service.process_next(runtime=runtime) is None
    runtime.run_once.assert_not_called()
    assert AgentRun.objects.get().state == AgentRun.CANCELLED


def test_expiry_and_rejected_admission_preserve_stop_request(prepared):
    from apps.assistant import agent_runs
    box, _ = prepared
    result = admit(prepared)
    run = agent_runs.claim_run(result['run_id'], **ctx(box))
    AgentRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now()-timedelta(seconds=1))
    # A different provider call cannot bypass the outstanding continuation.
    box.call_identity = 'different-call'
    with pytest.raises(work.WorkError):
        admit(prepared)
    run.refresh_from_db()
    assert run.state == 'unconfirmed' and Reservation.objects.get().stop_requested
    assert Reservation.objects.get().started


@pytest.mark.parametrize('erase', ['work', 'session', 'retention'])
def test_pending_erasure_preserves_started_cleanup_capacity(prepared, erase, settings):
    from apps.assistant import agent_runs
    from apps.core.retention import purge_assistant_sessions
    box, args = prepared
    result = admit(prepared)
    agent_runs.claim_run(result['run_id'], **ctx(box))
    if erase == 'work':
        work.discard_work(args['work_id'], **ctx(box))
    elif erase == 'session':
        box.session.delete()
    else:
        AssistantSession.objects.filter(pk=box.session.pk).update(updated_at=timezone.now()-timedelta(days=365))
        purge_assistant_sessions()
    if erase == 'retention':
        assert Continuation.objects.exists() and AgentRun.objects.exists()
        assert AssistantSession.objects.get(pk=box.session.pk).state['_private_run_pending']['id'] == result['run_id']
        assert Reservation.objects.get().started and not Reservation.objects.get().stop_requested
    else:
        assert not Continuation.objects.exists() and not AgentRun.objects.exists()
        assert Reservation.objects.get().started and Reservation.objects.get().stop_requested
        assert service.process_next(runtime=Mock()) is None
    # Missing receipts and clocks cannot prove an ambiguous start stopped.
    assert Reservation.objects.exists()


@pytest.mark.parametrize('change', ['binding', 'action-policy'])
def test_terminal_handoff_rechecks_saved_candidate_and_authority(prepared, backend, change):
    from apps.assistant.analysis_models import AnalysisExecutionReceipt
    box, _ = prepared
    result = admit(prepared, backend[0])
    assert service.process_next(runtime=backend[0]).code == 'succeeded'
    turns.release(box.session)
    box.session.refresh_from_db()
    assert turns.claim(box.session, 60)
    if change == 'binding':
        AnalysisExecutionReceipt.objects.filter(pk=result['run_id']).update(input_hash='f'*64)
    else:
        OrgAssistantConfig.objects.filter(org=box.studio.org).update(actions_enabled=False)
    with pytest.raises(PermissionDenied):
        service.resume(box.session, actor=box.actor, studio=box.studio, run_uuid=result['run_id'], provider_identity='a'*64)
    assert not Continuation.objects.get().consumed


@pytest.mark.heavy
def test_status_and_queue_tick_remain_bounded_with_history(prepared):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    box, _ = prepared
    result = admit(prepared)
    runtime = Mock()
    runtime.run_once.return_value = None
    def measure():
        with CaptureQueriesContext(connection) as queries:
            payload = service.status(result['run_id'], **ctx(box))
        with CaptureQueriesContext(connection) as queue:
            service.process_next(runtime=runtime)
        return payload, len(queries), len(queue)
    one, q1, w1 = measure()
    source = AgentRun.objects.get()
    # Historical failed rows do not participate in the bounded queue selection.
    AgentRun.objects.bulk_create([AgentRun(work=source.work,input_revision=source.input_revision,
        input_hash=source.input_hash,session=source.session,org=source.org,studio=source.studio,user=source.user,
        kind='analysis',idempotency_key=f'history-{n}',fingerprint=source.fingerprint,state='failed') for n in range(100)])
    many, q2, w2 = measure()
    assert q1 == q2 and w1 == w2 and one == many and len(json.dumps(many)) < 1024


def test_background_worker_ignores_expired_web_turn(prepared, backend):
    box, _ = prepared
    result = admit(prepared, backend[0])
    AssistantSession.objects.filter(pk=box.session.pk).update(turn_token=None, in_flight_until=None)
    assert service.process_next(runtime=backend[0]).code == 'succeeded'
    assert AgentRun.objects.get(pk=result['run_id']).state == AgentRun.SUCCEEDED


def test_replaced_generation_cannot_admit_or_checkpoint(prepared):
    box, _ = prepared
    stale = copy.copy(box.session)
    turns.release(box.session)
    current = AssistantSession.objects.get(pk=box.session.pk)
    assert turns.claim(current, 300)
    with pytest.raises(PermissionDenied):
        admit(prepared)
    with pytest.raises(PermissionDenied):
        turns.checkpoint(stale, release=True)
    assert not AgentRun.objects.exists()


def test_cancelled_resume_rejects_changed_saved_provider_arguments(prepared):
    box, _ = prepared
    run = terminal(prepared)
    box.session.transcript[-3]['content'][0]['input']['revision_id'] = str(uuid.uuid4())
    with pytest.raises(PermissionDenied):
        service.resume(box.session, actor=box.actor, studio=box.studio, run_uuid=run.pk, provider_identity='a'*64)
    assert not Continuation.objects.get().consumed


def test_reused_provider_tool_id_from_earlier_batch_is_closed(prepared):
    box, _ = prepared
    box.session.transcript.insert(0, {'role':'tool','tool_use_id':'run-call','result':'earlier response'})
    turns.checkpoint(box.session)
    result = admit(prepared)
    box.session.refresh_from_db()
    assert json.loads(box.session.transcript[-2]['result'])['run_id'] == result['run_id']


def test_old_saved_provider_generation_cannot_admit(prepared):
    box, _ = prepared
    turns.release(box.session)
    assert turns.claim(box.session, 300)
    with pytest.raises(work.WorkError, match='saved'):
        admit(prepared)
    assert not AgentRun.objects.exists()


@pytest.mark.parametrize('started', [False, True])
def test_retained_work_age_defers_accepted_or_started_execution(prepared, started):
    from apps.assistant import agent_runs
    from apps.core.retention import purge_assistant_sessions
    box, args = prepared
    result = admit(prepared)
    # Age maintenance preserves accepted execution and its durable acknowledgement.
    from apps.assistant.models import PrivateWork
    PrivateWork.objects.filter(pk=args['work_id']).update(kept_revision_id=args['revision_id'])
    if started:
        run = agent_runs.claim_run(result['run_id'], **ctx(box))
    AssistantSession.objects.filter(pk=box.session.pk).update(updated_at=timezone.now()-timedelta(days=365))
    purge_assistant_sessions()
    assert Continuation.objects.exists() and AgentRun.objects.exists()
    assert AssistantSession.objects.get(pk=box.session.pk).state['_private_run_pending']['id'] == result['run_id']
    if started:
        agent_runs.renew_lease(run, lease_token=run.lease_token, **ctx(box))
        assert Reservation.objects.get().started and not Reservation.objects.get().stop_requested
    else:
        assert AgentRun.objects.get().state == AgentRun.ACCEPTED
        assert not Reservation.objects.get().stop_requested


@pytest.mark.heavy
def test_concurrent_finally_and_admission_preserve_durable_batch(prepared):
    from threading import Barrier
    box, _ = prepared
    stale = copy.copy(box.session)
    stale.state = copy.deepcopy(stale.state)
    gate = Barrier(2)
    def perform(operation):
        try:
            gate.wait(timeout=10)
            if operation == 'admit':
                return admit(prepared)
            turns.checkpoint(stale, release=False)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(perform, ('admit','finally')))
    box.session.refresh_from_db()
    assert box.session.state['_private_run_pending']['id'] == str(AgentRun.objects.get().pk)
    assert box.session.transcript[-2]['tool_use_id'] == 'run-call'
    assert box.session.transcript[-1]['tool_use_id'] == 'later-write'


def test_origin_generation_is_not_outward_metadata(prepared):
    box, _ = prepared
    admit(prepared)
    assert '_generation' not in json.dumps(box.session.to_full())


def test_source_first_prompt_and_schema_gate_on_runtime_availability(box, monkeypatch):
    from apps.assistant import authoring_tools, private_runtime, system_prompt

    box.workspace_source_first = True
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: None)
    inactive_prompt = system_prompt.build_system_prompt(box)[0]['text']
    assert 'Do NOT try to create a Python report draft' in inactive_prompt
    assert 'render_chart' in inactive_prompt
    assert 'not because report runner slots are busy' in inactive_prompt
    inactive_names = {s['name'] for s in box.schemas}
    assert authoring_tools.PYTHON_EXECUTION_TOOLS.isdisjoint(inactive_names)
    create_schema = next(s for s in box.schemas if s['name'] == 'create_private_source')
    assert 'kind: analysis' in create_schema['description']

    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())
    active_prompt = system_prompt.build_system_prompt(box)[0]['text']
    assert 'Do NOT try to create a Python report draft' not in active_prompt
    assert "Use run_private_source(kind='report') on the saved revision when available." in active_prompt
    active_schema = next(s for s in box.schemas if s['name'] == 'run_private_source')
    assert 'isolated sandbox' in active_schema['description']


def test_overview_includes_private_execution_and_latest_run_diagnostic(box, login, settings):
    from apps.assistant.analysis_models import AnalysisExecutionReceipt

    settings.TRELLUM_ANALYSIS_ENABLED = False
    source, revision = work.create_work(files=FILES, dependencies=[], source_query_ids=[], **ctx(box))
    failed = AgentRun.objects.create(
        work=source,
        input_revision=revision,
        input_hash=revision.source_hash,
        session=box.session,
        studio=box.studio,
        org=box.studio.org,
        user=box.actor,
        kind='report',
        idempotency_key='failed-build-1',
        fingerprint=work.digest(['failed-build-1']),
        state=AgentRun.FAILED,
    )
    AnalysisExecutionReceipt.objects.create(
        id=failed.pk,
        lease_token=uuid.uuid4(),
        owner=uuid.uuid4(),
        input_hash=revision.source_hash,
        receipt={'diagnostic': 'KeyError: missing column revenue'},
    )
    client = login(box.actor)
    url = f'/s/{box.studio.org.slug}/{box.studio.slug}/api/assistant/sessions/{box.session.pk}/work'
    data = client.get(url).json()
    assert data['private_execution']['available'] is False
    assert data['private_execution']['reason'] == 'disabled'
    row = data['work'][0]
    assert row['latest_run_state'] == 'failed'
    assert row['latest_run_diagnostic'] == 'KeyError: missing column revenue'
