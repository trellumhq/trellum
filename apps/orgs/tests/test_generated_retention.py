"""Isolated policy tests: these transitions never invoke real cleanup."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError, PermissionDenied
from django.utils import timezone

from apps.core.retention import built_window
from apps.orgs import generated_retention as policy
from apps.orgs.generated_retention_impact import tick
from apps.orgs.models import Organization, GeneratedRetentionImpact
from apps.assistant.generated_data_retention import _effective_policy
from apps.reports.models import Report

pytestmark = pytest.mark.django_db


def prepare(org, actor, days=7):
    org.refresh_from_db()
    _, job = policy.propose(org_id=org.pk, actor=actor, days=days, expected_version=policy.version(org))
    for _ in range(4):
        tick(job.pk)
    job.refresh_from_db()
    assert job.state == 'ready'
    return job


def schedule(org, actor, job):
    return policy.confirm(org_id=org.pk, actor=actor, impact_id=job.pk,
        expected_version=job.policy_version, acknowledge_partial=True)


@pytest.fixture(autouse=True)
def off(settings):
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    settings.CLEANUP_ENABLED = True


@pytest.mark.parametrize('chosen', [None, 0, 7, 30])
def test_legacy_values_never_activate(org, chosen):
    Organization.objects.filter(pk=org.pk).update(retention_built_days=chosen)
    org.refresh_from_db()
    assert _effective_policy(org) is None
    assert org.generated_retention_version is None
    assert built_window(org) == (chosen or 0)


def test_notice_activation_and_clock(org, org_admin, studio):
    report = Report.objects.create(studio=studio, slug='old', last_built_at=timezone.now()-timedelta(days=90))
    job = prepare(org, org_admin)
    assert job.summary['report_generations'] == 1
    assert job.summary['unknown_bytes'] == 1
    assert job.summary['unknown_reconstruction'] == 1
    with pytest.raises(ValidationError):
        policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)
    schedule(org, org_admin, job)
    assert not policy.activate(org.pk)
    org.refresh_from_db()
    assert built_window(org) == 0 and _effective_policy(org) is None
    assert org.retention_built_days is None
    assert job.effective_at >= job.created_at + timedelta(days=7)
    with patch('django.utils.timezone.now', return_value=job.effective_at+timedelta(seconds=1)):
        assert policy.activate(org.pk)
        org.refresh_from_db()
        assert built_window(org) == _effective_policy(org).days == 7
    report.refresh_from_db()
    assert report.data_expired_at is None


@pytest.mark.parametrize('changed', ['operator', 'version', 'chosen', 'actor', 'expired'])
def test_stale_confirmation(org, org_admin, settings, changed):
    job = prepare(org, org_admin)
    if changed == 'operator':
        settings.RETENTION = {**settings.RETENTION, 'built_data_days': 3}
    elif changed == 'version':
        Organization.objects.filter(pk=org.pk).update(generated_retention_version=9)
    elif changed == 'chosen':
        Organization.objects.filter(pk=org.pk).update(retention_built_days=20)
    elif changed == 'actor':
        type(org_admin).objects.filter(pk=org_admin.pk).update(is_active=False)
    else:
        GeneratedRetentionImpact.objects.filter(pk=job.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
    with pytest.raises((ValidationError, PermissionDenied)):
        schedule(org, org_admin, job)


def test_longer_off_cancel_and_no_early_legacy_write(org, org_admin):
    job = prepare(org, org_admin)
    schedule(org, org_admin, job)
    org.refresh_from_db()
    updated, pending = policy.propose(org_id=org.pk, actor=org_admin, days=0, expected_version=policy.version(org))
    assert pending is None and updated.pending_generated_retention is None
    assert not policy.activate(org.pk)
    assert _effective_policy(updated) is None


def test_shorter_active_waits_and_longer_cancels(org, org_admin):
    job = prepare(org, org_admin, 30)
    schedule(org, org_admin, job)
    with patch('django.utils.timezone.now', return_value=job.effective_at+timedelta(seconds=1)):
        assert policy.activate(org.pk)
        org.refresh_from_db()
        shorter = prepare(org, org_admin)
        schedule(org, org_admin, shorter)
        org.refresh_from_db()
        assert built_window(org) == 30
        updated, pending = policy.propose(org_id=org.pk, actor=org_admin, days=60, expected_version=policy.version(org))
        assert pending is None and not updated.pending_generated_retention
        assert built_window(updated) == 60


def test_operator_ceiling_and_change_fails_closed(org, org_admin, settings):
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 5}
    with pytest.raises(ValidationError):
        policy.propose(org_id=org.pk, actor=org_admin, days=7, expected_version=0)
    job = prepare(org, org_admin, 5)
    schedule(org, org_admin, job)
    with patch('django.utils.timezone.now', return_value=job.effective_at+timedelta(seconds=1)):
        assert policy.activate(org.pk)
        org.refresh_from_db()
        assert _effective_policy(org).days == 5
        settings.RETENTION = {**settings.RETENTION, 'built_data_days': 2}
        assert _effective_policy(org) is None
        assert built_window(org) == 0


def test_cleanup_hold_and_bounded_coordinator(org, org_admin, settings):
    from apps.orgs.generated_retention_coordinator import tick as coordinate
    settings.CLEANUP_ENABLED = False
    with patch('apps.assistant.generated_data_retention.sweep_page') as sweep:
        coordinate()
        sweep.assert_not_called()


def test_upload_save_and_old_form_cannot_activate(login, org_admin, org):
    client = login(org_admin)
    url = f'/orgs/{org.slug}/settings/retention'
    response = client.post(url, {'retention_abandoned_upload_days': '90'}, HTTP_ACCEPT='application/json', HTTP_X_TRELLUM_SETTINGS='1')
    assert response.status_code == 200
    org.refresh_from_db()
    assert org.retention_abandoned_upload_days == 90 and org.generated_retention_activation is None
    client.post(url, {'retention_built_days': '7', 'retention_abandoned_upload_days': '20'})
    org.refresh_from_db()
    assert org.retention_built_days is None and org.retention_abandoned_upload_days == 90


def test_status_read_does_not_dispatch(login, org_admin, org, member):
    job = prepare(org, org_admin)
    url = f'/orgs/{org.slug}/settings/generated-retention/{job.pk}'
    with patch('apps.orgs.generated_retention_impact.tick') as worker:
        assert login(org_admin).get(url).status_code == 200
        worker.assert_not_called()
    assert login(member).get(url).status_code == 403


@pytest.mark.parametrize('case', ['revoked', 'operator', 'canceled'])
def test_due_policy_never_promotes_after_context_loss(org, org_admin, settings, case):
    job = prepare(org, org_admin)
    updated = schedule(org, org_admin, job)
    if case == 'operator':
        settings.RETENTION = {**settings.RETENTION, 'built_data_days': 2}
    elif case == 'revoked':
        from apps.orgs.models import OrgMembership
        from apps.core import roles
        OrgMembership.objects.filter(org=org, user=org_admin).update(role=roles.ORG_MEMBER)
    else:
        policy.cancel(org_id=org.pk, actor=org_admin, expected_version=policy.version(updated))
    with patch('django.utils.timezone.now', return_value=job.effective_at+timedelta(seconds=1)):
        assert not policy.activate(org.pk)
    org.refresh_from_db()
    assert org.generated_retention_activation is None


@pytest.mark.parametrize('endpoint', ['change', 'confirm', 'cancel'])
def test_policy_session_admin_csrf_routes(login, org_admin, org, member, endpoint):
    from django.test import Client
    url = f'/orgs/{org.slug}/settings/generated-retention/{endpoint}'
    assert login(member).post(url, {}).status_code == 403
    assert login(org_admin).get(url).status_code == 405
    client = Client(enforce_csrf_checks=True)
    client.force_login(org_admin)
    assert client.post(url, {}).status_code == 403


def test_stale_ordinary_selection_respects_current_window(org, org_admin, studio, settings):
    from apps.orgs.generated_retention_guard import expire_report
    from apps.reports.models import Report
    from apps.core import storage
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    Organization.objects.filter(pk=org.pk).update(retention_built_days=7)
    report = Report.objects.create(studio=studio, slug='stale-selection', last_built_at=timezone.now()-timedelta(days=20))
    # Selection happened under seven days, then an admin preserves the bytes.
    policy.propose(org_id=org.pk, actor=org_admin, days=60, expected_version=0)
    with patch.object(storage, 'delete_output') as delete:
        assert expire_report(report, timezone.now()) is None
        delete.assert_not_called()


def test_coordinator_rotates_durable_units_without_request_cleanup(org, org_admin, settings):
    from apps.orgs.generated_retention_coordinator import tick as coordinate
    from apps.core.models import OpsState
    job = prepare(org, org_admin)
    schedule(org, org_admin, job)
    with patch('apps.orgs.generated_retention.activate') as activate, patch('apps.orgs.generated_retention_impact.tick') as estimate, patch('apps.assistant.generated_data_retention.sweep_page') as sweep:
        coordinate()  # promotion phase; nothing due yet
        coordinate()  # estimate phase; no unfinished jobs
        coordinate()  # cleanup phase; no explicit active revisions
        activate.assert_not_called()
        estimate.assert_not_called()
        sweep.assert_not_called()
    assert OpsState.objects.get(pk='generated_retention_coordinator').payload['phase'] == 0


def test_native_guard_defers_storage_hold_without_releasing(org, studio, org_admin, settings):
    import uuid
    from apps.orgs.generated_retention_guard import expire_report
    from apps.reports.native_models import NativeReportArtifact
    from apps.assistant.models import AssistantSession
    from apps.assistant.storage_models import ChatStorageReservation
    Organization.objects.filter(pk=org.pk).update(retention_built_days=7)
    report = Report.objects.create(studio=studio, slug='native-held', last_built_at=timezone.now()-timedelta(days=20))
    NativeReportArtifact.objects.create(report=report, receipt_identity=uuid.uuid4(), content={'fixture': True}, byte_count=10)
    session = AssistantSession.objects.create(org=org, studio=studio, user=org_admin)
    held = ChatStorageReservation.objects.create(organization_id=org.pk, session_id=session.pk, key='fixture', binding='b', ordinary_bytes=10)
    assert expire_report(report, timezone.now()) is None
    assert ChatStorageReservation.objects.filter(pk=held.pk).exists()
    artifact = NativeReportArtifact.objects.get(report=report)
    assert artifact.content and artifact.byte_count == 10


def test_native_guard_uses_existing_eraser_on_isolated_fixture(org, studio, settings):
    import uuid
    from apps.orgs.generated_retention_guard import expire_report
    from apps.reports.native_models import NativeReportArtifact
    Organization.objects.filter(pk=org.pk).update(retention_built_days=7)
    report = Report.objects.create(studio=studio, slug='native-fixture', last_built_at=timezone.now()-timedelta(days=20))
    receipt = uuid.uuid4()
    NativeReportArtifact.objects.create(report=report, receipt_identity=receipt, content={'fixture': True}, byte_count=10)
    assert expire_report(report, timezone.now()) == 10
    artifact = NativeReportArtifact.objects.get(report=report)
    assert artifact.content is None and artifact.byte_count == 0
    assert artifact.receipt_identity == receipt
    report.refresh_from_db()
    assert report.data_expired_at is not None and report.slug == 'native-fixture'
