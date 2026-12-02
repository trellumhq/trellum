"""Synthetic repository/controller/package seams; PostgreSQL replacement fencing."""
import copy
import hashlib
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from apps.assistant import agent_runs, native_replacement as replacement, native_source, private_preview, remote_verify_process, source_review as reviews, work
from apps.assistant.analysis_models import AnalysisCandidate
from apps.assistant.models import AssistantSession
from apps.assistant.native_replacement_models import NativeReplacementOperation
from apps.assistant.publisher_models import PublicationAttempt
from apps.assistant.tests.test_publication_admission import (  # noqa: F401
    native, ctx, backend, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query, FILES,
)
from apps.reports.models import Report, SourceQuarantine, ReportFavorite, ShareLink
from apps.reports.native_models import NativeReportArtifact, NativeReportArtifactHistory, NativeReplacementReceipt
from apps.reports.native_delivery_retention import expire_native
from apps.reports import quarantine

pytestmark = pytest.mark.django_db(transaction=True)


def proof(files):
    files = sorted(files, key=lambda f: f['path'])
    return {'schema': 1, 'repository': {'id': 12, 'node_id': 'R_12', 'owner_id': 3},
            'commit': 'a' * 40, 'tree': 'b' * 40, 'directory_tree': 'c' * 40,
            'files': files, 'manifest': [{'path': f['path'], 'mode': '100644',
                'oid': hashlib.sha1(b'blob ' + str(len(f['content'].encode())).encode() + b'\0' + f['content'].encode()).hexdigest(),
                'sha256': hashlib.sha256(f['content'].encode()).hexdigest(), 'byte_count': len(f['content'].encode())} for f in files]}


@pytest.fixture
def existing(native, assistant_config):
    context, old_work, revision, candidate, repo, preparation = native
    assistant_config.share_report_source = True
    assistant_config.save()
    report = Report.objects.create(studio=context['studio'], slug='fresh', name='Existing', audience='studio',
                                    last_built_at=timezone.now() - timedelta(days=8))
    destination = native_source.remote.stable_repository(repo)
    held = SourceQuarantine.objects.create(studio_identity=report.studio_id, slug=report.slug,
        source_path='reports/fresh', repository_identity=destination['identity'],
        configuration_generation=destination['generation'], attempt_identity=uuid.uuid4())
    artifact = NativeReportArtifact.objects.create(report=report, receipt_identity=uuid.uuid4(),
        content={'old': 'private payload must not enter history'}, content_digest='d' * 64,
        byte_count=123, original_byte_count=123, renderer='e' * 64,
        generated_at=report.last_built_at, commit='f' * 40, tree='1' * 40, review_digest='2' * 64)
    return context, report, artifact, held, old_work


def imported(existing, context=None, files=None):
    context = context or existing[0]
    report, artifact = existing[1:3]
    row = native_source.admit(report.pk, expected_receipt=artifact.receipt_identity, operation_id=uuid.uuid4(), **context)
    def process(request, *, alive):
        assert request['mode'] == 'native_source_v1' and alive()
        from django.db import connection
        assert not connection.in_atomic_block
        return {'state': 'success', 'proof': proof(files or FILES)}
    with patch.object(remote_verify_process, 'run', side_effect=process):
        assert native_source.run_once(row.pk, **context) == row.pk
    row.refresh_from_db()
    assert row.state == 'success'
    return row


def reviewed(existing, backend, context=None):
    context = context or existing[0]
    row = imported(existing, context)
    revision = work.WorkRevision.objects.get(work_id=row.work_id)
    run, _ = agent_runs.admit_run(row.work_id, revision, kind='report', idempotency_key=str(uuid.uuid4()), **context)
    assert backend[0].run_once(run, **context).code == 'succeeded'
    candidate = AnalysisCandidate.objects.get(run=run)
    preparation = private_preview.admit(candidate, idempotency_key=str(uuid.uuid4()), **context)
    assert private_preview.run_once()
    preparation.refresh_from_db()
    assert preparation.state == 'ready', preparation.message
    review = reviews.create_replacement_review(row.pk, candidate=candidate, **context)
    return row, candidate, review


def approved(existing, backend):
    row, candidate, review = reviewed(existing, backend)
    context = existing[0]
    assert not reviews.read_review(review, **context)['confirmed']
    assert reviews.confirm_disclosure(review, displayed_digest=review.digest, **context)['confirmed']
    with patch('apps.assistant.publication_operations.browser_current'):
        op = replacement.admit(review, displayed_digest=review.digest, operation_id=uuid.uuid4(), browser={'session': 'synthetic'}, **context)
    return row, candidate, review, op


def test_other_developer_import_has_only_fresh_source(existing, make_user, grant_studio):
    from apps.core import roles
    context = existing[0]
    developer = make_user('replacement@example.invalid', org=context['studio'].org)
    grant_studio(developer, context['studio'], roles.DEVELOPER)
    session = AssistantSession.objects.create(user=developer, org=context['studio'].org, studio=context['studio'], purpose='workspace')
    current = context | {'actor': developer, 'session': session}
    old = existing[4]
    # The old author's whole private lineage can disappear; no private read is
    # involved in fetching current configured repository source.
    old.delete()
    row = imported(existing, current)
    source = work.WorkRevision.objects.get(work_id=row.work_id)
    assert row.work.user_id == developer.pk and source.content == sorted(FILES, key=lambda f: f['path'])
    assert source.snapshot_query_ids == []
    assert {p['id'] for p in source.provenance} == {'studio-source', 'report-source:' + str(existing[1].pk)}
    assert 'content' not in repr(row.proof) and 'synthetic-token' not in repr(row.request)
    with pytest.raises(PermissionDenied):
        native_source.resolve(row.pk, **context)
    assert not PublicationAttempt.objects.exists()


def test_replacement_preserves_identity_and_has_content_free_history(existing, backend, make_group, settings):
    context, report, artifact, held, _ = existing
    from apps.orgs.models import PermissionGroupGrant
    from apps.reports.models import ReportPermissionGrant
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    group = make_group('Retained report audience')
    grant = PermissionGroupGrant.objects.create(group=group, studio=context['studio'], role='viewer', viewer_scope='selected')
    permission = ReportPermissionGrant.objects.create(report=report, grant=grant)
    favourite = ReportFavorite.objects.create(user=context['actor'], report=report)
    link = ShareLink.objects.create(report=report, token='synthetic')
    _, candidate, review, op = approved(existing, backend)
    with patch('apps.assistant.publication_operations.browser_current'):
        result = replacement.finalize(op.pk, **context)
        assert replacement.finalize(op.pk, **context) == result
        assert replacement.read(op.pk, **context) == result
    assert result['state'] == 'replaced' and not result['git_write']
    report.refresh_from_db()
    current = NativeReportArtifact.objects.get(report=report)
    assert report.pk == artifact.report_id and report.slug == 'fresh' and report.audience == 'studio'
    assert report.name == 'Existing' and report.last_built_at == candidate.created_at and report.data_expired_at is None
    assert current.receipt_identity != artifact.receipt_identity and current.generated_at == candidate.created_at
    assert ReportFavorite.objects.get(pk=favourite.pk).report_id == report.pk
    assert ShareLink.objects.get(pk=link.pk).report_id == report.pk
    assert ReportPermissionGrant.objects.get(pk=permission.pk).grant_id == grant.pk
    history = NativeReportArtifactHistory.objects.get()
    receipt = NativeReplacementReceipt.objects.get()
    assert history.receipt_identity == artifact.receipt_identity and history.original_byte_count == 123
    assert not any(f.name in ('content', 'source', 'browser', 'work', 'review', 'user') for f in history._meta.fields)
    assert receipt.previous_receipt_identity == artifact.receipt_identity and receipt.review_digest == review.digest
    assert SourceQuarantine.objects.get(pk=held.pk).generation == held.generation
    with pytest.raises(PermissionDenied):
        quarantine.deny(context['studio'], report.slug)
    assert not PublicationAttempt.objects.exists()
    with pytest.raises(ValidationError):
        NativeReportArtifact.objects.all().update(content={'fake': True})
    with pytest.raises(ValidationError):
        NativeReportArtifactHistory.objects.all().delete()


@pytest.mark.parametrize('change', ['consent', 'config', 'expiry', 'audience', 'quarantine', 'erasure', 'cancel', 'candidate_expiry'])
def test_finalization_fences_changes(existing, backend, change):
    from apps.studios.models import StudioRepo
    context, report, artifact, held, _ = existing
    row, candidate, review, op = approved(existing, backend)
    if change == 'consent':
        reviews.SourceDisclosureConfirmation.objects.filter(review=review).delete()
    elif change == 'config':
        StudioRepo.objects.filter(studio=context['studio']).update(branch='changed')
    elif change == 'expiry':
        assert expire_native(report.pk, timezone.now(), timezone.now() - timedelta(days=7)) == 123
    elif change == 'audience':
        Report.objects.filter(pk=report.pk).update(name='Changed metadata')
    elif change == 'quarantine':
        # Permanent quarantine cannot be edited by supported model APIs.
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute('UPDATE reports_sourcequarantine SET generation=generation+1 WHERE id=%s', [held.pk])
    elif change == 'erasure':
        row.work.delete()
    elif change == 'cancel':
        replacement.cancel(op.pk, **context)
    elif change == 'candidate_expiry':
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_analysiscandidate SET content=NULL, retained_byte_count=0, data_expired_at=%s WHERE id=%s', [timezone.now(), candidate.pk])
    with patch('apps.assistant.publication_operations.browser_current'):
        if change == 'cancel':
            assert replacement.finalize(op.pk, **context)['state'] == 'cancelled'
        else:
            with pytest.raises((work.WorkError, PermissionDenied)):
                replacement.finalize(op.pk, **context)
    assert NativeReportArtifact.objects.get(report=report).receipt_identity == artifact.receipt_identity
    assert not NativeReplacementReceipt.objects.exists() and not NativeReportArtifactHistory.objects.exists()


def test_audit_rollback_and_exact_retry(existing, backend):
    context = existing[0]
    _, _, _, op = approved(existing, backend)
    with patch('apps.assistant.publication_operations.browser_current'):
        with patch.object(replacement, 'audit_system', return_value=None), pytest.raises(work.WorkError):
            replacement.finalize(op.pk, **context)
        assert not NativeReplacementReceipt.objects.exists() and not NativeReportArtifactHistory.objects.exists()
        assert replacement.read(op.pk, **context)['state'] == 'accepted'
        replacement.finalize(op.pk, **context)
    assert NativeReplacementReceipt.objects.count() == NativeReportArtifactHistory.objects.count() == 1


def test_fresh_consent_and_no_git_publication_authority(existing, backend):
    context = existing[0]
    _, _, review = reviewed(existing, backend)
    with patch('apps.assistant.publication_operations.browser_current'):
        with pytest.raises(work.WorkError):
            replacement.admit(review, displayed_digest=review.digest, operation_id=uuid.uuid4(), browser={}, **context)
    from apps.assistant import publication_admission
    reviews.confirm_disclosure(review, displayed_digest=review.digest, **context)
    with pytest.raises(work.WorkError):
        publication_admission.admit(review, displayed_digest=review.digest, identity=uuid.uuid4(), **context)
    assert not PublicationAttempt.objects.exists()


def test_edited_source_refuses_replacement(existing, backend):
    context = existing[0]
    row, _, review = reviewed(existing, backend)
    old = work.WorkRevision.objects.get(work_id=row.work_id)
    changed = copy.deepcopy(old.content)
    changed[0]['content'] += '# edited\n'
    revised = work.append_revision(row.work_id, parent_revision=old, files=changed, **context)
    run, _ = agent_runs.admit_run(row.work_id, revised, kind='report', idempotency_key=str(uuid.uuid4()), **context)
    backend[0].run_once(run, **context)
    candidate = AnalysisCandidate.objects.get(run=run)
    private_preview.admit(candidate, idempotency_key=str(uuid.uuid4()), **context)
    private_preview.run_once()
    with pytest.raises(work.WorkError, match='Edited or snapshot-assisted'):
        reviews.create_replacement_review(row.pk, candidate=candidate, **context)


def test_admission_reserves_old_plus_new_and_idempotency(existing, backend, settings):
    context, report, artifact, *_ = existing
    _, _, review, op = approved(existing, backend)
    assert op.reserved_bytes > 0
    settings.TRELLUM_NATIVE_STUDIO_BYTES = artifact.byte_count + op.reserved_bytes
    with patch('apps.assistant.publication_operations.browser_current'):
        assert replacement.admit(review, displayed_digest=review.digest, operation_id=op.pk,
                                 browser={'session': 'synthetic'}, **context).pk == op.pk
        with pytest.raises(work.WorkLimitReached):
            replacement.admit(review, displayed_digest=review.digest, operation_id=uuid.uuid4(),
                              browser={'session': 'synthetic'}, **context)
        replacement.finalize(op.pk, **context)
    assert NativeReplacementReceipt.objects.count() == 1


def test_source_import_cancel_and_status_never_dispatch(existing):
    context, report, artifact, *_ = existing
    identity = uuid.uuid4()
    first = native_source.admit(report.pk, expected_receipt=artifact.receipt_identity, operation_id=identity, **context)
    assert native_source.admit(report.pk, expected_receipt=artifact.receipt_identity, operation_id=identity, **context).pk == first.pk
    with patch.object(remote_verify_process, 'run', side_effect=AssertionError('read dispatched')):
        assert native_source.read(identity, **context)['state'] == 'pending'
        with patch.object(native_source, '_audit', wraps=native_source._audit) as acknowledged:
            native_source.cancel(identity, **context)
            native_source.cancel(identity, **context)
            assert acknowledged.call_count == 1
        assert native_source.read(identity, **context)['state'] == 'cancelled'
        assert native_source.run_once(identity, **context) is None


def test_expired_unclaimed_imports_stop_blocking_global_admission(existing):
    from apps.assistant.native_replacement_models import NativeSourceImport
    context, report, artifact, *_ = existing
    past = timezone.now() - timedelta(minutes=10)
    with patch.object(native_source.timezone, 'now', return_value=past):
        for _ in range(native_source.remote.MAX_PENDING):
            native_source.admit(report.pk, expected_receipt=artifact.receipt_identity,
                                operation_id=uuid.uuid4(), **context)
    next_session = AssistantSession.objects.create(user=context['actor'], org=context['studio'].org,
                                                   studio=context['studio'], purpose='workspace')
    with patch.object(remote_verify_process, 'run', side_effect=AssertionError('recovery dispatched')):
        row = native_source.admit(report.pk, expected_receipt=artifact.receipt_identity,
                                  operation_id=uuid.uuid4(), **(context | {'session': next_session}))
    assert row.state == 'pending'
    assert not NativeSourceImport.objects.filter(session=context['session'], state__in=('pending', 'running')).exists()
    assert NativeSourceImport.objects.filter(session=context['session']).count() == native_source.remote.MAX_PENDING


def test_stopped_native_reader_recovery_finishes_import_without_dispatch(existing):
    from apps.assistant.native_replacement_models import NativeSourceImport
    from apps.assistant.remote_verify_models import RemoteVerificationSlot
    context, report, artifact, *_ = existing
    row = native_source.admit(report.pk, expected_receipt=artifact.receipt_identity,
                              operation_id=uuid.uuid4(), **context)
    attempt, past = uuid.uuid4(), timezone.now() - timedelta(seconds=1)
    NativeSourceImport.objects.filter(pk=row.pk).update(state='running', attempt=attempt, lease_until=past)
    RemoteVerificationSlot.objects.create(slot=0, verification=row.pk, attempt=attempt, deadline=past)
    with patch.object(remote_verify_process, 'run', side_effect=AssertionError('recovery dispatched')):
        native_source.remote.recover()
        native_source.remote.recover()
    row.refresh_from_db()
    assert row.state == 'refused' and row.work_id is None and row.proof is None
    assert not RemoteVerificationSlot.objects.exists()
    assert native_source.read(row.pk, **context)['state'] == 'needs_input'


@pytest.mark.heavy
def test_native_reader_recovery_preserves_live_controller_slot(existing):
    import threading
    from django.db import close_old_connections, connection, connections
    from apps.assistant.native_replacement_models import NativeSourceImport
    from apps.assistant.remote_verify_models import RemoteVerificationSlot
    context, report, artifact, *_ = existing
    row = native_source.admit(report.pk, expected_receipt=artifact.receipt_identity,
                              operation_id=uuid.uuid4(), **context)
    attempt, past = uuid.uuid4(), timezone.now() - timedelta(seconds=1)
    NativeSourceImport.objects.filter(pk=row.pk).update(state='running', attempt=attempt, lease_until=past)
    RemoteVerificationSlot.objects.create(slot=0, verification=row.pk, attempt=attempt, deadline=past)
    entered, release = threading.Event(), threading.Event()
    errors = []

    def controller():
        close_old_connections()
        try:
            assert native_source.remote._slot_lock(0, session=True)
            entered.set()
            assert release.wait(15)
        except BaseException as exc:
            errors.append(exc)
        finally:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [native_source.remote.SLOT_NAMESPACE, 0])
            connections.close_all()

    thread = threading.Thread(target=controller)
    thread.start()
    try:
        assert entered.wait(10), errors
        native_source.remote.recover()
        row.refresh_from_db()
        assert row.state == 'running'
        assert RemoteVerificationSlot.objects.filter(verification=row.pk, attempt=attempt).exists()
    finally:
        release.set()
        thread.join(20)
    assert not thread.is_alive() and not errors, errors
    native_source.remote.recover()
    row.refresh_from_db()
    assert row.state == 'refused' and not RemoteVerificationSlot.objects.exists()


@pytest.mark.heavy
@pytest.mark.parametrize('rollback', [False, True])
def test_two_replacements_cannot_both_win_and_expiry_shares_boundary(existing, backend, monkeypatch, rollback):
    import threading
    from django.db import close_old_connections, connections
    context, report, artifact, *_ = existing
    _, candidate, review, op = approved(existing, backend)
    with patch('apps.assistant.publication_operations.browser_current'):
        other = replacement.admit(review, displayed_digest=review.digest, operation_id=uuid.uuid4(),
                                  browser={'session': 'synthetic'}, **context)
    entered, release = threading.Event(), threading.Event()
    real = replacement._audit
    outcomes = []
    def audit(row, ctx):
        if row.state == 'replaced' and row.pk == op.pk:
            entered.set()
            assert release.wait(15)
            if rollback:
                raise work.WorkError('Synthetic acknowledgement failure')
        return real(row, ctx)
    monkeypatch.setattr(replacement, '_audit', audit)
    def run():
        close_old_connections()
        try:
            outcomes.append(replacement.finalize(op.pk, **context))
        except BaseException as exc:
            outcomes.append(exc)
        finally:
            connections.close_all()
    with patch('apps.assistant.publication_operations.browser_current'):
        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert entered.wait(15)
            with pytest.raises((quarantine.QuarantineBusy, reviews.ReviewBusy)):
                replacement.finalize(other.pk, **context)
            with pytest.raises(quarantine.QuarantineBusy):
                expire_native(report.pk, timezone.now(), timezone.now() - timedelta(days=7))
        finally:
            release.set()
            thread.join(20)
        assert not thread.is_alive(), outcomes
        if rollback:
            assert isinstance(outcomes[0], work.WorkError), outcomes
            assert not NativeReplacementReceipt.objects.exists() and not NativeReportArtifactHistory.objects.exists()
            replacement.finalize(other.pk, **context)
        else:
            assert outcomes[0]['state'] == 'replaced', outcomes
            with pytest.raises(work.WorkError):
                replacement.finalize(other.pk, **context)
    assert NativeReplacementReceipt.objects.count() == NativeReportArtifactHistory.objects.count() == 1
    assert expire_native(report.pk, timezone.now(), timezone.now() - timedelta(days=7)) == -1
    assert NativeReplacementOperation.objects.get(pk=other.pk).state == ('replaced' if rollback else 'accepted')


@pytest.mark.heavy
@pytest.mark.parametrize('change', ['authorization', 'expiry', 'erasure', 'cancellation'])
def test_changes_between_payload_validation_and_commit_refuse(existing, backend, monkeypatch, assistant_config, change):
    import threading
    from django.db import close_old_connections, connections
    context, report, artifact, *_ = existing
    imported_row, _, _, op = approved(existing, backend)
    entered, release = threading.Event(), threading.Event()
    real = replacement._checked
    outcomes = []
    def checked(*args):
        value = real(*args)
        from django.db import connection
        if not connection.in_atomic_block:
            entered.set()
            assert release.wait(15)
        return value
    monkeypatch.setattr(replacement, '_checked', checked)
    def run():
        close_old_connections()
        try:
            outcomes.append(replacement.finalize(op.pk, **context))
        except BaseException as exc:
            outcomes.append(exc)
        finally:
            connections.close_all()
    with patch('apps.assistant.publication_operations.browser_current'):
        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert entered.wait(15)
            if change == 'authorization':
                assistant_config.share_report_source = False
                assistant_config.save()
            elif change == 'expiry':
                expire_native(report.pk, timezone.now(), timezone.now() - timedelta(days=7))
            elif change == 'erasure':
                imported_row.work.delete()
            else:
                replacement.cancel(op.pk, **context)
        finally:
            release.set()
            thread.join(20)
    assert not thread.is_alive()
    if change == 'cancellation':
        assert outcomes[0]['state'] == 'cancelled'
    else:
        assert isinstance(outcomes[0], (work.WorkError, PermissionDenied)), outcomes
    assert NativeReportArtifact.objects.get(report=report).receipt_identity == artifact.receipt_identity
    assert not NativeReplacementReceipt.objects.exists() and not NativeReportArtifactHistory.objects.exists()


def test_snapshot_assisted_same_bytes_requires_repair(existing, backend, source_context):
    context = existing[0]
    row = imported(existing)
    old = work.WorkRevision.objects.get(work_id=row.work_id)
    query = succeeded_query(context, source_context[3])
    revision = work.append_revision(row.work_id, parent_revision=old, files=old.content,
                                    source_query_ids=[query.pk], **context)
    run, _ = agent_runs.admit_run(row.work_id, revision, kind='report', idempotency_key=str(uuid.uuid4()), **context)
    assert backend[0].run_once(run, **context).code == 'succeeded'
    candidate = AnalysisCandidate.objects.get(run=run)
    from apps.assistant.build_evidence import candidate_evidence
    assert candidate_evidence(candidate, revision, context)['build'] == 'native_preview_snapshot_assisted'
    preparation = private_preview.admit(candidate, idempotency_key=str(uuid.uuid4()), **context)
    private_preview.run_once()
    preparation.refresh_from_db()
    assert preparation.state == 'ready'
    with pytest.raises(work.WorkError, match='Edited or snapshot-assisted'):
        reviews.create_replacement_review(row.pk, candidate=candidate, **context)


def test_permission_identity_change_refuses_even_with_same_effective_role(existing, backend, make_group):
    context = existing[0]
    row, _, review, op = approved(existing, backend)
    make_group('New policy group')
    assert replacement.read(op.pk, **context)['state'] == 'needs_input'
    with patch('apps.assistant.publication_operations.browser_current'), pytest.raises(work.WorkError):
        replacement.finalize(op.pk, **context)
    assert NativeReplacementOperation.objects.get(pk=op.pk).state == 'accepted'
    assert not NativeReplacementReceipt.objects.exists()


def test_running_source_cancellation_retains_slot_until_controller_returns(existing):
    context, report, artifact, *_ = existing
    row = native_source.admit(report.pk, expected_receipt=artifact.receipt_identity, operation_id=uuid.uuid4(), **context)
    from apps.assistant.remote_verify_models import RemoteVerificationSlot
    def process(request, *, alive):
        assert alive() and RemoteVerificationSlot.objects.filter(verification=row.pk).exists()
        native_source.cancel(row.pk, **context)
        assert not alive() and RemoteVerificationSlot.objects.filter(verification=row.pk).exists()
        return {'state': 'success', 'proof': proof(FILES)}
    with patch.object(remote_verify_process, 'run', side_effect=process):
        native_source.run_once(row.pk, **context)
    row.refresh_from_db()
    assert row.state == 'cancelled' and row.work_id is None and row.proof is None
    assert not RemoteVerificationSlot.objects.filter(verification=row.pk).exists()


def test_receipt_survives_private_erasure_and_operation_uuid_cannot_be_reused(existing, backend):
    context, report, artifact, *_ = existing
    imported_row, _, _, op = approved(existing, backend)
    with patch('apps.assistant.publication_operations.browser_current'):
        replacement.finalize(op.pk, **context)
    imported_row.work.delete()
    assert NativeReplacementReceipt.objects.filter(operation_identity=op.pk).exists()
    assert NativeReportArtifactHistory.objects.count() == 1
    with pytest.raises(PermissionDenied):
        replacement.read(op.pk, **context)
    with patch('apps.assistant.publication_operations.browser_current'), pytest.raises(PermissionDenied):
        replacement.admit(uuid.uuid4(), displayed_digest='0' * 64, operation_id=op.pk, browser={}, **context)


def test_expired_and_refused_replacements_release_quota_and_unblock_queue(existing, backend, settings):
    from apps.assistant import regeneration
    from apps.orgs.generated_retention_guard import expire_report
    from apps.orgs.models import Organization
    context, report, artifact, *_ = existing
    _, candidate, review, stale_op = approved(existing, backend)
    # Tight studio cap allows only artifact + 1 replacement reservation.
    settings.TRELLUM_NATIVE_STUDIO_BYTES = artifact.byte_count + stale_op.reserved_bytes
    with patch('apps.assistant.publication_operations.browser_current'):
        with pytest.raises(work.WorkLimitReached):
            replacement.admit(review, displayed_digest=review.digest, operation_id=uuid.uuid4(),
                              browser={'session': 'synthetic'}, **context)
        # Once expired, studio byte quota is released on next admit & process_next transitions to 'expired'.
        past = timezone.now() - timedelta(minutes=1)
        from django.db import models
        models.QuerySet.update(NativeReplacementOperation.objects.filter(pk=stale_op.pk), expires_at=past)
        fresh_op = replacement.admit(review, displayed_digest=review.digest, operation_id=uuid.uuid4(),
                                     browser={'session': 'synthetic'}, **context)
        stale_op.refresh_from_db()
        assert stale_op.state == 'expired'
        # Make fresh_op hit 'needs_input' (policy drift) and verify process_next transitions it out of 'accepted',
        # unblocking a subsequent valid replacement and retention/expiry.
        from apps.orgs.models import PermissionGroup
        PermissionGroup.objects.create(org=context['studio'].org, name='Drift group')
        assert replacement.read(fresh_op.pk, **context)['state'] == 'needs_input'
        regeneration.process_next()
        fresh_op.refresh_from_db()
        assert fresh_op.state == 'needs_input'
        # Retention/expiry is no longer blocked by stale 'accepted' replacement rows.
        settings.CLEANUP_ENABLED = True
        settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
        Organization.objects.filter(pk=context['studio'].org_id).update(retention_built_days=7)
        # Clear unexpired review so only replacement rows are tested against expire_report.
        reviews.cancel_review(review, **context)
        with patch('apps.reports.native_delivery_retention.expire_native', return_value=123) as expire:
            assert expire_report(report, timezone.now()) == 123
            expire.assert_called_once()


def test_native_source_cancel_preserves_success_and_stores_sanitized_reasons(existing, settings):
    context, report, artifact, *_ = existing
    row = imported(existing)
    native_source.cancel(row.pk, **context)
    row.refresh_from_db()
    assert row.state == 'success'
    assert native_source.read(row.pk, **context)['state'] == 'success'

    settings.TRELLUM_WORK_CHAT_BYTES = 1
    failing = native_source.admit(report.pk, expected_receipt=artifact.receipt_identity,
                                  operation_id=uuid.uuid4(), **context)
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': proof(FILES)}):
        native_source.run_once(failing.pk, **context)
    failing.refresh_from_db()
    assert failing.state == 'needs_input'
    status = native_source.read(failing.pk, **context)
    assert status['state'] == 'needs_input' and status['error_code'] == 'storage_quota' and status['reason']
