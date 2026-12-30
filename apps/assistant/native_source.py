"""Explicit read-only import of server-resolved quarantined native source.

Uses the existing verifier process, slots, hard deadline and kill/reap lifecycle.
No model, query, Git mutation, rendering or original-author private state reads.
"""
import hashlib
import uuid
from datetime import timedelta
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from apps.core.audit import audit_system
from apps.reports.models import Report, SourceQuarantine
from apps.reports.native_models import NativeReportArtifact
from apps.reports import quarantine
from apps.studios.models import StudioRepo
from . import authoring_access, remote_verification as remote, source_review as reviews, work
from .native_replacement_models import NativeSourceImport as Import


def target(report_id, ctx, *, locked=False):
    """Content-free current authority/version binding. Never read native content."""
    if locked:
        lock_authority(ctx)
    ctx = reviews._context(ctx)
    report_rows = Report.objects.select_for_update(nowait=True) if locked else Report.objects
    try:
        report = report_rows.get(pk=report_id, studio=ctx['studio'])
        artifact = NativeReportArtifact.objects.defer('content').get(report=report)
        held = SourceQuarantine.objects.get(studio_identity=report.studio_id, slug=report.slug)
        repos = StudioRepo.objects.select_for_update(nowait=True) if locked else StudioRepo.objects
        repo = repos.defer('token', 'webhook_secret').get(studio=ctx['studio'])
    except (Report.DoesNotExist, NativeReportArtifact.DoesNotExist, SourceQuarantine.DoesNotExist, StudioRepo.DoesNotExist):
        raise work.WorkError('Native repository source needs input or repair.') from None
    pins = [authoring_access.report_pin(report, source=True),
            {'id': 'studio-source', 'policy': work.digest([report.studio_id, ctx['studio'].org_id])}]
    authoring_access.authorize(pins, **ctx)
    destination = remote.stable_repository(repo)
    if (repo.path != 'reports' or held.source_path != 'reports/' + report.slug
            or held.repository_identity != destination['identity']
            or held.configuration_generation != destination['generation']):
        raise work.WorkError('Native repository configuration changed; source repair is required.')
    grant_rows = report.permission_group_grants
    if locked:
        grant_rows = grant_rows.select_for_update(nowait=True)
    grants = list(grant_rows.order_by('pk').values_list('pk', 'grant_id')[:129])
    if len(grants) > 128:
        raise work.WorkError('Native report access policy exceeds the replacement bound.')
    # Freeze metadata as well as audience: this mode replaces only payload.
    metadata = {field.name: getattr(report, field.attname) for field in Report._meta.concrete_fields
                if field.name not in ('last_viewed_at', 'last_scanned_at', 'last_built_at', 'data_expired_at')}
    def stable(value):
        if hasattr(value, 'isoformat'):
            return value.isoformat()
        return value
    metadata = {key: stable(value) for key, value in metadata.items()}
    binding = {'report': report.pk, 'studio': report.studio_id, 'slug': report.slug,
               'receipt': str(artifact.receipt_identity), 'digest': artifact.content_digest,
               'expired_at': report.data_expired_at.isoformat() if report.data_expired_at else None,
               'quarantine': str(held.pk), 'quarantine_generation': held.generation,
               'destination': destination, 'source_path': held.source_path,
               'access': work.digest({'metadata': metadata, 'grants': grants}),
               'authority': reviews.author_authority(ctx), 'authority_policy': policy_identity(ctx), 'pins': pins}
    return report, artifact, repo, binding


def _owned(identifier, ctx):
    try:
        return Import.objects.get(pk=identifier, session=ctx['session'])
    except (Import.DoesNotExist, ValueError, TypeError):
        raise PermissionDenied(work.DENIED) from None


def _current(row, ctx, *, locked=False):
    _, _, repo, bound = target(row.request['report'], ctx, locked=locked)
    if row.digest != work.digest(row.request) or row.request != bound:
        raise work.WorkError('Native source verification is stale; review current repository source again.')
    return repo, bound


def _audit(row, ctx, event):
    if audit_system('assistant.work_changed', org=ctx['studio'].org, event=event,
                    operation_id=str(row.pk), conversation_id=ctx['session'].pk,
                    user_id=ctx['actor'].pk, report_id=row.request['report']) is None:
        raise work.WorkError('Native source acknowledgement failed.')


def admit(report_id, *, expected_receipt, operation_id, **kwargs):
    ctx = reviews._context(kwargs)
    work.require_repository(ctx['studio'])
    identifier = uuid.UUID(str(operation_id))
    remote.recover()
    with quarantine.safety_lock(ctx['studio'].pk), transaction.atomic():
        lock_scope()
        from .models import AssistantSession
        AssistantSession.objects.select_for_update(nowait=True).get(pk=ctx['session'].pk)
        old = Import.objects.filter(pk=identifier).first()
        if old:
            old = _owned(identifier, ctx)
            if old.request['report'] != report_id or old.request['receipt'] != str(expected_receipt):
                raise work.WorkError('This import identity belongs to different inputs.')
            return old
        _, _, repo, bound = target(report_id, ctx, locked=True)
        if bound['receipt'] != str(expected_receipt):
            raise work.WorkError('Native report generation changed.')
        for rows, cap in ((Import.objects.filter(session=ctx['session']), 32),
                          (Import.objects.filter(session__org_id=ctx['studio'].org_id), 1024),
                          (Import.objects.filter(state__in=('pending', 'running')), 32)):
            if rows.count() >= cap:
                raise work.WorkLimitReached('Native source verification capacity is full.')
        state = 'pending'
        try:
            remote.configuration(repo.repo_url, repo.branch)
            if not remote.read_auth_supported(repo):
                raise remote.Refused()
        except remote.Refused:
            state = 'needs_input'
        row = Import.objects.create(id=identifier, session=ctx['session'], request=bound,
            digest=work.digest(bound), state=state, accepted_until=timezone.now() + remote.ACCEPTED_TTL)
        _audit(row, ctx, 'native_source_import_admitted')
        return row


def _proof(value, bound):
    """Validate exact bytes at the trusted child boundary; retain no copy here."""
    if type(value) is not dict or set(value) != {'schema', 'repository', 'commit', 'tree', 'directory_tree', 'files', 'manifest'} or value['schema'] != 1:
        raise remote.Refused()
    for name in ('commit', 'tree', 'directory_tree'):
        remote.oid(value[name])
    identity = value['repository']
    if (type(identity) is not dict or set(identity) != {'id', 'node_id', 'owner_id'}
            or any(type(identity[k]) is not int or not 0 < identity[k] < 2**63 for k in ('id', 'owner_id'))
            or type(identity['node_id']) is not str or not 1 <= len(identity['node_id']) <= 200):
        raise remote.Refused()
    from .native_source_http import MAX_FILES, MAX_BYTES
    files, size, source_hash = work.validate_files(value['files'])
    if len(files) > MAX_FILES or size > MAX_BYTES or files != value['files']:
        raise remote.Refused()
    reviews._select({'files': files}, [f['path'] for f in files], bound['slug'])
    manifest = value['manifest']
    if type(manifest) is not list or len(manifest) != len(files):
        raise remote.Refused()
    for item, file in zip(manifest, files, strict=True):
        if (type(item) is not dict or set(item) != {'path', 'oid', 'mode', 'sha256', 'byte_count'}
                or item['path'] != file['path'] or item['mode'] not in ('100644', '100755')
                or item['sha256'] != hashlib.sha256(file['content'].encode()).hexdigest()
                or type(item['byte_count']) is not int or item['byte_count'] != len(file['content'].encode())):
            raise remote.Refused()
        data = file['content'].encode()
        if item['oid'] != hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest():
            raise remote.Refused()
    proof = {k: v for k, v in value.items() if k != 'files'}
    proof['source_hash'] = source_hash
    return files, proof


@sensitive_variables()
def run_once(identifier, *, shutdown=None, **kwargs):
    if connection.in_atomic_block:
        raise work.WorkError('Native source IO must own its commit.')
    ctx = reviews._context(kwargs)
    # Slots/session locks are shared with ordinary remote verification. Its
    # recovery cannot release a native reader while that reader owns this lock.
    saved = _owned(identifier, ctx)
    hosted_token = None
    if (saved.state == 'pending' and saved.accepted_until > timezone.now()
            and StudioRepo.objects.filter(studio=ctx['studio'], auth_method='hosted').exists()):
        work.require_repository(ctx['studio'])
        repo, _ = _current(saved, ctx)
        if repo.auth_method == 'hosted' and remote.read_auth_supported(repo):
            hosted_token = remote.hosted_read_token(repo)
    remote.recover()
    for slot in range(remote.CONCURRENCY):
        if not remote._slot_lock(slot, session=True):
            continue
        try:
            with quarantine.safety_lock(ctx['studio'].pk), transaction.atomic():
                lock_scope()
                row = _owned(identifier, ctx)
                if row.state != 'pending' or row.accepted_until <= timezone.now() or remote.Slot.objects.filter(pk=slot).exists():
                    continue
                work.require_repository(ctx['studio'])
                repo, bound = _current(row, ctx, locked=True)
                remote.configuration(repo.repo_url, repo.branch)
                token = repo.token if repo.auth_method == 'https_token' else ''
                if repo.auth_method == 'hosted':
                    token = hosted_token
                if not remote.read_auth_supported(repo) or repo.auth_method != 'none' and not token:
                    raise work.WorkError('Native source credentials are unavailable.')
                attempt, deadline = uuid.uuid4(), timezone.now() + remote.LEASE
                remote.Slot.objects.create(slot=slot, verification=row.pk, attempt=attempt, deadline=deadline)
                Import.objects.filter(pk=row.pk).update(state='running', attempt=attempt, lease_until=deadline)
                request = {'mode': 'native_source_v1', 'url': repo.repo_url, 'branch': repo.branch,
                           'slug': bound['slug'], 'token': token, 'deadline': (deadline - timedelta(seconds=5)).timestamp()}
            def alive():
                reviews._context(ctx)
                return (not shutdown or not shutdown.is_set()) and Import.objects.filter(pk=identifier,
                    attempt=attempt, state='running', lease_until__gt=timezone.now()).exists()
            from .remote_verify_process import run
            try:
                result = run(request, alive=alive)
            except (remote.Refused, OSError, PermissionDenied):
                result = {'state': 'failure'}
            # run() has killed/reaped before any slot release, even on refusal.
            with quarantine.safety_lock(ctx['studio'].pk), transaction.atomic():
                lock_scope()
                row = _owned(identifier, ctx)
                if row.state == 'running' and row.attempt == attempt:
                    try:
                        work.require_repository(ctx['studio'])
                        _, bound = _current(row, ctx, locked=True)
                        if row.lease_until <= timezone.now():
                            raise work.WorkError('Source import timed out before completion.')
                        if result.get('state') != 'success':
                            raise remote.Refused(result.get('state') or 'failure')
                        files, proof = _proof(result.get('proof'), bound)
                        source, revision = work.create_work(files=files, source_query_ids=[], dependencies=bound['pins'], **ctx)
                        row.work, row.proof = source, proof
                        row.fresh_until, row.state = timezone.now() + remote.FRESHNESS, 'success'
                    except work.WorkLimitReached:
                        row.state = 'needs_input'
                        row.proof = {'error_code': 'storage_quota', 'reason': 'Private chat storage quota is full. Discard unused drafts or start a new chat.'}
                    except PermissionDenied:
                        row.state = 'needs_input'
                        row.proof = {'error_code': 'access_denied', 'reason': 'Your repository or source access changed.'}
                    except work.WorkError as exc:
                        row.state = 'needs_input'
                        if row.lease_until is not None and row.lease_until <= timezone.now():
                            row.proof = {'error_code': 'expired', 'reason': 'Source import timed out before completion.'}
                        elif any(k in str(exc) for k in ('configuration changed', 'stale', 'needs input')):
                            row.proof = {'error_code': 'target_changed', 'reason': 'Report or repository configuration changed during import.'}
                        else:
                            row.proof = {'error_code': 'unsupported_layout', 'reason': str(exc)}
                    except (remote.Refused, KeyError, TypeError) as exc:
                        row.state = 'needs_input'
                        code = 'unsupported_layout' if str(exc) in ('unsupported', '') else 'import_failed'
                        row.proof = {
                            'error_code': code,
                            'reason': ('The repository report layout or configuration is unsupported for replacement.'
                                       if code == 'unsupported_layout' else 'Repository source verification failed.'),
                        }
                    row.save(update_fields=['work', 'proof', 'fresh_until', 'state'])
                    _audit(row, ctx, 'native_source_import_finished')
                remote.Slot.objects.filter(pk=slot, verification=identifier, attempt=attempt).delete()
            return identifier
        finally:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [remote.SLOT_NAMESPACE, slot])
    return None


def resolve(identifier, **kwargs):
    ctx = reviews._context(kwargs)
    row = _owned(identifier, ctx)
    _current(row, ctx, locked=connection.in_atomic_block)
    if row.state != 'success' or row.fresh_until is None or row.fresh_until <= timezone.now() or row.work_id is None:
        raise work.WorkError('Fresh exact repository source is required; source needs input or repair.')
    return row, {'import': str(row.pk), 'request': row.request, 'proof': row.proof,
                 'fresh_until': row.fresh_until.isoformat()}


def read(identifier, **kwargs):
    studio, actor, session = work.context(**kwargs)
    row = _owned(identifier, dict(studio=studio, actor=actor, session=session))
    state = 'needs_input' if row.state == 'refused' else row.state
    if state == 'success':
        resolve(identifier, **kwargs)
    if state in ('pending', 'running') and (row.lease_until or row.accepted_until) <= timezone.now():
        state = 'needs_input'
    payload = {'id': str(row.pk), 'state': state, 'work': str(row.work_id) if row.work_id else None}
    if state == 'needs_input':
        if isinstance(row.proof, dict) and 'error_code' in row.proof:
            payload['error_code'] = row.proof['error_code']
            payload['reason'] = row.proof['reason']
        elif row.accepted_until <= timezone.now() or (row.lease_until and row.lease_until <= timezone.now()):
            payload['error_code'] = 'expired'
            payload['reason'] = 'Source import expired before completion.'
        else:
            payload['error_code'] = 'needs_input'
            payload['reason'] = 'Repository source verification could not complete; source needs input or repair.'
    return payload


@transaction.atomic
def cancel(identifier, **kwargs):
    lock_scope()
    studio, actor, session = work.context(**kwargs)
    ctx = dict(studio=studio, actor=actor, session=session)
    row = _owned(identifier, ctx)
    if row.state not in ('pending', 'running'):
        return
    if Import.objects.filter(pk=row.pk, state__in=('pending', 'running')).update(state='cancelled'):
        _audit(row, ctx, 'native_source_import_cancelled')
    # No capacity release: the controller must reap, or existing slot recovery
    # must acquire its session lock after the independent hard deadline.


def lock_authority(ctx):
    """Finite row fences for current actor and studio/source/access policy.

    Parent rows also fence FK insertions; existing grant/membership rows are
    locked explicitly. Never wait behind an authority mutation.
    """
    lock_scope()
    from django.contrib.auth import get_user_model
    from apps.orgs.models import Organization, OrgAssistantConfig, OrgMembership, PermissionGroup, PermissionGroupGrant, PermissionGroupMembership
    from apps.studios.models import Studio, StudioMembership
    for rows in (
        get_user_model().objects.filter(pk=ctx['actor'].pk),
        Organization.objects.filter(pk=ctx['studio'].org_id),
        Studio.objects.filter(pk=ctx['studio'].pk),
        OrgAssistantConfig.objects.filter(org_id=ctx['studio'].org_id),
        OrgMembership.objects.filter(user=ctx['actor'], org_id=ctx['studio'].org_id),
        StudioMembership.objects.filter(user=ctx['actor'], studio=ctx['studio']),
        PermissionGroup.objects.filter(org_id=ctx['studio'].org_id),
        PermissionGroupMembership.objects.filter(group__org_id=ctx['studio'].org_id),
        PermissionGroupGrant.objects.filter(group__org_id=ctx['studio'].org_id),
    ):
        ids = list(rows.order_by('pk').values_list('pk', flat=True)[:513])
        if len(ids) > 512:
            raise work.WorkError('Native replacement authority exceeds its bounded policy scope.')
        list(rows.filter(pk__in=ids).select_for_update(nowait=True, of=('self',)).values_list('pk', flat=True))


def lock_scope():
    reviews._lock_scope()
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '1s'")
        cursor.execute("SET LOCAL lock_timeout = '100ms'")


def policy_identity(ctx):
    """Content-free IDs/roles distinguish current policy from old approval."""
    from apps.orgs.models import OrgMembership, PermissionGroup, PermissionGroupGrant, PermissionGroupMembership
    from apps.studios.models import StudioMembership
    result = []
    for rows, fields in (
        (OrgMembership.objects.filter(user=ctx['actor'], org_id=ctx['studio'].org_id), ('pk', 'role', 'created_at')),
        (StudioMembership.objects.filter(user=ctx['actor'], studio=ctx['studio']), ('pk', 'role', 'created_at')),
        (PermissionGroup.objects.filter(org_id=ctx['studio'].org_id), ('pk', 'org_role', 'default_studio_role', 'updated_at')),
        (PermissionGroupGrant.objects.filter(group__org_id=ctx['studio'].org_id), ('pk', 'group_id', 'studio_id', 'role', 'viewer_scope')),
        (PermissionGroupMembership.objects.filter(group__org_id=ctx['studio'].org_id), ('pk', 'group_id', 'user_id', 'created_at')),
    ):
        values = list(rows.order_by('pk').values_list(*fields)[:513])
        if len(values) > 512:
            raise work.WorkError('Native replacement authority exceeds its bounded policy scope.')
        result.append([[v.isoformat() if hasattr(v, 'isoformat') else v for v in row] for row in values])
    return work.digest(result)
