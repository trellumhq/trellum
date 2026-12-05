"""Canonical logical bytes and atomic, non-expiring recovery reservations.

All callers acquire the existing global work lock before session/accounting
rows. Provider IO is never performed here. Legacy debt is measured, not erased.
"""
import hashlib
import json
import re
import time

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from .authoring_tools import PRIVATE_WRITES as _PRIVATE_EFFECT_TOOLS
from .storage_models import ChatStorageLedger as Ledger, ChatStorageReservation as Reservation

MiB = 1024 * 1024
BODY_BYTES = 65536
FRAME_BYTES = 4 * MiB
INPUT_BYTES = 8 * MiB
CONTEXT_BYTES = 65536
METADATA_BYTES = 1024
RESERVATION_METADATA_BYTES = 1024
RECEIPT_METADATA_BYTES = 512


class StorageError(ValueError):
    def __init__(self, code='chat_storage_full'):
        self.code = code
        messages = {
            'storage_accounting_pending': 'Chat storage accounting needs to finish before more work can be saved. Ask your instance operator; saved history remains available.',
            'chat_payload_too_large': 'This request or tool payload exceeds the chat byte or structural limit. Saved history is preserved.',
            'chat_recovery_pending': 'An earlier operation needs reconciliation. Its effects will not be repeated.',
            'chat_tool_receipt_unavailable': 'This tool cannot guarantee a bounded durable acknowledgement. No operation was admitted.',
            'storage_legacy_oversized': 'Legacy chat content exceeds the bounded inspection ceiling. It remains unmeasured and has not been erased.',
        }
        super().__init__(messages.get(code,
            'Chat storage is full. Saved history is preserved; remove unneeded chats or use a smaller request.'))

    def response(self):
        from django.http import JsonResponse
        response = JsonResponse({'code': self.code, 'error': str(self)}, status=409)
        response['Cache-Control'] = 'private, no-store'
        return response


def limits():
    names = ('SESSION_BYTES', 'SESSION_RECOVERY_BYTES', 'ORG_BYTES', 'ORG_RECOVERY_BYTES')
    values = []
    for name, default in zip(names, (24 * MiB, 16 * MiB, 512 * MiB, 128 * MiB)):
        value = getattr(settings, 'TRELLUM_CHAT_' + name, default)
        if type(value) is not int or not 65536 <= value <= 1024 * 1024 * MiB:
            raise ImproperlyConfigured('TRELLUM_CHAT_' + name + ' must be an integer byte limit between 65536 and 1 TiB.')
        values.append(value)
    return values


_ESCAPED_CHAR = re.compile(r'["\\\x00-\x1f]|[^\x20-\x7e]')


def serialized(value, *, maximum=None, depth=32, nodes=65536):
    """Prove the canonical byte size before allocating the encoded payload.

    Strings include dictionary keys and exact ASCII JSON escaping. The walk
    stops at the remaining byte/node budget; the encoder only receives a
    payload already proven to fit. No unbounded encoding mode is available.
    """
    maximum = FRAME_BYTES if maximum is None else maximum
    if type(maximum) is not int or maximum < 0:
        raise StorageError('chat_payload_too_large')
    pending, count, size = [(value, 0)], 0, 0
    while pending:
        item, level = pending.pop()
        count += 1
        if level > depth or count > nodes:
            raise StorageError('chat_payload_too_large')
        if type(item) in (dict, list, tuple):
            children = len(item) * (2 if type(item) is dict else 1)
            if children > nodes - count or children + size > maximum:
                raise StorageError('chat_payload_too_large')
            size += 2 + max(0, len(item) - 1)  # Delimiters and commas.
            if type(item) is dict:
                size += len(item)  # Colons.
                if any(type(key) is not str for key in item):
                    raise StorageError('chat_payload_too_large')
                pending.extend((key, level + 1) for key in item)
                pending.extend((v, level + 1) for v in item.values())
            else:
                pending.extend((v, level + 1) for v in item)
        elif type(item) is str:
            size += len(item) + 2  # Quotes and the minimum one byte per char.
            if size > maximum:
                raise StorageError('chat_payload_too_large')
            for match in _ESCAPED_CHAR.finditer(item):
                char = match.group()
                size += 1 if char in '"\\\b\f\n\r\t' else 5 if ord(char) <= 0xffff else 11
                if size > maximum:
                    raise StorageError('chat_payload_too_large')
        elif type(item) in (int, float, bool, type(None)):
            # Bound numeric conversion independently of the interpreter's
            # optional decimal-string limit, before calling the encoder.
            if type(item) is int and item.bit_length() > 14300:
                raise StorageError('chat_payload_too_large')
            try:
                size += len(json.dumps(item, allow_nan=False))
            except (ValueError, TypeError, OverflowError):
                raise StorageError('chat_payload_too_large') from None
        else:
            raise StorageError('chat_payload_too_large')
        if size > maximum:
            raise StorageError('chat_payload_too_large')
    try:
        # Sorted keys make binding and accounting independent of dict insertion.
        raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise StorageError('chat_payload_too_large') from None
    if len(raw) != size or len(raw) > maximum:
        raise StorageError('chat_payload_too_large')
    return raw


def measure(state, context, title):
    serialized(context, maximum=CONTEXT_BYTES)
    session_cap, recovery_cap, _, _ = limits()
    # Individual frames have 32-depth/65536-node limits. Wrapping retained
    # frames adds depth; aggregate nodes cannot exceed their allocated bytes.
    return len(serialized({'version': 1, 'state': state, 'authoring_context': context},
        maximum=session_cap + recovery_cap,
        depth=64, nodes=max(65536, session_cap + recovery_cap))) + len(title.encode('utf-8')) + METADATA_BYTES


def legacy_measure(state, context, title):
    return len(serialized({'version': 1, 'state': state, 'authoring_context': context},
        maximum=64 * MiB, nodes=1048576, depth=128)) + len(title.encode('utf-8')) + METADATA_BYTES


def preflight_effect(session, *, args=None, closures=(), future_nodes=2048):
    """Prove structural room before effect admission, as well as byte room.

    Private outcomes are fixed typed identifiers; source results have at most
    200x200 scalar cells. Future node headroom is intentionally conservative.
    """
    import copy
    state = copy.deepcopy(session.state)
    state.setdefault('transcript', []).append({'role': 'tool', 'input': args or {},
        'result': 'x' * 4096, 'provenance': None})
    state['transcript'].extend(closures)
    state['_storage_projection_only'] = [None] * future_nodes
    measure(state, session.authoring_context, session.title)


def _lock(session, *, metadata_only=False):
    from .work import lock_scope
    from .models import AssistantSession
    lock_scope()
    rows = AssistantSession.objects.select_for_update()
    if metadata_only:
        rows = rows.defer('state', 'authoring_context')
    return rows.get(pk=session.pk)


def _ledger(org_id):
    ledger, _ = Ledger.objects.get_or_create(organization_id=org_id)
    return Ledger.objects.select_for_update().get(pk=ledger.pk)


def _ready(ledger):
    if not ledger.complete:
        from .models import AssistantSession
        # Indexed existence only. Never aggregate or load legacy state on a request.
        if AssistantSession.objects.filter(org_id=ledger.pk).exists():
            raise StorageError('storage_accounting_pending')
        ledger.complete = True


def _reservations(row):
    return Reservation.objects.filter(session_id=row.pk).order_by('pk')


def _consume(row, ledger, amount, field):
    for reservation in _reservations(row).select_for_update():
        used = min(amount, getattr(reservation, field))
        if used:
            setattr(reservation, field, getattr(reservation, field) - used)
            reservation.save(update_fields=[field])
            counter = 'ordinary_reserved' if field == 'ordinary_bytes' else 'recovery_reserved'
            setattr(ledger, counter, getattr(ledger, counter) - used)
            amount -= used
        if not amount:
            return
    if amount:
        raise StorageError()


def _recovery_write(row, state, context):
    old = row.state or {}
    if any(old.get(key) or state.get(key) for key in
            ('_source_pending', '_private_run_pending', '_private_run_continuing')):
        return True
    old_tools = [entry for entry in old.get('transcript', []) if entry.get('role') == 'tool']
    new_tools = [entry for entry in state.get('transcript', []) if entry.get('role') == 'tool']
    if new_tools != old_tools:
        return True
    if context != row.authoring_context:
        # Trusted pins may grow inside an admitted tool before its ack. A new
        # ordinary question may not spend an unrelated pending decision's pool.
        transcript = old.get('transcript', [])
        latest = next((e for e in reversed(transcript) if e.get('role') == 'assistant'), {})
        return bool(latest.get('_response_identity') and _reservations(row).filter(
            response_identity=latest['_response_identity']).exists())
    return False


def account(row, *, state, context, title, recovery=False):
    """Called inside global/session transaction, before writing the envelope."""
    ledger = _ledger(row.org_id)
    recovery = recovery and _recovery_write(row, state, context)
    old = row.storage_bytes
    # Unknown legacy writes may only shrink their current measured envelope.
    baseline = legacy_measure(row.state, row.authoring_context, row.title) if old is None else old
    try:
        total = measure(state, context, title)
    except StorageError:
        total = legacy_measure(state, context, title)
        if total > baseline:
            raise
    delta = total - baseline
    debt_recovery = delta > 0 and recovery and not ledger.complete
    if delta > 0 and not debt_recovery:
        _ready(ledger)
    session_cap, recovery_cap, org_cap, _ = limits()
    old_recovery = row.storage_recovery_bytes or 0
    ordinary_old = baseline - old_recovery
    extra_recovery = 0
    if debt_recovery:
        _consume(row, ledger, delta, 'recovery_bytes')
        extra_recovery = delta
    elif delta > 0:
        # Provider reservations are ordinary capacity owned by this session.
        own = sum(_reservations(row).values_list('ordinary_bytes', flat=True))
        ordinary_room = min(session_cap - ordinary_old,
            org_cap - ledger.ordinary_bytes - ledger.ordinary_reserved + own)
        extra_recovery = max(0, delta - max(0, ordinary_room))
        ordinary_growth = delta - extra_recovery
        if ordinary_growth and own:
            _consume(row, ledger, min(ordinary_growth, own), 'ordinary_bytes')
        if extra_recovery:
            if not recovery:
                raise StorageError()
            _consume(row, ledger, extra_recovery, 'recovery_bytes')
    new_recovery = max(0, old_recovery + min(delta, 0)) + extra_recovery
    if delta > 0 and new_recovery > recovery_cap and not recovery:
        raise StorageError()
    if old is None:
        # First measurement records debt even when it exceeds today's policy.
        ledger.ordinary_bytes += baseline
    ledger.ordinary_bytes += (total - new_recovery) - ordinary_old
    ledger.recovery_bytes += new_recovery - old_recovery
    ledger.save()
    row.storage_bytes, row.storage_recovery_bytes = total, new_recovery
    return total


@transaction.atomic
def write(session, *, state=None, context=None, title=None, release=False, recovery=False, activity=True):
    from .models import AssistantSession
    row = _lock(session)
    state = session.state if state is None else state
    context = row.authoring_context if context is None else context
    title = row.title if title is None else title
    account(row, state=state, context=context, title=title, recovery=recovery)
    values = dict(state=state, authoring_context=context, title=title,
                  storage_bytes=row.storage_bytes, storage_recovery_bytes=row.storage_recovery_bytes,
                  updated_at=timezone.now())
    if not activity:
        values.pop('updated_at')
    if release:
        values.update(turn_token=None, in_flight_until=None)
    AssistantSession.objects.filter(pk=row.pk).update(**values)
    session.storage_bytes, session.storage_recovery_bytes = row.storage_bytes, row.storage_recovery_bytes
    session.updated_at = values.get('updated_at', row.updated_at)


@transaction.atomic
def reserve(session, *, key, binding, ordinary=0, recovery=0, call_id='', response_identity='', generation=None):
    """Reserve before dispatch. Repeated identities cannot change their binding."""
    row = _lock(session)
    ledger = _ledger(row.org_id)
    digest = hashlib.sha256(serialized(binding)).hexdigest()
    key = hashlib.sha256(key.encode()).hexdigest()
    old = Reservation.objects.filter(session_id=row.pk, key=key).first()
    if old:
        if old.binding != digest:
            raise StorageError('chat_operation_changed')
        return old
    _ready(ledger)
    if row.storage_bytes is None:
        raise StorageError('storage_accounting_pending')
    session_cap, recovery_cap, org_cap, org_recovery = limits()
    own_o = sum(_reservations(row).values_list('ordinary_bytes', flat=True))
    own_r = sum(_reservations(row).values_list('recovery_bytes', flat=True))
    receipts = receipt_bytes(row.pk)
    if (row.storage_bytes - (row.storage_recovery_bytes or 0) + own_o + ordinary > session_cap
            or ledger.ordinary_bytes + ledger.ordinary_reserved + ordinary > org_cap
            or (row.storage_recovery_bytes or 0) + receipts + own_r + recovery + RESERVATION_METADATA_BYTES > recovery_cap
            or ledger.recovery_bytes + ledger.recovery_reserved + recovery + RESERVATION_METADATA_BYTES > org_recovery):
        raise StorageError()
    record = Reservation.objects.create(organization_id=row.org_id, session_id=row.pk,
        key=key, binding=digest, ordinary_bytes=ordinary, recovery_bytes=recovery, recovery_capacity=recovery, call_id=call_id,
        response_identity=response_identity, generation=generation)
    ledger.ordinary_reserved += ordinary
    ledger.recovery_reserved += recovery
    ledger.recovery_bytes += RESERVATION_METADATA_BYTES
    _receipt_delta(row.pk, RESERVATION_METADATA_BYTES)
    ledger.save()
    return record


def receipt_bytes(session_id):
    from .models import AssistantSession
    return AssistantSession.objects.filter(pk=session_id).values_list('storage_receipt_bytes', flat=True).first() or 0


def _receipt_delta(session_id, delta):
    from django.db.models import F, Value
    from django.db.models.functions import Coalesce
    from .models import AssistantSession
    AssistantSession.objects.filter(pk=session_id).update(
        storage_receipt_bytes=Coalesce(F('storage_receipt_bytes'), Value(0)) + delta)


@transaction.atomic
def release(session, *, provider=False):
    """Only complete persisted acknowledgements free recovery headroom."""
    row = _lock(session)
    ledger = _ledger(row.org_id)
    state = row.state or {}
    from .models import SourceQuery, AgentRun, ProposedAction
    pending = (state.get('_source_pending') or state.get('_private_run_pending') or state.get('_private_run_continuing')
        or SourceQuery.objects.filter(session_id=row.pk, state__in=['accepted', 'running', 'unconfirmed']).exists()
        or AgentRun.objects.filter(session_id=row.pk, state__in=['accepted', 'running', 'unconfirmed']).exists()
        or ProposedAction.objects.filter(session_id=row.pk, status='approved').exists())
    records = list(_reservations(row).select_for_update())
    eligible = []
    required = 0
    for record in records:
        acknowledged = record.call_id and any(e.get('role') == 'tool' and e.get('tool_use_id') == record.call_id for e in state.get('transcript', []))
        if record.response_identity:
            transcript = state.get('transcript', [])
            origin = next((i for i, e in enumerate(transcript) if
                e.get('_response_identity') == record.response_identity and
                e.get('_generation') == str(record.generation)), None)
            acknowledged = origin is not None and any(e.get('role') == 'tool' and
                e.get('tool_use_id') == record.call_id for e in transcript[origin + 1:])
        if record.call_id.startswith('legacy:'):
            _, kind, identity = record.call_id.split(':', 2)
            if kind == 'sourcequery':
                acknowledged = SourceQuery.objects.filter(pk=identity, session_id=row.pk,
                    state__in=['succeeded', 'failed', 'cancelled']).exists()
            elif kind == 'privateruncontinuation':
                from .private_run_models import PrivateRunContinuation
                acknowledged = PrivateRunContinuation.objects.filter(pk=identity,
                    invocation__session_id=row.pk, consumed=True,
                    run__state__in=['succeeded', 'failed', 'cancelled']).exists()
            elif kind == 'proposedaction':
                acknowledged = ProposedAction.objects.filter(pk=identity, session_id=row.pk,
                    status__in=['executed', 'failed', 'rejected', 'expired']).exists()
        if record.call_id.startswith('legacy-state:'):
            marker = record.call_id[len('legacy-state:'):]
            acknowledged = not state.get(marker) and not pending
        if record.call_id.startswith('disclosure-approval:'):
            # This reservation and its terminal local approval commit together.
            # It never covers an external write or a dispatch continuation.
            acknowledged = True
        if record.call_id.startswith('source:'):
            acknowledged = SourceQuery.objects.filter(session_id=row.pk,
                idempotency_key=record.call_id[len('source:'):],
                state__in=['succeeded', 'failed', 'cancelled']).exists()
        if record.call_id.startswith(('proposal:', 'decision:')):
            from .models import ProposedAction
            acknowledged = ProposedAction.objects.filter(pk=record.call_id.split(':', 1)[1],
                status__in=['executed', 'failed', 'rejected', 'expired']).exists()
        if (provider and not record.call_id) or (acknowledged and not pending):
            eligible.append(record)
        else:
            required += record.recovery_capacity
    # Consumption is pooled within a session. Before freeing a completed call's
    # remainder, protect the *original* allowance of every other admission.
    # This conservative rule cannot steal an older operation's closure space.
    free = max(0, sum(record.recovery_bytes for record in records) - required)
    for record in eligible:
        amount = min(record.recovery_bytes, free)
        record.recovery_bytes -= amount
        free -= amount
        ledger.recovery_reserved -= amount
        ledger.ordinary_reserved -= record.ordinary_bytes
        record.ordinary_bytes = 0
        if record.recovery_bytes:
            record.save(update_fields=['ordinary_bytes', 'recovery_bytes'])
        else:
            ledger.recovery_bytes -= RESERVATION_METADATA_BYTES
            _receipt_delta(row.pk, -RESERVATION_METADATA_BYTES)
            record.delete()
    ledger.save()


def tool_admission(toolbox, name, args):
    if not getattr(getattr(toolbox, 'session', None), 'pk', None):
        return
    return _tool_admission(toolbox, name, args)


_SOURCE_EFFECT_TOOLS = frozenset({'describe_source', 'query_source', 'compare_source_periods', 'fetch_api_source', 'read_tabular_source'})
_PROPOSAL_TOOLS = frozenset({'configure_data_source', 'test_data_source', 'run_report', 'publish_repo_changes', 'create_alert', 'update_alert'})


def _is_effect_tool(toolbox, name):
    if name in _PRIVATE_EFFECT_TOOLS or name in _SOURCE_EFFECT_TOOLS:
        return True
    extra = getattr(toolbox, '_extra', {}).get(name)
    if extra and extra[0].get('mutates'):
        return True
    if name in _PROPOSAL_TOOLS:
        return False
    from .tools import _MUTATING
    if name in _MUTATING:
        return True
    for schema in getattr(toolbox, 'schemas', ()) or ():
        if schema.get('name') == name and schema.get('mutates'):
            return True
    return False


@transaction.atomic
def _tool_admission(toolbox, name, args):
    session = getattr(toolbox, 'session', None)
    if session is None:
        return
    from . import turns
    _lock(session)
    turns.boundary(toolbox)
    extra = getattr(toolbox, '_extra', {}).get(name)
    if extra and extra[0].get('mutates'):
        raise StorageError('chat_tool_receipt_unavailable')
    # Input is duplicated in the ack. Reserve the maximum complete frame, plus
    # bounded durable receipt/context/deferred closures, before any effect.
    serialized(args, maximum=FRAME_BYTES - 65536)
    allowance = FRAME_BYTES + 512 * 1024
    if name in _PRIVATE_EFFECT_TOOLS:
        # These adapters return typed identifiers/hashes and a fixed sentence,
        # never source or arbitrary runtime output. The full receipt is <4KiB.
        # Charge duplicate arguments exactly and bounded closures separately.
        closures = []
        for entry in reversed(session.transcript):
            if entry.get('role') == 'assistant':
                closures = [{'role': 'tool', 'tool_use_id': b['id'], 'name': b['name'],
                    'input': {}, 'result': 'Not executed: deferred until the private run completes; request again if needed.',
                    'is_error': True} for b in entry.get('content', []) if isinstance(b, dict) and b.get('type') == 'tool_use']
                break
        allowance = len(serialized(args)) + len(serialized(closures)) + 32768
        preflight_effect(session, args=args, closures=closures)
    elif name in _SOURCE_EFFECT_TOOLS:
        preflight_effect(session, args=args, future_nodes=45000)
    effect = _is_effect_tool(toolbox, name)
    return reserve(session, key='tool:'   + str(session._turn_token) + ':' + toolbox.response_identity + ':' + toolbox.call_identity,
        binding=[name, args], recovery=allowance,
        call_id=toolbox.call_identity if effect else '',
        response_identity=toolbox.response_identity if effect else '',
        generation=session._turn_token)


@transaction.atomic
def record_receipt(instance, session_id, payload):
    """Receipt bytes commit atomically with their authoritative database row."""
    from .models import AssistantSession
    from .storage_models import ChatStorageRecord
    row = _lock(AssistantSession(pk=session_id))
    ledger = _ledger(row.org_id)
    kind, identity = instance._meta.model_name, str(instance.pk)
    record, created = ChatStorageRecord.objects.get_or_create(kind=kind, identity=identity,
        defaults=dict(organization_id=row.org_id, session_id=row.pk))
    size = len(serialized(payload, maximum=FRAME_BYTES,
        nodes=max(65536, FRAME_BYTES // 2) if kind == 'sourcequery' else 65536)) + RECEIPT_METADATA_BYTES
    delta = size - record.logical_bytes
    if delta > 0 and not (created and not ledger.complete):
        _consume(row, ledger, delta, 'recovery_bytes')
    ledger.recovery_bytes += delta
    ledger.save()
    record.logical_bytes = size
    record.save(update_fields=['logical_bytes'])
    _receipt_delta(session_id, delta)


@transaction.atomic
def erased(session_id):
    """Content accounting rolls back with deletion; uncertain reservations survive."""
    from .models import AssistantSession, ProposedAction
    row = _lock(AssistantSession(pk=session_id))
    ledger = _ledger(row.org_id)
    if row.storage_bytes is not None:
        ledger.ordinary_bytes -= row.storage_bytes - (row.storage_recovery_bytes or 0)
        ledger.recovery_bytes -= row.storage_recovery_bytes or 0
    approved_proposals = set(
        ProposedAction.objects.filter(session_id=row.pk, status=ProposedAction.APPROVED)
        .values_list('pk', flat=True)
    )
    for reservation in _reservations(row).select_for_update():
        drop = reservation.call_id == ''
        if reservation.call_id.startswith(('decision:', 'proposal:')):
            try:
                drop = int(reservation.call_id.split(':', 1)[1]) not in approved_proposals
            except (ValueError, IndexError):
                drop = True
        elif reservation.call_id.startswith('legacy:proposedaction:'):
            try:
                drop = int(reservation.call_id.split(':', 2)[2]) not in approved_proposals
            except (ValueError, IndexError):
                drop = True
        if drop:
            ledger.ordinary_reserved -= reservation.ordinary_bytes
            ledger.recovery_reserved -= reservation.recovery_bytes
            ledger.recovery_bytes -= RESERVATION_METADATA_BYTES
            _receipt_delta(row.pk, -RESERVATION_METADATA_BYTES)
            reservation.delete()
    ledger.save()


@transaction.atomic
def erase_receipt(kind, identity):
    from .work import lock_scope
    from .storage_models import ChatStorageRecord
    lock_scope()
    record = ChatStorageRecord.objects.filter(kind=kind, identity=str(identity)).first()
    if record:
        ledger = _ledger(record.organization_id)
        ledger.recovery_bytes -= record.logical_bytes
        _receipt_delta(record.session_id, -record.logical_bytes)
        ledger.save()
        record.delete()


def _missing_receipts(org_id, session_id=None, cursors=None):
    from django.db.models import Exists, OuterRef, CharField
    from django.db.models.functions import Cast
    from .models import SourceQuery, PrivateInvocation, PrivateRunContinuation, ProposedAction
    from .storage_models import ChatStorageRecord
    for model in (SourceQuery, PrivateInvocation, PrivateRunContinuation, ProposedAction):
        kind = model._meta.model_name
        if cursors is not None and kind in cursors and cursors[kind] is None:
            continue
        scope = 'invocation__session' if model is PrivateRunContinuation else 'session'
        query = model.objects.filter(**{scope + '__org_id': org_id})
        if session_id is not None:
            query = query.filter(**{scope + '_id': session_id})
        if cursors is not None and cursors.get(kind):
            query = query.filter(pk__gt=cursors[kind])
        measured = ChatStorageRecord.objects.filter(kind=model._meta.model_name,
            identity=Cast(OuterRef('pk'), CharField()))
        query = query.filter(~Exists(measured)).order_by('pk')
        if query.exists():
            return query
        if cursors is not None:
            cursors[kind] = None
    return None


def _bounded_legacy_row(query):
    from django.db import connection, models
    from django.db.models.expressions import RawSQL
    heavy = [field for field in query.model._meta.concrete_fields
             if isinstance(field, (models.JSONField, models.TextField))]
    table = connection.ops.quote_name(query.model._meta.db_table)
    expression = ' + '.join('COALESCE(octet_length(' + table + '.' +
        connection.ops.quote_name(field.column) + '::text), 0)' for field in heavy) or '0'
    row = query.defer(*(field.name for field in heavy)).annotate(
        _storage_payload_bytes=RawSQL(expression, [])).first()
    if row is not None and row._storage_payload_bytes > 64 * MiB:
        raise StorageError('storage_legacy_oversized')
    return row


def backfill(*, org_id, max_rows=25, deadline_seconds=2):
    """Restartable pages include receipt debt before declaring an org complete.

    One item per transaction; unknown/over-limit legacy content is never erased.
    Database timeouts roll the item back, preserving the restart point.
    """
    from django.db import connection
    from .models import AssistantSession, PrivateRunContinuation
    from .storage_models import ChatStorageRecord
    end, done = time.monotonic() + min(10, max(.01, deadline_seconds)), 0
    for _ in range(min(100, max(0, max_rows))):
        if time.monotonic() >= end:
            break
        with transaction.atomic():
            from .work import lock_scope
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '100ms'")
                cursor.execute("SET LOCAL statement_timeout = '1000ms'")
            lock_scope()
            ledger = _ledger(org_id)
            cursors = dict(ledger.receipt_cursor)
            missing = _missing_receipts(org_id, cursors=cursors)
            ledger.receipt_cursor = cursors
            if missing is not None:
                receipt = _bounded_legacy_row(missing.select_for_update())
                ledger.receipt_cursor[receipt._meta.model_name] = str(receipt.pk)
                sid = receipt.invocation.session_id if isinstance(receipt, PrivateRunContinuation) else receipt.session_id
                amount = len(serialized(model_payload(receipt), maximum=64 * MiB, nodes=1048576, depth=128)) + RECEIPT_METADATA_BYTES
                ChatStorageRecord.objects.create(organization_id=org_id, session_id=sid,
                    kind=receipt._meta.model_name, identity=str(receipt.pk), logical_bytes=amount)
                ledger.recovery_bytes += amount
                _receipt_delta(sid, amount)
                active = (getattr(receipt, 'state', '') in ('accepted', 'running', 'unconfirmed')
                    or getattr(receipt, 'status', '') == 'approved'
                    or isinstance(receipt, PrivateRunContinuation) and not receipt.consumed)
                if active:
                    key = hashlib.sha256(('legacy:' + receipt._meta.model_name + ':' + str(receipt.pk)).encode()).hexdigest()
                    _, added = Reservation.objects.get_or_create(session_id=sid, key=key,
                        defaults=dict(organization_id=org_id, binding=key, recovery_bytes=FRAME_BYTES + 524288, recovery_capacity=FRAME_BYTES + 524288,
                            call_id='legacy:' + receipt._meta.model_name + ':' + str(receipt.pk)))
                    if added:
                        ledger.recovery_reserved += FRAME_BYTES + 524288
                        ledger.recovery_bytes += RESERVATION_METADATA_BYTES
                        _receipt_delta(sid, RESERVATION_METADATA_BYTES)
                ledger.save()
                done += 1
                continue
            row = _bounded_legacy_row(AssistantSession.objects.select_for_update().filter(
                org_id=org_id, storage_bytes__isnull=True).order_by('pk'))
            if row is None:
                ledger.complete = True
                ledger.save(update_fields=['complete', 'receipt_cursor'])
                return {'measured': done, 'complete': True}
            total = legacy_measure(row.state, row.authoring_context, row.title)
            # A terminal worker receipt can precede transcript recovery. Legacy
            # pending markers therefore carry recovery debt independently of
            # the worker's current state or whether its receipt was measured.
            for marker in ('_source_pending', '_private_run_pending', '_private_run_continuing'):
                if not (row.state or {}).get(marker):
                    continue
                key = hashlib.sha256(('legacy-state:' + str(row.pk) + ':' + marker).encode()).hexdigest()
                _, added = Reservation.objects.get_or_create(session_id=row.pk, key=key,
                    defaults=dict(organization_id=org_id, binding=key,
                        recovery_bytes=FRAME_BYTES + 524288, recovery_capacity=FRAME_BYTES + 524288, call_id='legacy-state:' + marker))
                if added:
                    ledger.recovery_reserved += FRAME_BYTES + 524288
                    ledger.recovery_bytes += RESERVATION_METADATA_BYTES
                    _receipt_delta(row.pk, RESERVATION_METADATA_BYTES)
            AssistantSession.objects.filter(pk=row.pk).update(storage_bytes=total, storage_recovery_bytes=0)
            ledger.ordinary_bytes += total
            ledger.cursor = row.pk
            ledger.save()
            done += 1
    return {'measured': done, 'complete': False}


def model_payload(instance):
    from datetime import date, datetime
    import uuid
    payload = {}
    for field in instance._meta.concrete_fields:
        value = getattr(instance, field.attname)
        if isinstance(value, (date, datetime, uuid.UUID)):
            value = str(value)
        payload[field.attname] = value
    return payload


def install_receipt_hooks():
    from django.db.models.signals import post_delete
    from .models import PrivateInvocation, PrivateRunContinuation, SourceQuery, ProposedAction
    from .disclosure_models import PublicationDisclosureIntent
    def deleted(sender, instance, **kwargs):
        erase_receipt(sender._meta.model_name, instance.pk)
    for model in (PrivateInvocation, PrivateRunContinuation, SourceQuery, ProposedAction, PublicationDisclosureIntent):
        post_delete.connect(deleted, sender=model, weak=False,
            dispatch_uid='chat-storage-delete-' + model._meta.model_name)


def _projected_payload(instance):
    from django.db import models as dj_models
    payload = model_payload(instance)
    if instance._state.adding:
        for field in instance._meta.concrete_fields:
            if payload.get(field.attname) is None and isinstance(field, (dj_models.AutoField, dj_models.BigAutoField, dj_models.SmallAutoField)):
                payload[field.attname] = 9223372036854775807
            elif getattr(field, 'auto_now_add', False) or getattr(field, 'auto_now', False):
                if isinstance(field, dj_models.DateTimeField):
                    payload[field.attname] = '2026-12-31 23:59:59.999999+00:00'
                elif isinstance(field, dj_models.DateField):
                    payload[field.attname] = '2026-12-31'
    return payload


@transaction.atomic
def prepare_record(instance, session_id, *, recovery=0):
    """Admission before inserting a standalone durable record.

    Effect adapters reserve their full acknowledgement separately, before their
    mutation. This also bounds direct job creation before a worker can see it.
    """
    import uuid
    from .models import AssistantSession
    row = _lock(AssistantSession(pk=session_id))
    kind = instance._meta.model_name
    receipt_nodes = max(65536, FRAME_BYTES // 2) if kind == 'sourcequery' else 65536
    needed = len(serialized(_projected_payload(instance), maximum=FRAME_BYTES, nodes=receipt_nodes)) + RECEIPT_METADATA_BYTES
    available = sum(_reservations(row).values_list('recovery_bytes', flat=True))
    if available >= needed:
        return
    amount = max(recovery, needed) - available
    ident = str(instance.pk) if instance.pk is not None else uuid.uuid4().hex
    reserve(row, key='record:' + kind + ':' + ident,
        binding=[kind, ident], recovery=amount)


@transaction.atomic
def changed_receipt_fields(kind, identity, session_id, before, after):
    """Exact serialized delta for metadata-only conditional queryset updates."""
    from .models import AssistantSession
    from .storage_models import ChatStorageRecord
    row = _lock(AssistantSession(pk=session_id), metadata_only=True)
    record = ChatStorageRecord.objects.select_for_update().filter(kind=kind, identity=str(identity)).first()
    if record is None:
        # Unmeasured legacy metadata stays debt until the resumable worker.
        return
    ledger = _ledger(row.org_id)
    def normalize(values):
        from datetime import date, datetime
        import uuid
        return {k: str(v) if isinstance(v, (date, datetime, uuid.UUID)) else v for k, v in values.items()}
    receipt_nodes = max(65536, FRAME_BYTES // 2) if kind == 'sourcequery' else 65536
    delta = (len(serialized(normalize(after), nodes=receipt_nodes))
             - len(serialized(normalize(before), nodes=receipt_nodes)))
    if delta > 0:
        _consume(row, ledger, delta, 'recovery_bytes')
    record.logical_bytes += delta
    record.save(update_fields=['logical_bytes'])
    _receipt_delta(session_id, delta)
    ledger.recovery_bytes += delta
    ledger.save()


@transaction.atomic
def reconcile(session):
    """Recover committed tool receipts from saved origins, without dispatch.

    A request can die between a committed effect and its checkpoint. Only an
    exact immutable invocation or admitted query closes that saved call; unknown
    operations remain fenced. Current source authority is checked by the reader.
    """
    import copy
    from types import SimpleNamespace
    from .models import PrivateInvocation, SourceQuery
    from . import context_refs, work
    row = _lock(session)
    records = list(_reservations(row).exclude(response_identity='')[:17])
    if len(records) > 16:
        raise StorageError('chat_recovery_pending')
    state = copy.deepcopy(row.state)
    changed = False
    batches = {}
    for record in records:
        transcript = state.get('transcript', [])
        origin = next((e for e in transcript if e.get('_response_identity') == record.response_identity
            and e.get('_generation') == str(record.generation)), None)
        if origin is None:
            continue
        calls = [b for b in origin.get('content', []) if isinstance(b, dict) and b.get('type') == 'tool_use']
        target = next((b for b in calls if b.get('id') == record.call_id), None)
        if target is None or any(e.get('role') == 'tool' and e.get('tool_use_id') == record.call_id
                for e in transcript[transcript.index(origin) + 1:]):
            continue
        batch = batches.setdefault((record.response_identity, record.generation), {
            'origin': origin, 'calls': calls, 'admitted': set(), 'results': {},
        })
        batch['admitted'].add(record.call_id)
        invocation = PrivateInvocation.objects.filter(session_id=row.pk, generation=record.generation,
            response_identity=record.response_identity, call_identity=record.call_id).first()
        pending = None
        if invocation is not None:
            context = dict(studio=row.studio, actor=row.user, session=row)
            if invocation.tool != target.get('name'):
                continue
            source = work._work(invocation.result['work_id'], row.studio, row.user, row)
            revision = work._revision(invocation.result['revision_id'], source)
            work.provenance_for((), inherited=revision.provenance, **context)
            if invocation.expected_revision:
                toolbox = SimpleNamespace(session=row, actor=row.user, studio=row.studio,
                                          context_refs=state.get('_turn_context_refs'))
                context_refs.advance_work(toolbox, source.pk, invocation.expected_revision, revision.pk)
            result = invocation.result
        elif target.get('name') in _SOURCE_EFFECT_TOOLS:
            key = hashlib.sha256(json.dumps([str(record.generation), record.response_identity, record.call_id]).encode()).hexdigest()
            query = SourceQuery.objects.filter(session_id=row.pk, idempotency_key=key).first()
            if query is None:
                continue
            from .source_tools import status_url
            from .source_queries import public_result
            result = public_result(query, studio=row.studio, actor=row.user, session=row)
            pending = {'id': str(query.pk), 'tool_use_id': record.call_id,
                       **({'present': True} if target['name'] == 'compare_source_periods' and len(calls) == 1 else {}),
                       'status_url': status_url(row.studio, row, str(query.pk))}
        else:
            continue
        batch['results'][record.call_id] = (result, pending)
    # Resolve every admitted sibling before closing a provider batch. A missing
    # receipt is an unknown outcome, not evidence that the effect never ran.
    for batch in batches.values():
        if batch['admitted'] - batch['results'].keys():
            raise StorageError('chat_recovery_pending')
    for batch in batches.values():
        origin, calls = batch['origin'], batch['calls']
        transcript = state.get('transcript', [])
        answered = {e.get('tool_use_id') for e in transcript[transcript.index(origin) + 1:] if e.get('role') == 'tool'}
        for call in calls:
            if call['id'] in answered:
                continue
            recovered = batch['results'].get(call['id'])
            transcript.append({'role': 'tool', 'tool_use_id': call['id'], 'name': call['name'],
                'input': call.get('input', {}) if recovered else {},
                'result': json.dumps(recovered[0]) if recovered else 'Not executed: no operation was admitted for this call. Request again if needed.',
                'is_error': not bool(recovered)})
            if recovered and recovered[1]:
                state['_source_pending'] = recovered[1]
        state.pop('_continuation_error', None)
        changed = True
    if not changed and state.get('_continuation_error'):
        changed = _close_unadmitted_trailing_tools(row, state, submit_only=True)
    if changed:
        write(row, state=state, recovery=True)
        session.state = state
        release(row)
    return changed


def _close_unadmitted_trailing_tools(row, state, *, submit_only=False):
    """Close trailing unanswered assistant tool_use calls that never admitted an effect.

    Only closes when zero durable reservations exist for the response, so an
    admitted tool with an unknown outcome is never bypassed.
    """
    transcript = state.get('transcript') or []
    origin_idx = None
    for i in range(len(transcript) - 1, -1, -1):
        role = transcript[i].get('role')
        if role == 'assistant':
            origin_idx = i
            break
        if role != 'tool':
            return False
    if origin_idx is None:
        return False
    origin = transcript[origin_idx]
    calls = [b for b in origin.get('content', []) if isinstance(b, dict) and b.get('type') == 'tool_use']
    if not calls:
        return False
    answered = {e.get('tool_use_id') for e in transcript[origin_idx + 1:] if e.get('role') == 'tool'}
    unanswered = [b for b in calls if b.get('id') not in answered]
    if not unanswered:
        state.pop('_continuation_error', None)
        return True
    resp_id = origin.get('_response_identity') or ''
    gen = origin.get('_generation') or ''
    if resp_id and _reservations(row).filter(response_identity=resp_id).exists():
        return False
    if submit_only:
        from .models import PrivateInvocation
        from .tools import _MUTATING
        protected = _PRIVATE_EFFECT_TOOLS | _SOURCE_EFFECT_TOOLS | _MUTATING
        has_provenance = bool(resp_id and gen) and not PrivateInvocation.objects.filter(
            session_id=row.pk, response_identity=resp_id).exists()
        if not has_provenance and any(b.get('name') in protected for b in unanswered):
            return False
    for call in unanswered:
        transcript.append({
            'role': 'tool',
            'tool_use_id': call['id'],
            'name': call['name'],
            'input': {},
            **({'_internal': True} if call.get('name') == 'submit_answer' else {}),
            'result': 'Cancelled before execution.',
            'is_error': True,
        })
    state.pop('_continuation_error', None)
    return True


@transaction.atomic
def close_unadmitted_tools(session, *, submit_only=False):
    import copy
    row = _lock(session)
    if not row.state.get('_continuation_error'):
        return False
    state = copy.deepcopy(row.state)
    if not _close_unadmitted_trailing_tools(row, state, submit_only=submit_only):
        return False
    write(row, state=state, release=True, recovery=True)
    session.state = state
    return True



@transaction.atomic
def source_admission(session, *, key, grant_id, kind, sql, fingerprint):
    row = _lock(session)
    _ready(_ledger(row.org_id))
    matched = any(record.response_identity and record.recovery_capacity >= FRAME_BYTES + 524288
        and hashlib.sha256(json.dumps([str(record.generation), record.response_identity,
            record.call_id]).encode()).hexdigest() == key for record in _reservations(row))
    if not matched:
        reserve(row, key='source:' + key, binding=[grant_id, kind, sql, fingerprint],
            recovery=FRAME_BYTES + 524288, call_id='source:' + key)
