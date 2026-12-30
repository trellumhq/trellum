"""Trusted one-shot publisher consumed by the explicit private browser queue.

Lock order: installation locks (when admitting) -> private mutation advisory
lock -> repository row -> attempt. Session slot locks enclose all subprocess IO,
kill/reap and reservation release. No transaction spans process/network work.
"""
import json
import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.core.audit import audit_system
from apps.reports.models import SourceQuarantine
from apps.studios.models import StudioRepo

from . import output_evidence, publication_admission as admission, publisher_process
from . import source_review as reviews, work
from .publication_git import MAX_PLAN, resulting_tree
from .publication_models import PublicationIntent as Intent, PublicationReceipt as Receipt
from .native_activation_models import PrivatePublicationOutput
from .publisher_http import Refused, exact_commit, history_proof, node_id, reference, wire_request
from .remote_verify_http import configuration
from .publisher_models import PublicationAttempt as Attempt, PublicationPlan as Plan, PublicationSlot as Slot

CONCURRENCY = 2
SLOT_NAMESPACE = 0x5055424C
LEASE = timedelta(seconds=100)  # Three independently bounded trusted subprocesses.


def _outer():
    if connection.in_atomic_block:
        raise work.WorkError('Publication IO must own its outer commits.')


def _audit(row, event):
    # No organization FK: factual outcomes survive concurrent tenant erasure.
    if audit_system('assistant.work_changed', event=event, operation_id=str(row.pk),
                    state=row.state, user_id=row.actor_identity) is None:
        raise work.WorkError('Publication acknowledgement failed.')


def _slot_lock(slot, *, session=False):
    function = 'pg_try_advisory_lock' if session else 'pg_try_advisory_xact_lock'
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT {function}(%s, %s)', [SLOT_NAMESPACE, slot])
        return cursor.fetchone()[0]


def _unlock(slot):
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [SLOT_NAMESPACE, slot])


@sensitive_variables()
def _credential(repo):
    """Check publishing authority without fetching hosted credentials."""
    from apps.studios.provider_credentials import github_publishing_enabled

    configuration(repo.repo_url, repo.branch)
    if repo.path != 'reports':
        raise work.WorkError('Publishing requires a supported GitHub reports directory.')
    if repo.auth_method == 'hosted':
        if not github_publishing_enabled(repo):
            raise work.WorkError('Publishing requires explicit GitHub App write access. Ask a studio administrator to reconnect with publishing allowed.')
        return None
    token = repo.token if repo.auth_method == 'https_token' else ''
    if (type(token) is not str or not token or len(token) > 4096
            or not all(33 <= ord(c) < 127 for c in token)):
        raise work.WorkError('Publishing requires a configured GitHub HTTPS token or an explicitly authorized GitHub App connection.')
    return token


@sensitive_variables()
def _remote_token(repo, *, write=False):
    from apps.studios import provider_credentials
    from apps.studios.provider_api import ProviderError

    token = _credential(repo)
    if token is not None:
        return token
    _outer()
    try:
        if write:
            return provider_credentials.github_publish_token(repo)
        return provider_credentials.clone_credentials(repo)[1]
    except ProviderError:
        raise work.WorkError('GitHub App authorization could not be verified. Ask a studio administrator to check Repository settings.') from None


def _current(identifier, ctx, renderer):
    ctx = reviews._context(ctx)
    from .publication_operations import current_for_engine
    current_for_engine(identifier, ctx)
    intent = admission._intent(identifier, ctx)
    repo = StudioRepo.objects.select_for_update(nowait=True).get(studio=ctx['studio']) if connection.in_atomic_block else StudioRepo.objects.get(studio=ctx['studio'])
    _credential(repo)  # Reject unsupported authentication before disclosure.
    result = admission._current(intent, renderer, ctx)
    snap = result['snapshot']
    proof = snap['remote_verification']['proof']
    request = {'repository_node': proof['repository']['node_id'],
        'repository_number': proof['repository']['id'], 'qualified_ref': 'refs/heads/' + repo.branch,
        'expected_parent': snap['expected_base'], 'slug': snap['slug'],
        'root_tree': proof['root_tree'], 'reports_tree': proof['reports_tree']}
    return intent, result, repo, request


def _git_files(result, ctx):
    snap = result['snapshot']
    files = list(snap['files'])
    if snap.get('schema') != 5:
        return files
    from . import document_captures
    revision = work.WorkRevision.objects.filter(
        pk=snap['revision'],
        work__studio=ctx['studio'],
        work__user=ctx['actor'],
        work__session=ctx['session'],
    ).first()
    if revision is None:
        raise work.WorkError('Analysis source revision is unavailable.')
    ev_map = document_captures.materialize_for_revision(revision, **ctx, load_content=True)
    saved_caps = snap.get('evidence_captures', [])
    if len(ev_map) != len(saved_caps):
        raise work.WorkError('Bound evidence captures changed during publication.')
    slug = snap['slug']
    for item in saved_caps:
        stem = item['stem']
        live = ev_map.get(stem)
        if (live is None or str(live['capture'].pk) != item['capture_id']
                or live['png_sha256'] != item['png_sha256']
                or live['sidecar_sha256'] != item['sidecar_sha256']):
            raise work.WorkError('Bound evidence capture integrity check failed.')
        files.append({'path': f'reports/{slug}/evidence/{stem}.png', 'content_base64': live['png_base64']})
        files.append({'path': f'reports/{slug}/evidence/{stem}.json', 'content': live['sidecar_json']})
    return files


def _observation(value, request, files):
    if (type(value) is not dict or set(value) != {'repository_node', 'repository_number', 'ref_node',
            'qualified_ref', 'expected_parent', 'root', 'reports'}
            or any(value[k] != request[k] for k in ('repository_node', 'repository_number', 'qualified_ref', 'expected_parent'))):
        raise Refused()
    node_id(value['ref_node'])
    if (type(value['root']) is not dict or (value['reports'] is not None and type(value['reports']) is not dict)
            or value['root'].get('sha') != request['root_tree']
            or (value['reports'].get('sha') if value['reports'] is not None else None) != request['reports_tree']):
        raise Refused()
    expected_tree, approved = resulting_tree(value['root'], value['reports'], files, request['slug'])
    return expected_tree, approved


@sensitive_variables()
def _call(mode, request, token, deadline, alive, reservation):
    _outer()
    slot, identifier, worker = reservation
    owned = Slot.objects.filter(pk=slot, operation=identifier, worker=worker)
    if owned.update(process_active=True) != 1:
        raise Refused()
    try:
        value = publisher_process.run({'mode': mode, 'request': request, 'token': token,
            'deadline': min(deadline.timestamp(), (timezone.now() + timedelta(seconds=22)).timestamp())}, alive=alive)
    except publisher_process.TerminationUnconfirmed:
        raise  # Retain durable capacity even if the session/lease is lost.
    except BaseException:
        owned.update(process_active=False)  # Runner guarantees kill/reap on this path.
        raise
    else:
        owned.update(process_active=False)
    if type(value) is not dict or value.get('state') != 'success' or type(value.get('proof')) is not dict:
        raise Refused()
    return value['proof']


@transaction.atomic
def _reserve(identifier, slot, ctx, renderer, preparing=False):
    reviews._lock_scope()
    intent, result, repo, request = _current(identifier, ctx, renderer)
    old = Attempt.objects.filter(pk=identifier).first()
    if preparing:
        if old:
            return None
    elif old is None or old.state != 'prepared':
        return None
    if Slot.objects.filter(pk=slot).exists():
        return None
    worker, deadline = uuid.uuid4(), timezone.now() + LEASE
    Slot.objects.create(slot=slot, operation=identifier, worker=worker, deadline=deadline)
    if old:
        Attempt.objects.filter(pk=old.pk, state='prepared').update(state='checking', worker=worker, lease_until=deadline)
        old.state = 'checking'
        _audit(old, 'publication_checking')
    return intent, result, repo, request, worker, deadline


@transaction.atomic
def _release(slot, identifier, worker):
    # Only called after the trusted supervisor has killed AND reaped its worker.
    Slot.objects.filter(pk=slot, operation=identifier, worker=worker, process_active=False).delete()


def _alive(identifier, worker, slot, ctx, *, private=True):
    reservation = Slot.objects.filter(pk=slot, operation=identifier, worker=worker,
                                    deadline__gt=timezone.now()).exists()
    if not reservation:
        return False
    if not private:
        return Attempt.objects.filter(pk=identifier, worker=worker, lease_until__gt=timezone.now()).exists()
    try:
        fresh = reviews._context(ctx)
        from apps.studios.repository_readiness import repository_ready
        if not repository_ready(fresh["studio"]):
            return False
        from .publication_operations import current_for_engine
        current_for_engine(identifier, fresh)
    except PermissionDenied:
        return False
    attempt = Attempt.objects.filter(pk=identifier).first()
    if attempt is not None and (attempt.worker != worker or attempt.state not in ('checking', 'dispatching')
            or attempt.lease_until <= timezone.now()):
        return False
    return Intent.objects.filter(pk=identifier, expires_at__gt=timezone.now()).exists()


def _plan(row):
    plan = Plan.objects.get(pk=row.pk)
    content = plan.content
    if (plan.digest != row.request_digest or work.digest(content) != plan.digest
            or plan.byte_count > MAX_PLAN or len(json.dumps(content, ensure_ascii=True).encode()) != plan.byte_count):
        raise work.WorkError('Publication plan integrity check failed.')
    if (content['repository_node'] != row.repository_node or content['ref_node'] != row.ref_node
            or content['repository_number'] != row.repository_number or content['qualified_ref'] != row.qualified_ref
            or content['expected_parent'] != row.expected_parent or content['expected_tree'] != row.expected_tree
            or content['marker'] != str(row.marker)):
        raise work.WorkError('Publication plan binding changed.')
    if content.get('protocol') != 'github_create_commit_on_branch_v1':
        raise Refused()
    wire_request(content)
    return content


@transaction.atomic
def _prepared(identifier, worker, slot, renderer, ctx, observed, staged):
    reviews._lock_scope()
    intent, result, repo, request = _current(identifier, ctx, renderer)
    if not _alive(identifier, worker, slot, ctx) or Attempt.objects.filter(pk=identifier).exists():
        raise work.WorkError('Publication preparation is no longer current.')
    snap = result['snapshot']
    expected_tree, approved = _observation(observed, request, _git_files(result, ctx))
    content, size, sealed = staged
    if (any(content[k] != observed[k] for k in ('repository_node', 'repository_number',
            'ref_node', 'qualified_ref', 'expected_parent'))
            or content['expected_tree'] != expected_tree or content['additions'] != approved):
        raise work.WorkError('Publication source plan changed.')
    marker = uuid.UUID(content['marker'])
    wire_request(content)
    receipt = Receipt.objects.get(pk=identifier)
    row = Attempt.objects.create(id=identifier, receipt_identity=receipt.pk,
        studio_identity=ctx['studio'].pk, actor_identity=ctx['actor'].pk,
        repository_identity=receipt.repository_identity, configuration_generation=receipt.configuration_generation,
        repository_node=content['repository_node'], repository_number=content['repository_number'],
        ref_node=content['ref_node'], qualified_ref=content['qualified_ref'], expected_parent=content['expected_parent'],
        expected_tree=expected_tree, request_digest=work.digest(content), intent_digest=intent.digest,
        marker=marker, quarantine_identity=receipt.quarantine_identity, quarantine_generation=receipt.quarantine_generation)
    Plan.objects.create(intent=intent, content=content, digest=row.request_digest, byte_count=size)
    from .native_activation import stage_for_publication
    stage_for_publication(intent, result, row, content, ctx, sealed)
    _audit(row, 'publication_prepared')
    return row


@sensitive_variables()
def prepare(identity, **kwargs):
    """Prepare exact immutable request with read-only IO, never a mutation."""
    _outer()
    identifier = admission._identity(getattr(identity, 'pk', identity))
    ctx = reviews._context(kwargs)
    renderer = output_evidence.renderer_identity()
    # Full native bytes/renderer inspection occurs outside DB transactions too.
    _, initial, repo, _ = _current(identifier, ctx, renderer)
    from .native_activation import staging_envelope
    staged = staging_envelope(initial)
    old = Attempt.objects.filter(pk=identifier).first()
    if old:
        return old  # No replacement, renewal or disclosure after a spent attempt.
    read_token = _remote_token(repo)
    for slot in range(CONCURRENCY):
        if not _slot_lock(slot, session=True):
            continue
        try:
            reserved = _reserve(identifier, slot, ctx, renderer, preparing=True)
            if reserved is None:
                continue
            intent, result, repo, request, worker, deadline = reserved
            try:
                proof = _call('observe', request, read_token, deadline,
                              lambda: _alive(identifier, worker, slot, ctx), (slot, identifier, worker))
                expected_tree, approved = _observation(proof, request, _git_files(initial, ctx))
                plan = {k: proof[k] for k in ('repository_node', 'repository_number', 'ref_node', 'qualified_ref', 'expected_parent')}
                plan.update(protocol='github_create_commit_on_branch_v1', expected_tree=expected_tree,
                    additions=approved, marker=str(uuid.uuid4()))
                size = len(json.dumps(plan, ensure_ascii=True).encode())
                if size > MAX_PLAN:
                    raise work.WorkError('Publication plan exceeds its byte bound.')
                wire_request(plan)
                from .native_activation import _seal_stage
                sealed = _seal_stage(intent, result, plan, staged)
                return _prepared(identifier, worker, slot, renderer, ctx, proof, (plan, size, sealed))
            finally:
                _release(slot, identifier, worker)
        finally:
            _unlock(slot)
    raise work.WorkLimitReached('Publication process capacity is occupied.')


@transaction.atomic
@sensitive_variables()
def _permit(identifier, worker, slot, renderer, ctx, observed, staged):
    # Local authorization linearization point. All write authority is checked
    # afresh; permit + audit COMMIT before the single mutation worker is started.
    reviews._lock_scope()
    intent, result, repo, request = _current(identifier, ctx, renderer)
    row = Attempt.objects.select_for_update().get(pk=identifier)
    if (row.state != 'checking' or row.worker != worker or row.lease_until <= timezone.now()
            or not _alive(identifier, worker, slot, ctx) or row.intent_digest != intent.digest):
        raise work.WorkError('Publication dispatch is no longer authorized.')
    expected_tree, approved = _observation(observed, request, _git_files(result, ctx))
    content = _plan(row)
    if (not PrivatePublicationOutput.objects.filter(pk=identifier, review_id=intent.review_id,
            digest=staged['digest'], expires_at__gt=timezone.now()).exists()
            or staged['intent'] != intent.digest or staged['plan'] != row.request_digest
            or staged['bound'] != result['snapshot']['native_output']):
        raise work.WorkError('Exact report output was not staged before publication.')
    if (observed['ref_node'] != row.ref_node or expected_tree != row.expected_tree
            or approved != content['additions']):
        raise work.WorkError('Publication remote base or exact source changed.')
    row.state, row.permitted_at = 'dispatching', timezone.now()
    row.save(update_fields=['state', 'permitted_at'])
    _audit(row, 'publication_dispatch_permitted')
    return content


def _result(proof, row, *, reachable=False):
    if (type(proof) is not dict or set(proof) != {'commit', 'head', 'repository_node', 'ref_node', 'marker', 'commit_evidence', 'ref_evidence'}
            or proof['repository_node'] != row.repository_node or proof['ref_node'] != row.ref_node
            or proof['marker'] != str(row.marker)):
        raise Refused()
    request = {k: getattr(row, k) for k in ('repository_node', 'repository_number', 'ref_node',
        'qualified_ref', 'expected_parent', 'expected_tree')}
    request['marker'] = str(row.marker)
    commit = exact_commit(proof['commit_evidence'], request)
    head = reference(proof['ref_evidence'], request)
    if commit != proof['commit'] or head != proof['head']:
        raise Refused()
    if reachable:
        verified = history_proof({'id': row.repository_node, 'databaseId': row.repository_number,
                                  'ref': proof['ref_evidence']}, request)
        if verified.get('commit') != commit or verified.get('head') != head:
            raise Refused()
    elif head != commit:
        raise Refused()
    return commit, head


@transaction.atomic
def _finish(identifier, worker, result):
    reviews._lock_scope()
    row = Attempt.objects.select_for_update().filter(pk=identifier, worker=worker,
        state__in=('checking', 'dispatching'), lease_until__gt=timezone.now()).first()
    if row is None:
        return  # Replaced/expired workers cannot acknowledge stale result state.
    if row.permitted_at is not None:
        row.state = 'unconfirmed'
        if result is not None:
            try:
                row.observed_commit, row.observed_head = _result(result, row)
                row.observed_at, row.state = timezone.now(), 'succeeded'
            except Refused:
                pass
    else:
        row.state = 'refused'
    row.lease_until = timezone.now()
    row.save(update_fields=['state', 'observed_commit', 'observed_head', 'observed_at', 'lease_until'])
    _audit(row, 'publication_outcome')
    if row.state == 'succeeded':
        from .publication_flows import register_saved
        register_saved(row.pk)


@sensitive_variables()
def run_once(identity, *, shutdown=None, **kwargs):
    """Claim only prepared attempts. A permitted/unknown attempt is NEVER replayed."""
    _outer()
    identifier = admission._identity(getattr(identity, 'pk', identity))
    ctx = reviews._context(kwargs)
    # Return before resolving approval for spent attempts; this is not renewal.
    if not Attempt.objects.filter(pk=identifier, state='prepared').exists():
        return None
    renderer = output_evidence.renderer_identity()
    _, _, repo, _ = _current(identifier, ctx, renderer)
    token = _remote_token(repo, write=True)
    for slot in range(CONCURRENCY):
        if not _slot_lock(slot, session=True):
            continue
        try:
            reserved = _reserve(identifier, slot, ctx, renderer)
            if reserved is None:
                continue
            _, _, repo, request, worker, deadline = reserved
            result = None
            try:
                alive = lambda: (shutdown is None or not shutdown.is_set()) and _alive(identifier, worker, slot, ctx)
                observed = _call('observe', request, token, deadline, alive, (slot, identifier, worker))
                # Re-read native output bytes outside the permit transaction.
                _current(identifier, ctx, output_evidence.renderer_identity())
                from .native_activation import staged_for_permit
                staged = staged_for_permit(identifier)
                content = _permit(identifier, worker, slot, renderer, ctx, observed, staged)
                result = _call('publish', content, token, deadline, alive, (slot, identifier, worker))
            except (Refused, OSError, PermissionDenied, work.WorkError, Intent.DoesNotExist, Plan.DoesNotExist,
                    PrivatePublicationOutput.DoesNotExist):
                pass
            finally:
                # If audit acknowledgement fails, the durable permit still
                # prevents replay; recovery will record uncertainty instead.
                try:
                    _finish(identifier, worker, result)
                finally:
                    _release(slot, identifier, worker)
            return identifier
        finally:
            _unlock(slot)
    return None


@transaction.atomic
def cancel(identity, **kwargs):
    # Existing admission erasure also covers intent/session/account cascades.
    return admission.cancel(identity, **kwargs)


def _recovery_authority(row, ctx):
    # Fresh current action/role policy, without resurrecting deleted source or
    # approval. No use of receipt/attempt as standing repository credentials.
    ctx = reviews._context(ctx)
    if row.studio_identity != ctx['studio'].pk:
        raise PermissionDenied(work.DENIED)
    repo = (StudioRepo.objects.select_for_update(nowait=True).get(studio=ctx['studio'])
            if connection.in_atomic_block else StudioRepo.objects.get(studio=ctx['studio']))
    snapshot = reviews.repository_snapshot(repo)
    if (snapshot['identity'] != row.repository_identity or snapshot['generation'] != row.configuration_generation
            or 'refs/heads/' + repo.branch != row.qualified_ref
            or not SourceQuarantine.objects.filter(pk=row.quarantine_identity,
                generation=row.quarantine_generation, attempt_identity=row.pk,
                studio_identity=row.studio_identity, repository_identity=row.repository_identity,
                configuration_generation=row.configuration_generation).exists()):
        raise work.WorkError('Recovery repository authority is unavailable.')
    return repo


def status(identity, **kwargs):
    # Read only: no expiry writes, network, plan/source reads or dispatch.
    ctx = reviews._context(kwargs)
    row = Attempt.objects.get(pk=admission._identity(identity), studio_identity=ctx['studio'].pk)
    if row.actor_identity != ctx['actor'].pk:
        raise PermissionDenied(work.DENIED)
    state = row.state
    if state == 'prepared' and not Intent.objects.filter(pk=row.pk, expires_at__gt=timezone.now()).exists():
        state = 'expired'
    if state in ('checking', 'dispatching') and row.lease_until <= timezone.now():
        state = 'unconfirmed' if row.permitted_at else 'refused'
    return {'operation_id': str(row.pk), 'state': state, 'repository_commit': row.observed_commit,
        'observed_branch_head': row.observed_head, 'live': False, 'publishable': False}


@transaction.atomic
def recover(*, limit=100, identities=None):
    """Bounded DB cleanup, no network or writes to GitHub, never a new permit.

    Orphan process reservations are deliberately retained: a DB lease/session
    expiring cannot establish kill/reap. Only the original supervisor releases
    them. Operators must establish process termination before offline cleanup.
    """
    reviews._lock_scope()
    rows = Attempt.objects.filter(state__in=('checking', 'dispatching'), lease_until__lte=timezone.now())
    if identities is not None:
        rows = rows.filter(pk__in=identities)
    ids = list(rows.order_by('lease_until').values_list('pk', flat=True)[:max(1, min(int(limit), 100))])
    for identifier in ids:
        row = Attempt.objects.select_for_update().get(pk=identifier)
        row.state = 'unconfirmed' if row.permitted_at else 'refused'
        row.save(update_fields=['state'])
        _audit(row, 'publication_recovered')
    return len(ids)


@sensitive_variables()
def reconcile(identity, **kwargs):
    """Read-only remote reconciliation, including after private erasure.

    Only bounded reachable history; no write, resubmit, source reconstruction,
    name-based repository lookup or inference of negative outcome from absence.
    """
    _outer()
    identifier = admission._identity(identity)
    ctx = reviews._context(kwargs)
    row = Attempt.objects.get(pk=identifier, studio_identity=ctx['studio'].pk)
    if row.permitted_at is None or row.state not in ('unconfirmed', 'succeeded'):
        return None
    repo = _recovery_authority(row, ctx)
    request = {k: getattr(row, k) for k in ('repository_node', 'repository_number', 'ref_node',
               'qualified_ref', 'expected_parent', 'expected_tree', 'observed_commit')}
    request['marker'] = str(row.marker)
    read_token = _remote_token(repo)
    for slot in range(CONCURRENCY):
        if not _slot_lock(slot, session=True):
            continue
        worker, deadline = uuid.uuid4(), timezone.now() + LEASE
        reserved = False
        try:
            with transaction.atomic():
                reviews._lock_scope()
                _recovery_authority(row, ctx)
                if Slot.objects.filter(pk=slot).exists():
                    continue
                # Serialize reconciliation per attempt too, with the same lease
                # fencing as dispatch. No mutation authority is acquired here.
                current = Attempt.objects.select_for_update().get(pk=identifier)
                if current.lease_until and current.lease_until > timezone.now() and current.worker:
                    continue
                Slot.objects.create(slot=slot, operation=identifier, worker=worker, deadline=deadline)
                Attempt.objects.filter(pk=identifier).update(worker=worker, lease_until=deadline)
                reserved = True
            try:
                proof = _call('reconcile', request, read_token, deadline,
                    lambda: _alive(identifier, worker, slot, ctx, private=False), (slot, identifier, worker))
                with transaction.atomic():
                    reviews._lock_scope()
                    _recovery_authority(row, ctx)
                    current = Attempt.objects.select_for_update().get(pk=identifier)
                    if current.worker != worker or current.lease_until <= timezone.now():
                        return None
                    if proof.get('commit') is not None:
                        commit, head = _result(proof, current, reachable=True)
                        if current.observed_commit and current.observed_commit != commit:
                            raise Refused()
                        current.state, current.observed_commit = 'succeeded', commit
                        current.observed_head, current.observed_at = head, timezone.now()
                        current.save(update_fields=['state', 'observed_commit', 'observed_head', 'observed_at'])
                        _audit(current, 'publication_reconciled')
                        from .publication_flows import register_saved
                        register_saved(current.pk)
                    # No match never negates historical success or uncertainty.
                return proof.get('commit')
            except (Refused, OSError, PermissionDenied, work.WorkError):
                return None
        finally:
            if reserved:
                with transaction.atomic():
                    Attempt.objects.filter(pk=identifier, worker=worker).update(lease_until=timezone.now())
                    _release(slot, identifier, worker)
            _unlock(slot)
    return None
