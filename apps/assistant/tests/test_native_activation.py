# ruff: noqa: F401,F811
"""Synthetic publisher/package boundaries; not runtime qualification."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from django.db import connection
from django.core.exceptions import PermissionDenied

from apps.assistant import native_activation as activation, publication_admission as admission, publisher, work
from apps.assistant.tests.test_publisher import (  # noqa: F401
    ready, native, make_review, backend, ctx, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query, prepare,
)
from apps.reports.native_models import NativeReportArtifact
from apps.reports.models import Report

pytestmark = pytest.mark.django_db(transaction=True)


def test_published_output_survives_real_intent_purge(ready):
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(minutes=6)):
        assert admission.purge_expired() == 1
        assert not admission.Intent.objects.exists()
        assert activation.Output.objects.count() == 1
        before = len(ready[4])
        # Authentication policy is independently covered by the browser queue;
        # this test substitutes only a current authenticated cookie session.
        with patch('apps.assistant.publication_operations.browser_current'):
            op = activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])
            activation.finalize(op.pk)
        op.refresh_from_db()
        assert op.state == 'activated'
        artifact = NativeReportArtifact.objects.get()
        assert artifact.commit == 'b' * 40 and artifact.report.audience == 'private'
        assert len(ready[4]) == before
        assert publisher.run_once(row.pk, **ready[0]) is None
        report_id = artifact.report_id
        ready[1].delete()
        assert NativeReportArtifact.objects.filter(report_id=report_id).exists()


@pytest.mark.parametrize('change', ['expiry', 'consent', 'config', 'source', 'renderer', 'unknown', 'cancel'])
def test_changed_evidence_refuses(ready, change):
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    renderer = None if change == 'renderer' else activation.output_evidence.renderer_identity()
    if change == 'consent':
        from apps.assistant.review_models import SourceDisclosureConfirmation
        SourceDisclosureConfirmation.objects.all().delete()
    elif change == 'config':
        from apps.studios.models import StudioRepo
        StudioRepo.objects.filter(studio=ready[0]['studio']).update(branch='other')
    elif change == 'source':
        revision = work.WorkRevision.objects.filter(work=ready[1]).latest('number')
        work.append_revision(ready[1], parent_revision=revision, files=revision.content, **ready[0])
    elif change == 'unknown':
        from apps.assistant.publisher_models import PublicationAttempt
        PublicationAttempt.objects.filter(pk=row.pk).update(state='unconfirmed')
    elif change == 'cancel':
        admission.cancel(row.pk, **ready[0])
        assert not activation.Output.objects.exists()
        return
    now = timezone.now() + timedelta(days=8) if change == 'expiry' else timezone.now()
    with patch('django.utils.timezone.now', return_value=now), pytest.raises((work.WorkError, PermissionDenied)):
        activation.validate(activation.owned(row.pk, ready[0]), ready[0], renderer)
    assert not NativeReportArtifact.objects.exists()


def test_atomic_audit_failure_and_terminal_no_resurrection(ready):
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])
        with patch.object(activation, 'audit_system', return_value=None), pytest.raises(work.WorkError):
            activation.finalize(op.pk)
        assert not NativeReportArtifact.objects.exists()
        op.refresh_from_db()
        assert op.state == 'accepted'
        activation.finalize(op.pk)
        Report.objects.get(pk=NativeReportArtifact.objects.get().report_id).delete()
        activation.finalize(op.pk)
        assert not NativeReportArtifact.objects.exists()


@pytest.mark.parametrize('change', ['audience', 'tree', 'binding', 'html'])
def test_forged_staging_cannot_supply_its_own_evidence(ready, change):
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    staged = activation.Output.objects.get(pk=row.pk)
    value = staged.content
    if change == 'audience':
        value['intent']['audience'] = {'audience': 'studio', 'grants': []}
    elif change == 'tree':
        value['plan']['expected_tree'] = '0' * 40
    elif change == 'binding':
        value['native_output']['binding'] = '0' * 64
    else:
        value['envelope']['html'] += '<p>Unvalidated addition</p>'
    # Simulate internally consistent encrypted corruption, not a supported
    # import API: permanent receipt/attempt and validated output still disagree.
    with connection.cursor() as cursor:
        cursor.execute('UPDATE assistant_privatepublicationoutput SET content=%s, digest=%s, byte_count=%s WHERE receipt_identity=%s',
            [staged._meta.get_field('content').get_prep_value(value), work.digest(value), activation._size(value), row.pk])
    with pytest.raises(work.WorkError):
        activation.validate(activation.owned(row.pk, ready[0]), ready[0], activation.output_evidence.renderer_identity())
    assert not NativeReportArtifact.objects.exists()


def test_short_activation_expiry_and_cancellation_never_revive(ready):
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(seconds=61)):
            activation.process_next()
        op.refresh_from_db()
        assert op.state == 'refused'
        activation.finalize(op.pk)
        assert not NativeReportArtifact.objects.exists()
        activation.cancel(row.pk, **ready[0])
        assert not activation.Output.objects.exists()
        with pytest.raises(PermissionDenied):
            activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])


def test_missing_staging_never_acquires_a_write_permit(ready):
    row = prepare(ready)
    activation.Output.objects.filter(pk=row.pk).delete()
    publisher.run_once(row.pk, **ready[0])
    row.refresh_from_db()
    assert row.permitted_at is None and row.state == 'refused'
    assert not any(call['mode'] == 'publish' for call in ready[4])


def test_cancellation_audit_failure_rolls_back_pending_state_and_erasure(ready):
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])
    with patch.object(activation, 'audit_system', return_value=None), pytest.raises(work.WorkError):
        activation.cancel(row.pk, **ready[0])
    op.refresh_from_db()
    assert op.state == 'accepted' and activation.Output.objects.filter(pk=row.pk).exists()
    with patch.object(activation, 'audit_system', wraps=activation.audit_system) as audit:
        assert activation.cancel(row.pk, **ready[0])
    assert audit.call_args.kwargs['event'] == 'report_availability_cancelled'
    assert not activation.Output.objects.filter(pk=row.pk).exists()
    assert not activation.Operation.objects.filter(pk=op.pk).exists()


@pytest.mark.parametrize('after_commit', [False, True])
def test_worker_crash_before_or_after_final_commit_recovers_one_report(ready, monkeypatch, after_commit):
    from django.db import transaction
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    real = activation._audit
    def crash():
        raise SystemExit('Synthetic local worker crash')
    def audit(op, ctx):
        result = real(op, ctx)
        if op.state == 'activated':
            if after_commit:
                transaction.on_commit(crash)
            else:
                crash()
        return result
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])
        monkeypatch.setattr(activation, '_audit', audit)
        with pytest.raises(SystemExit):
            activation.finalize(op.pk)
        assert NativeReportArtifact.objects.count() == int(after_commit)
        op.refresh_from_db()
        assert op.state == ('activated' if after_commit else 'accepted')
        monkeypatch.setattr(activation, '_audit', real)
        activation.finalize(op.pk)
        assert NativeReportArtifact.objects.count() == 1
        assert sum(call['mode'] == 'publish' for call in ready[4]) == 1


def test_staged_expiry_cleanup_never_decrypts_payloads(ready):
    row = prepare(ready)
    publisher.run_once(row.pk, **ready[0])
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])
        activation.finalize(op.pk)
    field = activation.Output._meta.get_field('content')
    with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(days=8)):
        with patch.object(field, 'from_db_value', side_effect=AssertionError('cleanup decrypted staging')):
            assert activation.purge_expired() == 1
    assert not activation.Output.objects.filter(pk=row.pk).exists()
    assert NativeReportArtifact.objects.count() == 1


@pytest.mark.parametrize('field', ['name', 'description', 'category'])
def test_null_yaml_metadata_rejected_before_activation(ready, field):
    from apps.reports.native_metadata import project
    with pytest.raises(work.WorkError):
        project({'slug': 'fresh', field: None})
    ctx, source, _, _, _ = ready[:5]
    rev = work.WorkRevision.objects.filter(work=source).latest('number')
    files = [
        {'path': 'reports/fresh/report.yaml', 'content': f'slug: fresh\n{field}: null\n'},
        next(f for f in rev.content if f['path'].endswith('generator.py')),
    ]
    r2 = work.append_revision(source, parent_revision=rev, files=files, **ctx)
    with pytest.raises(work.WorkError):
        activation.reviews.create_review(source, r2, selected_paths=[f['path'] for f in files], slug='fresh',
            audience={'audience': 'studio', 'grants': []}, **ctx)
