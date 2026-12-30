"""Internal durable fresh remote observation. No public adapter.

Call admit, then run_once from an explicitly managed worker. Every attempt is
claimed once; expired attempts are terminal. Only resolve can supply evidence
for a NEW immutable review. There is no publication authority here.
"""
import json
import re
import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.studios.models import StudioRepo

from . import source_review as reviews
from . import work
from .remote_verify_http import VERSION, Refused, configuration, oid
from .remote_verify_models import RemoteVerification as Verification
from .remote_verify_models import RemoteVerificationSlot as Slot

ACCEPTED_TTL = timedelta(minutes=5)
LEASE = timedelta(seconds=45)  # Above both child alarm (20s) and supervisor (25s).
FRESHNESS = timedelta(minutes=5)
RETENTION = timedelta(days=7)
MAX_CHAT, MAX_ORG, MAX_PENDING, CONCURRENCY = 32, 1024, 32, 2
SLOT_NAMESPACE = 0x52564552
MAX_REQUEST_BYTES = 32768


def stable_repository(repo):
    value = reviews.repository_snapshot(repo)
    return {k: v for k, v in value.items() if k not in
            ('observed_remote_head', 'observed_at', 'local_published_head')}


def _input(source, revision, paths, slug, ctx):
    work.require_repository(ctx['studio'])
    current = work._work(source, ctx['studio'], ctx['actor'], ctx['session'])
    rev = work._revision(revision, current)
    from .table_reports import private_only
    private_only(rev)
    payload = work.read_revision(current, rev, **ctx)
    if work.WorkRevision.objects.filter(work=current, number__gt=rev.number).exists():
        raise work.WorkError('Select the latest exact source revision.')
    slug = reviews.normalize_slug(slug)
    files = reviews._select(payload, paths, slug)
    repo = StudioRepo.objects.defer('token', 'webhook_secret').filter(studio=ctx['studio']).first()
    if repo is None or repo.path != 'reports':
        raise work.WorkError('This repository destination is unavailable.')
    # Short nonblocking row lock fences configuration changes at admission,
    # claim and commit; never held during network/process operations.
    if connection.in_atomic_block:
        repo = StudioRepo.objects.select_for_update(nowait=True).defer('token', 'webhook_secret').get(pk=repo.pk)
    request = {'schema': 1, 'work': str(current.pk), 'revision': str(rev.pk),
        'source_hash': rev.source_hash, 'selection': sorted(f['path'] for f in files),
        'policy': rev.provenance, 'slug': slug, 'path': 'reports/' + slug,
        'repository': stable_repository(repo), 'repo_row': repo.pk,
        'actor': ctx['actor'].pk, 'chat': ctx['session'].pk, 'studio': ctx['studio'].pk,
        'authority': reviews.author_authority(ctx)}
    if len(json.dumps(request, ensure_ascii=True).encode()) > MAX_REQUEST_BYTES:
        raise work.WorkError('Remote verification request exceeds its bound.')
    return current, rev, repo, request


def _current(row, ctx):
    saved = row.request
    _, _, repo, current = _input(row.work_id, row.revision_id, saved['selection'], saved['slug'], ctx)
    if work.digest(saved) != row.digest or current != saved:
        raise work.WorkError('This remote verification is stale.')
    return repo, saved


def _row(identifier, ctx):
    try:
        return Verification.objects.get(pk=getattr(identifier, 'pk', identifier), work__studio=ctx['studio'],
            work__user=ctx['actor'], work__session=ctx['session'])
    except (Verification.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(work.DENIED) from None


def read_auth_supported(repo):
    from apps.studios.provider_credentials import hosted_read_enabled

    return repo.auth_method in ('none', 'https_token') or hosted_read_enabled(repo)


@sensitive_variables()
def hosted_read_token(repo):
    from apps.studios import provider_credentials
    from apps.studios.provider_api import ProviderError

    if repo.auth_method != 'hosted':
        return None
    if connection.in_atomic_block:
        raise work.WorkError('Hosted repository authorization must be resolved outside a transaction.')
    configuration(repo.repo_url, repo.branch)
    try:
        return provider_credentials.clone_credentials(repo)[1]
    except ProviderError:
        return None


@transaction.atomic
def admit(source, revision, *, selected_paths, slug, idempotency_key, **kwargs):
    reviews._lock_scope()
    ctx = reviews._context(kwargs)
    if type(idempotency_key) is not str or not re.fullmatch('[A-Za-z0-9_.:-]{1,80}', idempotency_key):
        raise work.WorkError('Provide a bounded verification identity.')
    current, rev, repo, request = _input(source, revision, selected_paths, slug, ctx)
    digest = work.digest(request)
    old = Verification.objects.filter(work=current, key=idempotency_key).first()
    if old:
        if old.digest != digest:
            raise work.WorkError('This verification identity was already used for different inputs.')
        return old
    _expire_pending()
    for rows, limit in ((Verification.objects.filter(work__session=ctx['session']), MAX_CHAT),
                        (Verification.objects.filter(work__org_id=ctx['studio'].org_id), MAX_ORG),
                        (Verification.objects.filter(state__in=('pending', 'running')), MAX_PENDING)):
        if rows.count() >= limit:
            raise work.WorkLimitReached('Private remote verification capacity is full.')
    state = 'pending'
    try:
        configuration(repo.repo_url, repo.branch)
        if not read_auth_supported(repo):
            raise Refused('unsupported')
    except Refused:
        state = 'unsupported'
    now = timezone.now()
    from .models import AssistantSession
    AssistantSession.objects.filter(pk=ctx["session"].pk).update(updated_at=now)
    return Verification.objects.create(work=current, revision=rev, key=idempotency_key, digest=digest,
        request=request, state=state, accepted_until=now + ACCEPTED_TTL, retain_until=now + RETENTION)


def _review_event(row, state):
    # Internal legacy checks retain their contract; explicitly admitted UI work
    # also records its attempt transitions in the existing content-free audit.
    from .review_preparation_models import ReviewPreparation
    if ReviewPreparation.objects.filter(verification_id=row.pk).exists():
        from .review_preparation import _audit
        _audit(row.work, 'source_review_repository_check_changed', verification_id=str(row.pk), state=state)


def _expire_pending():
    Verification.objects.filter(state='pending', accepted_until__lte=timezone.now()).update(state='failure')


def _slot_lock(slot, *, session=False):
    if connection.vendor != 'postgresql':
        raise work.WorkError('Remote verification requires PostgreSQL.')
    function = 'pg_try_advisory_lock' if session else 'pg_try_advisory_xact_lock'
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT {function}(%s, %s)', [SLOT_NAMESPACE, slot])
        return cursor.fetchone()[0]


@transaction.atomic
def recover():
    """Bounded cleanup. A live controller's session lock retains its capacity."""
    from django.db.models import Q
    from .native_replacement_models import NativeSourceImport

    now = timezone.now()
    # An idle worker must not take the global private-content write lock.
    # A row crossing its deadline after this probe is handled on the next tick.
    due_verifications = Verification.objects.filter(
        Q(state='pending', accepted_until__lte=now) | (~Q(state='running') & Q(retain_until__lte=now)))
    if not (due_verifications.exists() or Slot.objects.filter(deadline__lte=now).exists()
            or NativeSourceImport.objects.filter(state='pending', accepted_until__lte=now).exists()):
        return 0
    reviews._lock_scope()
    _expire_pending()
    # Native imports share these reader slots. Expired unclaimed rows never
    # started a process; retire a bounded page without deleting their identity.
    pending = list(NativeSourceImport.objects.filter(state='pending', accepted_until__lte=now)
                   .order_by('created_at', 'id').values_list('pk', flat=True)[:MAX_PENDING])
    NativeSourceImport.objects.filter(pk__in=pending, state='pending', accepted_until__lte=now).update(state='refused')
    for slot in range(CONCURRENCY):
        if not _slot_lock(slot):
            continue
        reservation = Slot.objects.filter(pk=slot, deadline__lte=now).first()
        if reservation:
            Verification.objects.filter(pk=reservation.verification, attempt=reservation.attempt,
                state='running', lease_until__lte=now).update(state='failure', proof=None)
            # The exact reservation's hard deadline and released controller
            # lock establish stop; a calendar expiry alone never frees a reader.
            NativeSourceImport.objects.filter(pk=reservation.verification, attempt=reservation.attempt,
                state='running', lease_until__lte=now).update(state='refused')
            reservation.delete()
    # Never erase a running owner's row; independent reservations survive all
    # other erasure paths and continue counting against the global limit.
    ids = list(Verification.objects.exclude(state='running').filter(retain_until__lte=now)
               .order_by('retain_until').values_list('pk', flat=True)[:100])
    Verification.objects.filter(pk__in=ids).delete()
    return len(ids)


@transaction.atomic
@sensitive_variables()
def _claim(identifier, slot, ctx, hosted_token=None):
    reviews._lock_scope()
    row = _row(identifier, ctx)
    if row.state != 'pending' or row.accepted_until <= timezone.now() or Slot.objects.filter(pk=slot).exists():
        return None
    try:
        repo, request = _current(row, ctx)
        configuration(repo.repo_url, repo.branch)
        if not read_auth_supported(repo):
            raise Refused()
        token = repo.token if repo.auth_method == 'https_token' else ''
        if repo.auth_method == 'hosted':
            token = hosted_token
        if repo.auth_method != 'none' and not token:
            raise Refused()
    except (PermissionDenied, work.WorkError, Refused):
        Verification.objects.filter(pk=row.pk, state='pending').update(state='stale')
        return None
    attempt, deadline = uuid.uuid4(), timezone.now() + LEASE
    Slot.objects.create(slot=slot, verification=row.pk, attempt=attempt, deadline=deadline)
    row.state, row.attempt, row.lease_until = 'running', attempt, deadline
    row.save(update_fields=['state', 'attempt', 'lease_until'])
    _review_event(row, 'running')
    return row, {'url': repo.repo_url, 'branch': repo.branch, 'slug': request['slug'], 'token': token, 'deadline': (deadline - timedelta(seconds=5)).timestamp()}


def _alive(identifier, attempt, digest, ctx):
    # No blob reads in frequent supervision; full authority/source recheck at
    # claim and final commit. Cancellation/erasure/lease stop the child promptly.
    reviews._context(ctx)
    return Verification.objects.filter(pk=identifier, attempt=attempt, digest=digest,
        state='running', lease_until__gt=timezone.now()).exists()


def _proof(value, request):
    """Strict allowlist even at the trusted subprocess boundary."""
    if type(value) is not dict or set(value) != {'schema', 'provider', 'api_version', 'hash_algorithm',
            'repository', 'base', 'root_tree', 'reports_tree', 'path', 'absence'}:
        raise Refused()
    if not (type(value['schema']) is int and value['schema'] == 1 and value['provider'] == 'github'
            and value['api_version'] == VERSION and value['hash_algorithm'] == 'sha1'
            and value['path'] == request['path']):
        raise Refused()
    repo = value['repository']
    if type(repo) is not dict or set(repo) != {'id', 'node_id', 'owner_id'}:
        raise Refused()
    if not (all(type(repo[k]) is int and 0 < repo[k] < 2**63 for k in ('id', 'owner_id'))
            and type(repo['node_id']) is str and re.fullmatch('[A-Za-z0-9_=/+-]{1,200}', repo['node_id'])):
        raise Refused()
    oid(value['base'])
    oid(value['root_tree'])
    if value['reports_tree'] is None:
        if value['absence'] != 'complete_root_without_reports':
            raise Refused()
    else:
        oid(value['reports_tree'])
        if value['absence'] != 'complete_reports_tree_without_target':
            raise Refused()
    return value


@transaction.atomic
def _finish(identifier, attempt, digest, slot, result, ctx):
    reviews._lock_scope()
    row = Verification.objects.filter(pk=identifier, attempt=attempt, digest=digest,
        state='running', lease_until__gt=timezone.now()).first()
    if row:
        try:
            _, request = _current(row, reviews._context(ctx))
            state = result.get('state')
            if state not in ('success', 'unsupported', 'collision', 'failure', 'stale'):
                raise Refused()
            if state == 'success':
                proof = _proof(result.get('proof'), request)
                row.proof = proof
                row.verified_at = timezone.now()
                row.fresh_until = row.verified_at + FRESHNESS
            row.state = state
        except (PermissionDenied, work.WorkError, Refused):
            row.state, row.proof = 'stale', None
        row.save(update_fields=['state', 'proof', 'verified_at', 'fresh_until'])
        _review_event(row, row.state)
    # Called only after process runner has killed and reaped, even on failure.
    Verification.objects.filter(pk=identifier, attempt=attempt, digest=digest,
        state='running', lease_until__lte=timezone.now()).update(state='failure', proof=None)
    Slot.objects.filter(pk=slot, verification=identifier, attempt=attempt).delete()


@sensitive_variables()
def run_once(identifier, *, shutdown=None, **kwargs):
    """One explicit attempt. Workers dispatch only explicitly admitted review intents.

    Own the session advisory lock through kill/reap AND reservation release.
    Crashed owners leave a reservation until the hard child lifetime has passed.
    """
    if connection.in_atomic_block:
        raise work.WorkError('Remote IO cannot run inside a database transaction.')
    ctx = reviews._context(kwargs)
    saved = _row(identifier, ctx)
    hosted_token = None
    if (saved.state == 'pending' and saved.accepted_until > timezone.now()
            and StudioRepo.objects.filter(studio=ctx['studio'], auth_method='hosted').exists()):
        try:
            repo, _ = _current(saved, ctx)
            if repo.auth_method == 'hosted' and read_auth_supported(repo):
                hosted_token = hosted_read_token(repo)
        except (work.WorkError, Refused, PermissionDenied):
            pass  # The transactional claim records stale authority.
    recover()
    for slot in range(CONCURRENCY):
        if not _slot_lock(slot, session=True):
            continue
        try:
            claimed = _claim(identifier, slot, ctx, hosted_token)
            if claimed is None:
                continue
            row, request = claimed
            from . import remote_verify_process
            try:
                result = remote_verify_process.run(request, alive=lambda owned=row: (shutdown is None or not shutdown.is_set()) and _alive(owned.pk, owned.attempt, owned.digest, ctx))
            except (Refused, OSError, PermissionDenied):
                result = {'state': 'failure'}
            _finish(row.pk, row.attempt, row.digest, slot, result, ctx)
            return row.pk
        finally:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [SLOT_NAMESPACE, slot])
    return None


def read(identifier, **kwargs):
    ctx = reviews._context(kwargs)
    row = _row(identifier, ctx)
    try:
        _current(row, ctx)
        state = row.state
    except work.WorkError:
        state = 'stale'
    now = timezone.now()
    if row.retain_until <= now or (state == 'success' and (row.fresh_until is None or row.fresh_until <= now)):
        state = 'stale'
    if state == 'pending' and row.accepted_until <= now or state == 'running' and row.lease_until <= now:
        state = 'failure'
    return {'id': str(row.pk), 'state': state, 'fresh_until': row.fresh_until.isoformat() if row.fresh_until else None,
            'proof': _proof(row.proof, row.request) if state == 'success' else None}


def resolve(identifier, *, source, revision, selected_paths, slug, **kwargs):
    """Internal identity resolver for NEW reviews; no caller SHA/absence flags."""
    ctx = reviews._context(kwargs)
    _, _, _, expected = _input(source, revision, selected_paths, slug, ctx)
    row = _row(identifier, ctx)
    if row.request != expected or row.digest != work.digest(expected):
        raise work.WorkError('Remote evidence belongs to different selected source.')
    result = read(row, **ctx)
    if result['state'] != 'success':
        raise work.WorkError('Fresh successful remote verification is required.')
    return {'id': str(row.pk), 'digest': row.digest, 'attempt': str(row.attempt),
            'destination': expected['repository'],
            'verified_at': row.verified_at.isoformat(), 'fresh_until': result['fresh_until'], 'proof': result['proof']}


@transaction.atomic
def cancel(identifier, **kwargs):
    # Erasure remains authorized even when action/source authority is revoked.
    reviews._lock_scope()
    studio, actor, session = work.context(**kwargs)
    row = _row(identifier, {'studio': studio, 'actor': actor, 'session': session})
    if row.state == 'cancelled':
        return
    row.state, row.proof = 'cancelled', None
    row.save(update_fields=['state', 'proof'])
    _review_event(row, 'cancelled')
    # A running reservation remains until its owner has reaped or recovery can
    # prove the hard lifetime elapsed. Bound review reads now refuse this proof.


def admit_native_source(report_id, *, expected_receipt, operation_id, **kwargs):
    """Separate exact-existing-source mode; never an absent-target proof.

    Dispatch and browser adapters are intentionally not registered here. Status,
    cancellation, execution and resolution live in native_source and share this
    verifier's fixed-host process/slot lifecycle.
    """
    from .native_source import admit
    return admit(report_id, expected_receipt=expected_receipt, operation_id=operation_id, **kwargs)
