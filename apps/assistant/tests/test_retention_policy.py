"""Synthetic policy transitions and metadata-only bounded preparation."""
from datetime import timedelta
from unittest.mock import patch
import pytest
from django.core.exceptions import ValidationError, PermissionDenied
from django.utils import timezone
from apps.assistant.models import AssistantSession, RetentionImpact
from apps.assistant.retention import effective_retention_days, sweep_chat_retention
from apps.assistant.retention_impact import tick
from apps.orgs import chat_retention as policy
from apps.orgs.models import Organization

pytestmark = pytest.mark.django_db


def prepare(org, actor, days=30):
    _, job = policy.propose(org_id=org.pk, actor=actor, days=days, expected_version=0)
    return job


@pytest.mark.parametrize('operator', [180, 0])
def test_inherited_policy(org, settings, operator):
    settings.RETENTION = {**settings.RETENTION, 'assistant_session_days': operator}
    assert effective_retention_days(org_id=org.pk) == operator


@pytest.mark.parametrize('value', [-1, 36501, '180', None, True])
def test_invalid_operator_fails_closed(org, settings, value):
    settings.RETENTION = {**settings.RETENTION, 'assistant_session_days': value}
    with pytest.raises(ValueError):
        effective_retention_days(org_id=org.pk)


def test_reduction_prepare_confirm_cancel_and_no_early_effect(org, org_admin, studio):
    session = AssistantSession.objects.create(org=org, user=org_admin, studio=studio)
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now()-timedelta(days=90))
    job = prepare(org, org_admin)
    tick(job.pk)
    job.refresh_from_db()
    assert job.state == 'ready' and job.examined == 1
    assert job.summary['would_delete_chat'] == job.summary['known_byte_sessions'] == 1
    assert job.summary['known_logical_bytes'] == session.storage_bytes
    assert AssistantSession.objects.filter(pk=session.pk).exists()
    policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)
    assert not policy.activate(org.pk)
    assert effective_retention_days(org_id=org.pk) == 180
    assert sweep_chat_retention().deleted_chats == 0
    org.refresh_from_db()
    policy.cancel(org_id=org.pk, actor=org_admin, expected_version=policy.version(org))
    assert not policy.activate(org.pk)
    org.refresh_from_db()
    assert org.pending_chat_retention is None


def test_due_activation_is_separate_from_cleanup(org, org_admin, studio):
    session = AssistantSession.objects.create(org=org, user=org_admin, studio=studio)
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now()-timedelta(days=90))
    job = prepare(org, org_admin)
    tick(job.pk)
    policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)
    org.refresh_from_db()
    future = job.effective_at + timedelta(seconds=1)
    with patch('django.utils.timezone.now', return_value=future):
        assert policy.activate(org.pk)
        assert AssistantSession.objects.filter(pk=session.pk).exists()
        assert effective_retention_days(org_id=org.pk) == 30
        assert sweep_chat_retention().deleted_chats == 1


@pytest.mark.parametrize('days', [180, 365, 0, None])
def test_non_reductions_apply_directly(org, org_admin, days):
    updated, job = policy.propose(org_id=org.pk, actor=org_admin, days=days, expected_version=0)
    assert job is None and updated.inactive_chat_days == days and policy.version(updated) == 1


@pytest.mark.parametrize('old,new', [(0, 30), (365, None)])
def test_off_and_shorter_inherited_require_preview(org, org_admin, old, new):
    Organization.objects.filter(pk=org.pk).update(inactive_chat_days=old)
    assert prepare(org, org_admin, new).state == 'accepted'


@pytest.mark.parametrize('stale', ['operator', 'policy', 'expired', 'actor'])
def test_stale_confirm_rejected(org, org_admin, settings, stale):
    job = prepare(org, org_admin)
    tick(job.pk)
    if stale == 'operator':
        settings.RETENTION = {**settings.RETENTION, 'assistant_session_days': 90}
    elif stale == 'policy':
        Organization.objects.filter(pk=org.pk).update(chat_retention_version=1)
    elif stale == 'expired':
        RetentionImpact.objects.filter(pk=job.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
    else:
        type(org_admin).objects.filter(pk=org_admin.pk).update(is_active=False)
    with pytest.raises((ValidationError, PermissionDenied)):
        policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)


def test_partial_acknowledgement(org, org_admin):
    job = prepare(org, org_admin)
    RetentionImpact.objects.filter(pk=job.pk).update(state='ready', partial=True, examined=10000)
    with pytest.raises(ValidationError):
        policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)
    policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0, acknowledge_partial=True)


def test_operator_change_cancels_pending(org, org_admin, settings):
    job = prepare(org, org_admin)
    tick(job.pk)
    policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)
    settings.RETENTION = {**settings.RETENTION, 'assistant_session_days': 90}
    assert not policy.activate(org.pk)
    org.refresh_from_db()
    assert org.pending_chat_retention is None


def test_metadata_only_preview_and_resume(org, org_admin, studio):
    AssistantSession.objects.bulk_create([AssistantSession(org=org, user=org_admin, studio=studio,
        state={'secret': 'not an estimate input'}) for _ in range(101)])
    AssistantSession.objects.filter(org=org).update(updated_at=timezone.now()-timedelta(days=90))
    job = prepare(org, org_admin)
    from apps.assistant.retention import MaintenanceDeadline
    # A worker can exhaust its time budget and retain the lease before it commits a page.
    with patch('apps.assistant.retention_impact._process_chat_page', side_effect=MaintenanceDeadline):
        tick(job.pk)
    job.refresh_from_db()
    assert job.state == 'running' and job.examined == 0 and job.lease_until
    resume_at = job.lease_until + timedelta(seconds=1)
    for attempt in range(10):
        previous = job.examined
        with patch('django.utils.timezone.now', return_value=resume_at + timedelta(seconds=11 * attempt)):
            tick(job.pk)
        job.refresh_from_db()
        assert 0 <= job.examined - previous <= 100
        if job.state == 'ready':
            break
    assert job.state == 'ready' and job.examined == 101
    assert AssistantSession.objects.filter(org=org, state={'secret': 'not an estimate input'}).count() == 101


def test_impact_measured_bytes_exclude_unused_reservations(org, org_admin, studio, django_assert_num_queries):
    from apps.assistant import storage
    from apps.assistant.retention_impact import measure_session_metadata

    session = AssistantSession.objects.create(org=org, user=org_admin, studio=studio,
        state={'transcript': [{'role': 'user', 'content': 'private content'}]})
    storage.reserve(session, key='measurement', binding=[], recovery=100000)
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now()-timedelta(days=90))
    measured = AssistantSession.objects.only('storage_bytes', 'storage_receipt_bytes').get(pk=session.pk)
    assert {'state', 'authoring_context'} <= measured.get_deferred_fields()
    with django_assert_num_queries(0):
        total = measure_session_metadata(measured, accounting_complete=True)
    assert total == session.storage_bytes + storage.RESERVATION_METADATA_BYTES
    job = prepare(org, org_admin)
    tick(job.pk)
    job.refresh_from_db()
    assert job.summary['known_logical_bytes'] == total
    assert job.summary['known_byte_sessions'] == 1
    assert not job.summary.get('unknown_byte_sessions')


@pytest.mark.parametrize('unmeasured', ['session', 'organization'])
@pytest.mark.parametrize('resume_checkpoint', [False, True])
def test_impact_partial_accounting_stays_unknown(org, org_admin, studio, unmeasured, resume_checkpoint):
    from apps.assistant.models import ChatStorageLedger
    from apps.assistant.retention import MaintenanceDeadline

    session = AssistantSession.objects.create(org=org, user=org_admin, studio=studio)
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now()-timedelta(days=90))
    if unmeasured == 'session':
        AssistantSession.objects.filter(pk=session.pk).update(storage_bytes=None)
    else:
        ChatStorageLedger.objects.filter(pk=org.pk).update(complete=False)
    job = prepare(org, org_admin)
    if resume_checkpoint:
        with patch('apps.assistant.retention_impact._process_chat_page', side_effect=MaintenanceDeadline):
            tick(job.pk)
        job.refresh_from_db()
        assert job.state == 'running' and job.examined == 0 and job.summary == {} and job.lease_until
    # Each tick is time-bounded; a busy worker may checkpoint before measuring.
    for _ in range(10):
        resume_at = job.lease_until + timedelta(seconds=1) if job.lease_until else timezone.now()
        with patch('django.utils.timezone.now', return_value=resume_at):
            tick(job.pk)
        job.refresh_from_db()
        if job.state == 'ready':
            break
    assert job.state == 'ready' and job.examined == 1, (job.state, job.examined, job.summary)
    assert job.summary['unknown_byte_sessions'] == 1
    assert not job.summary.get('known_logical_bytes')
    assert not job.summary.get('known_byte_sessions')


def test_admin_routes_no_ai_config(login, org, org_admin):
    client = login(org_admin)
    response = client.post(f'/orgs/{org.slug}/settings/chat-retention/change', {'inactive_chat_days': '30', 'retention_version': '0'})
    assert response.status_code == 202
    data = response.json()
    assert client.get(data['status_url']).status_code == 200
    assert client.post(f'/orgs/{org.slug}/settings/chat-retention/confirm', {'impact_id': data['impact']['id'], 'retention_version': '0'}).status_code == 400


@pytest.mark.heavy
def test_impact_hard_page_snapshot_and_partial_bounds(org, org_admin, studio, monkeypatch):
    from apps.assistant import retention_impact
    from django.test.utils import CaptureQueriesContext
    from django.db import connection
    AssistantSession.objects.bulk_create([AssistantSession(org=org, user=org_admin, studio=studio) for _ in range(205)])
    AssistantSession.objects.filter(org=org).update(updated_at=timezone.now()-timedelta(days=90))
    job = prepare(org, org_admin)
    late = AssistantSession(org=org, user=org_admin, studio=studio)
    AssistantSession.objects.bulk_create([late])
    AssistantSession.objects.filter(pk=late.pk).update(updated_at=timezone.now()-timedelta(days=90))
    monkeypatch.setattr(retention_impact, '_protection', lambda session: None)
    with CaptureQueriesContext(connection) as queries:
        tick(job.pk)
    job.refresh_from_db()
    assert job.examined == 100 and job.state == 'running'
    selects = [q['sql'] for q in queries if q['sql'].startswith('SELECT') and 'assistant_assistantsession' in q['sql']]
    assert len(selects) == 1 and 'LIMIT 101' in selects[0]
    assert 'authoring_context' not in selects[0]
    assert 'AS "has_transcript"' in selects[0]
    RetentionImpact.objects.filter(pk=job.pk).update(elapsed_ms=30000)
    tick(job.pk)
    job.refresh_from_db()
    assert job.state == 'ready' and job.partial and job.examined == 100
    assert job.summary['would_delete_chat'] == job.summary['unknown_byte_sessions'] == 100


def test_invalid_persisted_policy_fails_closed(org, org_admin, studio):
    Organization.objects.filter(pk=org.pk).update(inactive_chat_days=-1)
    session = AssistantSession.objects.create(org=org, user=org_admin, studio=studio)
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now()-timedelta(days=365))
    from apps.assistant.retention import run_retention
    from apps.core.models import OpsState
    with pytest.raises(ValueError):
        run_retention()
    assert AssistantSession.objects.filter(pk=session.pk).exists()
    assert not OpsState.objects.get(key='cleanup_assistant').ok


def test_confirmation_current_actor_and_csrf(login, org, org_admin, viewer):
    from django.test import Client
    from django.urls import reverse
    job=prepare(org, org_admin)
    tick(job.pk)
    url=reverse('org-chat-retention-confirm',args=[org.slug])
    assert login(viewer).post(url, {'impact_id':str(job.pk),'retention_version':0}).status_code == 403
    csrf=Client(enforce_csrf_checks=True)
    csrf.force_login(org_admin)
    assert csrf.post(url, {'impact_id':str(job.pk),'retention_version':0}).status_code == 403


def test_coordinator_activation_never_sweeps_in_same_tick(org, org_admin, monkeypatch):
    from apps.assistant import retention
    job=prepare(org, org_admin)
    tick(job.pk)
    policy.confirm(org_id=org.pk,actor=org_admin,impact_id=job.pk,expected_version=0)
    calls=[]
    monkeypatch.setattr(retention,'run_retention',lambda: calls.append('sweep'))
    with patch('django.utils.timezone.now',return_value=job.effective_at+timedelta(seconds=1)):
        retention.coordinator_tick()
    assert calls==[] and effective_retention_days(org_id=org.pk)==30
    retention.coordinator_tick()
    assert calls==['sweep']


def test_expired_worker_and_stale_version_no_preview(org, org_admin):
    job=prepare(org, org_admin)
    RetentionImpact.objects.filter(pk=job.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
    tick(job.pk)
    job.refresh_from_db()
    assert job.state=='expired' and job.examined==0
    job=prepare(org, org_admin)
    Organization.objects.filter(pk=org.pk).update(chat_retention_version=2)
    tick(job.pk)
    job.refresh_from_db()
    assert job.state=='stale' and job.examined==0


def test_short_override_when_operator_off_and_cursor_restart(org, org_admin, studio, settings):
    settings.RETENTION={**settings.RETENTION,'assistant_session_days':0}
    Organization.objects.filter(pk=org.pk).update(inactive_chat_days=30)
    sessions=[AssistantSession.objects.create(org=org,user=org_admin,studio=studio) for _ in range(3)]
    AssistantSession.objects.filter(pk__in=[s.pk for s in sessions]).update(updated_at=timezone.now()-timedelta(days=60))
    first=sweep_chat_retention(max_sessions=1)
    assert first.deleted_chats==1 and not first.complete
    second=sweep_chat_retention(cursor=first.cursor,max_sessions=1)
    assert second.deleted_chats==1 and not second.complete
    assert sweep_chat_retention(cursor=second.cursor,max_sessions=1).complete
    assert not AssistantSession.objects.filter(org=org).exists()


def test_impact_lease_restart_and_snapshot_high_watermark(org,org_admin,studio):
    job=prepare(org,org_admin)
    late=AssistantSession.objects.create(org=org,user=org_admin,studio=studio)
    AssistantSession.objects.filter(pk=late.pk).update(updated_at=timezone.now()-timedelta(days=90))
    RetentionImpact.objects.filter(pk=job.pk).update(state='running',lease_until=timezone.now()+timedelta(seconds=10))
    tick(job.pk)
    job.refresh_from_db()
    assert job.state=='running' and job.examined==0
    RetentionImpact.objects.filter(pk=job.pk).update(lease_until=timezone.now()-timedelta(seconds=1))
    tick(job.pk)
    job.refresh_from_db()
    assert job.state=='ready' and job.examined==0
    assert AssistantSession.objects.filter(pk=late.pk).exists()


@pytest.mark.heavy
def test_impact_ten_thousand_cap(org,org_admin,studio,monkeypatch):
    from apps.assistant import retention_impact
    AssistantSession.objects.bulk_create([AssistantSession(org=org,user=org_admin,studio=studio) for _ in range(2)])
    AssistantSession.objects.filter(org=org).update(updated_at=timezone.now()-timedelta(days=90))
    job=prepare(org,org_admin)
    RetentionImpact.objects.filter(pk=job.pk).update(examined=9999)
    monkeypatch.setattr(retention_impact,'_protection',lambda session: None)
    tick(job.pk)
    job.refresh_from_db()
    assert job.examined==10000 and job.state=='ready' and job.partial
    assert job.summary['would_delete_chat']==1


def test_replacement_cancels_prior_receipt(org, org_admin):
    first=prepare(org,org_admin)
    tick(first.pk)
    policy.confirm(org_id=org.pk,actor=org_admin,impact_id=first.pk,expected_version=0)
    _,second=policy.propose(org_id=org.pk,actor=org_admin,days=60,expected_version=1)
    tick(second.pk)
    policy.confirm(org_id=org.pk,actor=org_admin,impact_id=second.pk,expected_version=1)
    first.refresh_from_db()
    assert first.state=='canceled'
    with patch('django.utils.timezone.now',return_value=second.effective_at+timedelta(seconds=1)):
        assert policy.activate(org.pk)
    assert effective_retention_days(org_id=org.pk)==60


def test_disabled_backlog_still_advances_bounded_cursor(org,org_admin,studio):
    disabled=Organization.objects.create(slug='disabled-retention',name='Disabled',inactive_chat_days=0)
    earlier=AssistantSession.objects.create(org=disabled,user=org_admin,purpose='portal')
    later=AssistantSession.objects.create(org=org,user=org_admin,studio=studio)
    AssistantSession.objects.filter(pk=earlier.pk).update(updated_at=timezone.now()-timedelta(days=400))
    AssistantSession.objects.filter(pk=later.pk).update(updated_at=timezone.now()-timedelta(days=365))
    first=sweep_chat_retention(max_sessions=1)
    assert first.scanned_sessions==1 and first.renewed==1 and not first.complete
    second=sweep_chat_retention(cursor=first.cursor,max_sessions=1)
    assert second.deleted_chats==1 and second.complete
    assert AssistantSession.objects.filter(pk=earlier.pk).exists()


@pytest.mark.parametrize('action', ['change', 'confirm', 'cancel'])
def test_policy_write_rolls_back_when_audit_is_unavailable(login, org, org_admin, monkeypatch, action):
    from apps.orgs import chat_retention_views
    job = prepare(org, org_admin)
    tick(job.pk)
    if action == 'cancel':
        policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)
    org.refresh_from_db()
    job.refresh_from_db()
    before = (org.inactive_chat_days, policy.version(org), org.pending_chat_retention,
              org.chat_retention_due_at, job.state)
    monkeypatch.setattr(chat_retention_views, 'audit', lambda *args, **kwargs: None)
    response = login(org_admin).post(f'/orgs/{org.slug}/settings/chat-retention/{action}', {
        'inactive_chat_days': '365', 'retention_version': policy.version(org),
        'impact_id': str(job.pk), 'acknowledge_partial': 'on',
    })
    assert response.status_code == 503
    assert 'unconfirmed' in response.json()['message']
    org.refresh_from_db()
    job.refresh_from_db()
    assert (org.inactive_chat_days, policy.version(org), org.pending_chat_retention,
            org.chat_retention_due_at, job.state) == before


def test_activation_rolls_back_when_audit_is_unavailable(org, org_admin, monkeypatch):
    from django.db import DatabaseError
    job = prepare(org, org_admin)
    tick(job.pk)
    policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)
    monkeypatch.setattr('apps.core.audit.audit_system', lambda *args, **kwargs: None)
    with patch('django.utils.timezone.now', return_value=job.effective_at + timedelta(seconds=1)):
        with pytest.raises(DatabaseError):
            policy.activate(org.pk)
    org.refresh_from_db()
    job.refresh_from_db()
    assert policy.effective_days(org) == 180
    assert org.pending_chat_retention['impact'] == str(job.pk)
    assert job.state == 'scheduled'


@pytest.mark.parametrize('state', ['accepted', 'running', 'ready'])
def test_settings_restores_current_actors_preparation(login, org, org_admin, state):
    from django.urls import reverse
    job = prepare(org, org_admin)
    RetentionImpact.objects.filter(pk=job.pk).update(state=state)
    response = login(org_admin).get(reverse('org-assistant', args=[org.slug]))
    assert response.status_code == 200
    assert response.context['retention_status_url'] == reverse('org-chat-retention-status', args=[org.slug, job.pk])
    assert RetentionImpact.objects.filter(org=org).count() == 1


@pytest.mark.parametrize('stale', ['actor', 'org', 'expired', 'version', 'operator', 'canceled'])
def test_settings_does_not_restore_foreign_or_stale_preparation(login, org, other_org, org_admin, make_user, settings, stale):
    from apps.core import roles
    from django.urls import reverse
    job = prepare(org, org_admin)
    if stale == 'actor':
        other = make_user('another-admin@example.com', org=org, org_role=roles.ORG_ADMIN)
        RetentionImpact.objects.filter(pk=job.pk).update(actor=other)
    elif stale == 'org':
        RetentionImpact.objects.filter(pk=job.pk).update(org=other_org)
    elif stale == 'expired':
        RetentionImpact.objects.filter(pk=job.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
    elif stale == 'version':
        Organization.objects.filter(pk=org.pk).update(chat_retention_version=1)
    elif stale == 'operator':
        settings.RETENTION = {**settings.RETENTION, 'assistant_session_days': 90}
    else:
        RetentionImpact.objects.filter(pk=job.pk).update(state='canceled')
    response = login(org_admin).get(reverse('org-assistant', args=[org.slug]))
    assert response.status_code == 200
    assert response.context['retention_status_url'] == ''


@pytest.mark.parametrize('state', ['accepted', 'running'])
def test_unfinished_obsolete_estimate_does_not_block_new_policy(org, org_admin, state):
    first = prepare(org, org_admin)
    RetentionImpact.objects.filter(pk=first.pk).update(state=state)
    policy.propose(org_id=org.pk, actor=org_admin, days=365, expected_version=0)
    updated, second = policy.propose(org_id=org.pk, actor=org_admin, days=60, expected_version=1)
    assert second.pk != first.pk
    assert second.old_days == 365 and second.policy_version == 1
    assert policy.version(updated) == 1


@pytest.mark.parametrize('changed', ['operator', 'actor', 'envelope'])
@pytest.mark.parametrize('audit_available', [True, False])
def test_automatic_cancellation_is_audited_atomically(org, org_admin, settings, monkeypatch, changed, audit_available):
    from django.db import DatabaseError
    from apps.core.models import AuditLog
    job = prepare(org, org_admin)
    tick(job.pk)
    policy.confirm(org_id=org.pk, actor=org_admin, impact_id=job.pk, expected_version=0)
    org.refresh_from_db()
    if changed == 'operator':
        settings.RETENTION = {**settings.RETENTION, 'assistant_session_days': 90}
        reason = 'policy_context_changed'
    elif changed == 'actor':
        type(org_admin).objects.filter(pk=org_admin.pk).update(is_active=False)
        reason = 'administrator_unavailable'
    else:
        Organization.objects.filter(pk=org.pk).update(pending_chat_retention={'invalid': True})
        org.refresh_from_db()
        reason = 'invalid_pending_policy'
    pending = org.pending_chat_retention
    if audit_available:
        assert policy.activate(org.pk) is False
        event = AuditLog.objects.get(org=org, action='assistant.config.update')
        assert event.metadata['event'] == 'canceled'
        assert event.metadata['reason'] == reason
    else:
        monkeypatch.setattr('apps.core.audit.audit_system', lambda *args, **kwargs: None)
        with pytest.raises(DatabaseError):
            policy.activate(org.pk)
        assert not AuditLog.objects.filter(org=org, action='assistant.config.update').exists()
    org.refresh_from_db()
    assert org.pending_chat_retention == (None if audit_available else pending)
    assert policy.version(org) == (2 if audit_available else 1)
