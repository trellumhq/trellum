"""Synthetic PostgreSQL + published SDK/fake HTTP. No containment evidence."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
import uuid

from asgiref.sync import async_to_sync, sync_to_async
from cryptography.fernet import Fernet
import httpx
import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.assistant import agent_runs as runs, work
from apps.assistant.analysis_candidates import CandidateOutput, list_candidates
from apps.assistant.analysis_controller import AnalysisController, _mark_stop, _request
from apps.assistant.analysis_models import AnalysisCandidate as Candidate, AnalysisExecutionReceipt as Record
from apps.assistant.analysis_receipts import ReceiptWriter, decode
from apps.assistant.models import AgentRun, AssistantSession, AgentExecutionReservation as Reservation
from apps.assistant.tests.test_private_work import ctx, succeeded_query, expire_query_result  # noqa: F401
from apps.assistant.tests.test_source_access import ready_source_context as source_context  # noqa: F401
from apps.core.models import AuditLog
from apps.core.retention import purge_assistant_sessions
from apps.orgs import personal_data
from apps.runner.analysis_backend import AnalysisError, Code, Identity, Phase, TerminationEvidence
from apps.runner.analysis_opensandbox import BackendConfig, OpenSandboxAttempt, OpenSandboxCleanup
from apps.runner.tests.test_analysis_backend import ENDPOINT, FixtureAuthority, evidence, profile

pytestmark = pytest.mark.django_db(transaction=True)
FILES = [{'path': 'analysis.py', 'content': "print('private synthetic source')"}]


@pytest.fixture
def admitted(ctx):
    w, r = work.create_work(files=FILES, **ctx)
    run, _ = runs.admit_run(w, r, kind='analysis', idempotency_key='one', **ctx)
    return w, r, run


class Observer:
    def __init__(self):
        self.confirm = True
        self.seen = []
        self.change = None

    async def observe(self, receipt):
        self.seen.append(receipt)
        if self.change:
            await sync_to_async(self.change)()
        if not self.confirm:
            return None
        return TerminationEvidence(receipt.identity, receipt.request_sha256, receipt.sandbox_id,
                                   receipt.profile_sha256, 'e' * 64, timezone.now())


@pytest.fixture
def backend():
    pytest.importorskip('opensandbox')
    from apps.runner.tests.test_analysis_opensandbox import Wire
    wire = Wire()
    p = profile()
    now = timezone.now()
    authority = FixtureAuthority(replace(evidence(p), observed_at=now - timedelta(minutes=1),
                                          expires_at=now + timedelta(hours=1)))
    observer = Observer()
    controller = AnalysisController(BackendConfig(p, ENDPOINT, 'fake-control-plane-key'),
        conformance=authority, termination=observer, _transport=httpx.MockTransport(wire))
    return controller, wire, observer


def execute(admitted, ctx, backend, **kwargs):
    return backend[0].run_once(admitted[2], **ctx, **kwargs)


def calls(wire, method, suffix):
    return [c for c in wire.calls if c[0][0] == method and c[0][1].endswith(suffix)]


def prepared(admitted, ctx, backend):
    run = runs.claim_run(admitted[2], **ctx)
    controller = backend[0]
    _, request, pins = _request(run, Identity(run.pk, run.lease_token, 1), controller.config, (), ctx)
    writer = ReceiptWriter(run.pk, run.lease_token, uuid.uuid4(), run.input_hash, context=ctx, provenance=pins)
    attempt = OpenSandboxAttempt(request, controller.config, persist=sync_to_async(writer.save),
        conformance=controller.conformance, termination=controller.termination,
        deadline=timezone.now() + timedelta(seconds=120), _transport=controller._transport)
    async_to_sync(attempt.prepare)()
    return run, request, writer, attempt


def candidate_ready(admitted, ctx, backend):
    run, request, writer, attempt = prepared(admitted, ctx, backend)
    async def ready():
        await attempt.create()
        await attempt.upload()
        await attempt.execute()
        await attempt.poll()
        q = await attempt.collect()
        await attempt.destroy()
        e = await attempt.confirm_termination()
        await attempt.close()
        return CandidateOutput(q, e, ())
    return run, async_to_sync(ready)()


def finish(run, output, ctx):
    return runs.finish_run(run, lease_token=run.lease_token, state=AgentRun.SUCCEEDED,
        verify_stopped=lambda identity: identity == run.pk, candidate_output=output, **ctx)


def test_default_unavailable_leaves_run_unclaimed(ctx, admitted, settings):
    settings.TRELLUM_ANALYSIS_ENABLED = True
    settings.TRELLUM_ANALYSIS_PROFILE = {'verified': True, 'runtime': 'runsc'}
    assert AnalysisController().run_once(admitted[2], **ctx).code == Code.UNAVAILABLE.value
    admitted[2].refresh_from_db()
    assert admitted[2].state == AgentRun.ACCEPTED
    assert not Reservation.objects.get().started
    assert not Record.objects.exists()


def test_missing_conformance_prevents_claim(ctx, admitted, backend):
    controller, wire, _ = backend
    controller.conformance.value = None
    assert execute(admitted, ctx, backend).code == Code.UNAVAILABLE.value
    assert not wire.calls and not Record.objects.exists()
    assert not Reservation.objects.get().started


def test_worker_atomic_encrypted_candidate_no_source_or_delivery(ctx, admitted, backend):
    result = execute(admitted, ctx, backend)
    assert result.code == 'succeeded'
    run = AgentRun.objects.get(pk=admitted[2].pk)
    assert run.state == AgentRun.SUCCEEDED and run.output_revision_id is None
    assert admitted[0].revisions.count() == 1 and not Reservation.objects.exists()
    candidate = Candidate.objects.get(run=run)
    assert candidate.state == 'candidate_unservable'
    assert base64.b64decode(candidate.content[0]) == backend[1].output
    assert candidate.input_hash == admitted[1].source_hash
    assert candidate.revision_id == admitted[1].pk
    assert candidate.manifest[0]['sha256'] == hashlib.sha256(backend[1].output).hexdigest()
    receipt = decode(Record.objects.get(pk=run.pk).receipt)
    assert receipt.identity == Identity(run.pk, backend[2].seen[0].identity.attempt_id, 1)
    assert candidate.request_sha256 == receipt.request_sha256
    with connection.cursor() as cursor:
        cursor.execute('SELECT content FROM assistant_analysiscandidate WHERE id = %s', [candidate.pk])
        raw = cursor.fetchone()[0]
    assert raw.startswith('enc$1$') and 'result' not in raw
    with CaptureQueriesContext(connection) as queries:
        listing = list(list_candidates(admitted[0], **ctx))
    assert listing[0]['state'] == 'candidate_unservable'
    assert all('"content"' not in q['sql'] and '"manifest"' not in q['sql'] for q in queries)
    audits = list(AuditLog.objects.filter(action__startswith='assistant.').values())
    text = json.dumps(audits, default=str)
    for secret in ('private synthetic source', 'safe test log', 'fake-control-plane-key', backend[1].output.decode()):
        assert secret not in text
    assert len(calls(backend[1], 'POST', '/v1/sandboxes')) == 1
    assert len(calls(backend[1], 'POST', '/command')) == 1
    assert len(calls(backend[1], 'DELETE', '/sbx-1')) == 1


def test_network_has_no_database_transaction_or_work_lock(ctx, admitted, backend):
    controller, wire, _ = backend
    async def checked(req):
        def check():
            assert not connection.in_atomic_block
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'")
                assert cursor.fetchone()[0] == 0
        await sync_to_async(check)()
        return await wire(req)
    controller._transport = httpx.MockTransport(checked)
    assert execute(admitted, ctx, backend).code == 'succeeded'
    with transaction_context():
        with pytest.raises(runs.RunError, match='autocommit'):
            controller.recover()
        with pytest.raises(runs.RunError, match='autocommit'):
            controller.run_once(admitted[2], **ctx)


def transaction_context():
    from django.db import transaction
    return transaction.atomic()


def test_duplicate_restored_prepared_receipt_cas_blocks_second_create(ctx, admitted, backend):
    run, request, writer, first = prepared(admitted, ctx, backend)
    second_writer = replace(writer)
    second = OpenSandboxAttempt(request, backend[0].config, persist=sync_to_async(second_writer.save),
        conformance=backend[0].conformance, deadline=first.receipt.deadline,
        saved=decode(Record.objects.get().receipt), _transport=httpx.MockTransport(backend[1]))
    async def check():
        await first.create()
        with pytest.raises(AnalysisError):
            await second.create()
        await first.close()
        await second.close()
    async_to_sync(check)()
    assert len(calls(backend[1], 'POST', '/v1/sandboxes')) == 1
    assert decode(Record.objects.get().receipt).phase is Phase.CREATED
    assert Record.objects.get().version == 3


@pytest.mark.parametrize('change', ['owner', 'lease', 'version', 'input', 'deadline', 'profile', 'revision', 'execution_contract'])
def test_receipt_cas_identity_immutability(ctx, admitted, backend, change):
    _, _, writer, attempt = prepared(admitted, ctx, backend)
    saved = attempt.receipt
    if change in {'owner', 'lease', 'version', 'input'}:
        setattr(writer, {'lease': 'lease_token', 'input': 'input_hash'}.get(change, change),
                {'version': 0, 'input': 'f' * 64}.get(change, uuid.uuid4()))
    else:
        saved = replace(saved, **{
            'deadline': {'deadline': saved.deadline + timedelta(seconds=1)},
            'profile': {'profile_sha256': 'f' * 64}, 'revision': {'input_revision': uuid.uuid4()},
            'execution_contract': {'execution_contract': 'trellum_build_layout_v1'}
        }[change])
    with pytest.raises(AnalysisError):
        writer.save(saved)
    assert Record.objects.get().version == 1
    async_to_sync(attempt.close)()


@pytest.mark.parametrize('mutation', ['create', 'upload', 'execute'])
def test_persisted_intent_crash_before_dispatch_never_replays(ctx, admitted, backend, mutation):
    _, _, writer, attempt = prepared(admitted, ctx, backend)
    async def crash(receipt):
        await sync_to_async(writer.save)(receipt)
        if mutation in receipt.mutations:
            raise RuntimeError('simulated crash after commit before remote call')
    async def run():
        if mutation != 'create':
            await attempt.create()
        if mutation == 'execute':
            await attempt.upload()
        attempt._persist = crash
        with pytest.raises(AnalysisError):
            await getattr(attempt, mutation)()
        await attempt.close()
    async_to_sync(run)()
    saved = decode(Record.objects.get().receipt)
    assert mutation in saved.mutations
    _mark_stop(writer.execution_id, writer.lease_token)
    backend[0].recover()
    assert not Candidate.objects.exists()
    assert not calls(backend[1], 'POST', '/command')
    assert len(calls(backend[1], 'POST', '/v1/sandboxes')) == (0 if mutation == 'create' else 1)
    if mutation == 'create':
        assert Reservation.objects.exists()  # Empty lookup is not proof.


@pytest.mark.parametrize('path', ['/v1/sandboxes', '/v1/sandboxes/sbx-1/proxy/44772/files/upload',
                                 '/v1/sandboxes/sbx-1/proxy/44772/command'])
def test_unknown_mutation_is_never_resubmitted(ctx, admitted, backend, path):
    _, wire, observer = backend
    wire.overrides[('POST', path)] = httpx.ReadTimeout('unknown outcome with secret')
    observer.confirm = False
    assert execute(admitted, ctx, backend).code == Code.UNCONFIRMED.value
    backend[0].recover()
    backend[0].recover()
    assert len(calls(wire, 'POST', path)) == 1
    assert not Candidate.objects.exists() and Reservation.objects.exists()


def test_unknown_destroy_delayed_stop_recovery_never_repeats_delete(ctx, admitted, backend):
    controller, wire, observer = backend
    wire.overrides[('DELETE', '/v1/sandboxes/sbx-1')] = httpx.ReadTimeout('unknown delete')
    observer.confirm = False
    assert execute(admitted, ctx, backend).code == Code.UNCONFIRMED.value
    assert Reservation.objects.exists()
    assert controller.recover()['confirmed'] == 0
    observer.confirm = True
    assert controller.recover()['confirmed'] == 1
    assert len(calls(wire, 'DELETE', '/sbx-1')) == 1
    assert not Reservation.objects.exists() and not Candidate.objects.exists()


@pytest.mark.parametrize('change', ['cancel', 'expiry', 'inactive', 'edit'])
def test_sensitive_boundary_rechecks_authority(ctx, admitted, backend, change):
    controller, wire, observer = backend
    original = wire.__call__
    async def changed(req):
        response = await original(req)
        if req.method == 'POST' and req.url.path == '/v1/sandboxes':
            def mutate():
                if change == 'cancel':
                    runs.request_cancel(admitted[2], **ctx)
                elif change == 'expiry':
                    AgentRun.objects.filter(pk=admitted[2].pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
                elif change == 'inactive':
                    type(ctx['actor']).objects.filter(pk=ctx['actor'].pk).update(is_active=False)
                else:
                    work.append_revision(admitted[0], parent_revision=admitted[1], files=FILES, **ctx)
            await sync_to_async(mutate)()
        return response
    controller._transport = httpx.MockTransport(changed)
    assert execute(admitted, ctx, backend).code == Code.UNCONFIRMED.value
    assert not calls(wire, 'POST', '/files/upload') and not Candidate.objects.exists()
    assert len(calls(wire, 'POST', '/v1/sandboxes')) == 1


@pytest.mark.parametrize('scope', ['work', 'chat', 'user', 'studio', 'org', 'personal_data'])
def test_erasure_keeps_only_cleanup_identity_without_source(ctx, admitted, backend, scope, rf):
    run, _, writer, attempt = prepared(admitted, ctx, backend)
    async_to_sync(attempt.create)()
    async_to_sync(attempt.close)()
    if scope == 'work':
        work.discard_work(admitted[0], **ctx)
    elif scope == 'chat':
        ctx['session'].delete()
    elif scope == 'user':
        ctx['actor'].delete()
    elif scope == 'studio':
        ctx['studio'].delete()
    elif scope == 'org':
        ctx['studio'].org.delete()
    else:
        request = rf.post('/')
        request.user = ctx['actor']
        personal_data.erase(request, ctx['actor'], ctx['studio'].org)
    assert not AgentRun.objects.filter(pk=run.pk).exists()
    text = json.dumps(Record.objects.get(pk=run.pk).receipt)
    assert 'private synthetic source' not in text and 'files' not in text and 'test-backend' not in text
    backend[0].conformance.value = None
    assert backend[0].recover()['confirmed'] == 1
    assert not Reservation.objects.exists()
    assert not calls(backend[1], 'POST', '/files/upload')
    assert not calls(backend[1], 'POST', '/command')


def test_cleanup_different_deployment_refused(ctx, admitted, backend):
    _, _, writer, attempt = prepared(admitted, ctx, backend)
    _mark_stop(writer.execution_id, writer.lease_token)
    wrong = replace(backend[0].config, profile=profile(deployment_id='other'))
    with pytest.raises(AnalysisError):
        OpenSandboxCleanup(attempt.receipt, wrong, persist=sync_to_async(writer.save))
    assert not backend[1].calls
    assert not any(hasattr(OpenSandboxCleanup, method) for method in ('create', 'upload', 'execute', 'prepare', 'collect'))
    async_to_sync(attempt.close)()


@pytest.mark.parametrize('change', ['edit', 'cancel', 'expire'])
def test_intervening_change_during_stop_rejects_output(ctx, admitted, backend, change):
    def mutate():
        if change == 'edit':
            work.append_revision(admitted[0], parent_revision=admitted[1], files=FILES, **ctx)
        elif change == 'cancel':
            runs.request_cancel(admitted[2], **ctx)
        else:
            AgentRun.objects.filter(pk=admitted[2].pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    backend[2].change = mutate
    assert execute(admitted, ctx, backend).code == Code.UNCONFIRMED.value
    assert not Candidate.objects.exists()


def test_candidate_quota_failure_rolls_back_completion_and_audit(ctx, admitted, backend, settings):
    run, output = candidate_ready(admitted, ctx, backend)
    before = AuditLog.objects.filter(action='assistant.work_changed').count()
    settings.TRELLUM_WORK_CHAT_BYTES = admitted[1].byte_count + len(backend[1].output) - 1
    with pytest.raises(work.WorkLimitReached):
        finish(run, output, ctx)
    run.refresh_from_db()
    assert run.state == AgentRun.RUNNING and Reservation.objects.exists()
    assert not Candidate.objects.exists()
    assert AuditLog.objects.filter(action='assistant.work_changed').count() == before
    settings.TRELLUM_WORK_CHAT_BYTES += 1
    assert finish(run, output, ctx)
    with pytest.raises(work.WorkLimitReached):
        work.append_revision(admitted[0], parent_revision=admitted[1], files=FILES, **ctx)


def test_expiry_during_candidate_save_rolls_back_bytes(ctx, admitted, backend, monkeypatch):
    from apps.assistant import analysis_candidates
    run, output = candidate_ready(admitted, ctx, backend)
    original = analysis_candidates.admit
    def expire(*args, **kwargs):
        row = original(*args, **kwargs)
        AgentRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        # The completion fence also checks the in-memory clock against its
        # immutable lease expiry, as a real save taking too long would do.
        run_clock = run.lease_expires_at + timedelta(seconds=1)
        monkeypatch.setattr(runs.timezone, 'now', lambda: run_clock)
        return row
    monkeypatch.setattr(analysis_candidates, 'admit', expire)
    assert not finish(run, output, ctx)
    assert not Candidate.objects.exists() and Reservation.objects.exists()


@pytest.mark.parametrize('change', ['quarantine', 'bytes', 'termination', 'revision'])
def test_exact_output_binding(ctx, admitted, backend, change):
    run, output = candidate_ready(admitted, ctx, backend)
    if change == 'quarantine':
        output = replace(output, quarantine=replace(output.quarantine, request_sha256='f' * 64))
    elif change == 'bytes':
        artifact = replace(output.quarantine.artifacts[0], data=b'changed')
        output = replace(output, quarantine=replace(output.quarantine, artifacts=(artifact,)))
    elif change == 'termination':
        output = replace(output, termination=replace(output.termination, sandbox_id='other'))
    else:
        work.append_revision(admitted[0], parent_revision=admitted[1], files=FILES, **ctx)
    with pytest.raises(AnalysisError):
        finish(run, output, ctx)
    assert not Candidate.objects.exists() and Reservation.objects.exists()


def test_candidate_rotation_retention_and_erasure(ctx, admitted, backend, settings):
    assert execute(admitted, ctx, backend).code == 'succeeded'
    row = Candidate.objects.get()
    old = settings.SECRET_ENCRYPTION_KEY
    new = Fernet.generate_key().decode()
    settings.SECRET_ENCRYPTION_KEY = new + ',' + old
    from apps.core.management.commands.rotate_encryption import Command
    Command().handle()
    settings.SECRET_ENCRYPTION_KEY = new
    assert Candidate.objects.get().content == row.content
    settings.RETENTION = {**settings.RETENTION, "assistant_session_days": 30}
    work.keep_revision(admitted[0], admitted[1], **ctx)
    AssistantSession.objects.filter(pk=ctx['session'].pk).update(updated_at=timezone.now() - timedelta(days=60))
    purge_assistant_sessions()
    assert Candidate.objects.exists()
    work.discard_work(admitted[0], **ctx)
    assert not Candidate.objects.exists()


def test_unkept_candidate_expires_with_work(ctx, admitted, backend, settings):
    settings.RETENTION = {**settings.RETENTION, "assistant_session_days": 30}
    assert execute(admitted, ctx, backend).code == 'succeeded'
    AssistantSession.objects.filter(pk=ctx['session'].pk).update(updated_at=timezone.now() - timedelta(days=60))
    purge_assistant_sessions()
    assert not Candidate.objects.exists()


def test_governed_snapshots_and_actual_lineage(source_context, backend):
    studio, actor, session, grant = source_context
    ctx = dict(studio=studio, actor=actor, session=session)
    query = succeeded_query(ctx, grant)
    w, revision = work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    run, _ = runs.admit_run(w, revision, kind='analysis', idempotency_key='one', **ctx)
    assert backend[0].run_once(run, **ctx).code == 'succeeded'
    row = Candidate.objects.get()
    assert row.provenance == revision.provenance
    uploaded = calls(backend[1], 'POST', '/files/upload')[0][2]
    assert f'snapshots/{query.pk}.json'.encode() in uploaded
    assert b'password' not in uploaded and b'policy_fingerprint' not in uploaded


def test_additional_snapshot_revocation_prevents_dispatch(source_context, backend):
    studio, actor, session, grant = source_context
    ctx = dict(studio=studio, actor=actor, session=session)
    query = succeeded_query(ctx, grant)
    w, revision = work.create_work(files=FILES, **ctx)
    run, _ = runs.admit_run(w, revision, kind='analysis', idempotency_key='one', **ctx)
    controller, wire, _ = backend
    async def revoke(req):
        response = await wire(req)
        if req.method == 'POST' and req.url.path == '/v1/sandboxes':
            await sync_to_async(grant.users.clear)()
        return response
    controller._transport = httpx.MockTransport(revoke)
    with pytest.raises(AnalysisError):
        controller.run_once(run, source_query_ids=[query.pk], **ctx)
    assert not calls(wire, 'POST', '/v1/sandboxes')
    assert not calls(wire, 'POST', '/files/upload') and not Candidate.objects.exists()


@pytest.mark.heavy
def test_concurrent_receipt_intent_has_one_winner(ctx, admitted, backend):
    _, _, writer, attempt = prepared(admitted, ctx, backend)
    receipt = replace(attempt.receipt, phase=Phase.CREATING, mutations=('create',))
    writers = [replace(writer) for _ in range(4)]
    def save(item):
        try:
            item.save(receipt)
            return True
        except AnalysisError:
            return False
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(save, writers))
    assert results.count(True) == 1 and Record.objects.get().version == 2
    async_to_sync(attempt.close)()


@pytest.mark.heavy
def test_concurrent_candidates_share_org_quota(ctx, admitted, backend, settings):
    run1, out1 = candidate_ready(admitted, ctx, backend)
    second_ctx = ctx | {'session': AssistantSession.objects.create(user=ctx['actor'], studio=ctx['studio'], org=ctx['studio'].org, purpose='workspace')}
    w2, r2 = work.create_work(files=FILES, **second_ctx)
    run2, _ = runs.admit_run(w2, r2, kind='analysis', idempotency_key='two', **second_ctx)
    run2, out2 = candidate_ready((w2, r2, run2), second_ctx, backend)
    settings.TRELLUM_WORK_ORG_BYTES = admitted[1].byte_count + r2.byte_count + len(backend[1].output)
    def complete(args):
        run, output, scope = args
        try:
            return finish(run, output, scope)
        except work.WorkLimitReached:
            return False
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(complete, [(run1, out1, ctx), (run2, out2, second_ctx)]))
    assert results.count(True) == 1 and Candidate.objects.count() == 1
    assert Reservation.objects.count() == 1


@pytest.mark.parametrize('legacy', [False, True])
def test_cleanup_unknown_create_uses_only_exact_saved_receipt(ctx, admitted, backend, monkeypatch, legacy):
    run, request, writer, attempt = prepared(admitted, ctx, backend)
    saved = replace(attempt.receipt, phase=Phase.CREATING, mutations=('create',))
    writer.save(saved)
    async_to_sync(attempt.close)()
    if legacy:
        row = Record.objects.get(pk=run.pk)
        value = dict(row.receipt)
        value.pop('execution_contract')
        Record.objects.filter(pk=row.pk).update(receipt=value)
    backend[1].metadata = saved.metadata  # Remote create happened, response was lost.
    _mark_stop(run.pk, run.lease_token)
    def forbidden(*args, **kwargs):
        pytest.fail('Cleanup must not load or reconstruct executable inputs')
    monkeypatch.setattr(work, 'read_revision', forbidden)
    monkeypatch.setattr('apps.assistant.analysis_controller._request', forbidden)
    backend[0].conformance = None
    assert backend[0].recover()['confirmed'] == 1
    assert not Reservation.objects.exists()
    assert len(calls(backend[1], 'GET', '/v1/sandboxes')) == 1
    assert len(calls(backend[1], 'DELETE', '/sbx-1')) == 1
    assert not calls(backend[1], 'POST', '/v1/sandboxes')
    assert not calls(backend[1], 'POST', '/command')
    assert decode(Record.objects.get().receipt).request_sha256 == request.sha256


def test_expired_worker_recovery_uses_original_deadline_and_lease(ctx, admitted, backend):
    run, _, writer, attempt = prepared(admitted, ctx, backend)
    async_to_sync(attempt.create)()
    original = attempt.receipt
    async_to_sync(attempt.close)()
    AgentRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    backend[0].conformance.value = None
    assert backend[0].recover()['confirmed'] == 1
    saved = decode(Record.objects.get().receipt)
    assert saved.deadline == original.deadline and saved.identity == original.identity
    assert len(calls(backend[1], 'POST', '/v1/sandboxes')) == 1
    assert not calls(backend[1], 'POST', '/command')


@pytest.mark.parametrize('scope', ['user', 'studio', 'org', 'personal_data'])
def test_candidate_erasure_removes_finished_cleanup_history(ctx, admitted, backend, scope, rf):
    assert execute(admitted, ctx, backend).code == 'succeeded'
    assert Candidate.objects.exists() and Record.objects.exists()
    if scope == 'user':
        ctx['actor'].delete()
    elif scope == 'studio':
        ctx['studio'].delete()
    elif scope == 'org':
        ctx['studio'].org.delete()
    else:
        request = rf.post('/')
        request.user = ctx['actor']
        preview = personal_data.preview(ctx['actor'], ctx['studio'].org)
        assert preview
        personal_data.erase(request, ctx['actor'], ctx['studio'].org)
    assert not Candidate.objects.exists() and not Record.objects.exists()


def test_candidate_record_bound_applies_to_sources_and_candidates(ctx, admitted, backend, settings):
    run, output = candidate_ready(admitted, ctx, backend)
    settings.TRELLUM_WORK_CHAT_REVISIONS = 1
    with pytest.raises(work.WorkLimitReached):
        finish(run, output, ctx)
    assert not Candidate.objects.exists() and Reservation.objects.exists()


def test_candidate_does_not_load_on_metadata_list(ctx, admitted, backend, monkeypatch):
    assert execute(admitted, ctx, backend).code == 'succeeded'
    def forbidden(*args, **kwargs):
        pytest.fail('Candidate lists must not decrypt blobs')
    monkeypatch.setattr(Candidate._meta.get_field('content'), 'from_db_value', forbidden)
    assert len(list(list_candidates(admitted[0], **ctx))) == 1
    with pytest.raises(PermissionDenied):
        list_candidates(admitted[0], **(ctx | {'actor': type(ctx['actor']).objects.create_user(email='other@example.test', password='unused')}))


def test_cleanup_mismatched_remote_attempt_never_deletes(ctx, admitted, backend):
    run, _, writer, attempt = prepared(admitted, ctx, backend)
    async_to_sync(attempt.create)()
    async_to_sync(attempt.close)()
    backend[1].metadata = {**backend[1].metadata, 'trellum.attempt': str(uuid.uuid4())}
    backend[2].confirm = False  # Original attempt's termination is unknown.
    _mark_stop(run.pk, run.lease_token)
    assert backend[0].recover()['confirmed'] == 0
    assert Reservation.objects.exists() and not calls(backend[1], 'DELETE', '/sbx-1')


def test_cleanup_metadata_read_failure_does_not_consume_delete(ctx, admitted, backend):
    run, _, _, attempt = prepared(admitted, ctx, backend)
    async_to_sync(attempt.create)()
    async_to_sync(attempt.close)()
    _mark_stop(run.pk, run.lease_token)
    controller, wire, observer = backend
    observer.confirm = False
    lookup = ('GET', '/v1/sandboxes/sbx-1')
    wire.overrides[lookup] = httpx.ReadTimeout('temporary metadata lookup failure')
    assert controller.recover()['confirmed'] == 0
    assert Reservation.objects.exists()
    assert 'destroy' not in decode(Record.objects.get().receipt).mutations
    assert not calls(wire, 'DELETE', '/sbx-1')
    del wire.overrides[lookup]
    observer.confirm = True
    assert controller.recover()['confirmed'] == 1
    assert not Reservation.objects.exists()
    assert len(calls(wire, 'DELETE', '/sbx-1')) == 1
    assert controller.recover()['scanned'] == 0
    assert len(calls(wire, 'DELETE', '/sbx-1')) == 1


@pytest.mark.parametrize('independent_proof', [False, True])
def test_removed_sandbox_requires_independent_termination_proof(ctx, admitted, backend, independent_proof):
    from apps.runner.tests.test_analysis_opensandbox import response

    run, _, _, attempt = prepared(admitted, ctx, backend)
    async_to_sync(attempt.create)()
    async_to_sync(attempt.close)()
    _mark_stop(run.pk, run.lease_token)
    controller, wire, observer = backend
    observer.confirm = independent_proof
    wire.overrides[('GET', '/v1/sandboxes/sbx-1')] = response({'message': 'not found'}, status=404)
    assert controller.recover()['confirmed'] == int(independent_proof)
    assert Reservation.objects.exists() is not independent_proof
    assert len(observer.seen) == 1
    assert not calls(wire, 'DELETE', '/sbx-1') and not Candidate.objects.exists()
    saved = decode(Record.objects.get().receipt)
    assert 'destroy' not in saved.mutations and saved.stop_requested_at is None
    assert (saved.phase is Phase.TERMINATED) is independent_proof


def test_recovery_keyset_does_not_starve_later_orphans(ctx, admitted, backend, monkeypatch):
    run, _, writer, attempt = prepared(admitted, ctx, backend)
    async_to_sync(attempt.create)()
    async_to_sync(attempt.close)()
    _mark_stop(run.pk, run.lease_token)
    # An earlier reservation with no saved receipt cannot prove termination.
    orphan = uuid.UUID(int=1)
    Reservation.objects.create(id=orphan, organization_id=ctx['studio'].org_id,
        studio_id=ctx['studio'].pk, actor_id=ctx['actor'].pk, conversation_id=999999,
        started=True, stop_requested=True, lease_token=uuid.uuid4())
    monkeypatch.setattr(runs, 'RECOVERY_BATCH', 1)
    first = backend[0].recover()
    assert first == {'scanned': 1, 'confirmed': 0, 'after': orphan}
    second = backend[0].recover(after=first['after'])
    assert second == {'scanned': 1, 'confirmed': 1, 'after': run.pk}
    assert backend[0].recover(after=second['after'])['after'] is None
    assert Reservation.objects.filter(pk=orphan).exists()


def test_original_deadline_gates_candidate_despite_renewed_lease(ctx, admitted, backend, monkeypatch):
    run, output = candidate_ready(admitted, ctx, backend)
    deadline = decode(Record.objects.get().receipt).deadline
    AgentRun.objects.filter(pk=run.pk).update(lease_expires_at=deadline + timedelta(minutes=1))
    monkeypatch.setattr(runs.timezone, 'now', lambda: deadline + timedelta(seconds=1))
    with pytest.raises(AnalysisError):
        finish(run, output, ctx)
    assert not Candidate.objects.exists() and Reservation.objects.exists()


def test_conformance_revoked_at_stop_denies_candidate_but_allows_cleanup(ctx, admitted, backend):
    backend[2].change = lambda: setattr(backend[0].conformance, 'value', None)
    assert execute(admitted, ctx, backend).code == Code.UNCONFIRMED.value
    assert not Candidate.objects.exists() and not Reservation.objects.exists()
    assert len(calls(backend[1], 'DELETE', '/sbx-1')) == 1


def test_report_operation_and_immutable_layout(ctx, backend):
    from apps.runner.analysis_backend import Operation
    files = [{'path': 'reports/demo/generator.py', 'content': 'synthetic'},
             {'path': 'reports/demo/helper.py', 'content': 'helper'},
             {'path': 'reports/demo/report.yaml', 'content': 'name: Synthetic\n'}]
    w, revision = work.create_work(files=files, **ctx)
    run, _ = runs.admit_run(w, revision, kind='report', idempotency_key='report', **ctx)
    _, request, _ = _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
    assert request.operation is Operation.TRELLUM_BUILD
    assert request.input_revision == revision.pk
    assert [(f.path, f.data) for f in request.files] == [
        ('reports/report/generator.py', b'synthetic'), ('reports/report/helper.py', b'helper'),
        ('reports/report/report.yaml', b'name: Synthetic\n')]
    assert request.outputs[0].path == 'result.json'


@pytest.mark.parametrize('paths', [ ['helper.py'], ['generator.py', 'nested/generator.py'],
    ['nested/generator.py', 'helper.py'], ['generator.py', 'snapshots/helper.py'],
    ['generator.py', 'README.md'] ])
def test_incompatible_report_layout_rejected_before_claim(ctx, backend, paths):
    files = [{'path': p, 'content': 'pass'} for p in paths]
    files.append({'path': 'report.yaml', 'content': 'name: Synthetic\n'})
    w, revision = work.create_work(files=files, **ctx)
    run, _ = runs.admit_run(w, revision, kind='report', idempotency_key='bad', **ctx)
    with pytest.raises(AnalysisError):
        backend[0].run_once(run, **ctx)
    run.refresh_from_db()
    assert run.lease_token is None
    assert not backend[1].calls


@pytest.mark.parametrize('manifest', [
    'kind: analysis\n', 'disabled: true\n', 'name: [unterminated',
    'name: &private [*private]\n',
    'unused: ' + '[' * 600 + '0' + ']' * 600,
    'unused:\n' + '- 0\n' * 5001,
    'name: ' + 'x' * (64 * 1024),
    'unused: 2026-02-31\n',
])
def test_unsupported_report_manifest_rejected_before_claim(ctx, backend, manifest):
    w, revision = work.create_work(files=[
        {'path': 'generator.py', 'content': 'raise AssertionError("must not load")'},
        {'path': 'report.yaml', 'content': manifest},
    ], **ctx)
    run, _ = runs.admit_run(w, revision, kind='report', idempotency_key='manifest', **ctx)
    with pytest.raises(AnalysisError):
        backend[0].run_once(run, **ctx)
    run.refresh_from_db()
    assert run.lease_token is None
    assert not backend[1].calls


@pytest.mark.heavy
def test_metadata_pins_do_not_consume_snapshot_budget_or_add_queries(ctx, backend):
    from apps.assistant.authoring_access import report_pin
    from apps.reports.models import Report
    counts = []
    for size in (20, 200):
        rows = Report.objects.bulk_create([Report(studio=ctx['studio'], slug=f'pin-{size}-{i}') for i in range(size)])
        pins = [report_pin(row) for row in rows]
        w, revision = work.create_work(files=FILES, dependencies=pins, **ctx)
        run, _ = runs.admit_run(w, revision, kind='analysis', idempotency_key=f'pins-{size}', **ctx)
        with CaptureQueriesContext(connection) as capture:
            _, request, inherited = _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
        counts.append(len(capture))
        assert inherited == tuple(revision.provenance)
        assert len(request.files) == 1
        runs.request_cancel(run, **ctx)  # Accepted only; nothing was dispatched.
        rows[0].delete()
        with pytest.raises(PermissionDenied):
            _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
    assert counts[1] <= counts[0] + 1


@pytest.mark.parametrize("change", ["report", "missing-snapshot", "failed-snapshot"])
def test_mixed_snapshot_and_report_pins_fail_closed(source_context, backend, change):
    from apps.assistant.authoring_access import report_pin
    from apps.reports.models import Report
    studio, actor, session, grant = source_context
    context = dict(studio=studio, actor=actor, session=session)
    query = succeeded_query(context, grant)
    report = Report.objects.create(studio=studio, slug='mixed-lineage')
    w, revision = work.create_work(files=FILES, source_query_ids=[query.pk],
                                   dependencies=[report_pin(report)], **context)
    run, _ = runs.admit_run(w, revision, kind='analysis', idempotency_key='mixed', **context)
    identity = Identity(run.pk, uuid.uuid4(), 1)
    _, request, pins = _request(run, identity, backend[0].config, (), context)
    assert len(pins) == 2 and len(request.files) == 2
    if change == 'report':
        report.delete()
    elif change == 'missing-snapshot':
        query.delete()
    else:
        type(query).objects.filter(pk=query.pk).update(state='failed')
    with pytest.raises(PermissionDenied):
        _request(run, identity, backend[0].config, (), context)


def test_new_revision_mounts_only_selected_actual_snapshots(source_context, backend):
    studio, actor, session, grant = source_context
    ctx = dict(studio=studio, actor=actor, session=session)
    old = succeeded_query(ctx, grant)
    source, first = work.create_work(files=FILES, source_query_ids=[old.pk], **ctx)
    work.keep_revision(source, first, **ctx)
    fresh = succeeded_query(ctx, grant)
    second = work.append_revision(source, parent_revision=first, files=FILES, source_query_ids=[fresh.pk], **ctx)
    expire_query_result(old)
    run, _ = runs.admit_run(source, second, kind='analysis', idempotency_key='selected', **ctx)
    _, request, pins = _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
    assert {p['id'] for p in pins} == {str(old.pk), str(fresh.pk)}
    assert [f.path for f in request.files if f.path.startswith('snapshots/')] == [f'snapshots/{fresh.pk}.json']
    source.refresh_from_db()
    assert source.kept_revision_id == first.pk
    with pytest.raises(AnalysisError):
        _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, [old.pk], ctx)
    expire_query_result(fresh, clear_sql=False)
    with pytest.raises(work.WorkError, match='Needs input'):
        _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)


def test_legacy_null_preserves_mounting(source_context, backend):
    studio, actor, session, grant = source_context
    ctx = dict(studio=studio, actor=actor, session=session)
    query = succeeded_query(ctx, grant)
    source, first = work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    # Represents a pre-expansion row, without rewriting an existing revision.
    legacy = work.WorkRevision.objects.create(work=source, parent=first, number=2,
        content=first.content, byte_count=first.byte_count, file_count=first.file_count,
        source_hash=first.source_hash, source_kind=first.source_kind, provenance=first.provenance)
    run, _ = runs.admit_run(source, legacy, kind='analysis', idempotency_key='legacy', **ctx)
    _, request, _ = _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
    assert f'snapshots/{query.pk}.json' in [f.path for f in request.files]
