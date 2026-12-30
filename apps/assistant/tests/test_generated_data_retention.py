"""Synthetic PostgreSQL payload expiry; no providers or cleanup registration."""
from datetime import timedelta
import uuid

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, models, transaction
from django.utils import timezone

from apps.assistant import generated_data_retention as expiry, private_preview, work, storage
from apps.assistant.analysis_models import AnalysisCandidate
from apps.assistant.candidate_access import read_candidate
from apps.assistant.native_activation_models import PrivatePublicationOutput
from apps.assistant.payload_tombstones import GeneratedDataExpired
from apps.assistant.preview_models import PreparedPreview, PreviewPreparation
from apps.assistant.review_models import SourceReview
from apps.assistant.source_models import SourceQuery
from apps.assistant.storage_models import ChatStorageReservation
from apps.assistant.tests.test_private_work import ctx, succeeded_query  # noqa: F401
from apps.assistant.tests.test_source_access import ready_source_context as source_context  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
from apps.core.models import OpsState

pytestmark = pytest.mark.django_db


@pytest.fixture
def policy(monkeypatch):
    value = expiry.Policy('synthetic-v1', 7, timezone.now() - timedelta(days=1))
    monkeypatch.setattr(expiry, '_effective_policy', lambda org: value)
    return value


def aged(ctx, *, days=8):
    source, revision, candidate = synthetic_candidate(ctx)
    # Test-only historical setup. Ordinary managers must reject this mutation.
    models.QuerySet.update(AnalysisCandidate.objects.filter(pk=candidate.pk),
                           created_at=timezone.now() - timedelta(days=days))
    candidate.refresh_from_db()
    storage.release(ctx['session'], provider=True)
    return source, revision, candidate


def copies(ctx, source, revision, candidate):
    binding = read_candidate(candidate, max_bytes=1024 * 1024, **ctx)[3]
    job = PreviewPreparation.objects.create(candidate=candidate, idempotency_key='synthetic',
        binding=binding, renderer='synthetic', state='ready', finished_at=timezone.now())
    preview = PreparedPreview.objects.create(preparation=job, candidate=candidate, revision=revision,
        binding=job.binding, renderer=job.renderer, title='Synthetic', content={'synthetic': 'payload'}, byte_count=23)
    review = SourceReview.objects.create(work=source, revision=revision, digest='c' * 64,
        content={}, byte_count=2, expires_at=timezone.now() - timedelta(seconds=1))
    staged = PrivatePublicationOutput.objects.create(receipt_identity=uuid.uuid4(), review=review,
        candidate=candidate, audience='studio', content={'synthetic': 'staged'}, digest='d' * 64,
        byte_count=22, expires_at=review.expires_at)
    source.kept_revision, source.kept_preview = revision, preview
    source.save(update_fields=['kept_revision', 'kept_preview'])
    return job, preview, staged


def sweep(ctx, **kwargs):
    return expiry.sweep_page(org_id=ctx['studio'].org_id, **kwargs)


def finish_pass(ctx):
    pages = []
    for _ in range(10):
        page = sweep(ctx)
        pages.append(page)
        if page['complete']:
            return pages
    pytest.fail('Sweep did not finish its bounded pass')


def test_inactive_by_default_even_with_built_policy(ctx):
    _, _, candidate = aged(ctx)
    type(ctx['studio'].org).objects.filter(pk=ctx['studio'].org_id).update(retention_built_days=7)
    assert sweep(ctx)['inactive']
    candidate.refresh_from_db()
    assert candidate.content and candidate.data_expired_at is None
    assert not OpsState.objects.filter(key__startswith='generated_data_expiry:').exists()


def test_whole_private_family_preserves_evidence_keep_and_source(ctx, policy):
    source, revision, candidate = aged(ctx)
    job, preview, staged = copies(ctx, source, revision, candidate)
    original = candidate.byte_count, candidate.manifest, candidate.quarantine_sha256
    result = sweep(ctx)
    assert result['payload_families'] == 1, result
    assert result['payload_rows'] == 3
    assert result['logical_retained_bytes_removed'] == candidate.byte_count + 45
    for row in (candidate, preview, staged):
        row = type(row).objects.defer(None).get(pk=row.pk)
        assert row.content is None and row.retained_byte_count == 0 and row.data_expired_at
        with pytest.raises(ValidationError):
            type(row).objects.filter(pk=row.pk).update(content={'resurrected': True})
        row.content = {'resurrected': True}
        with pytest.raises(ValidationError):
            row.save()
    source.refresh_from_db()
    assert (candidate.byte_count, candidate.manifest, candidate.quarantine_sha256) == original
    assert source.kept_preview_id == preview.pk and source.kept_revision_id == revision.pk
    assert work.read_revision(source, revision, **ctx)['files']
    # Metadata access stays authorized, while content is a distinct expiry.
    assert read_candidate(candidate.pk, max_bytes=1024 * 1024, **ctx)[0].data_expired_at
    with pytest.raises(GeneratedDataExpired):
        read_candidate(candidate.pk, content=True, max_bytes=1024 * 1024, **ctx)
    with pytest.raises(GeneratedDataExpired):
        private_preview._admit(candidate.pk, idempotency_key='again', renderer='synthetic', **ctx)
    assert private_preview.status(job.pk, **ctx)['state'] == 'data_expired'
    with pytest.raises(GeneratedDataExpired):
        private_preview._keep(job.pk, 'synthetic', ctx)
    assert sum(p['payload_rows'] for p in finish_pass(ctx)) == 0


def test_fresh_candidate_copies_do_not_expire_on_old_policy_cursor(ctx, policy):
    source, revision, candidate = aged(ctx, days=1)
    _, output, staged = copies(ctx, source, revision, candidate)
    assert sum(p['payload_rows'] for p in finish_pass(ctx)) == 0
    assert PreparedPreview.objects.get(pk=output.pk).content
    assert PrivatePublicationOutput.objects.get(pk=staged.pk).content


def test_dry_run_rolls_back_recipe_and_payload_writes(ctx, policy):
    _, _, candidate = aged(ctx)
    result = sweep(ctx, dry_run=True)
    assert result['payload_rows'] == 1, result
    candidate.refresh_from_db()
    assert candidate.content and candidate.data_expired_at is None
    assert not OpsState.objects.filter(key__startswith='generated_data_expiry:').exists()


@pytest.mark.parametrize('fence', ['turn', 'uncertain', 'preview', 'storage', 'review', 'continuation', 'reservation'])
def test_fences_never_release_capacity(ctx, policy, fence):
    from apps.assistant.models import AssistantSession
    from apps.assistant.preview_models import PreviewReservation
    from apps.assistant.private_run_models import PrivateRunContinuation
    from apps.assistant.run_models import AgentExecutionReservation
    source, revision, candidate = aged(ctx)
    if fence == 'turn':
        AssistantSession.objects.filter(pk=ctx['session'].pk).update(turn_token=uuid.uuid4())
    elif fence == 'uncertain':
        candidate.run.state = 'unconfirmed'
        candidate.run.save(update_fields=['state'])
    elif fence == 'preview':
        PreviewPreparation.objects.create(candidate=candidate, idempotency_key='uncertain',
            binding='x', renderer='x', state='unconfirmed', lease_expires_at=timezone.now() - timedelta(days=5))
    elif fence == 'storage':
        storage.reserve(ctx['session'], key='synthetic-held', binding=['synthetic'], recovery=4096)
    elif fence == 'review':
        SourceReview.objects.create(work=source, revision=revision, digest='f' * 64,
            content={}, byte_count=2, expires_at=timezone.now() + timedelta(minutes=1))
    elif fence == 'continuation':
        # Exact fields are intentionally filled by the existing continuation contract.
        from apps.assistant.authoring_models import PrivateInvocation
        storage.reserve(ctx['session'], key='synthetic-cont', binding=['synthetic'], recovery=4096)
        invocation = PrivateInvocation.objects.create(session=ctx['session'], generation=uuid.uuid4(),
            response_identity='synthetic', call_identity='synthetic', argument_hash='a' * 64,
            tool='run_private_source', result={})
        PrivateRunContinuation.objects.create(run=candidate.run, invocation=invocation,
                                              provider_identity='synthetic')
    else:
        AgentExecutionReservation.objects.create(id=candidate.run_id, organization_id=ctx['studio'].org_id,
                                                 conversation_id=ctx['session'].pk, studio_id=ctx['studio'].pk,
                                                 actor_id=ctx['actor'].pk, started=True)
    held_before = (AgentExecutionReservation.objects.count(), PreviewReservation.objects.count(),
                   ChatStorageReservation.objects.count())
    result = sweep(ctx)
    assert result['payload_rows'] == 0, result
    assert result.get('deferred_active', 0) + result.get('deferred_uncertain', 0) == 1, result
    candidate.refresh_from_db()
    assert candidate.content
    assert held_before == (AgentExecutionReservation.objects.count(), PreviewReservation.objects.count(),
                           ChatStorageReservation.objects.count())


def test_legacy_unbound_stage_and_oversized_family_defer_intact(ctx, policy):
    source, revision, candidate = aged(ctx)
    _, preview, staged = copies(ctx, source, revision, candidate)
    models.QuerySet.update(PrivatePublicationOutput.objects.filter(pk=staged.pk), candidate_id=None)
    assert sweep(ctx)['deferred_unknown_family'] == 1
    staged.refresh_from_db()
    assert staged.content


def test_quota_uses_retained_bytes_but_still_counts_tombstone_records(ctx, policy, settings):
    source, revision, candidate = aged(ctx)
    settings.TRELLUM_WORK_CHAT_BYTES = revision.byte_count + 1
    with pytest.raises(work.WorkLimitReached):
        work._quota(ctx['session'], ctx['studio'].org_id, 1)
    assert sweep(ctx)['payload_rows'] == 1
    work._quota(ctx['session'], ctx['studio'].org_id, 1)
    settings.TRELLUM_WORK_CHAT_REVISIONS = 2
    with pytest.raises(work.WorkLimitReached):
        work._quota(ctx['session'], ctx['studio'].org_id, 0)


def source_ctx(source_context):
    studio, actor, session, grant = source_context
    return dict(studio=studio, actor=actor, session=session), grant


def aged_query(context, grant):
    row = succeeded_query(context, grant)
    row.finished_at = timezone.now() - timedelta(days=8)
    row.save(update_fields=['finished_at'])
    storage.release(context['session'], provider=True)
    return row


def test_source_result_receipt_metadata_accounting_recipe_and_revocation(source_context, policy):
    from apps.assistant import source_queries, query_recipes
    from apps.assistant.storage_models import ChatStorageRecord, ChatStorageLedger
    from apps.assistant.work_models import WorkQueryRecipe
    context, grant = source_ctx(source_context)
    row = aged_query(context, grant)
    source, revision = work.create_work(files=[{'path': 'analysis.py', 'content': '# synthetic'}],
                                       source_query_ids=[str(row.pk)], **context)
    expected_digest, expected_size = row.result_digest, row.result_byte_count
    record = ChatStorageRecord.objects.get(kind='sourcequery', identity=str(row.pk))
    before = record.logical_bytes
    initial_ledger = ChatStorageLedger.objects.get(organization_id=context['studio'].org_id).recovery_bytes
    pages = finish_pass(context)
    assert sum(p['query_results'] for p in pages) == 1, pages
    row.refresh_from_db()
    record.refresh_from_db()
    assert row.result == {} and row.result_expired_at
    assert row.result_digest == expected_digest and row.result_byte_count == expected_size
    delta = record.logical_bytes - before
    assert ChatStorageLedger.objects.get(organization_id=context['studio'].org_id).recovery_bytes == initial_ledger + delta
    assert delta == len(storage.serialized(storage.model_payload(row))) + storage.RECEIPT_METADATA_BYTES - before
    assert WorkQueryRecipe.objects.filter(work=source, original_query_id=row.pk).exists()
    assert query_recipes.read(source, revision, **context)['recipes'][0]['sql'] == row.sql
    payload = source_queries.public_result(row, **context)
    assert payload['data_expired'] and 'result' not in payload
    with pytest.raises(work.WorkError, match='Needs input'):
        query_recipes.snapshot_bytes(row.result)
    for mutation in ('save', 'update', 'bulk'):
        with pytest.raises(ValidationError):
            if mutation == 'save':
                row.result = {'restored': True}
                row.save()
            elif mutation == 'update':
                SourceQuery.objects.filter(pk=row.pk).update(result={'restored': True})
            else:
                SourceQuery.objects.bulk_update([row], ['result'])
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        source_queries.public_result(row, **context)
    assert sum(p['query_results'] for p in finish_pass(context)) == 0


def test_missing_legacy_recipe_defers_query_and_candidate_whole_family(source_context, policy):
    from apps.assistant.work_models import WorkQueryRecipe
    context, grant = source_ctx(source_context)
    row = aged_query(context, grant)
    source, revision, candidate = synthetic_candidate(context, source_query_ids=[str(row.pk)])
    models.QuerySet.update(AnalysisCandidate.objects.filter(pk=candidate.pk), created_at=timezone.now() - timedelta(days=8))
    # Test legacy rows whose source SQL had already been removed without recipes.
    models.QuerySet.delete(WorkQueryRecipe.objects.filter(work=source))
    row.sql = ''
    row.save(update_fields=['sql'])
    storage.release(context['session'], provider=True)
    pages = finish_pass(context)
    assert sum(p.get('deferred_recipe_or_access', 0) for p in pages) == 2, pages
    candidate.refresh_from_db()
    row.refresh_from_db()
    assert candidate.content and row.result
    assert not candidate.data_expired_at and not row.result_expired_at


def test_legacy_unknown_query_age_is_deferred(source_context, policy):
    context, grant = source_ctx(source_context)
    row = succeeded_query(context, grant)
    SourceQuery.objects.filter(pk=row.pk).update(finished_at=None)  # legacy unknown completion
    storage.release(context['session'], provider=True)
    pages = finish_pass(context)
    assert sum(p.get('deferred_unknown_age', 0) for p in pages) == 1, pages
    assert SourceQuery.objects.get(pk=row.pk).result


def test_policy_change_invalidates_cursor_and_is_rechecked_under_lock(ctx, policy, monkeypatch):
    _, _, candidate = aged(ctx)
    initial = expiry._one
    def switch(*args, **kwargs):
        monkeypatch.setattr(expiry, '_effective_policy', lambda org: expiry.Policy('changed', 14, policy.effective_at))
        return initial(*args, **kwargs)
    monkeypatch.setattr(expiry, '_one', switch)
    page = sweep(ctx)
    assert page['stale_policy'] == 1 and page['payload_rows'] == 0
    candidate.refresh_from_db()
    assert candidate.content
    monkeypatch.setattr(expiry, '_one', initial)
    monkeypatch.setattr(expiry, '_effective_policy', lambda org: policy)
    assert sweep(ctx)['payload_rows'] == 1


def test_interrupted_page_replays_uncheckpointed_erasure_truthfully(ctx, policy, monkeypatch):
    _, _, first = aged(ctx)
    _, _, second = aged(ctx)
    original = OpsState.record
    def failed(*args, **kwargs):
        raise RuntimeError('synthetic checkpoint interruption')
    monkeypatch.setattr(OpsState, 'record', failed)
    with pytest.raises(RuntimeError):
        sweep(ctx, max_identities=1)
    assert AnalysisCandidate.objects.filter(data_expired_at__isnull=False).count() == 1
    monkeypatch.setattr(OpsState, 'record', original)
    assert sum(p['payload_rows'] for p in finish_pass(ctx)) == 1


def test_expired_history_retains_authority_without_blob_hydration(ctx, policy, monkeypatch):
    from types import SimpleNamespace
    from apps.assistant import private_results
    from apps.assistant.tests.test_private_results import disclosed
    from apps.core.crypto import EncryptedJSONField
    from apps.orgs.models import OrgMembership
    ref, source, candidate = disclosed(ctx)
    models.QuerySet.update(AnalysisCandidate.objects.filter(pk=candidate.pk), created_at=timezone.now() - timedelta(days=8))
    storage.release(ctx['session'], provider=True)
    # disclosed fixture has a synthetic success clock; unknown legacy stays held.
    candidate.run.finished_at = timezone.now() - timedelta(days=8)
    candidate.run.save(update_fields=['finished_at'])
    assert sweep(ctx)['payload_rows'] == 1
    def forbidden(*args, **kwargs):
        raise AssertionError('Tombstone history must not decrypt payloads')
    monkeypatch.setattr(EncryptedJSONField, 'from_db_value', forbidden)
    private_results.check_history(ctx['session'], studio=ctx['studio'], actor=ctx['actor'])
    assert private_results.evidence(SimpleNamespace(**ctx)) == []
    with pytest.raises(GeneratedDataExpired):
        private_results.read(ref, **ctx)
    OrgMembership.objects.filter(org=ctx['studio'].org, user=ctx['actor']).delete()
    with pytest.raises(PermissionDenied):
        private_results.check_history(ctx['session'], studio=ctx['studio'], actor=ctx['actor'])


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('lock_kind', ['work', 'safety'])
def test_work_and_safety_lock_contention_defers_without_waiting(ctx, policy, lock_kind):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import close_old_connections
    _, _, candidate = aged(ctx)
    held, release = Event(), Event()
    def hold():
        close_old_connections()
        try:
            from contextlib import nullcontext
            safety = expiry.quarantine.safety_lock(ctx['studio'].pk) if lock_kind == 'safety' else nullcontext()
            with safety, transaction.atomic():
                if lock_kind == 'work':
                    work.lock_scope()
                held.set()
                assert release.wait(10)
        finally:
            connection.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(hold)
        assert held.wait(10)
        try:
            page = sweep(ctx)
            assert page['deferred_busy'] == 1, page
        finally:
            release.set()
        future.result(timeout=10)
    candidate.refresh_from_db()
    assert candidate.content
    finish_pass(ctx)  # finish the pass which already deferred this identity
    assert sum(p['payload_rows'] for p in finish_pass(ctx)) == 1


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_subordinate_lock_timeout_rolls_back_entire_copy_family(ctx, policy):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import close_old_connections
    source, revision, candidate = aged(ctx)
    _, output, staged = copies(ctx, source, revision, candidate)
    held, release = Event(), Event()
    def hold():
        close_old_connections()
        try:
            with transaction.atomic():
                PreparedPreview.objects.select_for_update().get(pk=output.pk)
                held.set()
                assert release.wait(10)
        finally:
            connection.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(hold)
        assert held.wait(10)
        try:
            page = sweep(ctx)
            assert page['deferred_busy'] == 1, page
        finally:
            release.set()
        future.result(timeout=10)
    for row in (candidate, output, staged):
        row.refresh_from_db()
        assert row.content and row.data_expired_at is None
    finish_pass(ctx)
    assert sum(p['payload_rows'] for p in finish_pass(ctx)) == 3


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_page_keyset_scale_bound_and_deferred_rows_revisited(ctx, policy):
    # Bulk synthetic metadata keeps setup finite; one real stopped candidate is
    # enough to prove the family's encrypted graph is never fetched in a scan.
    from django.test.utils import CaptureQueriesContext
    from apps.assistant.run_models import AgentRun
    source, revision, candidate = aged(ctx)
    candidates = []
    for n in range(104):
        run = AgentRun.objects.create(work=source, input_revision=revision, input_hash=revision.source_hash,
            org=ctx['studio'].org, studio=ctx['studio'], session=ctx['session'], user=ctx['actor'],
            kind='report', idempotency_key='scale-' + str(n), fingerprint='f' * 64, state='succeeded')
        candidates.append(AnalysisCandidate(id=uuid.UUID(int=n + 1), run=run, revision=revision, input_hash=revision.source_hash,
            request_sha256='a' * 64, input_manifest_sha256='b' * 64, termination_report_sha256='c' * 64,
            quarantine_sha256='d' * 64, manifest=[], provenance=[], content=['synthetic'], byte_count=9,
            file_count=1, created_at=candidate.created_at + timedelta(seconds=1)))
    AnalysisCandidate.objects.bulk_create(candidates)
    with CaptureQueriesContext(connection) as captured:
        page = sweep(ctx, max_identities=7)
    # The first valid candidate stays intact because preserving its work's
    # legacy provenance would exceed the 100-candidate bound. It must be
    # revisited with the six unknown-age rows, regardless of UUID ordering.
    assert page['scanned'] == 7 and page.get('deferred_unknown_age') == 6, page
    assert page.get('deferred_oversized') == 1, page
    assert not any('"assistant_analysiscandidate"."content"' in q['sql'] for q in captured.captured_queries)
    assert page['cursor']['id']
    page_first_cursor = page['cursor']
    seen = page['scanned']
    for _ in range(20):
        page = sweep(ctx, max_identities=100)
        seen += page['scanned']
        if page['complete']:
            break
    assert seen == 105 and page['complete']
    again = sweep(ctx, max_identities=7)
    assert again['scanned'] == 7 and again.get('deferred_unknown_age') == 6, again
    assert again.get('deferred_oversized') == 1, again
    assert again['cursor'] == page_first_cursor


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_generation_completion_after_selection_cannot_be_erased(ctx, policy, monkeypatch):
    _, _, candidate = aged(ctx)
    original = expiry._one
    fresh = []
    def concurrent_generation(*args, **kwargs):
        # A successful new generation creates rows rather than repopulating old
        # identities. Its completion races the already selected old family.
        fresh.append(synthetic_candidate(ctx)[2])
        return original(*args, **kwargs)
    monkeypatch.setattr(expiry, '_one', concurrent_generation)
    assert sweep(ctx)['payload_rows'] == 1
    assert len(fresh) == 1
    assert AnalysisCandidate.objects.get(pk=fresh[0].pk).content


def test_oversized_family_defers_all_copies_without_decryption(ctx, policy, monkeypatch):
    from apps.core.crypto import EncryptedJSONField
    source, revision, candidate = aged(ctx)
    _, output, staged = copies(ctx, source, revision, candidate)
    models.QuerySet.update(PreparedPreview.objects.filter(pk=output.pk), byte_count=expiry.MAX_FAMILY_BYTES + 1)
    def forbidden(*args, **kwargs):
        raise AssertionError('Oversized families must not decrypt payloads')
    monkeypatch.setattr(EncryptedJSONField, 'from_db_value', forbidden)
    assert sweep(ctx)['deferred_oversized'] == 1
    assert AnalysisCandidate.objects.filter(pk=candidate.pk, data_expired_at__isnull=True).exists()
    assert PrivatePublicationOutput.objects.filter(pk=staged.pk, data_expired_at__isnull=True).exists()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_source_admission_after_selection_defers_family(source_context, policy, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import close_old_connections
    from apps.assistant import source_queries
    context, grant = source_ctx(source_context)
    source, revision, candidate = aged(context)
    selected, admitted = Event(), Event()
    original = expiry._one
    def pause(*args, **kwargs):
        selected.set()
        assert admitted.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(expiry, '_one', pause)
    def query():
        close_old_connections()
        try:
            assert selected.wait(10)
            row, _ = source_queries.admit(**context, grant_id=grant.pk, sql='SELECT 1 FROM analytics.sales',
                idempotency_key='synthetic-race')
            admitted.set()
            return row.pk
        finally:
            connection.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(query)
        page = sweep(context)
        identity = future.result(timeout=10)
    assert page['deferred_active'] == 1 and page['payload_rows'] == 0, page
    assert SourceQuery.objects.get(pk=identity).state == 'accepted'
    assert AnalysisCandidate.objects.get(pk=candidate.pk).content


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_ordinary_rotation_save_and_erasure_serialize_without_refill(ctx, policy, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import close_old_connections
    _, _, candidate = aged(ctx)
    checked, release = Event(), Event()
    original = models.Model.save
    def pause(instance, *args, **kwargs):
        if isinstance(instance, AnalysisCandidate) and not instance._state.adding:
            checked.set()
            assert release.wait(10)
        return original(instance, *args, **kwargs)
    monkeypatch.setattr(models.Model, 'save', pause)
    def rotate():
        close_old_connections()
        try:
            candidate.save(update_fields=['content'])
        finally:
            connection.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(rotate)
        assert checked.wait(10)
        try:
            assert sweep(ctx)['deferred_busy'] == 1
        finally:
            release.set()
        future.result(timeout=10)
    finish_pass(ctx)
    assert sum(p['payload_rows'] for p in finish_pass(ctx)) == 1
    with pytest.raises(ValidationError):
        candidate.save(update_fields=['content'])
    assert AnalysisCandidate.objects.get(pk=candidate.pk).content is None


def test_copy_and_upsert_paths_cannot_repopulate_expired_generation(ctx, policy):
    source, revision, candidate = aged(ctx)
    _, preview, staged = copies(ctx, source, revision, candidate)
    assert sweep(ctx)['payload_rows'] == 3
    with pytest.raises(ValidationError):
        AnalysisCandidate.objects.bulk_create([candidate], update_conflicts=True,
            update_fields=['content'], unique_fields=['id'])
    preview.pk = uuid.uuid4()
    preview._state.adding = True
    with pytest.raises(GeneratedDataExpired):
        preview.save()
    with pytest.raises(GeneratedDataExpired):
        PreparedPreview.objects.bulk_create([preview])
    staged.pk = uuid.uuid4()
    staged._state.adding = True
    with pytest.raises(GeneratedDataExpired):
        staged.save()
    with pytest.raises(GeneratedDataExpired):
        PrivatePublicationOutput.objects.bulk_create([staged])


def test_concurrent_deliberate_discard_reports_already_empty(ctx, policy, monkeypatch):
    from contextlib import contextmanager
    source, _, candidate = aged(ctx)
    original = expiry.quarantine.safety_lock
    @contextmanager
    def discard_after_selection(studio_id):
        with original(studio_id):
            work.discard_work(source, **ctx)
            yield
    monkeypatch.setattr(expiry.quarantine, 'safety_lock', discard_after_selection)
    page = sweep(ctx)
    assert page['already_empty'] == 1 and page['payload_rows'] == 0, page
    assert not AnalysisCandidate.objects.filter(pk=candidate.pk).exists()


def test_dry_run_legacy_recipe_capture_issues_no_writes(source_context, policy):
    from django.test.utils import CaptureQueriesContext
    from apps.assistant.work_models import PrivateWork, WorkRevision, WorkQueryRecipe
    context, grant = source_ctx(source_context)
    row = aged_query(context, grant)
    source = PrivateWork.objects.create(studio=context['studio'], org=context['studio'].org,
        user=context['actor'], session=context['session'])
    files, size, digest = work.validate_files([{'path': 'analysis.py', 'content': '# synthetic'}])
    WorkRevision.objects.create(work=source, number=1, content=files, byte_count=size,
        file_count=1, source_hash=digest, provenance=work.provenance_for([row.pk], **context))
    # Advance the persisted scan to source-query identities before dry run.
    sweep(context)
    with CaptureQueriesContext(connection) as captured:
        page = sweep(context, dry_run=True)
    assert page['query_results'] == 1, page
    assert not WorkQueryRecipe.objects.exists()
    assert not any(q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
                   for q in captured.captured_queries)
    assert SourceQuery.objects.get(pk=row.pk).result


def test_storage_failure_rolls_back_recipe_capture_and_retains_source_result(source_context, policy, monkeypatch):
    from apps.assistant.work_models import PrivateWork, WorkRevision, WorkQueryRecipe
    context, grant = source_ctx(source_context)
    row = aged_query(context, grant)
    source = PrivateWork.objects.create(studio=context['studio'], org=context['studio'].org,
        user=context['actor'], session=context['session'])
    files, size, digest = work.validate_files([{'path': 'analysis.py', 'content': '# synthetic'}])
    WorkRevision.objects.create(work=source, number=1, content=files, byte_count=size,
        file_count=1, source_hash=digest, provenance=work.provenance_for([row.pk], **context))
    original = storage.changed_receipt_fields
    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise storage.StorageError()
    monkeypatch.setattr(storage, 'changed_receipt_fields', fail)
    pages = finish_pass(context)
    assert sum(p.get('deferred_storage', 0) for p in pages) == 1, pages
    row.refresh_from_db()
    assert row.result and row.result_expired_at is None and not WorkQueryRecipe.objects.exists()


@pytest.mark.heavy
def test_shared_query_lineage_across_bounded_revision_history_expires_once(source_context, policy):
    from apps.assistant.work_models import WorkRevision
    context, grant = source_ctx(source_context)
    query = aged_query(context, grant)
    source, revision, candidate = synthetic_candidate(context, source_query_ids=[str(query.pk)])
    parent, revisions = revision, []
    for number in range(2, 66):
        child = WorkRevision(work=source, parent=parent, number=number, content=revision.content,
            byte_count=revision.byte_count, file_count=revision.file_count,
            source_hash=revision.source_hash, provenance=revision.provenance,
            snapshot_query_ids=revision.snapshot_query_ids, source_kind=revision.source_kind)
        revisions.append(child)
        parent = child
    WorkRevision.objects.bulk_create(revisions)
    models.QuerySet.update(AnalysisCandidate.objects.filter(pk=candidate.pk),
        created_at=timezone.now() - timedelta(days=8))
    storage.release(context['session'], provider=True)
    page = sweep(context)
    assert page['payload_rows'] == 1, page
    assert source.revisions.count() == 65


def test_legacy_candidate_only_query_pin_preserves_recipe(source_context, policy):
    from apps.assistant.work_models import WorkQueryRecipe
    context, grant = source_ctx(source_context)
    query = aged_query(context, grant)
    source, revision, candidate = aged(context)
    pins = work.provenance_for([query.pk], inherited=candidate.provenance, **context)
    models.QuerySet.update(AnalysisCandidate.objects.filter(pk=candidate.pk), provenance=pins)
    assert not WorkQueryRecipe.objects.filter(work=source).exists()
    page = sweep(context)
    assert page['payload_rows'] == 1, page
    assert WorkQueryRecipe.objects.get(work=source, original_query_id=query.pk).recipe['sql'] == query.sql
    assert str(query.pk) not in str(revision.provenance)
