"""Policy resolution through the existing synthetic payload expiry foundation."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import models
from django.utils import timezone

from apps.orgs import generated_retention as policy
from apps.orgs.generated_retention_impact import tick
from apps.orgs.models import GeneratedRetentionImpact
from apps.assistant import generated_data_retention as expiry
from apps.assistant.tests.test_generated_data_retention import aged, copies, ctx, source_context  # noqa: F401

pytestmark = pytest.mark.django_db


def test_explicit_revision_estimates_and_rechecks_private_family(ctx, settings):
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    settings.CLEANUP_ENABLED = True
    source, revision, candidate = aged(ctx, days=20)
    job, preview, stage = copies(ctx, source, revision, candidate)
    org = ctx['studio'].org
    actor = ctx['actor']
    # The synthetic work fixture actor must also be an organization admin.
    from apps.orgs.models import OrgMembership
    from apps.core import roles
    OrgMembership.objects.update_or_create(org=org, user=actor, defaults={'role': roles.ORG_ADMIN})
    _, impact = policy.propose(org_id=org.pk, actor=actor, days=7, expected_version=0)
    for _ in range(4):
        tick(impact.pk)
    impact.refresh_from_db()
    assert impact.state == 'ready'
    assert impact.summary['private_families'] == impact.summary['kept_previews'] == 1
    assert impact.summary['known_logical_bytes'] == candidate.byte_count + preview.byte_count + stage.byte_count
    assert candidate.content and source.kept_preview_id == preview.pk
    policy.confirm(org_id=org.pk, actor=actor, impact_id=impact.pk, expected_version=0, acknowledge_partial=True)
    assert expiry.sweep_page(org_id=org.pk)['inactive']
    with patch('django.utils.timezone.now', return_value=impact.effective_at+timedelta(seconds=1)):
        assert policy.activate(org.pk)
        org.refresh_from_db()
        current = expiry._effective_policy(org)
        assert current.days == 7
        # Selection made under the old revision cannot cross a subsequent hold.
        settings.CLEANUP_ENABLED = False
        outcome = expiry.sweep_page(org_id=org.pk)
        assert outcome['inactive']
        candidate.refresh_from_db()
        assert candidate.content and candidate.data_expired_at is None


@pytest.mark.heavy
def test_bounded_metadata_resume(org, org_admin, studio, settings, django_assert_num_queries):
    from apps.reports.models import Report
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    Report.objects.bulk_create([Report(studio=studio, slug=f'bounded-{n}',
        last_built_at=timezone.now()-timedelta(days=100)) for n in range(151)])
    _, job = policy.propose(org_id=org.pk, actor=org_admin, days=7, expected_version=0)
    tick(job.pk)
    job.refresh_from_db()
    assert job.examined == 100 and job.phase == 0 and job.state == 'running'
    # New tick reloads the durable cursor; no in-memory work survives a restart.
    tick(job.pk)
    job.refresh_from_db()
    assert job.examined == 151 and job.phase == 1
    tick(job.pk)
    tick(job.pk)
    job.refresh_from_db()
    assert job.state == 'ready' and not job.partial
    assert job.summary['report_generations'] == 151
    assert not Report.objects.filter(data_expired_at__isnull=False).exists()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_expiry_policy_write_race_defers_without_mutation(org, org_admin, studio, settings):
    """Independent connections exercise the shared cross-service scope fence."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import close_old_connections, connection
    from django.core.exceptions import ValidationError
    from apps.assistant.work import LOCK_NAMESPACE
    from apps.orgs.models import Organization
    from apps.orgs.generated_retention_guard import expire_report
    from apps.reports.models import Report
    settings.CLEANUP_ENABLED = True
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    Organization.objects.filter(pk=org.pk).update(retention_built_days=7)
    report = Report.objects.create(studio=studio, slug='concurrent-policy', last_built_at=timezone.now()-timedelta(days=20))
    locked, release = Event(), Event()
    def hold_policy_scope():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_lock(%s, 0)', [LOCK_NAMESPACE])
            locked.set()
            assert release.wait(5)
        finally:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s, 0)', [LOCK_NAMESPACE])
            connection.close()
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(hold_policy_scope)
        try:
            assert locked.wait(5)
            with patch('apps.core.storage.delete_output') as delete:
                assert expire_report(report, timezone.now()) is None
                delete.assert_not_called()
            with pytest.raises(ValidationError):
                policy.propose(org_id=org.pk, actor=org_admin, days=3, expected_version=0)
        finally:
            release.set()
        future.result(timeout=5)
    org.refresh_from_db()
    assert org.retention_built_days == 7 and org.generated_retention_activation is None


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_storage_expiry_does_not_hold_the_global_chat_lock(org, org_admin, studio, settings):
    from concurrent.futures import ThreadPoolExecutor
    from django.core.exceptions import ValidationError
    from django.db import close_old_connections, connection, transaction
    from apps.assistant.retention import _try_scope
    from apps.core import roles
    from apps.orgs.models import Organization, OrgMembership
    from apps.orgs.generated_retention_guard import expire_report
    from apps.reports.models import Report

    settings.CLEANUP_ENABLED = True
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    Organization.objects.filter(pk=org.pk).update(retention_built_days=7)
    other = Organization.objects.create(slug='other-cleanup-scope', name='Other cleanup scope')
    OrgMembership.objects.create(org=other, user=org_admin, role=roles.ORG_ADMIN)
    report = Report.objects.create(studio=studio, slug='slow-storage',
        last_built_at=timezone.now()-timedelta(days=20))

    def concurrent_requests():
        close_old_connections()
        try:
            with transaction.atomic():
                assert _try_scope(), 'Storage IO must not hold the global Chat mutation lock.'
            with pytest.raises(ValidationError):
                policy.propose(org_id=org.pk, actor=org_admin, days=0, expected_version=0)
            updated, pending = policy.propose(org_id=other.pk, actor=org_admin, days=0, expected_version=0)
            assert updated.retention_built_days == 0 and pending is None
        finally:
            connection.close()

    def storage_delete(*_):
        assert not connection.in_atomic_block
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(concurrent_requests).result(timeout=5)
        return 0

    with patch('apps.core.storage.delete_output', side_effect=storage_delete):
        assert expire_report(report, timezone.now()) == 0
    report.refresh_from_db()
    assert report.data_expired_at is not None
    # Finishing storage cleanup releases this organization's policy fence too.
    updated, pending = policy.propose(org_id=org.pk, actor=org_admin, days=0, expected_version=0)
    assert updated.retention_built_days == 0 and pending is None
