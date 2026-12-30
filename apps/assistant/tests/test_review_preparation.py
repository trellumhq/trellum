# ruff: noqa: F811
"""Exact operation recovery, fenced completion and bounded runner dispatch."""
import uuid
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import remote_verification as remote
from apps.assistant import remote_verify_process, review_views, work
from apps.assistant import review_preparation as prepare
from apps.assistant import source_review as reviews
from apps.assistant.models import (
    AssistantSession,
    RemoteVerification,
    ReviewPreparation,
    SourceReview,
)
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer,
    installed_package,
    trusted_install,
)
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.test_remote_verification import PROOF, prepared  # noqa: F401
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_confirmation import url
from apps.assistant.tests.test_source_review import FILES, setup_review  # noqa: F401
from apps.core.models import AuditLog
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db(transaction=True)


def admit(prepared, audience='private', identity=None):
    ctx, _, source, revision = prepared
    return prepare.admit(source, revision, audience=audience, identity=identity or uuid.uuid4(), **ctx)


def run():
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}) as process:
        prepare.process_next()
    return process


def test_atomic_idempotency_encryption_and_two_audiences(prepared):
    ctx, _, _source, _revision = prepared
    identity = uuid.uuid4()
    with pytest.raises(RuntimeError), transaction.atomic():
        admit(prepared, identity=identity)
        raise RuntimeError('rollback')
    assert not ReviewPreparation.objects.exists() and not RemoteVerification.objects.exists()
    one = admit(prepared, identity=identity)
    assert admit(prepared, identity=identity).pk == one.pk
    two = admit(prepared, audience='studio')
    assert one.verification_id != two.verification_id
    with pytest.raises(work.WorkError):
        admit(prepared, audience='studio', identity=identity)
    with connection.cursor() as cursor:
        cursor.execute('SELECT request FROM assistant_reviewpreparation WHERE id=%s', [one.pk])
        assert cursor.fetchone()[0].startswith('enc$1$')
    with pytest.raises(ValidationError):
        ReviewPreparation.objects.filter(pk=one.pk).update(request={})
    assert run().call_count == 2
    one.refresh_from_db(); two.refresh_from_db()
    assert one.state == two.state == 'done' and one.review_id != two.review_id
    assert reviews.read_review(one.review_id, **ctx)['remote_base_verified']
    assert not reviews.read_review(one.review_id, **ctx)['publishable']
    assert not reviews.read_review(one.review_id, **ctx)['confirmed']
    assert run().call_count == 0
    assert AuditLog.objects.filter(metadata__event='source_review_operation_admitted').count() == 2


def test_stored_success_restart_and_duplicate_completion(prepared):
    ctx = prepared[0]; row = admit(prepared)
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        remote.run_once(row.verification_id, **ctx)
    assert not SourceReview.objects.exists()
    with patch.object(remote_verify_process, 'run', side_effect=AssertionError('No second network check')):
        assert prepare.process_next()
        prepare.complete(row.pk, **ctx)
    assert SourceReview.objects.count() == 1
    assert prepare.read(row, **ctx)['state'] == 'done'


@pytest.mark.parametrize('change', ['cancel', 'erase', 'revision', 'config', 'candidate', 'authority', 'expiry'])
def test_late_materialization_is_fenced(prepared, assistant_config, change):
    ctx, repo, source, revision = prepared; row = admit(prepared)
    def observed(request, *, alive):
        if change == 'cancel': prepare.cancel(row, **ctx)
        elif change == 'erase': work.discard_work(source, **ctx)
        elif change == 'revision': work.append_revision(source, parent_revision=revision, files=FILES, **ctx)
        elif change == 'config': StudioRepo.objects.filter(pk=repo.pk).update(branch='changed')
        elif change == 'authority':
            assistant_config.actions_enabled = False; assistant_config.save()
        return {'state': 'success', 'proof': PROOF}
    with patch.object(remote_verify_process, 'run', side_effect=observed):
        remote.run_once(row.verification_id, **ctx)
    if change == 'expiry':
        RemoteVerification.objects.filter(pk=row.verification_id).update(fresh_until=timezone.now())
    with patch.object(prepare, '_candidate', return_value=uuid.uuid4()) if change == 'candidate' else patch.object(prepare, '_candidate', wraps=prepare._candidate):
        prepare.process_next()
    assert not SourceReview.objects.exists()
    assert not ReviewPreparation.objects.filter(pk=row.pk, state='done').exists()


@pytest.mark.parametrize('state', ['unsupported', 'collision', 'failure'])
def test_terminal_failures_never_replay_or_downgrade(prepared, state):
    ctx = prepared[0]
    previous = admit(prepared); run(); previous.refresh_from_db()
    failed = admit(prepared)
    with patch.object(remote_verify_process, 'run', return_value={'state': state}) as process:
        prepare.process_next(); prepare.process_next()
        assert process.call_count == 1
    assert prepare.read(failed, **ctx)['state'] == state
    assert SourceReview.objects.count() == 1
    assert reviews.read_review(previous.review_id, **ctx)['snapshot']['schema'] == 2


def test_exact_expiration_invalidate_consent_and_no_renewal(prepared):
    ctx = prepared[0]; row = admit(prepared); run(); row.refresh_from_db()
    result = reviews.confirm_disclosure(row.review_id, displayed_digest=SourceReview.objects.get(pk=row.review_id).digest, **ctx)
    assert result['confirmed']
    proof = RemoteVerification.objects.get(pk=row.verification_id)
    with patch('django.utils.timezone.now', return_value=proof.fresh_until):
        assert prepare.read(row, **ctx)['state'] == 'stale'
        current = reviews.read_review(row.review_id, **ctx)
        assert not current['confirmed'] and not current['remote_base_verified']
    assert run().call_count == 0 and RemoteVerification.objects.count() == 1


def test_actor_chat_studio_and_metadata_recovery(prepared, login, member, other_studio):
    ctx, _, source, revision = prepared; row = admit(prepared)
    for changed in (ctx | {'actor': member}, ctx | {'studio': other_studio}, ctx | {'session': AssistantSession.objects.create(
            user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])}):
        with pytest.raises(PermissionDenied): prepare.read(row, **changed)
        with pytest.raises(PermissionDenied): prepare.cancel(row, **changed)
    client = login(ctx['actor'])
    with patch.object(remote_verify_process, 'run', side_effect=AssertionError('No request IO')):
        endpoint = url(ctx, 'assistant-source-review-create', work_id=source.pk)
        body = {'revision': str(revision.pk), 'audience': 'private', 'operation_id': str(row.pk)}
        response = client.post(endpoint, body, content_type='application/json')
        assert response.status_code == 202, response.content
        status_url = response.json()['status_url']
        assert status_url.startswith('/') and not status_url.startswith('//')
        assert client.get(status_url).json()['operation_id'] == str(row.pk)
        with CaptureQueriesContext(connection) as queries:
            status = client.get(url(ctx, 'assistant-source-review-work-status', work_id=source.pk), {'operation': str(row.pk)})
        assert status.json()['operation_ids'] == [str(row.pk)]
        assert not any('"request"' in q['sql'] or '"content"' in q['sql'] or '"state" FROM "assistant_assistantsession"' in q['sql'] for q in queries)
    assert client.post(endpoint, body | {'remote_sha': 'a' * 40}, content_type='application/json').status_code == 409
    assert client.post(url(ctx, 'assistant-source-review-operation-cancel', operation_id=row.pk), {}, content_type='application/json').status_code == 200
    assert client.get(status_url).json()['state'] == 'cancelled'
    assert run().call_count == 0


@pytest.mark.parametrize('revoke', [False, True])
def test_http_contention_retry_rechecks_authority(prepared, login, revoke):
    from apps.orgs.models import OrgAssistantConfig
    ctx, _, source, revision = prepared
    client = login(ctx['actor'])
    endpoint = url(ctx, 'assistant-source-review-create', work_id=source.pk)
    body = {'revision': str(revision.pk), 'audience': 'private', 'operation_id': str(uuid.uuid4())}
    original = reviews._lock_scope
    attempts = []
    def lock():
        attempts.append(True)
        if len(attempts) == 1:
            raise reviews.ReviewBusy('Synthetic contention')
        return original()
    def after_rollback(_delay):
        assert not connection.in_atomic_block
        assert not ReviewPreparation.objects.exists() and not RemoteVerification.objects.exists()
        if revoke:
            OrgAssistantConfig.objects.filter(org=ctx['studio'].org).update(actions_enabled=False)
    with patch.object(reviews, '_lock_scope', side_effect=lock), patch.object(review_views, 'sleep', side_effect=after_rollback) as pause:
        response = client.post(endpoint, body, content_type='application/json')
    pause.assert_called_once()
    assert response.status_code == (403 if revoke else 202)
    assert ReviewPreparation.objects.count() == RemoteVerification.objects.count() == (0 if revoke else 1)
    assert AuditLog.objects.filter(metadata__event='source_review_operation_admitted').count() == (0 if revoke else 1)


@pytest.mark.parametrize('clock', ['fixed', 'expired'])
def test_http_contention_retry_has_count_and_time_bounds(prepared, login, clock):
    ctx, _, source, revision = prepared
    client = login(ctx['actor'])
    endpoint = url(ctx, 'assistant-source-review-create', work_id=source.pk)
    body = {'revision': str(revision.pk), 'audience': 'private', 'operation_id': str(uuid.uuid4())}
    with patch.object(reviews, '_lock_scope', side_effect=reviews.ReviewBusy('Synthetic contention')) as lock, \
            patch.object(review_views, 'sleep') as pause, \
            patch.object(review_views, 'monotonic', **({'return_value': 0} if clock == 'fixed' else {'side_effect': [0, 2]})):
        response = client.post(endpoint, body, content_type='application/json')
    assert response.status_code == 409
    assert lock.call_count == (review_views.BUSY_RETRIES + 1 if clock == 'fixed' else 1)
    assert pause.call_count == (review_views.BUSY_RETRIES if clock == 'fixed' else 0)
    assert not ReviewPreparation.objects.exists() and not RemoteVerification.objects.exists()


def test_http_unknown_result_after_commit_is_not_retried(prepared, login):
    ctx, _, source, revision = prepared
    client = login(ctx['actor'])
    endpoint = url(ctx, 'assistant-source-review-create', work_id=source.pk)
    body = {'revision': str(revision.pk), 'audience': 'private', 'operation_id': str(uuid.uuid4())}
    original = prepare.admit
    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('Synthetic lost result after commit')
    with patch.object(prepare, 'admit', side_effect=lost) as write, pytest.raises(RuntimeError, match='Synthetic lost result'):
        client.post(endpoint, body, content_type='application/json')
    write.assert_called_once()
    assert ReviewPreparation.objects.count() == RemoteVerification.objects.count() == 1
    status = client.get(url(ctx, 'assistant-source-review-work-status', work_id=source.pk), {'operation': body['operation_id']})
    assert status.json()['operation_ids'] == [body['operation_id']]


def test_routing_batch_pending_ttl_and_shutdown(prepared):
    ctx, _, _, _ = prepared; row = admit(prepared)
    with patch.object(remote_verify_process, 'run') as process:
        assert not prepare.process_next(pools=['unmatched'])
        process.assert_not_called()
        stop = Event(); stop.set()
        prepare.process_next(shutdown=stop)
        process.assert_not_called()
    RemoteVerification.objects.filter(pk=row.verification_id).update(accepted_until=timezone.now() - timedelta(seconds=1))
    assert run().call_count == 0
    assert prepare.read(row, **ctx)['state'] == 'failure'
    assert prepare.start_for_worker(is_runner=False, pools=[]) is None


def test_audit_failure_rolls_back_admission_and_completion(prepared):
    with patch.object(prepare, 'audit_system', return_value=None), pytest.raises(work.WorkError):
        admit(prepared)
    assert not ReviewPreparation.objects.exists() and not RemoteVerification.objects.exists()
    row = admit(prepared)
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        remote.run_once(row.verification_id, **prepared[0])
    with patch.object(prepare, 'audit_system', return_value=None), pytest.raises(work.WorkError):
        prepare.complete(row.pk, **prepared[0])
    assert not SourceReview.objects.exists()
    prepare.complete(row.pk, **prepared[0])
    assert SourceReview.objects.count() == 1


@pytest.mark.heavy
def test_two_workers_materialize_once_and_do_not_dispatch_internal_checks(prepared):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections
    row = admit(prepared)
    remote.admit(prepared[2], prepared[3], selected_paths=[f['path'] for f in FILES],
        slug='fresh', idempotency_key='internal-not-dispatched', **prepared[0])
    barrier = Barrier(2)
    def worker():
        try:
            barrier.wait(timeout=5)
            try:
                return prepare.process_next()
            except reviews.ReviewBusy:
                return False
        finally:
            connections.close_all()
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}) as process:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: worker(), range(2)))
        assert any(results)
        prepare.process_next()  # Finish durable success if completion contended.
        assert process.call_count == 1
    row.refresh_from_db()
    assert row.state == 'done' and SourceReview.objects.count() == 1
    assert RemoteVerification.objects.get(key='internal-not-dispatched').state == 'pending'


@pytest.mark.heavy
def test_shutdown_reaps_before_releasing_capacity_and_closes_thread(prepared, monkeypatch):
    import subprocess
    import sys
    from threading import Event

    from apps.assistant.models import RemoteVerificationSlot
    launched, children = Event(), []
    real = subprocess.Popen
    def launch(*args, **kwargs):
        child = real(*args, **kwargs); children.append(child); launched.set(); return child
    monkeypatch.setattr(remote_verify_process.subprocess, 'Popen', launch)
    monkeypatch.setattr(remote_verify_process, 'command', lambda: [sys.executable, '-I', '-B', '-c', 'import time; time.sleep(60)'])
    row = admit(prepared)
    thread = prepare.start_for_worker(is_runner=True, pools=[])
    try:
        assert launched.wait(5)
        assert RemoteVerificationSlot.objects.count() == 1
    finally:
        thread.stop()
    assert not thread.is_alive() and all(child.returncode is not None for child in children)
    assert not RemoteVerificationSlot.objects.exists()
    assert prepare.read(row, **prepared[0])['state'] in ('failure', 'stale')


@pytest.mark.heavy
def test_sql_batch_and_status_cost_are_bounded(prepared):
    _ctx, _, source, _ = prepared
    for _ in range(6): admit(prepared)
    with patch.object(prepare, 'BATCH', 2), patch.object(remote_verify_process, 'run', return_value={'state': 'failure'}) as process:
        prepare.process_next()
        assert process.call_count == 2
    assert ReviewPreparation.objects.filter(state='pending').count() == 4
    with CaptureQueriesContext(connection) as queries:
        ids = list(ReviewPreparation.objects.filter(work=source).order_by('-created_at', '-pk').values_list('pk', flat=True)[:32])
    assert len(ids) == 6 and len(queries) == 1
    assert 'LIMIT 32' in queries[0]['sql'] and '"request"' not in queries[0]['sql']


@pytest.mark.heavy
def test_shutdown_wait_is_bounded_without_releasing_uncertain_slot(prepared, monkeypatch):
    import sys
    from threading import Thread

    from apps.assistant.models import RemoteVerificationSlot

    entered, release, stopped = Event(), Event(), Event()
    def stalled_read(*args):
        entered.set()
        return release.wait(10)
    monkeypatch.setattr(remote, '_alive', stalled_read)
    monkeypatch.setattr(remote_verify_process, 'command', lambda: [sys.executable, '-I', '-B', '-c', 'import time; time.sleep(60)'])
    monkeypatch.setattr(remote_verify_process, 'TIMEOUT', 1)
    monkeypatch.setattr(prepare, 'SHUTDOWN_WAIT', .1)
    row = admit(prepared)
    thread = prepare.start_for_worker(is_runner=True, pools=[])
    def stop():
        thread.stop()
        stopped.set()
    stopper = Thread(target=stop)
    try:
        assert entered.wait(5)
        stopper.start()
        assert stopped.wait(2)
        assert thread.is_alive()
        assert RemoteVerificationSlot.objects.filter(verification=row.verification_id).exists()
    finally:
        release.set()
        if stopper.ident is not None:
            stopper.join(timeout=5)
        thread.shutdown.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert not RemoteVerificationSlot.objects.exists()


def test_revoked_source_blocks_operation_but_allows_cancellation(source_context, assistant_config):
    from apps.assistant.tests.test_private_work import succeeded_query
    studio, actor, session, grant = source_context
    assistant_config.actions_enabled = True; assistant_config.save()
    ctx = {'studio': studio, 'actor': actor, 'session': session}
    repo = ready_repo(studio=studio, repo_url='https://github.com/owner/repository', auth_method='none')
    query = succeeded_query(ctx, grant)
    source, revision = work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    row = admit((ctx, repo, source, revision))
    grant.users.clear()
    with pytest.raises(PermissionDenied): prepare.read(row, **ctx)
    assert run().call_count == 0
    assert ReviewPreparation.objects.get(pk=row.pk).state == 'stale'
    prepare.cancel(row, **ctx)
    assert ReviewPreparation.objects.get(pk=row.pk).state == 'cancelled'


def test_candidate_revocation_is_rechecked_before_network(prepared, backend):
    from apps.assistant.tests.test_build_evidence import executed
    ctx, repo, _, _ = prepared
    source, revision, candidate = executed(ctx, backend)
    row = admit((ctx, repo, source, revision))
    assert row.request['candidate_binding']
    from apps.assistant.models import AgentRun
    AgentRun.objects.filter(pk=candidate.run_id).update(cancel_requested=True)
    with pytest.raises(PermissionDenied): prepare.read(row, **ctx)
    assert run().call_count == 0
    assert ReviewPreparation.objects.get(pk=row.pk).state == 'stale'


def test_waiting_previews_do_not_starve_ready_preparations(prepared, backend, fast_renderer, settings):
    from apps.assistant import private_preview
    from apps.assistant.tests.test_build_evidence import executed
    settings.TRELLUM_WORK_CHAT_BYTES = 256 * 1024 * 1024
    settings.TRELLUM_WORK_ORG_BYTES = 512 * 1024 * 1024
    ctx, repo, _, _ = prepared
    source, revision, candidate = executed(ctx, backend)
    waiting = []
    for _ in range(2):
        row = prepare.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
        assert row.request['preview_preparation'] is not None
        with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
            remote.run_once(row.verification_id, **ctx)
        waiting.append(row)
    assert all(remote.read(r.verification_id, **ctx)['state'] == 'success' for r in waiting)
    # 3rd preparation has no waiting preview (or fresh work) and must not be starved by the 2 waiting rows.
    source2, rev2 = work.create_work(files=FILES, **ctx)
    ready_row = prepare.admit(source2, rev2, audience='studio', identity=uuid.uuid4(), **ctx)
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        assert prepare.process_next() is True
    ready_row.refresh_from_db()
    assert ready_row.state == 'done'
    assert all(ReviewPreparation.objects.get(pk=r.pk).state == 'pending' for r in waiting)
    assert private_preview.run_once() is True
