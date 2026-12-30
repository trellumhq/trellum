"""Private immutable selected-source review; no publication API.

Only an entire single report directory is supported in this increment. Files
are never transformed, executed, imported, installed or written into Git. A
structurally valid snapshot remains unpublishable.
"""
import difflib
import hashlib
import json
import re
from datetime import timedelta
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.core.audit import audit_system
from apps.reports.quarantine import normalize_slug
from apps.studios.models import StudioRepo

from . import work
from .private_runs import authority
from .review_models import SourceDisclosureConfirmation, SourceReview

MAX_REVIEWS = 32
MAX_ORG_REVIEWS = 1024
MAX_BYTES = 3 * 1024 * 1024
MAX_DIFF_BYTES = work.MAX_BYTES + 128 * 1024
LIFETIME = timedelta(days=7)


class ReviewBusy(work.WorkError):
    """Transient local serialization contention; no attempt is replayed."""


def _lock_scope():
    # Share the existing private-content serialization identity, but never wait
    # indefinitely behind another writer or cleanup operation.
    if connection.vendor != 'postgresql' or not connection.in_atomic_block:
        raise work.WorkError('Private review mutations require PostgreSQL.')
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_xact_lock(%s, 0)', [work.LOCK_NAMESPACE])
        if not cursor.fetchone()[0]:
            raise ReviewBusy('Private review storage is busy; retry later.')


def repository_label(repo):
    # Never disclose userinfo, query credentials, fragments or URL paths.
    try:
        host = urlsplit(repo.repo_url).hostname or 'configured repository'
        if len(host) > 253 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-' for c in host):
            host = 'configured repository'
    except ValueError:
        host = 'configured repository'
    return f'Repository {repo.pk} · {host}'


def repository_snapshot(repo):
    # Tokens/credentials never enter the snapshot. Generation changes on every
    # persisted configuration change, including credential replacement.
    return {'identity': work.digest({'row': repo.pk, 'studio': repo.studio_id, 'url': repo.repo_url}),
            'generation': repo.configuration_generation, 'label': repository_label(repo), 'branch': repo.branch,
            'path': repo.path, 'observed_remote_head': repo.remote_sha,
            'observed_at': repo.remote_checked_at.isoformat() if repo.remote_checked_at else None,
            'local_published_head': repo.last_synced_sha}


def author_authority(ctx):
    from apps.core.request_access import actor_studio_access
    from apps.orgs.models import OrgAssistantConfig
    facts = actor_studio_access(ctx['actor'], ctx['studio'])
    policy = OrgAssistantConfig.objects.filter(org_id=ctx['studio'].org_id).values(
        'pk', 'config_revision', 'enabled', 'actions_enabled', 'share_report_source', 'updated_at').first()
    if policy and policy['updated_at']:
        policy['updated_at'] = policy['updated_at'].isoformat()
    return work.digest({'role': facts.role, 'full': facts.full,
        'org_admin': facts.is_org_admin, 'auth_epoch': ctx['actor'].auth_epoch, 'policy': policy})


def _context(kwargs):
    studio, actor, session = authority(**kwargs)
    return dict(studio=studio, actor=actor, session=session)


def _select(payload, paths, slug):
    if not isinstance(paths, (list, tuple)) or len(paths) > work.MAX_FILES or any(not isinstance(p, str) for p in paths):
        raise work.WorkError('Provide a bounded exact source manifest.')
    files = payload['files']
    # Partial directories, external helpers and sibling dependencies need a
    # separately verified layout contract; do not silently omit or relocate them.
    if len(set(paths)) != len(paths) or set(paths) != {f['path'] for f in files}:
        raise work.WorkError('Only the complete single-directory revision is supported.')
    from . import document_source
    if document_source.is_analysis_document_files(files):
        doc_slug, by_path = document_source.parse_report_dir_paths(files)
        if doc_slug != slug:
            raise work.WorkError('The declared YAML slug must match the report directory.')
        from trellum.preview.analysis_document import validate_analysis_manifest
        from apps.reports.native_metadata import project
        manifest_path = f'reports/{slug}/report.yaml'
        if manifest_path not in by_path:
            raise work.WorkError(f'Missing {manifest_path}.')
        try:
            config = validate_analysis_manifest(by_path[manifest_path], expected_slug=slug)
        except ValueError as exc:
            raise work.WorkError(str(exc)) from None
        project(config)
        body_name = 'slides.yaml' if config.get('format', 'article') == 'presentation' else 'content.md'
        if set(by_path) != {manifest_path, f'reports/{slug}/{body_name}'}:
            raise work.WorkError(f'Analysis source requires {manifest_path} and reports/{slug}/{body_name}.')
        return files
    import ast
    root = PurePosixPath('reports') / slug
    if any(not PurePosixPath(f['path']).is_relative_to(root) for f in files):
        raise work.WorkError('All source must remain inside the selected report directory.')
    root_prefix = f'reports/{slug}/'
    prefixes = {}
    for item in files:
        parts = item['path'][len(root_prefix):].split('/')
        if (len(parts) > 8
                or not all(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}', p) and p not in ('.', '..') for p in parts)):
            raise work.WorkError('This selection contains unsupported report paths.')
        for depth in range(1, len(parts) + 1):
            prefix = '/'.join(parts[:depth])
            if prefixes.setdefault(prefix.casefold(), prefix) != prefix:
                raise work.WorkError('This selection contains case-conflicting report paths.')
    if not {str(root / 'generator.py'), str(root / 'report.yaml')} <= set(paths):
        raise work.WorkError('The selected report requires generator.py and report.yaml.')
    if any(not (p.endswith('.py') or p == str(root / 'report.yaml')) for p in paths):
        raise work.WorkError('This selection contains unsupported dependencies.')
    for item in files:
        if not item['path'].endswith('.py'):
            continue
        try:
            tree = ast.parse(item['content'])
        except (SyntaxError, ValueError, RecursionError):
            raise work.WorkError('Selected Python source is not structurally valid.') from None
        for node in ast.walk(tree):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                depth = len(PurePosixPath(item['path']).relative_to(root).parts) - 1
                if node.level > depth + 1:
                    raise work.WorkError('External relative helpers are not supported.')
                if node.module:
                    names.append(node.module)
                if node.module == 'reports':
                    names.extend('reports.' + alias.name for alias in node.names)
            if any(name == 'reports' or (name.startswith('reports.') and
                   not (name == f'reports.{slug}' or name.startswith(f'reports.{slug}.'))) for name in names):
                raise work.WorkError('External or sibling report helpers are not supported.')
    from apps.reports.native_metadata import project
    from .analysis_controller import _validate_report_manifest
    manifest = next(f['content'] for f in files if f['path'] == str(root / 'report.yaml'))
    config = _validate_report_manifest(manifest)
    project(config)
    if config.get('slug') != slug:
        raise work.WorkError('The declared YAML slug must match the report directory.')
    return files


def captures_match(revision, files, snap, ctx):
    from . import document_captures, document_source
    ev_map = document_captures.materialize_for_revision(revision, **ctx, load_content=False)
    cap_pairs = [(stem, item['capture']) for stem, item in sorted(ev_map.items())]
    expected_caps = [
        (str(item['capture'].pk), stem, item['png_sha256'], item['sidecar_sha256'])
        for stem, item in sorted(ev_map.items())
    ]
    saved_caps = [
        (c['capture_id'], c['stem'], c['png_sha256'], c['sidecar_sha256'])
        for c in snap.get('evidence_captures', [])
    ]
    return (expected_caps == saved_caps
            and document_source.document_binding(files, captures=cap_pairs) == snap['evidence'].get('binding'))


def _audience(value):
    from .publication_access import normalize
    return normalize(value)


def create_review(source, revision, *, selected_paths, slug, audience, candidate=None, verification=None, **kwargs):
    from .output_evidence import for_candidate, renderer_identity
    renderer = renderer_identity()
    output = for_candidate(candidate, renderer, _context(kwargs))
    return _create_review(source, revision, selected_paths=selected_paths, slug=slug, audience=audience,
        candidate=candidate, verification=verification, renderer=renderer, native_output=output, **kwargs)


@transaction.atomic
def _create_review(source, revision, *, selected_paths, slug, audience, candidate=None, verification=None, renderer=None, preparation=None, native_output=None, document_output=None, replacement=None, audience_grant_bindings=None, **kwargs):
    _lock_scope()
    ctx = _context(kwargs)
    work.require_repository(ctx['studio'])
    from . import publication_access
    audience = _audience(audience)
    audience_bindings = publication_access.bindings(audience, ctx, lock=True)
    if audience_grant_bindings is not None and audience_bindings != audience_grant_bindings:
        raise work.WorkError('Selected permission groups changed during review preparation.')
    current = work._work(source, ctx['studio'], ctx['actor'], ctx['session'])
    rev = work._revision(revision, current)
    from .table_reports import private_only
    private_only(rev)
    payload = work.read_revision(current, rev, **ctx)
    if work.WorkRevision.objects.filter(work=current, number__gt=rev.number).exists():
        raise work.WorkError('Select the latest exact work revision.')
    slug = normalize_slug(slug)
    files = _select(payload, selected_paths, slug)
    repo = StudioRepo.objects.get(studio=ctx['studio'])
    if repo.path != 'reports':
        raise work.WorkError('Relocating report source is not supported.')
    destination = repository_snapshot(repo)
    evidence = {'build': 'missing', 'layout': 'unverified', 'remote_base': 'unverified' if repo.remote_sha else 'missing',
                'disclosure': 'unresolved', 'activation': 'unavailable'}
    evidence_captures = []
    manifest = [{'path': f['path'], 'sha256': hashlib.sha256(f['content'].encode()).hexdigest(),
                 'byte_count': len(f['content'].encode()), 'destination': f['path']} for f in files]
    doc_binding = None
    doc_format = None
    if rev.source_kind == 'analysis_document':
        from . import document_captures, document_source
        ev_map = document_captures.materialize_for_revision(rev, **ctx, load_content=False)
        cap_pairs = [(stem, item['capture']) for stem, item in sorted(ev_map.items())]
        doc_meta = document_source.validate_analysis_document(files, captures=cap_pairs)
        doc_binding = document_source.document_binding(files, captures=cap_pairs)
        doc_format = doc_meta['format']
        evidence.update(
            build='analysis_document_v1',
            layout='analysis_document_directory_v1',
            binding=doc_binding,
            document_format=doc_format,
            capture_count=len(cap_pairs),
        )
        for stem, item in sorted(ev_map.items()):
            cap = item['capture']
            evidence_captures.append({
                'capture_id': str(cap.pk),
                'stem': stem,
                'label': cap.label,
                'png_sha256': item['png_sha256'],
                'png_byte_count': item['png_byte_count'],
                'sidecar_sha256': item['sidecar_sha256'],
                'sidecar_byte_count': item['sidecar_byte_count'],
                'provenance_summary': item['provenance_summary'],
            })
            manifest.append({
                'path': f'reports/{slug}/evidence/{stem}.png',
                'sha256': item['png_sha256'],
                'byte_count': item['png_byte_count'],
                'destination': f'reports/{slug}/evidence/{stem}.png',
                'binary': True,
                'capture_id': str(cap.pk),
            })
            manifest.append({
                'path': f'reports/{slug}/evidence/{stem}.json',
                'sha256': item['sidecar_sha256'],
                'byte_count': item['sidecar_byte_count'],
                'destination': f'reports/{slug}/evidence/{stem}.json',
                'capture_id': str(cap.pk),
            })
    elif candidate is not None:
        from .candidate_access import read_candidate
        row, candidate_revision, _, binding, _ = read_candidate(candidate, **ctx, max_bytes=16 * 1024 * 1024, kind='report')
        if candidate_revision.pk != rev.pk:
            raise work.WorkError('Candidate evidence belongs to a different source revision.')
        evidence.update(build='exact_revision_only', candidate=str(row.pk), binding=binding)
        from .build_evidence import candidate_evidence
        verified = candidate_evidence(row, candidate_revision, ctx)
        if verified:
            evidence.update(verified)
    # Addition diff is explicitly provisional: no fresh remote base has been
    # verified and a local checkout/last fetch is never outbound approval.
    diff = ''.join(''.join(difflib.unified_diff([], f['content'].splitlines(keepends=True),
                   fromfile='/dev/null', tofile=f['path'])) for f in files)
    if len(diff.encode()) > MAX_DIFF_BYTES:
        raise work.WorkError('The source diff exceeds its review bound.')
    snapshot = {'schema': 1, 'author_authority': author_authority(ctx), 'revision': str(rev.pk), 'source_hash': rev.source_hash,
                'files': files, 'manifest': manifest, 'policy_pins': rev.provenance,
                'dependency_layout': 'unchanged_complete_directory', 'destination': destination,
                'slug': slug, 'source_path': f'reports/{slug}', 'audience': _audience(audience),
                'expected_base': destination['observed_remote_head'], 'diff': diff,
                'diff_base': 'unverified_new_target_additions', 'evidence': evidence,
                'publishable': False}
    if rev.source_kind == 'analysis_document':
        snapshot.update(content_kind='analysis', document_format=doc_format, evidence_captures=evidence_captures)
    if audience_bindings:
        snapshot['audience_grant_bindings'] = audience_bindings
    if verification is not None:
        from .remote_verification import resolve
        binding = resolve(verification, source=current, revision=rev, selected_paths=selected_paths, slug=slug, **ctx)
        snapshot.update(schema=2, destination=binding['destination'],
                        expected_base=binding['proof']['base'],
                        diff_base='verified_absent_target_additions_v1', remote_verification=binding)
        evidence['remote_base'] = 'verified_absent_target_v1'
    if document_output is not None:
        if rev.source_kind != 'analysis_document' or verification is None:
            raise work.WorkError('Analysis publication requires repository verification and document preview evidence.')
        from .output_evidence import resolve_document
        output = resolve_document(rev, doc_binding, renderer, ctx,
            identifier=document_output['output'], preparation=preparation, check_content=False)
        if output != document_output:
            raise work.WorkError('Validated analysis preview changed during review preparation.')
        snapshot.update(schema=5, native_output=output)
    elif native_output is not None:
        from .output_evidence import resolve
        output = resolve(row, candidate_revision, evidence['binding'], renderer, ctx,
            identifier=native_output['output'], preparation=preparation, check_content=False)
        if output != native_output:
            raise work.WorkError('Validated native output changed during review preparation.')
        snapshot.update(schema=3, native_output=output)
    if replacement is not None:
        if verification is not None or native_output is None:
            raise work.WorkError('Replacement requires fresh native output and separate repository source evidence.')
        from .native_source import resolve as resolve_source
        imported, bound = resolve_source(replacement, **ctx)
        if (imported.work_id != current.pk or bound['proof']['source_hash'] != rev.source_hash
                or evidence.get('build') != 'native_preview_source_only'
                or evidence.get('extra_inputs') != 0 or evidence.get('layout') != 'preserved_report_directory_v1'):
            raise work.WorkError('Edited or snapshot-assisted replacement needs source repair and a fresh repository review.')
        from .native_source import target as replacement_target
        report, _, _, _ = replacement_target(imported.request['report'], ctx)
        if audience['audience'] != report.audience:
            raise work.WorkError('Replacement audience changed.')
        snapshot.update(schema=4, replacement=bound, destination=bound['request']['destination'],
            expected_base=bound['proof']['commit'], diff='', diff_base='unchanged_repository_source_v1')
        evidence['remote_base'] = 'verified_existing_native_source_v1'
    digest = work.digest(snapshot)
    now = timezone.now()
    old = SourceReview.objects.filter(work=current, digest=digest).first()
    if old:
        if old.expires_at <= now:
            old.delete()
        else:
            return old
    size = len(json.dumps(snapshot, ensure_ascii=False).encode())
    if size > MAX_BYTES:
        raise work.WorkError('The encrypted review exceeds its byte bound.')
    SourceReview.objects.filter(work__session=ctx['session'], expires_at__lte=now).delete()
    for rows, count_limit, byte_limit in (
        (SourceReview.objects.filter(work__session=ctx['session']), MAX_REVIEWS, MAX_REVIEWS * MAX_BYTES),
        (SourceReview.objects.filter(work__org_id=ctx['studio'].org_id, expires_at__gt=now), MAX_ORG_REVIEWS, MAX_ORG_REVIEWS * MAX_BYTES),
    ):
        stats = rows.aggregate(count=Count('pk'), size=Sum('byte_count'))
        if stats['count'] >= count_limit or (stats['size'] or 0) + size > byte_limit:
            raise work.WorkLimitReached('Private review storage is full.')
    row = SourceReview.objects.create(work=current, revision=rev, digest=digest,
            content=snapshot, byte_count=size, expires_at=timezone.now() + LIFETIME)
    work._audit(current, 'source_review_created', review_id=str(row.pk), digest=digest)
    return row


def _row(identifier, ctx):
    try:
        return SourceReview.objects.defer('content').get(pk=getattr(identifier, 'pk', identifier),
            work__session=ctx['session'], work__studio=ctx['studio'], work__user=ctx['actor'])
    except (SourceReview.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(work.DENIED) from None


def read_review(identifier, *, renderer=..., **kwargs):
    ctx = _context(kwargs)
    row = _row(identifier, ctx)
    if row.expires_at <= timezone.now():
        raise work.WorkError('This private review expired.')
    work.read_revision(row.work_id, row.revision_id, **ctx)
    snapshot = row.content
    if work.digest(snapshot) != row.digest:
        raise work.WorkError('Private review integrity check failed.')
    repo = StudioRepo.objects.filter(studio=ctx['studio']).first()
    if (snapshot.get('schema') in (2, 3, 5) and 'remote_verification' in snapshot) or snapshot.get('schema') == 4:
        from .remote_verification import stable_repository
        current = stable_repository(repo) if repo else None
    else:
        current = repository_snapshot(repo) if repo else None
    stale = []
    from . import publication_access
    try:
        publication_access.validate(snapshot['audience'], snapshot.get('audience_grant_bindings', []), ctx,
            lock=connection.in_atomic_block)
    except (PermissionDenied, work.WorkError):
        stale.append('audience_grants_changed')
    if snapshot.get('author_authority') != author_authority(ctx):
        stale.append('author_authority_changed')
    if current != snapshot['destination']:
        stale.append('destination_or_observed_head_changed')
    if snapshot.get('schema') in (2, 3, 5) and 'remote_verification' in snapshot:
        from .remote_verification import resolve
        try:
            bound = snapshot['remote_verification']
            fresh = resolve(bound['id'], source=row.work_id, revision=row.revision_id,
                selected_paths=[f['path'] for f in snapshot['files']], slug=snapshot['slug'], **ctx)
            if fresh != bound or snapshot['expected_base'] != fresh['proof']['base']:
                stale.append('remote_verification_changed')
        except (PermissionDenied, ValueError, KeyError):
            stale.append('remote_verification_unavailable')
    if snapshot.get('schema') == 4:
        try:
            from .native_source import resolve as resolve_source
            imported, bound = resolve_source(snapshot['replacement']['import'], **ctx)
            if (bound != snapshot['replacement'] or imported.work_id != row.work_id
                    or bound['proof']['source_hash'] != snapshot['source_hash']):
                stale.append('replacement_source_changed')
        except (PermissionDenied, ValueError, KeyError):
            stale.append('replacement_source_unavailable')
    if snapshot.get('schema') in (3, 4):
        from .output_evidence import renderer_identity, resolve
        if renderer is ...:
            renderer = renderer_identity()
        try:
            bound_output = snapshot['native_output']
            if resolve(bound_output['candidate'], row.revision_id, bound_output['binding'], renderer, ctx,
                       identifier=bound_output['output'], check_content=not connection.in_atomic_block) != bound_output:
                stale.append('native_output_changed')
        except (PermissionDenied, ValueError, KeyError):
            stale.append('native_output_unavailable')
    if snapshot.get('schema') == 5:
        from .output_evidence import renderer_identity, resolve_document
        if renderer is ...:
            renderer = renderer_identity()
        try:
            if not captures_match(row.revision, snapshot['files'], snapshot, ctx):
                stale.append('capture_evidence_changed')
        except (PermissionDenied, work.WorkError, ValueError, KeyError):
            stale.append('capture_evidence_unavailable')
        try:
            bound_output = snapshot['native_output']
            if resolve_document(row.revision_id, bound_output['binding'], renderer, ctx,
                                identifier=bound_output['output'], check_content=not connection.in_atomic_block) != bound_output:
                stale.append('native_output_changed')
        except (PermissionDenied, work.WorkError, ValueError, KeyError):
            stale.append('native_output_unavailable')
    candidate = snapshot['evidence'].get('candidate')
    if candidate:
        from .candidate_access import read_candidate
        try:
            candidate_row, candidate_revision, _, binding, _ = read_candidate(candidate, **ctx, max_bytes=16 * 1024 * 1024, kind='report')
            if snapshot['evidence'].get('layout') == 'preserved_report_directory_v1':
                from .build_evidence import candidate_evidence
                verified = candidate_evidence(candidate_row, candidate_revision, ctx)
                if not verified or any(snapshot['evidence'].get(k) != v for k, v in verified.items()):
                    stale.append('candidate_evidence_changed')
            if binding != snapshot['evidence']['binding']:
                stale.append('candidate_evidence_changed')
        except PermissionDenied:
            stale.append('candidate_evidence_unavailable')
    if work.WorkRevision.objects.filter(work_id=row.work_id, number__gt=row.revision.number).exists():
        stale.append('work_revision_changed')
    consent = SourceDisclosureConfirmation.objects.filter(review=row).first()
    confirmed = not stale and consent is not None and consent.binding == disclosure_binding(row, snapshot, ctx)
    return {'id': str(row.pk), 'digest': row.digest, 'snapshot': snapshot,
            'confirmed': confirmed, 'confirmed_at': consent.confirmed_at.isoformat() if confirmed else None,
            'status': 'stale' if stale else 'unverified', 'reasons': stale,
            'remote_base_verified': snapshot.get('schema') in (2, 3, 5) and 'remote_verification' in snapshot and not stale,
            'native_output_validated': snapshot.get('schema') in (3, 4, 5) and not stale,
            'publishable': False, 'expires_at': row.expires_at.isoformat()}


def list_reviews(*, page=1, **kwargs):
    ctx = _context(kwargs)
    rows = SourceReview.objects.filter(work__session=ctx['session'], work__studio=ctx['studio'],
            work__user=ctx['actor']).order_by('-created_at', '-pk').values(
                'id', 'digest', 'created_at', 'expires_at', 'byte_count', 'revision__provenance')
    return work._metadata_page(rows, page, ctx['studio'], ctx['actor'], ctx['session'], ('revision__provenance',))


@transaction.atomic
def cancel_review(identifier, **kwargs):
    # Erasure remains available after inherited source revocation.
    _lock_scope()
    studio, actor, session = work.context(**kwargs)
    ctx = dict(studio=studio, actor=actor, session=session)
    row = _row(identifier, ctx)
    from . import remote_verification
    from .review_preparation import _transition
    from .review_preparation_models import ReviewPreparation
    for operation in ReviewPreparation.objects.filter(review=row):
        remote_verification.cancel(operation.verification_id, **ctx)
        _transition(operation, 'cancelled')
    audit_system('assistant.work_changed', org=ctx['studio'].org, event='source_review_erased', review_id=str(row.pk))
    row.delete()


@transaction.atomic
def purge_expired(*, limit=100):
    _lock_scope()
    ids = list(SourceReview.objects.filter(expires_at__lte=timezone.now()).order_by('expires_at').values_list('pk', flat=True)[:max(1, min(int(limit), 100))])
    for identifier in ids:
        audit_system('assistant.work_changed', event='source_review_expired', review_id=str(identifier))
    SourceReview.objects.filter(pk__in=ids).delete()
    return len(ids)


def disclosure_binding(row, snapshot, ctx):
    return work.digest({'review': str(row.pk), 'digest': row.digest,
        'actor': ctx['actor'].pk, 'chat': ctx['session'].pk, 'studio': ctx['studio'].pk,
        'revision': snapshot['revision'], 'policy': snapshot['policy_pins'],
        'authority': author_authority(ctx),
        'destination': snapshot['destination']})


def confirm_disclosure(identifier, *, displayed_digest, **kwargs):
    from .output_evidence import renderer_identity
    renderer = renderer_identity()
    checked = read_review(identifier, renderer=renderer, **kwargs)
    if checked['status'] == 'stale' or checked['digest'] != displayed_digest:
        raise work.WorkError('This review changed or is stale; review the current exact files.')
    return _confirm_disclosure(identifier, displayed_digest=displayed_digest, renderer=renderer, **kwargs)


@transaction.atomic
def _confirm_disclosure(identifier, *, displayed_digest, renderer, **kwargs):
    """Internal trusted browser adapter only; never register as an agent tool.

    The adapter verifies server-issued exact-summary and file-view bindings.
    All durable authority is resolved again here under the private mutation lock.
    """
    _lock_scope()
    ctx = _context(kwargs)
    result = read_review(identifier, renderer=renderer, **ctx)
    if result['status'] == 'stale' or result['digest'] != displayed_digest:
        raise work.WorkError('This review changed or is stale; review the current exact files.')
    row = _row(identifier, ctx)
    binding = disclosure_binding(row, result['snapshot'], ctx)
    consent, created = SourceDisclosureConfirmation.objects.get_or_create(review=row,
        defaults={'binding': binding})
    if consent.binding != binding:
        raise work.WorkError('This confirmation does not match the exact review.')
    if created:
        acknowledgement = audit_system('assistant.work_changed', org=ctx['studio'].org,
            event='source_disclosure_confirmed', work_id=str(row.work_id),
            conversation_id=ctx['session'].pk, user_id=ctx['actor'].pk,
            review_id=str(row.pk), digest=row.digest, binding=binding)
        if acknowledgement is None:
            raise work.WorkError('Confirmation could not be recorded. No consent was saved.')
    return read_review(identifier, renderer=renderer, **ctx)


def create_replacement_review(source_import, *, candidate, **kwargs):
    """Trusted preparation interface; fresh renderer validation precedes locks.

    Browser adapters use the ordinary exact-file view/confirmation bindings.
    This review never supplies add-only publication authority.
    """
    from .native_source import resolve as resolve_source, target
    from .output_evidence import for_candidate, renderer_identity
    ctx = _context(kwargs)
    imported, bound = resolve_source(source_import, **ctx)
    report, _, _, _ = target(bound['request']['report'], ctx)
    revision = work.WorkRevision.objects.filter(work_id=imported.work_id).latest('number')
    payload = work.read_revision(imported.work_id, revision, **ctx)
    renderer = renderer_identity()
    output = for_candidate(candidate, renderer, ctx)
    return _create_review(imported.work_id, revision, selected_paths=[f['path'] for f in payload['files']],
        slug=report.slug, audience={'audience': report.audience, 'grants': []}, candidate=candidate,
        renderer=renderer, native_output=output, replacement=source_import, **ctx)
