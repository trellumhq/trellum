"""Logical bytes, reservation admission and rollback, using synthetic content."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import close_old_connections, connections, transaction
from django.test import override_settings

from apps.assistant import storage, turns
from apps.assistant.models import AssistantSession, ChatStorageLedger, ChatStorageReservation

pytestmark = pytest.mark.django_db


def test_canonical_escaped_unicode():
    value = {'z': '\u0000😀é', 'a': ['雪', 1]}
    assert storage.serialized(value) == json.dumps(value, ensure_ascii=True, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()
    assert len(storage.serialized(value)) > len(json.dumps(value, ensure_ascii=False).encode())
    with pytest.raises(storage.StorageError):
        storage.serialized(value, maximum=len(storage.serialized(value)) - 1)


def test_depth_nodes_and_nonfinite():
    value = []
    for _ in range(34):
        value = [value]
    for invalid in (value, [0] * 65536, float('nan'), {1: 'key'}):
        with pytest.raises(storage.StorageError):
            storage.serialized(invalid)


@pytest.mark.parametrize('value', [
    {'x' * 1000: ''}, ['x' * 100] * 10, {'雪' * 30: '😀' * 30},
])
def test_oversized_strings_and_keys_rejected_before_encoding(monkeypatch, value):
    monkeypatch.setattr(storage.json, 'dumps', lambda *a, **kw: pytest.fail('must reject before encoding'))
    with pytest.raises(storage.StorageError):
        storage.serialized(value, maximum=200)


@pytest.mark.parametrize('value', [
    {}, [], (), [True, False, None, -12, 1.5, -0.0],
    {chr(n): chr(n) for n in range(128)}, {'\ud800': '\uffff😀\\"\n'},
])
def test_exact_encoding_budget_includes_keys_separators_and_escapes(value):
    expected = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    assert storage.serialized(value, maximum=len(expected)) == expected
    with pytest.raises(storage.StorageError):
        storage.serialized(value, maximum=len(expected)-1)


@pytest.mark.heavy
def test_rejected_encoding_does_not_copy_a_large_key():
    import tracemalloc
    value = {'x' * (4 * storage.MiB): ''}
    tracemalloc.start()
    try:
        with pytest.raises(storage.StorageError):
            storage.serialized(value, maximum=65536)
        assert tracemalloc.get_traced_memory()[1] < 65536
    finally:
        tracemalloc.stop()


@pytest.fixture
def chat(db):
    from django.contrib.auth import get_user_model
    from apps.orgs.models import Organization
    from apps.studios.models import Studio
    org = Organization.objects.create(name='Byte tests', slug='byte-tests')
    user = get_user_model().objects.create_user('bytes@example.test')
    studio = Studio.objects.create(org=org, name='Bytes', slug='bytes')
    return AssistantSession.objects.create(org=org, user=user, studio=studio)


def test_measure_and_model_updates(chat):
    old = chat.storage_bytes
    chat.state['transcript'].append({'role': 'user', 'content': '雪' * 100})
    chat.save(update_fields=['state'])
    chat.refresh_from_db()
    assert chat.storage_bytes == storage.measure(chat.state, chat.authoring_context, chat.title)
    assert chat.storage_bytes > old
    ledger = ChatStorageLedger.objects.get(pk=chat.org_id)
    assert ledger.ordinary_bytes == chat.storage_bytes


def test_recovery_survives_lower_policy_and_ordinary_exhaustion(chat):
    storage.reserve(chat, key='effect', binding=['x'], recovery=100000, call_id='call')
    with override_settings(TRELLUM_CHAT_SESSION_BYTES=65536, TRELLUM_CHAT_ORG_BYTES=65536,
                           TRELLUM_CHAT_SESSION_RECOVERY_BYTES=65536, TRELLUM_CHAT_ORG_RECOVERY_BYTES=65536):
        chat.state['transcript'].append({'role': 'tool', 'tool_use_id': 'call', 'result': 'x' * 80000})
        storage.write(chat, recovery=True)
    chat.refresh_from_db()
    assert chat.storage_recovery_bytes > 0
    storage.release(chat)
    assert not ChatStorageReservation.objects.filter(session_id=chat.pk).exists()


def test_unknown_reservation_survives_erasure_and_rollback(chat):
    storage.reserve(chat, key='unknown', binding=['x'], recovery=100000, call_id='missing')
    ledger = ChatStorageLedger.objects.get(pk=chat.org_id)
    before = ledger.ordinary_bytes
    identifier = chat.pk
    with pytest.raises(RuntimeError), transaction.atomic():
        chat.delete()
        raise RuntimeError('rollback')
    chat.pk = identifier
    ledger.refresh_from_db()
    assert ledger.ordinary_bytes == before
    assert AssistantSession.objects.filter(pk=chat.pk).exists()
    storage.release(chat)
    assert ChatStorageReservation.objects.filter(session_id=chat.pk).exists()
    chat.delete()
    ledger.refresh_from_db()
    assert ledger.ordinary_bytes == 0
    assert ledger.recovery_reserved == 100000


def test_legacy_pending_shrink_backfill_restart(chat):
    AssistantSession.objects.filter(pk=chat.pk).update(storage_bytes=None, storage_recovery_bytes=None, storage_receipt_bytes=None)
    ChatStorageLedger.objects.filter(pk=chat.org_id).update(ordinary_bytes=0, complete=False)
    with pytest.raises(storage.StorageError, match='accounting'):
        storage.reserve(chat, key='blocked', binding=[], ordinary=1)
    assert storage.backfill(org_id=chat.org_id, max_rows=1)['measured'] == 1
    assert storage.backfill(org_id=chat.org_id, max_rows=1)['complete']
    chat.refresh_from_db()
    assert ChatStorageLedger.objects.get(pk=chat.org_id).ordinary_bytes == chat.storage_bytes


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('pool_kind', ['ordinary', 'recovery'])
def test_org_reservation_race(chat, pool_kind):
    other = AssistantSession.objects.create(org=chat.org, user=chat.user, studio=chat.studio)
    cap = ChatStorageLedger.objects.get(pk=chat.org_id).ordinary_bytes + 100000
    def reserve(pk):
        close_old_connections()
        try:
            try:
                storage.reserve(AssistantSession(pk=pk), key='race', binding=[],
                    ordinary=100000 if pool_kind == 'ordinary' else 0,
                    recovery=100000 if pool_kind == 'recovery' else 0)
                return True
            except storage.StorageError:
                return False
        finally:
            connections.close_all()
    # Settings override is process-global; set it once for both connections.
    policy = {'TRELLUM_CHAT_ORG_BYTES': cap} if pool_kind == 'ordinary' else {'TRELLUM_CHAT_ORG_RECOVERY_BYTES': 101024}
    with override_settings(**policy), ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(reserve, [chat.pk, other.pk]))
    assert sorted(outcomes) == [False, True]


@pytest.mark.heavy
def test_exact_session_boundary_and_unicode_growth(chat):
    cap = 65536
    base = storage.measure(chat.state, chat.authoring_context, chat.title)
    chat.state['padding'] = ''
    overhead = storage.measure(chat.state, chat.authoring_context, chat.title) - base
    chat.state['padding'] = 'x' * (cap - base - overhead)
    with override_settings(TRELLUM_CHAT_SESSION_BYTES=cap):
        chat.save(update_fields=['state'])
        assert chat.storage_bytes == cap
        chat.state['padding'] += '雪'
        with pytest.raises(storage.StorageError):
            chat.save(update_fields=['state'])
    chat.refresh_from_db()
    assert chat.storage_bytes == cap


@pytest.mark.heavy
def test_lost_ack_at_capacity_preserves_committed_receipt(box):
    from apps.assistant.authoring_tools import mutate
    from apps.assistant.models import PrivateInvocation, WorkRevision
    from apps.assistant.tests.test_private_authoring import FILES
    row = box.session
    storage.release(row, provider=True)
    other = AssistantSession.objects.create(org=row.org, user=row.user, studio=row.studio)
    other.state['padding'] = 'x' * 65536
    other.save(update_fields=['state'])
    result = mutate(box, 'create_private_source', {'files': FILES})
    # Another chat fills the exact ordinary allowance before this ack save.
    cap = ChatStorageLedger.objects.get(pk=row.org_id).ordinary_bytes
    with override_settings(TRELLUM_CHAT_ORG_BYTES=cap):
        row.transcript.append({'role': 'assistant', '_response_identity': box.response_identity,
            '_generation': str(row._turn_token), 'content': []})
        row.transcript.append({'role': 'tool', 'tool_use_id': box.call_identity,
            'input': {'files': FILES}, 'result': json.dumps(result)})
        turns.checkpoint(row)
        assert mutate(box, 'create_private_source', {'files': FILES}) == result
    assert PrivateInvocation.objects.filter(session=row).count() == 1
    assert WorkRevision.objects.filter(work__session=row).count() == 1


def test_backfill_durable_receipt_debt_is_resumable(chat):
    from apps.assistant.models import ProposedAction, ChatStorageRecord
    from django.utils import timezone
    proposal = ProposedAction.objects.create(session=chat, org=chat.org, studio=chat.studio, user=chat.user,
        tool='run_report', summary='Synthetic', arguments={}, secret_fields=[], required_role='developer',
        expires_at=timezone.now())
    ChatStorageRecord.objects.all().delete()
    ChatStorageReservation.objects.all().delete()
    ChatStorageLedger.objects.filter(pk=chat.org_id).update(ordinary_bytes=0, recovery_bytes=0,
        recovery_reserved=0, ordinary_reserved=0, complete=False)
    AssistantSession.objects.filter(pk=chat.pk).update(storage_bytes=None, storage_recovery_bytes=None, storage_receipt_bytes=None)
    assert storage.backfill(org_id=chat.org_id, max_rows=1) == {'measured': 1, 'complete': False}
    assert ChatStorageRecord.objects.filter(identity=str(proposal.pk)).exists()
    assert not ChatStorageLedger.objects.get(pk=chat.org_id).complete
    assert storage.backfill(org_id=chat.org_id, max_rows=1)['measured'] == 1
    assert storage.backfill(org_id=chat.org_id, max_rows=1)['complete']


@pytest.mark.parametrize('setting,value', [('TRELLUM_CHAT_SESSION_BYTES', 0),
    ('TRELLUM_CHAT_ORG_BYTES', -1), ('TRELLUM_CHAT_ORG_RECOVERY_BYTES', 'bad')])
def test_invalid_operator_limits(setting, value):
    from django.core.exceptions import ImproperlyConfigured
    with override_settings(**{setting: value}), pytest.raises(ImproperlyConfigured):
        storage.limits()


# Reuse the production-authority fixture; it does not bypass storage admission.
from apps.assistant.tests.test_private_authoring import box  # noqa: E402,F401


@pytest.mark.parametrize('second_committed', [True, False])
def test_reconcile_preserves_committed_siblings_and_fences_unknown_ones(box, second_committed, monkeypatch):
    from apps.assistant import private_runtime
    from apps.assistant.authoring_tools import mutate
    from apps.assistant.tests.test_private_authoring import FILES
    from apps.assistant.models import WorkRevision
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())

    row = box.session
    ids = [box.call_identity, 'second-call']
    row.transcript.append({'role': 'assistant', '_response_identity': box.response_identity,
        '_generation': str(row._turn_token), 'content': [
            {'type': 'tool_use', 'id': identity, 'name': 'create_private_source', 'input': {'files': FILES}}
            for identity in ids]})
    row.state['_continuation_error'] = True
    turns.checkpoint(row)
    results = [mutate(box, 'create_private_source', {'files': FILES})]
    box.call_identity = ids[1]
    if second_committed:
        results.append(mutate(box, 'create_private_source', {'files': FILES}))
    else:
        storage.tool_admission(box, 'create_private_source', {'files': FILES})
    turns.release(row)
    if second_committed:
        assert storage.reconcile(row)
        row.refresh_from_db()
        acks = [entry for entry in row.transcript if entry.get('role') == 'tool']
        assert [entry['tool_use_id'] for entry in acks] == ids
        assert [json.loads(entry['result']) for entry in acks] == results
        assert all(not entry['is_error'] for entry in acks)
        assert not storage.reconcile(row)
    else:
        with pytest.raises(storage.StorageError) as failure:
            storage.reconcile(row)
        assert failure.value.code == 'chat_recovery_pending'
        row.refresh_from_db()
        assert not any(entry.get('role') == 'tool' for entry in row.transcript)
        assert row.state['_continuation_error']
        assert ChatStorageReservation.objects.filter(session_id=row.pk, call_id=ids[1]).exists()
    assert WorkRevision.objects.filter(work__session=row).count() == len(results)


@pytest.mark.heavy
def test_reconcile_lost_ack_by_origin_without_replaying_at_lower_policy(box):
    from apps.assistant.authoring_tools import mutate
    from apps.assistant.tests.test_private_authoring import FILES
    from apps.assistant.models import WorkRevision
    row = box.session
    row.transcript.append({'role': 'assistant', '_response_identity': box.response_identity,
        '_generation': str(row._turn_token), 'content': [{'type': 'tool_use',
        'id': box.call_identity, 'name': 'create_private_source', 'input': {'files': FILES}}]})
    row.state['_continuation_error'] = True
    turns.checkpoint(row)
    expected = mutate(box, 'create_private_source', {'files': FILES})
    # Simulate process loss: only the provider origin and immutable receipt exist.
    turns.release(row)
    with override_settings(TRELLUM_CHAT_ORG_BYTES=65536):
        assert turns.claim(row, 300)
    row.refresh_from_db()
    ack = row.transcript[-1]
    assert json.loads(ack['result']) == expected
    assert not row.state.get('_continuation_error')
    assert WorkRevision.objects.filter(work__session=row).count() == 1
    assert not ChatStorageReservation.objects.filter(session_id=row.pk, call_id=box.call_identity).exists()


def test_reused_call_id_does_not_release_new_response_reservation(chat):
    import uuid
    generation = uuid.uuid4()
    chat.state['transcript'] = [
        {'role': 'assistant', '_response_identity': 'a' * 64, '_generation': str(generation)},
        {'role': 'tool', 'tool_use_id': 'reused', 'result': 'old'},
        {'role': 'assistant', '_response_identity': 'b' * 64, '_generation': str(generation)},
    ]
    chat.save(update_fields=['state'])
    storage.reserve(chat, key='new-response', binding=[], recovery=10000,
        call_id='reused', response_identity='b' * 64, generation=generation)
    storage.release(chat)
    assert ChatStorageReservation.objects.filter(session_id=chat.pk).exists()


@pytest.mark.heavy
def test_accounting_pending_does_not_revoke_admitted_recovery(chat):
    storage.reserve(chat, key='admitted', binding=[], recovery=100000, call_id='ack')
    ChatStorageLedger.objects.filter(pk=chat.org_id).update(complete=False)
    chat.state['transcript'].append({'role': 'tool', 'tool_use_id': 'ack', 'result': 'retained outcome'})
    storage.write(chat, recovery=True)
    chat.refresh_from_db()
    assert chat.storage_recovery_bytes > 0
    assert ChatStorageLedger.objects.get(pk=chat.org_id).complete is False
    with pytest.raises(storage.StorageError):
        storage.reserve(chat, key='new-effect', binding=[], recovery=1)


@pytest.mark.heavy
def test_receipt_cascade_accounting_rolls_back(chat):
    from apps.assistant.models import ProposedAction, ChatStorageRecord
    from django.utils import timezone
    proposal = ProposedAction.objects.create(session=chat, org=chat.org, studio=chat.studio, user=chat.user,
        tool='run_report', arguments={}, secret_fields=[], expires_at=timezone.now())
    before = ChatStorageLedger.objects.values().get(pk=chat.org_id)
    with pytest.raises(RuntimeError), transaction.atomic():
        AssistantSession.objects.filter(pk=chat.pk).delete()
        raise RuntimeError('rollback after receipt cascade')
    assert ChatStorageLedger.objects.values().get(pk=chat.org_id) == before
    assert ChatStorageRecord.objects.filter(kind='proposedaction', identity=str(proposal.pk)).exists()
    chat.refresh_from_db()
    assert chat.storage_receipt_bytes > 0


def test_unbounded_extension_mutation_refused_before_dispatch(box):
    from unittest.mock import Mock
    handler = Mock(return_value='unbounded')
    box._extra['unbounded_write'] = ({'mutates': True}, handler)
    with pytest.raises(storage.StorageError) as failure:
        storage.tool_admission(box, 'unbounded_write', {})
    assert failure.value.code == 'chat_tool_receipt_unavailable'
    handler.assert_not_called()


@pytest.mark.heavy
def test_legacy_terminal_pending_marker_keeps_recovery_debt(chat):
    chat.state['_source_pending'] = {'id': 'legacy', 'tool_use_id': 'legacy-call'}
    chat.save(update_fields=['state'])
    AssistantSession.objects.filter(pk=chat.pk).update(storage_bytes=None, storage_recovery_bytes=None)
    ChatStorageLedger.objects.filter(pk=chat.org_id).update(ordinary_bytes=0, complete=False)
    assert storage.backfill(org_id=chat.org_id, max_rows=1)['measured'] == 1
    assert ChatStorageReservation.objects.filter(session_id=chat.pk, call_id='legacy-state:_source_pending').exists()
    chat.refresh_from_db()
    chat.state.pop('_source_pending')
    chat.state['transcript'].append({'role': 'tool', 'tool_use_id': 'legacy-call', 'result': 'x' * 2000})
    storage.write(chat, recovery=True)
    storage.release(chat)
    assert ChatStorageLedger.objects.get(pk=chat.org_id).recovery_reserved == 0


@pytest.mark.heavy
def test_unknown_byte_reservation_defers_age_cleanup(chat):
    from datetime import timedelta
    from django.utils import timezone
    from apps.assistant.retention import sweep_chat_retention
    storage.reserve(chat, key='uncertain-effect', binding=[], recovery=10000, call_id='unacknowledged')
    AssistantSession.objects.filter(pk=chat.pk).update(updated_at=timezone.now() - timedelta(days=365))
    page = sweep_chat_retention()
    assert page.deferred_uncertain == 1
    assert AssistantSession.objects.filter(pk=chat.pk).exists()



def test_ordinary_growth_cannot_spend_an_existing_recovery_reservation(chat):
    storage.reserve(chat, key='admitted-decision', binding=[], recovery=100000, call_id='pending-decision')
    other = AssistantSession.objects.create(org=chat.org, studio=chat.studio, user=chat.user,
        state={'transcript': [], 'padding': 'x' * 65536})
    cap = ChatStorageLedger.objects.get(pk=chat.org_id).ordinary_bytes
    chat.state['transcript'].append({'role': 'user', 'content': 'Unadmitted ordinary growth'})
    with override_settings(TRELLUM_CHAT_ORG_BYTES=cap), pytest.raises(storage.StorageError):
        storage.write(chat, recovery=True)
    assert ChatStorageReservation.objects.get(session_id=chat.pk).recovery_bytes == 100000


@pytest.mark.heavy
def test_completed_call_cannot_release_another_admissions_capacity(chat):
    import uuid
    from apps.assistant.models import PrivateInvocation
    generation = uuid.uuid4()
    storage.reserve(chat, key='older-admission', binding=[], recovery=100000, call_id='older')
    storage.reserve(chat, key='newer-admission', binding=[], recovery=100000, call_id='newer')
    PrivateInvocation.objects.create(session=chat, generation=generation, response_identity='a' * 64,
        call_identity='newer', argument_hash='b' * 64, tool='synthetic', result={'payload': 'x' * 50000})
    chat.state['transcript'].append({'role': 'tool', 'tool_use_id': 'newer', 'result': 'saved'})
    storage.write(chat, recovery=True)
    storage.release(chat)
    available = sum(ChatStorageReservation.objects.filter(session_id=chat.pk).values_list('recovery_bytes', flat=True))
    assert available >= 100000
    policy = ChatStorageLedger.objects.get(pk=chat.org_id)
    with override_settings(TRELLUM_CHAT_ORG_RECOVERY_BYTES=policy.recovery_bytes + policy.recovery_reserved):
        PrivateInvocation.objects.create(session=chat, generation=generation, response_identity='c' * 64,
            call_identity='older', argument_hash='d' * 64, tool='synthetic', result={'payload': 'x' * 80000})
        chat.state['transcript'].append({'role': 'tool', 'tool_use_id': 'older', 'result': 'saved'})
        storage.write(chat, recovery=True)
        storage.release(chat)
    assert not ChatStorageReservation.objects.filter(session_id=chat.pk).exists()


@pytest.mark.heavy
def test_legacy_receipt_capacity_releases_only_after_factual_close(chat):
    from django.utils import timezone
    from apps.assistant.models import ProposedAction, ChatStorageRecord
    proposal = ProposedAction.objects.create(session=chat, org=chat.org, studio=chat.studio,
        user=chat.user, tool='run_report', status='approved', arguments={}, expires_at=timezone.now())
    ChatStorageRecord.objects.all().delete()
    ChatStorageReservation.objects.all().delete()
    ChatStorageLedger.objects.filter(pk=chat.org_id).update(ordinary_bytes=0, recovery_bytes=0,
        ordinary_reserved=0, recovery_reserved=0, complete=False, receipt_cursor={})
    AssistantSession.objects.filter(pk=chat.pk).update(storage_bytes=None,
        storage_recovery_bytes=None, storage_receipt_bytes=None)
    assert storage.backfill(org_id=chat.org_id, max_rows=3)['complete']
    storage.release(chat)
    assert ChatStorageReservation.objects.filter(session_id=chat.pk).exists()
    proposal.status = 'failed'  # factual closure, no elapsed-time release
    proposal.result = 'No external effect was admitted.'
    proposal.save(update_fields=['status', 'result'])
    storage.release(chat)
    assert not ChatStorageReservation.objects.filter(session_id=chat.pk).exists()


def test_unadmitted_protected_tool_recovers_on_next_turn(chat):
    import uuid

    for tool_name in ('query_source', 'create_private_source', 'run_report'):
        gen = uuid.uuid4()
        chat.state = {
            'transcript': [
                {'role': 'user', 'content': 'go'},
                {
                    'role': 'assistant',
                    'content': [{'type': 'tool_use', 'id': 'call_unadmitted', 'name': tool_name, 'input': {}}],
                    '_response_identity': 'resp_unadmitted',
                    '_generation': str(gen),
                },
            ],
            '_continuation_error': True,
        }
        chat.save(update_fields=['state'])
        assert turns.claim(chat, 60) is True
        chat.refresh_from_db()
        last_tool_result = chat.state['transcript'][-1]
        assert last_tool_result['role'] == 'tool'
        assert last_tool_result['tool_use_id'] == 'call_unadmitted'
        assert last_tool_result['is_error'] is True
        turns.release(chat)

        # With an active response-identity reservation, protected tools remain blocked.
        gen2 = uuid.uuid4()
        storage.reserve(
            chat, key=f'resp-held-{tool_name}', binding=['r'],
            recovery=storage.FRAME_BYTES, response_identity='resp_unadmitted',
            call_id='call_admitted', generation=gen2,
        )
        chat.state = {
            'transcript': [
                {'role': 'user', 'content': 'go'},
                {
                    'role': 'assistant',
                    'content': [{'type': 'tool_use', 'id': 'call_admitted', 'name': tool_name, 'input': {}}],
                    '_response_identity': 'resp_unadmitted',
                    '_generation': str(gen2),
                },
            ],
        }
        chat.save(update_fields=['state'])
        with pytest.raises(storage.StorageError) as blocked:
            turns.claim(chat, 60)
        assert blocked.value.code == 'chat_recovery_pending'
        ChatStorageReservation.objects.filter(session_id=chat.pk).delete()
        ChatStorageLedger.objects.filter(pk=chat.org_id).update(ordinary_reserved=0, recovery_reserved=0)
        AssistantSession.objects.filter(pk=chat.pk).update(turn_token=None, in_flight_until=None)


def test_proposal_approve_reserves_headroom_and_frees_on_close(chat):
    from django.utils import timezone
    from apps.assistant.models import ProposedAction

    proposal = ProposedAction.objects.create(
        session=chat, org=chat.org, studio=chat.studio, user=chat.user,
        tool='run_report', status=ProposedAction.PROPOSED, arguments={}, expires_at=timezone.now(),
    )
    assert ChatStorageReservation.objects.filter(session_id=chat.pk, call_id=f'decision:{proposal.pk}').exists()
    assert not ChatStorageReservation.objects.filter(session_id=chat.pk, call_id=f'proposal:{proposal.pk}').exists()

    # Claiming approval adds the execution reservation without colliding with decision:<pk>.
    storage.reserve(
        chat, key=f'proposal:{proposal.pk}', binding=['run_report', {}],
        recovery=storage.FRAME_BYTES + 524288, call_id=f'proposal:{proposal.pk}',
    )
    assert ChatStorageReservation.objects.filter(session_id=chat.pk, call_id=f'decision:{proposal.pk}').exists()
    assert ChatStorageReservation.objects.filter(session_id=chat.pk, call_id=f'proposal:{proposal.pk}').exists()

    proposal.status = ProposedAction.FAILED
    proposal.result = 'Execution failed cleanly.'
    proposal.save(update_fields=['status', 'result'])
    storage.release(chat)
    assert not ChatStorageReservation.objects.filter(session_id=chat.pk).exists()
    ledger = ChatStorageLedger.objects.get(pk=chat.org_id)
    assert ledger.recovery_reserved == 0


def test_deleting_session_with_open_proposal_frees_ledger_reservations(chat):
    from django.utils import timezone
    from apps.assistant.models import ProposedAction

    ProposedAction.objects.create(
        session=chat, org=chat.org, studio=chat.studio, user=chat.user,
        tool='run_report', status=ProposedAction.PROPOSED, arguments={}, expires_at=timezone.now(),
    )
    ledger_before = ChatStorageLedger.objects.get(pk=chat.org_id)
    assert ledger_before.recovery_reserved > 0
    session_pk = chat.pk
    org_id = chat.org_id
    chat.delete()
    assert not ChatStorageReservation.objects.filter(session_id=session_pk).exists()
    ledger_after = ChatStorageLedger.objects.get(pk=org_id)
    assert ledger_after.recovery_reserved == 0
    assert ledger_after.ordinary_reserved == 0
    assert ledger_after.recovery_bytes == 0
    assert ledger_after.ordinary_bytes == 0

