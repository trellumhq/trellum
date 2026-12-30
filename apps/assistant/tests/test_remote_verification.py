"""Durable PostgreSQL authority, lease and immutable-review binding fences."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import remote_verification as verify
from apps.assistant import remote_verify_process, work
from apps.assistant import source_review as reviews
from apps.assistant.models import (
    AssistantSession,
    RemoteVerification,
    RemoteVerificationSlot,
)
from apps.assistant.tests.test_remote_verify_http import (  # noqa: F401
    responses,
    transport,
)
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_review import FILES, setup_review  # noqa: F401
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db(transaction=True)
PATHS = [f['path'] for f in FILES]
PROOF = {'schema': 1, 'provider': 'github', 'api_version': '2026-03-10', 'hash_algorithm': 'sha1',
    'repository': {'id': 12, 'node_id': 'R_12', 'owner_id': 3}, 'base': 'a' * 40,
    'root_tree': 'b' * 40, 'reports_tree': 'c' * 40, 'path': 'reports/fresh',
    'absence': 'complete_reports_tree_without_target'}


def test_idle_recovery_leaves_private_review_writes_available():
    with patch.object(reviews, '_lock_scope') as acquire:
        assert verify.recover() == 0
    acquire.assert_not_called()


@pytest.fixture
def prepared(setup_review):  # noqa: F811 - imported pytest fixture
    ctx, repo, w, r = setup_review
    repo = ready_repo(ctx['studio'], repo_url='https://github.com/owner/repository.git', branch='main')
    return ctx, repo, w, r


def admit(prepared, key='synthetic'):
    ctx, _repo, w, r = prepared
    return verify.admit(w, r, selected_paths=PATHS, slug='fresh', idempotency_key=key, **ctx)


def success(prepared, key='synthetic'):
    row = admit(prepared, key)
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        assert verify.run_once(row, **prepared[0]) == row.pk
    row.refresh_from_db()
    assert row.state == 'success'
    return row


def review(prepared, verification=None):
    ctx, _repo, w, r = prepared
    return reviews.create_review(w, r, selected_paths=PATHS, slug='fresh',
        audience={'audience': 'private', 'grants': []}, verification=verification, **ctx)


def test_hosted_verification_reads_without_a_write_grant(prepared, monkeypatch):
    from django.db import connection
    from apps.studios import provider_api
    from apps.studios.provider_models import StudioRepoProviderCredential

    ctx, _, _, _ = prepared
    repo = ready_repo(ctx['studio'], auth_method='hosted')
    StudioRepoProviderCredential.objects.create(
        repo=repo, provider='github', repository_key='owner/repository',
        installation_id=17, github_repo_id=12, publish_granted=False,
    )
    monkeypatch.setattr(provider_api, 'config', lambda name: {'write': False})

    def mint(installation_id, repo_id, *, write=False):
        assert not connection.in_atomic_block and not write
        assert (installation_id, repo_id) == (17, 12)
        return 'synthetic-read-token'

    def transport(request, *, alive):
        assert alive() and request['token'] == 'synthetic-read-token'
        return {'state': 'success', 'proof': PROOF}

    monkeypatch.setattr(provider_api, 'mint_github_token', mint)
    monkeypatch.setattr(remote_verify_process, 'run', transport)
    row = admit(prepared)
    assert row.state == 'pending'
    assert verify.run_once(row, **ctx) == row.pk
    row.refresh_from_db()
    assert row.state == 'success'


def test_success_new_snapshot_and_legacy_consent_unchanged(prepared, transport):  # noqa: F811 - imported pytest fixture
    ctx, repo, _w, _r = prepared
    legacy = review(prepared)
    old = reviews.confirm_disclosure(legacy, displayed_digest=legacy.digest, **ctx)
    row = admit(prepared)
    def observed(request, *, alive):
        assert alive()
        values = responses()
        values[2]['ref'] = values[-1]['ref'] = 'refs/heads/main'
        return {'state': 'success', 'proof': transport[0](values, request)}
    with patch.object(remote_verify_process, 'run', side_effect=observed):
        verify.run_once(row, **ctx)
    assert admit(prepared).pk == row.pk
    current = review(prepared, row.pk)
    read = reviews.read_review(current, **ctx)
    assert not read['confirmed'] and read['publishable'] is False and read['remote_base_verified']
    assert read['snapshot']['schema'] == 2 and read['snapshot']['expected_base'] == PROOF['base']
    assert read['snapshot']['evidence']['remote_base'] == 'verified_absent_target_v1'
    assert 'observed_remote_head' not in read['snapshot']['destination']
    assert reviews.read_review(legacy, **ctx)['snapshot'] == old['snapshot']
    assert reviews.read_review(legacy, **ctx)['confirmed']
    assert reviews.confirm_disclosure(current, displayed_digest=current.digest, **ctx)['confirmed']
    StudioRepo.objects.filter(pk=repo.pk).update(remote_sha='d' * 40, remote_checked_at=timezone.now(), last_synced_sha='e' * 40, verified_sha='e' * 40)
    assert reviews.read_review(current, **ctx)['confirmed']  # Cached sync observations are independent.
    assert reviews.read_review(legacy, **ctx)['status'] == 'stale'
    verify.cancel(row, **ctx)
    after = reviews.read_review(current, **ctx)
    assert after['status'] == 'stale' and not after['confirmed'] and not after['remote_base_verified']
    assert RemoteVerification.objects.get(pk=row.pk).proof is None


def test_encrypted_minimal_records_no_credentials_or_source_values(prepared):
    ctx, repo, _w, _r = prepared
    ready_repo(ctx['studio'], auth_method='https_token', token='private-synthetic-token')
    row = admit(prepared)
    def process(request, *, alive):
        assert request['token'] == 'private-synthetic-token' and alive()
        assert 'Synthetic' not in str(request) and 'generator.py' not in str(request)
        assert not connection.in_atomic_block
        return {'state': 'success', 'proof': PROOF}
    with patch.object(remote_verify_process, 'run', side_effect=process):
        verify.run_once(row, **ctx)
    row.refresh_from_db()
    assert 'private-synthetic-token' not in str(row.request) + str(row.proof)
    with connection.cursor() as cursor:
        cursor.execute('SELECT request,proof FROM assistant_remoteverification WHERE id=%s', [row.pk])
        raw = cursor.fetchone()
    assert all(v.startswith('enc$1$') for v in raw)
    assert all('reports/fresh' not in v and 'private-synthetic-token' not in v and 'Synthetic' not in v for v in raw)
    assert not RemoteVerificationSlot.objects.exists()
    with pytest.raises(ValidationError):
        RemoteVerification.objects.filter(pk=row.pk).update(digest='0' * 64)
    row.digest = '0' * 64
    with pytest.raises(ValidationError):
        row.save()


@pytest.mark.parametrize('change', ['source', 'config_aba', 'repo_replace', 'authority', 'expiry', 'proof_delete'])
def test_bound_evidence_refuses_changed_or_expired_inputs(prepared, change, assistant_config):
    ctx, repo, w, r = prepared
    row = success(prepared)
    current = review(prepared, row)
    identifier = row.pk
    if change == 'source':
        work.append_revision(w, parent_revision=r, files=FILES, **ctx)
    elif change == 'config_aba':
        StudioRepo.objects.filter(pk=repo.pk).update(branch='other')
        StudioRepo.objects.filter(pk=repo.pk).update(branch='main')
    elif change == 'repo_replace':
        url = repo.repo_url
        repo.delete()
        ready_repo(studio=ctx['studio'], repo_url=url, branch='main', auth_method='none')
    elif change == 'authority':
        assistant_config.actions_enabled = False
        assistant_config.save()
        with pytest.raises(PermissionDenied):
            verify.read(row, **ctx)
        with pytest.raises(PermissionDenied):
            reviews.read_review(current, **ctx)
        return
    elif change == 'expiry':
        RemoteVerification.objects.filter(pk=row.pk).update(fresh_until=timezone.now() - timedelta(seconds=1))
    else:
        row.delete()
    assert reviews.read_review(current, **ctx)['status'] == 'stale'
    with pytest.raises((work.WorkError, PermissionDenied)):
        review(prepared, identifier)


def test_same_author_chat_tenant_and_selection(prepared, member, other_studio):
    ctx, _repo, w, r = prepared
    row = success(prepared)
    for changed in (ctx | {'actor': member}, ctx | {'studio': other_studio}, ctx | {'session': AssistantSession.objects.create(
            user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])}):
        with pytest.raises(PermissionDenied):
            verify.read(row, **changed)
    w2, r2 = work.create_work(files=FILES, **ctx)
    with pytest.raises(work.WorkError):
        verify.resolve(row, source=w2, revision=r2, selected_paths=PATHS, slug='fresh', **ctx)
    with pytest.raises(work.WorkError):
        verify.admit(w, r, selected_paths=PATHS[:1], slug='fresh', idempotency_key='subset', **ctx)


def test_admission_idempotency_quota_ttl_and_unsupported(prepared):
    ctx, repo, _w, _r = prepared
    first = admit(prepared)
    assert admit(prepared).pk == first.pk
    StudioRepo.objects.filter(pk=repo.pk).update(branch='other')
    with pytest.raises(work.WorkError):
        admit(prepared)
    ready_repo(ctx['studio'], branch='other')
    with patch.object(verify, 'MAX_CHAT', 1), pytest.raises(work.WorkLimitReached):
        admit(prepared, 'another')
    RemoteVerification.objects.filter(pk=first.pk).update(accepted_until=timezone.now() - timedelta(seconds=1))
    verify.recover()
    assert verify.run_once(first, **ctx) is None
    first.refresh_from_db()
    assert first.state == 'failure'
    ready_repo(ctx['studio'], repo_url='https://enterprise.invalid/owner/repository')
    unsupported = admit(prepared, 'unsupported')
    assert unsupported.state == 'unsupported'
    with patch.object(remote_verify_process, 'run') as process:
        assert verify.run_once(unsupported, **ctx) is None
        process.assert_not_called()


@pytest.mark.parametrize('change', ['cancel', 'erase', 'source', 'config', 'lease', 'authority'])
def test_final_result_fenced_and_capacity_held_until_reap(prepared, change, assistant_config):
    ctx, repo, w, r = prepared
    row = admit(prepared)
    def process(request, *, alive):
        assert RemoteVerificationSlot.objects.count() == 1
        if change == 'cancel':
            verify.cancel(row, **ctx)
        elif change == 'erase':
            work.discard_work(w, **ctx)
        elif change == 'source':
            work.append_revision(w, parent_revision=r, files=FILES, **ctx)
        elif change == 'config':
            StudioRepo.objects.filter(pk=repo.pk).update(branch='other')
        elif change == 'lease':
            RemoteVerification.objects.filter(pk=row.pk).update(lease_until=timezone.now() - timedelta(seconds=1))
        else:
            assistant_config.actions_enabled = False
            assistant_config.save()
        assert RemoteVerificationSlot.objects.count() == 1
        return {'state': 'success', 'proof': PROOF}
    with patch.object(remote_verify_process, 'run', side_effect=process):
        verify.run_once(row, **ctx)
    assert not RemoteVerificationSlot.objects.exists()
    assert not RemoteVerification.objects.filter(pk=row.pk, state='success').exists()
    assert not RemoteVerification.objects.filter(pk=row.pk, state='running').exists()


def test_expired_claim_is_not_rerun_and_old_attempt_cannot_complete(prepared):
    ctx, _repo, _w, _r = prepared
    row = admit(prepared)
    claimed = verify._claim(row, 0, ctx)
    assert claimed
    running, _ = claimed
    past = timezone.now() - timedelta(seconds=1)
    RemoteVerificationSlot.objects.update(deadline=past)
    RemoteVerification.objects.filter(pk=row.pk).update(lease_until=past)
    verify.recover()
    assert not RemoteVerificationSlot.objects.exists()
    with patch.object(remote_verify_process, 'run') as process:
        assert verify.run_once(row, **ctx) is None
        process.assert_not_called()
    verify._finish(row.pk, running.attempt, running.digest, 0, {'state': 'success', 'proof': PROOF}, ctx)
    assert RemoteVerification.objects.get(pk=row.pk).state == 'failure'


def test_private_source_policy_revocation(source_context, assistant_config):  # noqa: F811 - imported pytest fixture
    from apps.assistant.tests.test_private_work import succeeded_query
    studio, actor, session, grant = source_context
    assistant_config.actions_enabled = True
    assistant_config.save()
    ctx = {'studio': studio, 'actor': actor, 'session': session}
    repo = ready_repo(studio=studio, repo_url='https://github.com/owner/repository', auth_method='none')
    query = succeeded_query(ctx, grant)
    w, r = work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    row = success((ctx, repo, w, r))
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        verify.read(row, **ctx)
    verify.cancel(row, **ctx)
    assert RemoteVerification.objects.get(pk=row.pk).state == 'cancelled'


def test_retention_erasure_and_unbound_success_cannot_inject_proof(prepared):
    ctx, _repo, _w, _r = prepared
    row = success(prepared)
    RemoteVerification.objects.filter(pk=row.pk).update(retain_until=timezone.now() - timedelta(seconds=1))
    assert verify.read(row, **ctx)['state'] == 'stale'
    assert verify.recover() == 1
    row = success(prepared, 'new')
    RemoteVerification.objects.filter(pk=row.pk).update(proof=PROOF | {'temp_clone_token': 'forbidden'})
    with pytest.raises(verify.Refused):
        verify.read(row, **ctx)


@pytest.mark.heavy
def test_concurrent_admission_is_atomic(prepared):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections
    _ctx, _repo, _w, _r = prepared
    barrier = Barrier(2)
    def concurrent(key):
        close_old_connections()
        try:
            barrier.wait(timeout=3)
            try:
                return str(admit(prepared, key).pk)
            except work.WorkError:
                return None  # Nonblocking lock contention/capacity is explicit.
        finally:
            connection.close()
    with patch.object(verify, 'MAX_PENDING', 1), ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(concurrent, ['one', 'two']))
    assert sum(v is not None for v in results) == 1
    assert RemoteVerification.objects.count() == 1
    RemoteVerification.objects.all().delete()
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(concurrent, ['same', 'same']))
    assert RemoteVerification.objects.count() == 1
    assert len({v for v in results if v is not None}) == 1
    assert str(admit(prepared, 'same').pk) in results


@pytest.mark.heavy
def test_live_controller_slot_survives_erasure_and_expired_recovery(prepared):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections
    ctx, _repo, w, _r = prepared
    row = admit(prepared)
    started, release = Event(), Event()
    def process(request, *, alive):
        started.set()
        assert release.wait(5)
        return {'state': 'success', 'proof': PROOF}
    def worker():
        close_old_connections()
        try:
            return verify.run_once(row.pk, **ctx)
        finally:
            connection.close()
    with patch.object(remote_verify_process, 'run', side_effect=process), ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        try:
            assert started.wait(5)
            work.discard_work(w, **ctx)
            RemoteVerificationSlot.objects.update(deadline=timezone.now() - timedelta(seconds=1))
            verify.recover()
            assert RemoteVerificationSlot.objects.count() == 1  # Owned session lock defeats expiry.
        finally:
            release.set()
        future.result(timeout=5)
    assert not RemoteVerificationSlot.objects.exists()
