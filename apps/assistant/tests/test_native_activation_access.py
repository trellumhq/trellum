# ruff: noqa: F401,F811
"""Studio ownership, current viewer policy, quarantine and payload retention."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.utils import timezone

from apps.assistant import native_activation as activation, publisher, publication_admission, work
from apps.assistant.tests.test_native_activation import (
    ready, native, make_review, backend, ctx, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query, prepare,
)
from apps.assistant.tests.test_publisher import unknown, successful
from apps.core.report_access import can_view_report
from apps.orgs.models import PermissionGroupGrant
from apps.reports.models import Report, ReportPermissionGrant
from apps.reports.native_models import NativeReportArtifact
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db(transaction=True)


def promote(ready):
    attempt = prepare(ready)
    publisher.run_once(attempt.pk, **ready[0])
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(attempt.pk, browser={'session': 'synthetic'}, **ready[0])
        activation.finalize(op.pk)
    return op, NativeReportArtifact.objects.get()


def test_second_user_private_grant_revoke_and_creator_source_independence(ready, member, make_group, attach_group, settings, client):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    op, artifact = promote(ready)
    report = artifact.report
    StudioMembership.objects.create(user=member, studio=report.studio, role='viewer')
    assert not can_view_report(member, report)
    group = make_group('Report readers')
    attach_group(member, group)
    grant = PermissionGroupGrant.objects.create(group=group, studio=report.studio, role='viewer', viewer_scope='all')
    assignment = ReportPermissionGrant.objects.create(report=report, grant=grant)
    assert can_view_report(member, report)
    client.force_login(member)
    url = f'/s/{report.studio.org.slug}/{report.studio.slug}/api/reports/{report.slug}/native-content'
    response = client.get(url)
    assert response.status_code == 200 and response.json()['html']
    assert response['Cache-Control'] == 'private, no-store'
    assert response['X-Content-Type-Options'] == 'nosniff'
    field = NativeReportArtifact._meta.get_field('content')
    with patch.object(field, 'from_db_value', side_effect=AssertionError('HEAD decrypted content')):
        head = client.head(url)
    assert head.status_code == 200 and head.content == b''
    # Remove original author's private source and account. Studio delivery stays.
    from apps.assistant.source_models import SourceReadGrant
    SourceReadGrant.objects.filter(studio=report.studio).update(enabled=False)
    ready[1].delete()
    ready[0]['actor'].delete()
    assert client.get(url).status_code == 200
    assignment.delete()
    assert client.get(url).status_code in (403, 404)
    assert NativeReportArtifact.objects.filter(report=report).exists()


def test_all_legacy_content_paths_stay_denied_and_renderer_change_unavailable(ready, client, monkeypatch, settings):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    op, artifact = promote(ready)
    report = artifact.report
    client.force_login(ready[0]['actor'])
    prefix = f'/s/{report.studio.org.slug}/{report.studio.slug}'
    assert client.get(prefix + f'/r/{report.slug}/').status_code == 200
    for path in [f'/r/{report.slug}/index.html', f'/r/{report.slug}/data.json',
                 f'/api/reports/{report.slug}/download', f'/api/reports/{report.slug}/source']:
        assert client.get(prefix + path).status_code in (403, 404, 405)
    from apps.core import storage
    from apps.reports.quarantine import deny
    from apps.runner.services import enqueue
    with pytest.raises(PermissionDenied):
        deny(report.studio, report.slug)
    with pytest.raises(PermissionDenied):
        storage.output_root(report.studio, report.slug)
    with pytest.raises(PermissionDenied):
        enqueue(report, user=ready[0]['actor'])
    original_renderer = activation.output_evidence.renderer_identity
    monkeypatch.setattr(activation.output_evidence, 'renderer_identity', lambda: None)
    assert client.get(prefix + f'/api/reports/{report.slug}/native-content').status_code == 409
    assert client.get(prefix + f'/r/{report.slug}/index.html').status_code == 403
    monkeypatch.setattr(activation.output_evidence, 'renderer_identity', original_renderer)
    with connection.cursor() as cursor:
        cursor.execute('UPDATE reports_nativereportartifact SET content=%s WHERE report_id=%s', ['invalid encrypted envelope', report.pk])
    corrupted = client.get(prefix + f'/api/reports/{report.slug}/native-content')
    assert corrupted.status_code == 409 and corrupted['Cache-Control'] == 'private, no-store'


def test_retention_atomic_payload_removal_and_scan_identity(ready, monkeypatch):
    from apps.core.retention import _sweep_built_data
    from apps.reports.scan import sync_studio_registry
    from apps.assistant.publication_models import PublicationReceipt
    from apps.reports.models import SourceQuarantine
    op, artifact = promote(ready)
    report = artifact.report
    Report.objects.filter(pk=report.pk).update(last_built_at=timezone.now() - timedelta(days=90))
    monkeypatch.setattr('apps.core.retention.built_window', lambda org: 30)
    # Other reports in this fixture have no successful output age.
    preview = _sweep_built_data(delete=False)
    assert preview == (1, artifact.byte_count)
    # Age-only estimates do not authorize deletion. This recently activated
    # fixture still has an unexpired source review, so cleanup must defer.
    assert ready[2].expires_at > timezone.now()
    assert _sweep_built_data(delete=True) == (0, 0)
    artifact.refresh_from_db()
    report.refresh_from_db()
    assert artifact.content is not None and report.data_expired_at is None
    with patch('django.utils.timezone.now', return_value=ready[2].expires_at + timedelta(seconds=1)):
        actual = _sweep_built_data(delete=True)
    assert preview == actual == (1, artifact.byte_count)
    artifact.refresh_from_db()
    report.refresh_from_db()
    assert artifact.content is None and artifact.byte_count == 0 and report.data_expired_at
    assert _sweep_built_data(delete=True) == (0, 0)
    # The quarantined source is absent from the scanned list. Its durable
    # registration must survive regardless of payload availability.
    with patch('trellum.runner.scan_report_configs', return_value=[]):
        sync_studio_registry(report.studio)
    report.refresh_from_db()
    assert report.present_in_scan
    assert PublicationReceipt.objects.filter(pk=op.output_id).exists()
    assert SourceQuarantine.objects.filter(attempt_identity=op.output_id).exists()
    activation.finalize(op.pk)
    assert NativeReportArtifact.objects.get().content is None


def test_late_readonly_reconciliation_then_explicit_activation_after_purge(ready, monkeypatch):
    from apps.assistant import publisher_process
    row = unknown(ready, monkeypatch)
    calls = []
    def reconcile(value, **kwargs):
        calls.append(value['mode'])
        assert value['mode'] == 'reconcile' and 'additions' not in value['request']
        return successful(value['request'], head='c' * 40)
    monkeypatch.setattr(publisher_process, 'run', reconcile)
    with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(minutes=6)):
        publication_admission.purge_expired()
        assert publisher.reconcile(row.pk, **ready[0]) == 'b' * 40
        assert not publication_admission.Intent.objects.exists()
        with patch('apps.assistant.publication_operations.browser_current'):
            op = activation.admit(row.pk, browser={'session': 'synthetic'}, **ready[0])
            activation.finalize(op.pk)
        assert calls == ['reconcile']
        assert publisher.run_once(row.pk, **ready[0]) is None
        assert NativeReportArtifact.objects.get().commit == 'b' * 40


def test_staging_obeys_private_byte_quota_before_any_permit(ready, settings):
    settings.TRELLUM_WORK_CHAT_BYTES = 1
    with pytest.raises(work.WorkLimitReached):
        prepare(ready)
    from apps.assistant.publisher_models import PublicationAttempt
    assert not PublicationAttempt.objects.exists()
    assert not activation.Output.objects.exists()
    assert not any(call['mode'] == 'publish' for call in ready[4])


def test_native_registration_spends_the_existing_scan_report_budget(ready, monkeypatch):
    from apps.reports.scan import _apply_report_cap
    _, artifact = promote(ready)
    monkeypatch.setattr('apps.orgs.quotas.limit', lambda org, key: 1)
    entries = [{'slug': 'ordinary'}]
    assert _apply_report_cap(artifact.report.studio, entries) == (1, 1)
    assert entries == []


def test_native_registration_never_occupies_source_reconciliation_queue(ready, monkeypatch):
    from apps.reports import source_reconciliation, source_summary
    from apps.reports.models import ReportSourceSummary
    _, artifact = promote(ready)
    report = artifact.report
    ordinary = Report.objects.create(studio=report.studio, slug='ordinary-source')
    assert source_summary.acquire(report.pk) is None
    assert not ReportSourceSummary.objects.filter(report=report).exists()
    # Existing due rows must also be excluded, without starving ordinary work
    # when the worker selects its bounded next batch.
    ReportSourceSummary.objects.create(report=report, next_check_at=timezone.now() - timedelta(days=1))
    queued = source_reconciliation.eligible_reports()
    assert not queued.filter(pk=report.pk).exists()
    assert queued.filter(pk=ordinary.pk).exists()
    seen = []
    def reconcile(identifier):
        seen.append(identifier)
        return {'status': 'unchanged', 'bytes': 0}
    monkeypatch.setattr(source_reconciliation, 'reconcile', reconcile)
    source_reconciliation.run_batch()
    assert report.pk not in seen and ordinary.pk in seen


@pytest.mark.parametrize('target', ['studio', 'organization'])
def test_tenant_removal_erases_payload_and_retains_permanent_safety_facts(ready, target):
    from apps.assistant.publication_models import PublicationReceipt
    from apps.reports.models import SourceQuarantine
    op, artifact = promote(ready)
    receipt = op.output_id
    studio = artifact.report.studio
    if target == 'studio':
        studio.delete()
    else:
        studio.org.delete()
    assert not NativeReportArtifact.objects.exists()
    assert not activation.Output.objects.exists()
    assert PublicationReceipt.objects.filter(pk=receipt).exists()
    assert SourceQuarantine.objects.filter(attempt_identity=receipt).exists()
