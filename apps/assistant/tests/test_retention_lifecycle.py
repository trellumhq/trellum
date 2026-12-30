"""Synthetic retention concurrency and bounded maintenance regressions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from django.db import close_old_connections, connection
from django.utils import timezone

from apps.assistant.models import AssistantSession
from apps.assistant import turns


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kept", [False, True])
def test_selected_old_chat_renewed_before_cleanup_mutation(studio, org_admin, monkeypatch, kept):
    """Separate PostgreSQL connections, synchronized after old-ID selection."""
    from apps.assistant import retention
    session = AssistantSession.objects.create(studio=studio, org=studio.org, user=org_admin, purpose='workspace')
    if kept:
        from apps.assistant import work
        from apps.assistant.tests.repository_fixtures import ready_repo
        ready_repo(studio)
        context = dict(studio=studio, actor=org_admin, session=session)
        item, revision = work.create_work(files=[{'path': 'analysis.py', 'content': '# synthetic'}], **context)
        work.keep_revision(item, revision, **context)
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now() - timedelta(days=365))
    selected, renewed = Event(), Event()
    original = retention._candidate

    def intercept(*args, **kwargs):
        selected.set()
        assert renewed.wait(10), 'claim thread did not finish'
        return original(*args, **kwargs)

    monkeypatch.setattr(retention, '_candidate', intercept)

    def cleanup():
        close_old_connections()
        try:
            return retention.sweep_chat_retention()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(cleanup)
        assert selected.wait(10), 'cleanup did not select old IDs'
        assert turns.claim(session, 60)
        renewed.set()
        future.result(timeout=15)
    assert AssistantSession.objects.filter(pk=session.pk, turn_token=session._turn_token).exists()


@pytest.fixture
def ctx(studio, org_admin):
    from apps.assistant.tests.repository_fixtures import ready_repo
    ready_repo(studio)
    session = AssistantSession.objects.create(studio=studio, org=studio.org, user=org_admin, purpose='workspace')
    return dict(studio=studio, actor=org_admin, session=session)


def age(ctx):
    AssistantSession.objects.filter(pk=ctx['session'].pk).update(updated_at=timezone.now() - timedelta(days=365))


def make_work(ctx):
    from apps.assistant.work import create_work
    return create_work(files=[{'path': 'analysis.py', 'content': '# synthetic'}], **ctx)


@pytest.mark.django_db
def test_kept_whole_lineage_clear_once_and_dry_run(ctx):
    from apps.assistant import work, retention
    from apps.assistant.models import default_state
    from apps.core.models import OpsState, AuditLog
    item, revision = make_work(ctx)
    work.append_revision(item, parent_revision=revision, files=[{'path': 'analysis.py', 'content': '# second'}], **ctx)
    work.keep_revision(item, revision, **ctx)
    unrelated, _ = make_work(ctx)
    AssistantSession.objects.filter(pk=ctx['session'].pk).update(state={'transcript': [{'role': 'user', 'content': 'synthetic'}]}, authoring_context={'version': 1, 'pins': []})
    age(ctx)
    before = (OpsState.objects.count(), AuditLog.objects.count())
    dry = retention.run_retention(dry_run=True)
    assert (dry.protected_kept, dry.cleared_transcripts, dry.removed_private_work) == (1, 1, 1)
    assert (OpsState.objects.count(), AuditLog.objects.count()) == before
    assert unrelated.__class__.objects.filter(pk=unrelated.pk).exists()
    real = retention.sweep_chat_retention()
    assert (real.cleared_transcripts, real.removed_private_work, real.deleted_chats) == (1, 1, 0)
    assert item.revisions.count() == 2
    ctx['session'].refresh_from_db()
    assert ctx['session'].state == default_state()
    assert ctx['session'].authoring_context == {'version': 1, 'pins': []}
    again = retention.sweep_chat_retention()
    assert (again.unchanged_shells, again.cleared_transcripts, again.removed_private_work) == (1, 0, 0)


@pytest.mark.django_db
@pytest.mark.parametrize('state', ['failed', 'cancelled'])
def test_terminal_source_partial_results_are_cleared_and_accounted(source_context, state):
    from apps.assistant import retention, storage, work
    from apps.assistant.models import SourceQuery
    from apps.assistant.source_access import policy_fingerprint
    from apps.assistant.storage_models import ChatStorageLedger, ChatStorageRecord

    studio, actor, session, grant = source_context
    from apps.assistant.tests.repository_fixtures import ready_repo
    ready_repo(studio)
    context = dict(studio=studio, actor=actor, session=session)
    item, revision = make_work(context)
    work.keep_revision(item, revision, **context)
    old = timezone.now() - timedelta(days=365)
    row = SourceQuery.objects.create(studio=studio, org=studio.org, user=actor,
        session=session, grant=grant, state=state, kind='query', sql='SELECT 1',
        policy_fingerprint=policy_fingerprint(grant), accepted_at=old, finished_at=old,
        result={'partial': ['synthetic stored result']})
    storage.release(session, provider=True)
    age(context)
    record = ChatStorageRecord.objects.get(kind='sourcequery', identity=str(row.pk))
    before = record.logical_bytes
    ledger_before = ChatStorageLedger.objects.get(organization_id=studio.org_id).recovery_bytes

    assert retention.sweep_chat_retention(dry_run=True).cleared_source_snapshots == 1
    row.refresh_from_db()
    assert row.result and row.sql
    assert retention.sweep_chat_retention().cleared_source_snapshots == 1
    row.refresh_from_db()
    record.refresh_from_db()
    assert row.result == {} and row.sql == ''
    assert row.state == state and row.result_expired_at is None
    assert record.logical_bytes < before
    assert record.logical_bytes == len(storage.serialized(storage.model_payload(row))) + storage.RECEIPT_METADATA_BYTES
    assert ChatStorageLedger.objects.get(organization_id=studio.org_id).recovery_bytes == ledger_before + record.logical_bytes - before
    item.refresh_from_db()
    assert item.kept_revision_id == revision.pk
    assert retention.sweep_chat_retention().cleared_source_snapshots == 0


@pytest.mark.django_db
@pytest.mark.parametrize('marker', ['_private_run_pending', '_private_run_continuing', '_source_pending'])
def test_uncertain_ack_markers_protect_content(ctx, marker):
    from apps.assistant.retention import sweep_chat_retention
    AssistantSession.objects.filter(pk=ctx['session'].pk).update(state={marker: 'synthetic'})
    age(ctx)
    page = sweep_chat_retention()
    assert page.deferred_uncertain == 1 and page.deleted_chats == 0


@pytest.mark.django_db
@pytest.mark.parametrize('kind', ['active', 'expired', 'agent_reservation', 'preview_reservation'])
def test_owners_and_independent_started_reservations(ctx, kind):
    import uuid
    from apps.assistant.models import AgentExecutionReservation, PreviewReservation
    from apps.assistant.retention import sweep_chat_retention
    session = ctx['session']
    if kind in ('active', 'expired'):
        AssistantSession.objects.filter(pk=session.pk).update(turn_token=uuid.uuid4(), in_flight_until=timezone.now() + timedelta(seconds=60 if kind == 'active' else -60))
    elif kind == 'agent_reservation':
        AgentExecutionReservation.objects.create(id=uuid.uuid4(), organization_id=session.org_id,
            studio_id=session.studio_id, actor_id=session.user_id, conversation_id=session.pk, started=True)
    else:
        PreviewReservation.objects.create(id=uuid.uuid4(), organization_id=session.org_id, conversation_id=session.pk, started=True)
    age(ctx)
    page = sweep_chat_retention()
    assert page.deferred_active + page.deferred_uncertain == 1
    assert AssistantSession.objects.filter(pk=session.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('state', ['accepted', 'running', 'unconfirmed'])
def test_source_queries_protect_even_expired_lease(source_context, state):
    from apps.assistant.models import SourceQuery
    from apps.assistant.retention import sweep_chat_retention
    studio, actor, session, grant = source_context
    SourceQuery.objects.create(studio=studio, user=actor, session=session, org=studio.org, grant=grant,
        state=state, kind='query', sql='SELECT 1', lease_expires_at=timezone.now() - timedelta(days=1))
    age({'session': session})
    page = sweep_chat_retention()
    assert page.deferred_active + page.deferred_uncertain == 1


@pytest.mark.django_db
@pytest.mark.parametrize('value', [-1, '180', True, 36501, None])
def test_invalid_policy_refuses_cleanup(ctx, settings, value):
    from apps.assistant.retention import sweep_chat_retention
    settings.RETENTION = {**settings.RETENTION, 'assistant_session_days': value}
    age(ctx)
    with pytest.raises(ValueError):
        sweep_chat_retention()
    assert AssistantSession.objects.filter(pk=ctx['session'].pk).exists()


@pytest.mark.django_db
def test_off_and_meaningful_claim_not_read(ctx, settings):
    from apps.assistant.retention import sweep_chat_retention
    age(ctx)
    session = AssistantSession.objects.get(pk=ctx['session'].pk)
    assert sweep_chat_retention(dry_run=True).deleted_chats == 1
    assert turns.claim(session, 60)
    assert sweep_chat_retention().scanned_sessions == 0
    turns.release(session)
    age(ctx)
    settings.RETENTION = {**settings.RETENTION, 'assistant_session_days': 0}
    assert sweep_chat_retention().scanned_sessions == 0


@pytest.mark.heavy
@pytest.mark.django_db
def test_graph_budget_defers_without_pruning_and_later_rows_progress(ctx):
    from apps.assistant import retention, work
    item, revision = make_work(ctx)
    for n in range(8):
        revision = work.append_revision(item, parent_revision=revision, files=[{'path': 'analysis.py', 'content': f'# {n}'}], **ctx)
    age(ctx)
    later = AssistantSession.objects.create(studio=ctx['studio'], org=ctx['studio'].org, user=ctx['actor'])
    AssistantSession.objects.filter(pk=later.pk).update(updated_at=timezone.now() - timedelta(days=364))
    first = retention.sweep_chat_retention(max_sessions=1, max_children=8)
    assert first.deferred_oversized == 1 and not first.complete
    second = retention.sweep_chat_retention(cursor=first.cursor, max_sessions=1, max_children=8)
    assert second.deleted_chats == 1 and second.complete
    assert item.revisions.count() == 9


# The source fixtures use only synthetic persisted grants.
from apps.assistant.tests.test_source_access import source_context  # noqa: E402,F401


@pytest.mark.django_db
@pytest.mark.parametrize('kind', ['run_accepted', 'run_running', 'run_unconfirmed', 'continuation',
    'preview_accepted', 'preview_running', 'preview_unconfirmed', 'verification_pending',
    'verification_running', 'verification_slot', 'review_pending', 'publication_queued',
    'publication_unconfirmed', 'activation', 'publication_attempt'])
def test_private_operation_guards(ctx, kind):
    import uuid
    from apps.assistant.models import (AgentRun, AgentExecutionReservation, PrivateInvocation,
        PrivateRunContinuation, PreviewPreparation, RemoteVerification, RemoteVerificationSlot,
        ReviewPreparation, SourceReview, PublicationOperation, PrivatePublicationOutput,
        NativeActivationOperation, PublicationIntent, PublicationAttempt)
    from apps.assistant.retention import sweep_chat_retention
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
    item, revision, candidate = synthetic_candidate(ctx)
    now = timezone.now()
    later = now + timedelta(days=1)
    if kind.startswith('run_'):
        AgentRun.objects.filter(pk=candidate.run_id).update(state=kind[4:])
    elif kind == 'continuation':
        invocation = PrivateInvocation.objects.create(session=ctx['session'], generation=uuid.uuid4(),
            response_identity='synthetic', call_identity='synthetic', argument_hash='a' * 64, tool='synthetic', result={})
        PrivateRunContinuation.objects.create(run=candidate.run, invocation=invocation, provider_identity='a' * 64)
    elif kind.startswith('preview_'):
        PreviewPreparation.objects.create(candidate=candidate, idempotency_key='synthetic', binding='a' * 64,
            renderer='synthetic', state=kind[8:], lease_expires_at=now - timedelta(days=1))
    elif kind.startswith('verification') or kind == 'review_pending':
        row = RemoteVerification.objects.create(work=item, revision=revision, key='synthetic',
            digest='a' * 64, request={}, state='success' if kind in ('verification_slot', 'review_pending') else kind[13:],
            accepted_until=later, retain_until=later)
        if kind == 'verification_slot':
            RemoteVerificationSlot.objects.create(slot=1, verification=row.pk, attempt=uuid.uuid4(), deadline=now - timedelta(days=1))
        elif kind == 'review_pending':
            ReviewPreparation.objects.create(work=item, revision=revision, verification=row, request={}, digest='a' * 64)
    else:
        review = SourceReview.objects.create(work=item, revision=revision, digest='a' * 64, content={}, byte_count=2, expires_at=later)
        if kind.startswith('publication_') and kind != 'publication_attempt':
            PublicationOperation.objects.create(id=uuid.uuid4(), work=item, review=review,
                review_identity=review.pk, review_digest=review.digest, login_digest='a' * 64,
                browser={}, state=kind[12:], expires_at=later, next_at=now)
        elif kind == 'activation':
            output = PrivatePublicationOutput.objects.create(receipt_identity=uuid.uuid4(), review=review,
                audience='studio', content={}, digest='a' * 64, byte_count=2, expires_at=later)
            NativeActivationOperation.objects.create(output=output, login_digest='a' * 64, browser={},
                evidence_digest='b' * 64, expires_at=later)
        else:
            intent = PublicationIntent.objects.create(id=uuid.uuid4(), review=review, digest='a' * 64, content={}, byte_count=2, expires_at=later)
            PublicationAttempt.objects.create(id=intent.pk, receipt_identity=uuid.uuid4(),
                studio_identity=ctx['studio'].pk, actor_identity=ctx['actor'].pk,
                repository_identity='a' * 64, configuration_generation=1, repository_node='synthetic',
                repository_number=1, ref_node='synthetic', qualified_ref='refs/heads/main',
                expected_parent='a' * 40, expected_tree='b' * 40, request_digest='a' * 64,
                intent_digest='a' * 64, marker=uuid.uuid4(), quarantine_identity=uuid.uuid4(),
                quarantine_generation=1, state='unconfirmed', permitted_at=now)
    assert not AgentExecutionReservation.objects.exists()
    age(ctx)
    page = sweep_chat_retention()
    assert page.deferred_active + page.deferred_uncertain == 1, page
    assert page.deleted_chats == 0


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('lock', ['global', 'row'])
def test_busy_locks_advance_cursor_without_waiting(ctx, lock):
    from django.db import transaction
    from apps.assistant import retention, work
    entered, finish = Event(), Event()
    age(ctx)
    def holder():
        close_old_connections()
        try:
            with transaction.atomic():
                if lock == 'global':
                    work.lock_scope()
                else:
                    AssistantSession.objects.select_for_update().get(pk=ctx['session'].pk)
                entered.set()
                assert finish.wait(10)
        finally:
            connection.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(holder)
        assert entered.wait(10)
        try:
            page = retention.sweep_chat_retention()
            assert page.deferred_busy == 1 and page.scanned_sessions == 1 and page.complete
        finally:
            finish.set()
        future.result(timeout=15)
    assert retention.sweep_chat_retention().deleted_chats == 1


@pytest.mark.django_db
def test_deadline_restart_and_no_transcript_selection(ctx, monkeypatch):
    from django.test.utils import CaptureQueriesContext
    from apps.assistant import retention
    age(ctx)
    original = retention.monotonic
    from contextlib import nullcontext
    monkeypatch.setattr(retention, '_budget', lambda end: nullcontext())
    values = iter([0, 3, 3])
    monkeypatch.setattr(retention, 'monotonic', lambda: next(values, 3))
    with CaptureQueriesContext(connection) as queries:
        page = retention.sweep_chat_retention()
    assert not page.complete and page.scanned_sessions == 0
    assert all('"state"' not in q['sql'] for q in queries)
    monkeypatch.setattr(retention, 'monotonic', original)
    assert retention.sweep_chat_retention(cursor=page.cursor).deleted_chats == 1


@pytest.mark.django_db
def test_target_health_not_masked_and_dry_command_read_only(ctx, settings, capsys):
    import io
    from django.core.management import call_command
    from apps.core import health
    from apps.core.models import OpsState, AuditLog
    settings.CLEANUP_ENABLED = True
    age(ctx)
    before = AuditLog.objects.count()
    out = io.StringIO()
    call_command('cleanup', target=['purge_assistant_sessions'], dry_run=True, stdout=out)
    assert 'scanned 1' in out.getvalue() and 'byte totals unknown' in out.getvalue()
    assert not OpsState.objects.exists() and AuditLog.objects.count() == before
    OpsState.record('cleanup_assistant', ok=False, deferred_uncertain=1)
    OpsState.record('cleanup', ok=True, removed={}, failures={})
    row = next(c for c in health.run_checks(quick=True) if c['label'] == 'retention')
    assert not row['ok'] and 'assistant cleanup' in row['detail']


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_statement_deadline_interrupts_and_rolls_back_candidate(ctx, monkeypatch):
    from apps.assistant import retention
    age(ctx)
    def slow_graph(*args):
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_sleep(5)')
        raise AssertionError('statement timeout did not interrupt synthetic slow SQL')
    monkeypatch.setattr(retention, '_graph_fits', slow_graph)
    page = retention.sweep_chat_retention(deadline_seconds=0.1)
    assert page.deferred_busy == 1 and page.deleted_chats == 0
    assert AssistantSession.objects.filter(pk=ctx['session'].pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('status,expected', [('proposed', 1), ('approved', 0)])
def test_unapproved_obsolete_proposal_not_indefinitely_protected(ctx, status, expected):
    from apps.assistant.models import ProposedAction
    from apps.assistant.retention import sweep_chat_retention
    ProposedAction.objects.create(session=ctx['session'], studio=ctx['studio'], org=ctx['studio'].org,
        user=ctx['actor'], tool='synthetic', summary='synthetic', required_role='admin',
        status=status, expires_at=timezone.now() - timedelta(days=1))
    age(ctx)
    page = sweep_chat_retention()
    assert page.deleted_chats == expected
    assert page.deferred_active == 1 - expected


@pytest.mark.django_db
def test_management_admission_fences_turn_and_retention_without_network(ctx):
    from apps.assistant.models import ProposedAction
    from apps.assistant.views import _claim_proposal, _close_proposal
    from apps.assistant.retention import sweep_chat_retention
    proposal = ProposedAction.objects.create(session=ctx['session'], studio=ctx['studio'], org=ctx['studio'].org,
        user=ctx['actor'], tool='synthetic', summary='synthetic', required_role='admin',
        expires_at=timezone.now() + timedelta(days=1))
    assert _claim_proposal(proposal)
    assert not _claim_proposal(proposal)
    other = ProposedAction.objects.create(session=ctx['session'], studio=ctx['studio'], org=ctx['studio'].org,
        user=ctx['actor'], tool='synthetic', summary='second synthetic action', required_role='admin',
        expires_at=timezone.now() + timedelta(days=1))
    assert not _claim_proposal(other)
    assert not turns.claim(ctx['session'], 60)
    age(ctx)
    assert sweep_chat_retention().deferred_active == 1
    assert _close_proposal(proposal, ProposedAction.EXECUTED, 'synthetic').status_code == 200
    assert _claim_proposal(other)
    assert _close_proposal(other, ProposedAction.EXECUTED, 'synthetic second result').status_code == 200
    assert turns.claim(ctx['session'], 60)


@pytest.mark.django_db
def test_expiring_stale_proposal_read_cannot_clear_admitted_action(ctx, monkeypatch):
    """Approval wins after a competing reader loaded the still-proposed card."""
    from types import SimpleNamespace
    from apps.assistant import views
    from apps.assistant.models import ProposedAction
    deadline = timezone.now() + timedelta(seconds=10)
    proposal = ProposedAction.objects.create(session=ctx['session'], studio=ctx['studio'],
        org=ctx['studio'].org, user=ctx['actor'], tool='synthetic', summary='synthetic',
        required_role='admin', expires_at=deadline)
    request = SimpleNamespace(user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])
    monkeypatch.setattr(views, '_session_rows', lambda request: AssistantSession.objects.filter(pk=ctx['session'].pk))
    get_object = views.get_object_or_404

    def read_before_approval(*args, **kwargs):
        stale = get_object(*args, **kwargs)
        assert views._claim_proposal(stale)
        monkeypatch.setattr(views.timezone, 'now', lambda: deadline + timedelta(seconds=1))
        return stale

    monkeypatch.setattr(views, 'get_object_or_404', read_before_approval)
    _, refusal = views._open_proposal(request, proposal.pk)
    proposal.refresh_from_db()
    assert proposal.status == ProposedAction.APPROVED
    assert refusal.status_code == 409
    assert not turns.claim(ctx['session'], 60)


@pytest.mark.django_db
def test_trusted_authoring_context_write_renews_meaningful_activity(ctx):
    from types import SimpleNamespace
    from apps.assistant.authoring_access import remember
    age(ctx)
    remember(SimpleNamespace(session=ctx['session'], actor=ctx['actor']), [])
    ctx['session'].refresh_from_db()
    assert ctx['session'].updated_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
@pytest.mark.parametrize('facts', [None, {'last_completed_at': '2000-01-01T00:00:00+00:00'},
    {'sweep_started_at': '2000-01-01T00:00:00+00:00', 'cursor': {'after': 1}}])
def test_other_success_does_not_mask_missing_or_overdue_assistant_pass(settings, facts):
    from apps.core import health
    from apps.core.models import OpsState
    settings.CLEANUP_ENABLED = True
    OpsState.record('cleanup', ok=True, removed={}, failures={})
    if facts is not None:
        OpsState.record('cleanup_assistant', **facts)
    row = next(c for c in health.run_checks(quick=True) if c['label'] == 'retention')
    assert not row['ok'] and 'assistant cleanup' in row['detail']


@pytest.mark.heavy
@pytest.mark.django_db
@pytest.mark.parametrize('size', [10, 100])
def test_legacy_storage_guard_does_not_decode_or_prune(ctx, size, monkeypatch):
    from django.test.utils import CaptureQueriesContext
    from apps.assistant import retention
    monkeypatch.setattr(retention, 'MAX_GRAPH_STORAGE_BYTES', 32)
    AssistantSession.objects.filter(pk=ctx['session'].pk).update(state={'transcript': ['synthetic' * size]})
    age(ctx)
    with CaptureQueriesContext(connection) as captured:
        page = retention.sweep_chat_retention()
    assert page.deferred_oversized == 1 and page.deleted_chats == 0
    assert not any('SELECT "assistant_assistantsession"."state"' in q['sql'] for q in captured)
    assert AssistantSession.objects.get(pk=ctx['session'].pk).state['transcript'] == ['synthetic' * size]


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_subordinate_row_lock_timeout_rolls_back_and_reports_busy(source_context):
    from django.db import transaction
    from apps.assistant.models import SourceQuery
    from apps.assistant.retention import sweep_chat_retention
    studio, actor, session, grant = source_context
    query = SourceQuery.objects.create(studio=studio, user=actor, session=session, org=studio.org,
        grant=grant, state='succeeded', kind='query', sql='SELECT 1')
    age({'session': session})
    locked, finish = Event(), Event()
    def holder():
        close_old_connections()
        try:
            with transaction.atomic():
                SourceQuery.objects.select_for_update().get(pk=query.pk)
                locked.set()
                assert finish.wait(10)
        finally:
            connection.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(holder)
        assert locked.wait(10)
        try:
            page = sweep_chat_retention()
            assert page.deferred_busy == 1 and page.deleted_chats == 0
        finally:
            finish.set()
        future.result(timeout=15)
    assert AssistantSession.objects.filter(pk=session.pk).exists()
    assert sweep_chat_retention().deleted_chats == 1


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_source_admission_cannot_slip_behind_final_cleanup_check(source_context, monkeypatch):
    from django.core.exceptions import PermissionDenied
    from apps.assistant import retention, source_queries, work
    studio, actor, session, grant = source_context
    age({'session': session})
    checked, entering, finish = Event(), Event(), Event()
    original_graph, original_lock = retention._graph_fits, work.lock_scope
    def graph(*args):
        checked.set()
        assert finish.wait(10)
        return original_graph(*args)
    def source_lock():
        entering.set()
        return original_lock()
    monkeypatch.setattr(retention, '_graph_fits', graph)
    monkeypatch.setattr(work, 'lock_scope', source_lock)
    def cleanup():
        close_old_connections()
        try:
            return retention.sweep_chat_retention()
        finally:
            connection.close()
    def admit():
        close_old_connections()
        try:
            with pytest.raises(PermissionDenied):
                source_queries.admit(studio=studio, actor=actor, session=session,
                    grant_id=grant.pk, sql='SELECT 1', idempotency_key='synthetic')
        finally:
            connection.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        cleanup_future = pool.submit(cleanup)
        assert checked.wait(10)
        admission_future = pool.submit(admit)
        assert entering.wait(10)
        finish.set()
        assert cleanup_future.result(timeout=15).deleted_chats == 1
        admission_future.result(timeout=15)


@pytest.mark.django_db
def test_new_agent_run_admission_touches_activity(ctx):
    from apps.assistant.agent_runs import admit_run
    item, revision = make_work(ctx)
    age(ctx)
    admit_run(item, revision, kind='analysis', idempotency_key='synthetic', **ctx)
    ctx['session'].refresh_from_db()
    assert ctx['session'].updated_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_independent_source_reservation_defers_after_terminal_job_and_expired_clock(source_context):
    import uuid
    from apps.assistant.models import SourceQuery, SourceExecutionReservation
    from apps.assistant.retention import sweep_chat_retention
    studio, actor, session, grant = source_context
    query = SourceQuery.objects.create(studio=studio, user=actor, session=session, org=studio.org,
        grant=grant, state='succeeded', kind='query', sql='SELECT 1')
    SourceExecutionReservation.objects.create(id=query.pk, organization_id=studio.org_id,
        lease_token=uuid.uuid4(), expires_at=timezone.now() - timedelta(days=1))
    age({'session': session})
    page = sweep_chat_retention()
    assert page.deferred_uncertain == 1 and page.deleted_chats == 0
    assert SourceExecutionReservation.objects.filter(pk=query.pk).exists()
    assert SourceQuery.objects.get(pk=query.pk).sql == 'SELECT 1'


@pytest.mark.django_db
def test_expired_inherited_query_recipe_does_not_block_new_work(source_context):
    from apps.assistant import work
    from apps.assistant.models import PrivateWork, SourceQuery, WorkQueryRecipe
    from apps.assistant.source_access import policy_fingerprint
    from apps.assistant.tests.test_private_work import expire_query_result

    studio, actor, session, grant = source_context
    from apps.assistant.tests.repository_fixtures import ready_repo
    ready_repo(studio)
    session.purpose = 'workspace'
    session.save(update_fields=['purpose'])
    fp = policy_fingerprint(grant)
    q1 = SourceQuery.objects.create(
        studio=studio, user=actor, session=session, org=studio.org,
        grant=grant, state='succeeded', kind='query', sql='SELECT 1 AS n',
        policy_fingerprint=fp, finished_at=timezone.now(),
        result={'columns': ['n'], 'rows': [[1]], 'truncated': False, 'elapsed_ms': 1, 'query': 'SELECT 1', 'executed_at': timezone.now().isoformat()},
    )
    w1, r1 = work.create_work(
        studio=studio, actor=actor, session=session,
        files=[{'path': 'reports/example/report.py', 'content': 'x = 1\n'}],
        source_query_ids=[str(q1.pk)],
    )
    assert WorkQueryRecipe.objects.filter(work=w1, original_query_id=q1.pk).exists()

    # Expire the source query after capture, then create a dependent work inheriting its provenance.
    expire_query_result(q1)
    w2, _ = work.create_work(
        studio=studio, actor=actor, session=session,
        files=[{'path': 'reports/example/report.py', 'content': 'x = 2\n'}],
        source_query_ids=[],
        dependencies=r1.provenance,
    )
    assert PrivateWork.objects.filter(pk=w2.pk).exists()
    assert WorkQueryRecipe.objects.filter(work=w2, original_query_id=q1.pk).exists()

