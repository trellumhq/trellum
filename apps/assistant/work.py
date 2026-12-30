"""Private chat source services; no filesystem, Git, provider or execution IO.

Source query IDs are untrusted selectors. Resolve successful same-chat records
and current policy pins through provenance_for; never accept model policy hashes.
See the integration contract in the assistant customer guide. All content delivery (including mounting) uses
read_revision, so current source evidence is checked again.
"""
from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import PurePosixPath

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Count, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.core.audit import audit_system
from apps.core.request_access import actor_studio_access
from apps.studios.models import Studio
from .models import AssistantSession
from .work_models import PrivateWork, WorkRevision

DENIED = "Private chat work is unavailable."
LOCK_NAMESPACE = 0x574F524B
MAX_FILES, MAX_FILE_BYTES, MAX_BYTES, MAX_PROVENANCE = 128, 512 * 1024, 2 * 1024 * 1024, 64


class WorkError(ValueError):
    pass


def require_repository(studio):
    from apps.studios.repository_readiness import repository_ready

    if not repository_ready(Studio(pk=studio.pk)):
        raise WorkError("Connect and initialize a studio repository before saving or publishing reports or analyses.")


class WorkLimitReached(WorkError):
    pass


class KeptWorkError(WorkError):
    pass


def lock_scope():
    """One short database-only critical section for capacity/content mutation."""
    if connection.vendor != "postgresql" or not connection.in_atomic_block:
        raise WorkError("Private work mutations require a PostgreSQL transaction.")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, 0)", [LOCK_NAMESPACE])


def context(*, studio, actor, session):
    """Fresh authority, independent of provider availability and cached roles.

    Internal session services have no bearer/MCP entry point. HTTP adapters must
    retain _session_only, CSRF and the studio decorator before calling them.
    """
    if not getattr(actor, "is_authenticated", False) or not getattr(session, "pk", None):
        raise PermissionDenied(DENIED)
    user = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    current = Studio.objects.select_related("org").filter(pk=getattr(studio, "pk", None), org__is_active=True).first()
    if user is None or current is None:
        raise PermissionDenied(DENIED)
    from .purposes import private_rows
    conversation = private_rows(AssistantSession.objects.defer("state")).filter(
        pk=session.pk, user=user, org_id=current.org_id, studio=current,
        scope=AssistantSession.SCOPE_FULL, report_id__isnull=True,
    ).first()
    access = actor_studio_access(user, current, org=current.org)
    if conversation is None or not access.role or not access.full:
        raise PermissionDenied(DENIED)
    return current, user, conversation


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def source_kind(files):
    paths = {item['path'] for item in files}
    if 'analysis.py' in paths and all(p.endswith('.py') for p in paths):
        return 'analysis'
    if any(p.split('/')[-1] == 'generator.py' for p in paths):
        return 'report'
    from . import document_source
    if document_source.is_analysis_document_files(files):
        return 'analysis_document'
    return None


def validate_files(files):
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise WorkError("Provide 1–128 UTF-8 source files.")
    normalized, seen, total = [], set(), 0
    for item in files:
        if not isinstance(item, dict) or len(item) != 2 or set(item) != {"path", "content"}:
            raise WorkError("Each file needs a path and text content.")
        path, content = item["path"], item["content"]
        if not isinstance(path, str) or not isinstance(content, str):
            raise WorkError("Each file needs a path and text content.")
        if len(path) > 512 or len(content) > MAX_FILE_BYTES:
            raise WorkError("Source paths or file content exceed their bounds.")
        path = unicodedata.normalize("NFC", path)
        try:
            path_bytes = path.encode("utf-8")
        except UnicodeError:
            raise WorkError("Source paths must be valid UTF-8.") from None
        parts = path.split("/")
        lowered = [p.casefold() for p in parts]
        if (not path or len(path_bytes) > 512 or path.startswith("/")
                or "\\" in path or ":" in path or any(ord(c) < 32 or ord(c) == 127 for c in path)
                or any(p in ("", ".", "..") or p != p.strip() for p in parts)
                or len(parts) > 12 or any(p == ".git" for p in lowered)):
            raise WorkError("Use normalized relative POSIX source paths, at most 12 levels deep.")
        # Dependency manifests (requirements.txt, pyproject.toml, lockfiles,
        # package.json) and ordinary Trellum YAML remain valid source inputs.
        if any(p in {".ssh", ".aws", ".azure", ".kube", ".gnupg", ".netrc", ".npmrc", ".pypirc", ".gitconfig", ".git-credentials", ".pgpass", ".pg_service.conf", ".my.cnf", ".boto", ".envrc", "service-account.json", "application_default_credentials.json", "credentials.ini", "secrets.ini", "keys.json", "credentials", "credentials.json", "credentials.yaml", "credentials.yml", "credentials.toml", "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml", "id_rsa", "id_ed25519", "id_ecdsa", "authorized_keys"}
               or p == ".env" or p.startswith(".env.") or p.endswith((".pem", ".key", ".p12", ".pfx", ".keystore")) for p in lowered):
            raise WorkError("Credential and secret configuration files cannot be stored as source.")
        canonical = str(PurePosixPath(path))
        if canonical in seen:
            raise WorkError("Duplicate normalized source path.")
        if any(canonical.startswith(other + "/") or other.startswith(canonical + "/") for other in seen):
            raise WorkError("A source file cannot also be a directory.")
        seen.add(canonical)
        try:
            encoded = content.encode("utf-8")
        except UnicodeError:
            raise WorkError("Source must be valid UTF-8 text.") from None
        if "\x00" in content or len(encoded) > MAX_FILE_BYTES:
            raise WorkError("Each UTF-8 source file must be at most 512 KiB and contain no NUL.")
        total += len(encoded)
        if total > MAX_BYTES:
            raise WorkError("A source revision must be at most 2 MiB.")
        normalized.append({"path": canonical, "content": content})
    normalized.sort(key=lambda f: f["path"])
    return normalized, total, digest(normalized)


def _work(identifier, current, user, conversation):
    try:
        return PrivateWork.objects.get(pk=getattr(identifier, "pk", identifier), studio=current, user=user, session=conversation, org_id=current.org_id)
    except (PrivateWork.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(DENIED) from None


def _revision(identifier, work, *, content=False):
    rows = WorkRevision.objects.all() if content else WorkRevision.objects.defer("content")
    try:
        return rows.get(pk=getattr(identifier, "pk", identifier), work=work)
    except (WorkRevision.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(DENIED) from None


def provenance_for(query_ids, *, inherited=(), studio, actor, session):
    """Validate succeeded same-chat reads through the existing disclosure gate."""
    from .authoring_access import authorize, merge
    from .source_models import SourceQuery
    import uuid

    if not isinstance(query_ids, (list, tuple)) or len(query_ids) > MAX_PROVENANCE:
        raise WorkError("Too many source provenance records.")
    try:
        ids = {str(uuid.UUID(str(q))) for q in query_ids}
    except (ValueError, TypeError, AttributeError):
        raise PermissionDenied(DENIED) from None
    rows = list(SourceQuery.objects.filter(pk__in=ids, user=actor, studio=studio,
        org_id=studio.org_id, session=session, state=SourceQuery.SUCCEEDED
    ).values("pk", "policy_fingerprint"))
    if len(rows) != len(ids):
        raise PermissionDenied(DENIED)
    pins = merge(inherited, [{"id": str(row["pk"]), "policy": row["policy_fingerprint"]} for row in rows])
    return authorize(pins, studio=studio, actor=actor, session=session)


def _audit(work, event, **metadata):
    # Source edits and Keep are conversation activity even without a new chat
    # message. Do not let an old transcript timestamp expire newly edited work.
    AssistantSession.objects.filter(pk=work.session_id).update(updated_at=timezone.now())
    audit_system("assistant.work_changed", org=work.org, work_id=str(work.pk),
                 conversation_id=work.session_id, user_id=work.user_id, event=event, **metadata)


def _quota(conversation, org_id, added_bytes, *, preview_reservation=None, added_records=1):
    """Require room for the addition and return byte headroom before it."""
    from django.db.models import Value
    from .analysis_models import AnalysisCandidate
    from .document_models import PreparedDocumentPreview, WorkspaceCapture
    from .native_activation_models import PrivatePublicationOutput
    from .preview_models import PreparedPreview, PreviewReservation
    headroom = []
    for rows, prefix, byte_default, row_default in (
        (WorkRevision.objects.filter(work__session=conversation), "CHAT", 16 * MAX_BYTES, 512),
        (WorkRevision.objects.filter(work__org_id=org_id), "ORG", 128 * MAX_BYTES, 8192),
    ):
        stats = rows.aggregate(total=Sum("byte_count"), count=Count("pk"))
        candidates = AnalysisCandidate.objects.filter(**({"run__session": conversation} if prefix == "CHAT" else {"run__org_id": org_id}))
        extra = candidates.aggregate(total=Sum(Coalesce("retained_byte_count", "byte_count")), count=Count("pk"))
        outputs = PreparedPreview.objects.filter(**({'candidate__run__session': conversation} if prefix == 'CHAT' else {'candidate__run__org_id': org_id}))
        prepared = outputs.aggregate(total=Sum(Coalesce('retained_byte_count', 'byte_count')), count=Count('pk'))
        doc_outputs = PreparedDocumentPreview.objects.filter(**({'revision__work__session': conversation} if prefix == 'CHAT' else {'revision__work__org_id': org_id}))
        doc_prepared = doc_outputs.aggregate(total=Sum(Coalesce('retained_byte_count', 'byte_count')), count=Count('pk'))
        captures = WorkspaceCapture.objects.filter(**({'session': conversation} if prefix == 'CHAT' else {'session__org_id': org_id}))
        capture_stats = captures.aggregate(total=Sum(Coalesce('retained_byte_count', 'byte_count')), count=Count('pk'))
        stats = {
            key: (stats[key] or 0) + (extra[key] or 0) + (prepared[key] or 0) + (doc_prepared[key] or 0) + (capture_stats[key] or 0)
            for key in ("total", "count")
        }
        staged = PrivatePublicationOutput.objects.filter(**({'review__work__session': conversation} if prefix == 'CHAT' else {'review__work__org_id': org_id})).aggregate(total=Sum(Coalesce('retained_byte_count', 'byte_count')), count=Count('pk'))
        stats = {key: stats[key] + (staged[key] or 0) for key in ('total', 'count')}
        from .work_models import WorkQueryRecipe
        recipes = WorkQueryRecipe.objects.filter(**({'work__session': conversation} if prefix == 'CHAT' else {'work__org_id': org_id})).aggregate(total=Sum('byte_count'), count=Count('pk'))
        stats = {key: stats[key] + (recipes[key] or 0) for key in ('total', 'count')}
        reservations = PreviewReservation.objects.filter(**({'conversation_id': conversation.pk} if prefix == 'CHAT' else {'organization_id': org_id}))
        if preview_reservation is not None:
            reservations = reservations.exclude(pk=preview_reservation)
        res_stats = reservations.aggregate(
            total=Sum(Coalesce('reserved_bytes', Value(16 * 1024 * 1024))),
            count=Count('pk'),
        )
        stats['total'] += res_stats['total'] or 0
        stats['count'] += res_stats['count'] or 0
        ceiling = max(1, int(getattr(settings, f"TRELLUM_WORK_{prefix}_BYTES", byte_default)))
        count_limit = max(1, int(getattr(settings, f"TRELLUM_WORK_{prefix}_REVISIONS", row_default)))
        remaining = ceiling - stats["total"]
        if added_bytes > remaining or stats["count"] + added_records > count_limit:
            raise WorkLimitReached("Private source storage is full; discard unneeded work.")
        headroom.append(remaining)
    return min(headroom)


def _inherit_session_recipes(target, pins, source_query_ids, *, studio, actor, session, recipe_source=None):
    """Reuse the copied work's recipes, or recover expired inherited recipes from the session."""
    from django.db.models import Q
    from .query_recipes import query_ids
    from .source_models import SourceQuery
    from .work_models import WorkQueryRecipe
    explicit = {str(q) for q in (source_query_ids or ())} if recipe_source is None else set()
    inherited_ids = [qid for qid in query_ids(pins) if qid not in explicit]
    if not inherited_ids:
        return
    already = set(WorkQueryRecipe.objects.filter(
        work=target, original_query_id__in=inherited_ids).values_list('original_query_id', flat=True))
    missing = [qid for qid in inherited_ids if qid not in {str(pk) for pk in already}]
    if not missing:
        return
    candidates = WorkQueryRecipe.objects.filter(work__session=session, work__studio=studio,
                                                work__user=actor, work__org_id=studio.org_id)
    if recipe_source is None:
        expired = SourceQuery.objects.filter(
            pk__in=missing, session=session, user=actor, studio=studio, org_id=studio.org_id,
            state=SourceQuery.SUCCEEDED,
        ).filter(Q(result_expired_at__isnull=False) | Q(sql='')).values('pk')
        candidates = candidates.filter(original_query_id__in=expired)
    else:
        source = _work(recipe_source, studio, actor, session)
        candidates = candidates.filter(work=source, original_query_id__in=missing)
    policies = {p['id']: p['policy'] for p in pins}
    seen, pending, total = set(), [], 0
    for row in candidates.order_by('pk'):
        qid = str(row.original_query_id)
        if qid in seen or row.policy_fingerprint != policies.get(qid) or digest(row.recipe) != row.digest:
            continue
        seen.add(qid)
        total += row.byte_count
        pending.append(WorkQueryRecipe(
            work=target, original_query_id=row.original_query_id,
            policy_fingerprint=row.policy_fingerprint, recipe=row.recipe,
            digest=row.digest, byte_count=row.byte_count,
        ))
    if pending:
        _quota(session, studio.org_id, total, added_records=len(pending))
        WorkQueryRecipe.objects.bulk_create(pending)


@transaction.atomic
def create_work(*, studio, actor, session, files, source_query_ids=None, dependencies=(), captures=(), recipe_source=None):
    lock_scope()
    from .purposes import require_workspace
    require_workspace(session)
    current, user, conversation = context(studio=studio, actor=actor, session=session)
    require_repository(current)
    normalized, size, source_hash = validate_files(files)
    pins = provenance_for(source_query_ids or (), inherited=dependencies, studio=current, actor=user, session=conversation)
    from .query_recipes import selection
    selected = selection(source_query_ids, pins)
    _quota(conversation, current.org_id, size)
    work = PrivateWork.objects.create(studio=current, user=user, session=conversation, org_id=current.org_id)
    revision = WorkRevision.objects.create(work=work, number=1, content=normalized, byte_count=size, file_count=len(normalized), source_hash=source_hash, source_kind=source_kind(normalized), provenance=pins, snapshot_query_ids=selected)
    if captures:
        from .document_models import RevisionCapture
        RevisionCapture.objects.bulk_create([
            RevisionCapture(revision=revision, capture_id=capture_id, stem=stem)
            for capture_id, stem in captures
        ])
    _inherit_session_recipes(work, pins, source_query_ids, studio=current, actor=user, session=conversation, recipe_source=recipe_source)
    from .query_recipes import capture
    capture(work, pins, studio=current, actor=user, session=conversation)
    _audit(work, "created", revision_id=str(revision.pk), byte_count=size, file_count=len(normalized))
    return work, revision


@transaction.atomic
def append_revision(work, *, parent_revision, files, source_query_ids=None, dependencies=(), captures=(), recipe_source=None, studio, actor, session):
    lock_scope()
    from .purposes import require_workspace
    require_workspace(session)
    current, user, conversation = context(studio=studio, actor=actor, session=session)
    require_repository(current)
    fresh = _work(work, current, user, conversation)
    parent = _revision(parent_revision, fresh)
    if WorkRevision.objects.filter(work=fresh, number__gt=parent.number).exists():
        raise WorkError("The work changed; use its latest revision as the parent.")
    normalized, size, source_hash = validate_files(files)
    from .authoring_access import merge
    pins = provenance_for(source_query_ids or (), inherited=merge(parent.provenance, dependencies), studio=current, actor=user, session=conversation)
    from .query_recipes import selection
    selected = selection(source_query_ids, pins)
    _quota(conversation, current.org_id, size)
    revision = WorkRevision.objects.create(work=fresh, parent=parent, number=parent.number + 1, content=normalized, byte_count=size, file_count=len(normalized), source_hash=source_hash, source_kind=source_kind(normalized), provenance=pins, snapshot_query_ids=selected)
    if captures:
        from .document_models import RevisionCapture
        RevisionCapture.objects.bulk_create([
            RevisionCapture(revision=revision, capture_id=capture_id, stem=stem)
            for capture_id, stem in captures
        ])
    _inherit_session_recipes(fresh, pins, source_query_ids, studio=current, actor=user, session=conversation, recipe_source=recipe_source)
    from .query_recipes import capture
    capture(fresh, pins, studio=current, actor=user, session=conversation)
    _audit(fresh, "appended", revision_id=str(revision.pk), byte_count=size, file_count=len(normalized))
    return revision


@transaction.atomic
def keep_revision(work, revision, *, studio, actor, session):
    lock_scope()
    current, user, conversation = context(studio=studio, actor=actor, session=session)
    require_repository(current)
    fresh = _work(work, current, user, conversation)
    revision = _revision(revision, fresh)
    provenance_for((), inherited=revision.provenance, studio=current, actor=user, session=conversation)
    fresh.kept_revision = revision
    # Explicit source-only Keep does not carry an unrelated result pin forward.
    fresh.kept_preview = None
    fresh.kept_document_preview = None
    fresh.save(update_fields=["kept_revision", "kept_preview", "kept_document_preview"])
    _audit(fresh, "kept", revision_id=str(revision.pk))
    return fresh


def list_work(*, studio, actor, session, page=1):
    current, user, conversation = context(studio=studio, actor=actor, session=session)
    from django.db.models import OuterRef, Subquery
    latest = WorkRevision.objects.filter(work_id=OuterRef("pk")).order_by("-number")
    kept = WorkRevision.objects.filter(pk=OuterRef("kept_revision_id"))
    rows = PrivateWork.objects.filter(studio=current, user=user, session=conversation, org_id=current.org_id).annotate(
        _latest_pins=Subquery(latest.values("provenance")[:1]),
        _kept_pins=Subquery(kept.values("provenance")[:1]),
    ).order_by("-created_at", "-pk").values(
        "id", "kept_revision_id", "created_at", "_latest_pins", "_kept_pins")
    return _metadata_page(rows, page, current, user, conversation, ("_latest_pins", "_kept_pins"))


def list_revisions(work, *, studio, actor, session, page=1):
    current, user, conversation = context(studio=studio, actor=actor, session=session)
    fresh = _work(work, current, user, conversation)
    rows = WorkRevision.objects.filter(work=fresh).order_by("-number").values(
        "id", "number", "parent_id", "source_hash", "byte_count", "file_count", "created_at", "provenance",
    )
    return _metadata_page(rows, page, current, user, conversation, ("provenance",))


def _metadata_page(rows, page, studio, actor, session, keys):
    from .authoring_access import MAX_PINS, authorize, merge
    result = Paginator(rows, 25).get_page(str(page) if len(str(page)) <= 10 else "1")
    records = list(result.object_list)
    lineages = [row.pop(key) or [] for row in records for key in keys]
    for lineage in lineages:
        merge(lineage)  # each immutable lineage has its own dependency ceiling
    pins = merge(*lineages, limit=25 * 2 * MAX_PINS)
    authorize(pins, studio=studio, actor=actor, session=session, limit=25 * 2 * MAX_PINS)
    result.object_list = records
    return result


def read_revision(work, revision, *, studio, actor, session):
    current, user, conversation = context(studio=studio, actor=actor, session=session)
    fresh = _work(work, current, user, conversation)
    row = _revision(revision, fresh)
    provenance_for((), inherited=row.provenance, studio=current, actor=user, session=conversation)
    # Load/decrypt only after authority and evidence have passed.
    payload = {"id": str(row.pk), "source_hash": row.source_hash, "files": row.content,
               "byte_count": row.byte_count, "file_count": row.file_count}
    if len(json.dumps(payload, ensure_ascii=True).encode()) > 13 * MAX_BYTES:
        raise WorkError("Source response exceeds the bounded JSON envelope.")
    return payload


@transaction.atomic
def discard_work(work, *, studio, actor, session):
    lock_scope()
    current, user, conversation = context(studio=studio, actor=actor, session=session)
    fresh = _work(work, current, user, conversation)
    # Discard remains available after source revocation; it never discloses data.
    _audit(fresh, "discarded")
    fresh.delete()


@transaction.atomic
def discard_owned_history(session, *, actor):
    """Explicit owned erasure, including after studio/source access revocation.

    The HTTP management adapter checks fresh org membership and a signed review.
    This service discloses no work metadata and preserves cascade fencing.
    """
    lock_scope()
    from apps.core.request_access import _actor_org_facts
    current = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    fresh = AssistantSession.objects.select_related('org').defer('state', 'authoring_context').filter(
        pk=session.pk, user_id=getattr(current, 'pk', None)).first()
    if fresh is None or _actor_org_facts(current, fresh.org)[0] is None:
        raise PermissionDenied(DENIED)
    for work in PrivateWork.objects.filter(session=fresh).iterator(chunk_size=25):
        _audit(work, 'discarded')
        work.delete()
