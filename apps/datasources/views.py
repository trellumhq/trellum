"""Data source API (legacy shapes for portal.js) + management UI."""
from __future__ import annotations

import os
import uuid
from copy import copy
from dataclasses import replace
from functools import wraps
from urllib.parse import quote, urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.views.decorators.debug import sensitive_post_parameters
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.db.models.functions import Collate
from django.http import FileResponse, Http404, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.utils import timezone
from django.utils.timesince import timesince
from django.views.decorators.http import require_POST

from apps.core import health, roles
from apps.core import instance as instance_config
from apps.core.audit import audit
from apps.core.form_responses import is_settings_request, settings_error, settings_success
from apps.core.permissions import require_org_role, require_studio_role
from apps.core.report_access import require_full_studio_visibility
from apps.datasources.forms import (
    DataSourceForm, beta_credentials, confirm_beta_resource, validate_beta_credentials, validate_firebase_credentials,
)
from apps.datasources.materialize import (
    file_mutation_problem,
    resolve_path,
    stored_file,
    upload_rel_path,
)
from apps.datasources.models import (
    SCALAR_TYPES,
    CREDENTIAL_KEYS,
    INLINE_TYPES,
    SSH_FIELDS,
    TYPE_FIELDS,
    BETA_CONFIG_KEYS,
    BETA_SECRET_KEYS,
    BETA_SECRET_FIELDS,
    BETA_TYPES,
    beta_resource,
    DataSource,
    RepoDataSource,
    credential_binding_for,
    credential_binding_mismatch,
    has_http_api_credentials,
    sources_for_studio,
)
from apps.datasources.status import (
    SourceState,
    binding_state,
    effective_fields,
    _state,
)
from apps.datasources import catalog
from apps.datasources.catalog import effective_bindings, states_for
from apps.datasources.connectors import available_for, recommended_for, source_icon
from apps.datasources.testing import STALE_CHECK, check_binding, check_draft, check_revision, draft_revision, fmt_size, run_state_check
from apps.datasources.uploads import UploadChange, UploadRecoveryError, file_scope_lock
from apps.orgs import quotas
from apps.orgs.views import paginate


def _resolve_source(studio, name: str) -> DataSource | None:
    """The source a report build would actually use for this name
    (studio shadows org — same rule as the materializer)."""
    for ds in sources_for_studio(studio):
        if ds.name == name:
            return ds
    return None


def _upload_target(studio, name: str) -> DataSource | None:
    """The studio row an upload for ``name`` lands on. A declared upload
    source has nothing to bind until its first file arrives, so the row is
    created here rather than asking for a form first."""
    ds = _resolve_source(studio, name)
    if ds is not None:
        return ds
    declaration = RepoDataSource.objects.filter(studio=studio, name=name, present=True).first()
    if declaration is None or not (declaration.config or {}).get("upload"):
        return None
    return DataSource.objects.create(
        studio=studio, name=name, type=declaration.type, config={"upload": True, **({"mode": declaration.config["mode"]} if "mode" in declaration.config else {})}
    )


#: Source states the legacy ``configured`` status stands for.
_CONFIGURED = (SourceState.CONNECTED, SourceState.NOT_IN_REPO, SourceState.CHECKING)


def _source_info(ds: DataSource, state: SourceState) -> dict:
    """The legacy _handle_datasources_list entry shape (+scope), with
    ``status``/``status_detail`` read off the source's state."""
    info = {
        "name": ds.name,
        "type": state.type or ds.type,
        "description": ds.description,
        "upload": bool((ds.config or {}).get("upload")),
        "used_by": len(state.used_by),
        "scope": ds.scope,
    }
    # File-ish sources report on their FILE, at either scope — an org source's
    # bytes live in the organization's share rather than a studio project.
    if state.type in INLINE_TYPES:
        full = stored_file(ds)
        info["filename"] = full.name if full is not None else ""
        if full and full.is_file():
            stat = os.stat(full)
            info["status"] = "available"
            info["file_size"] = stat.st_size
            info["last_modified"] = stat.st_mtime
            info["status_detail"] = fmt_size(stat.st_size)
        else:
            info["status"] = "missing"
            info["status_detail"] = state.detail
    else:
        configured = state.state in _CONFIGURED and not state.missing
        info["status"] = "configured" if configured else "not_configured"
        info["status_detail"] = state.detail
    return info


@require_studio_role(roles.VIEWER)
@require_full_studio_visibility
def api_list(request, org_slug, studio_slug):  # noqa: ARG001
    """The studio's effective sources, by name.

    Without ``?page=`` or ``?limit=`` this returns every source, as it did
    before paging existed, so API-key scripts that read the whole list keep
    working. With either, it returns one page (default 50, ``?limit=`` 1 to
    200); ``total``/``has_next`` say whether to ask again. A page past the end
    is an empty page, and a value that is not a whole number in range is a 400,
    as for ``api/registry``."""
    bindings = effective_bindings(request.studio).annotate(n=Collate("name", "C")).order_by("n")
    if "page" not in request.GET and "limit" not in request.GET:
        items = list(bindings)
        states = states_for(request.studio, [ds.name for ds in items])
        return JsonResponse({
            "sources": [_source_info(ds, states[ds.name]) for ds in items],
            "total": len(items), "page": 1, "has_next": False,
        })
    try:
        page = _whole_number(request.GET.get("page"), 1, 1, API_MAX_PAGE, "page")
        limit = _whole_number(request.GET.get("limit"), 50, 1, API_MAX_LIMIT, "limit")
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    total = bindings.count()
    offset = (page - 1) * limit
    items = list(bindings[offset:offset + limit]) if offset < total else []
    states = states_for(request.studio, [ds.name for ds in items])
    return JsonResponse({
        "sources": [_source_info(ds, states[ds.name]) for ds in items],
        "total": total, "page": page, "has_next": offset + len(items) < total,
    })


#: Bounds of ``api/datasources?page=&limit=``: the same page ceiling as the registry.
API_MAX_PAGE = 1_000_000
API_MAX_LIMIT = 200


def _whole_number(raw, default: int, low: int, high: int, name: str) -> int:
    """A query-string whole number in ``low..high`` (``default`` when blank)."""
    if raw is None or raw == "":
        return default
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 10) or not low <= int(raw) <= high:
        raise ValueError(f"Invalid {name}: use a whole number from {low} to {high}.")
    return int(raw)


def _file_settings_lock(view):
    """Keep path edits, deletion, uploads and repository sync mutually exclusive."""
    @wraps(view)
    @sensitive_post_parameters()
    def guarded(request, *args, **kwargs):
        if request.method != "POST":
            return view(request, *args, **kwargs)
        with file_scope_lock(studio=getattr(request, "studio", None), org=request.org) as acquired:
            if not acquired:
                message = "Data source files are being updated. This change was not saved."
                if is_settings_request(request) or request.path.endswith("/upload"):
                    return settings_error(request, message, errors={"__all__": [message]}, status=409)
                messages.error(request, message)
                return redirect(request.path)
            studio = getattr(request, "studio", None)
            if studio is not None and (request.POST.get("org_level") or request.POST.get("scope") == "org"):
                from apps.core.request_access import request_org_access
                if not request_org_access(request, request.org).is_org_admin:
                    raise PermissionDenied("Only organization admins may change shared sources.")
                if request.POST.get("scope") == "org" and not request.POST.get("org_level"):
                    raise PermissionDenied("Shared sources are managed in Organization settings.")
            try:
                if view.__name__ in {"api_upload", "api_org_upload"}:
                    return view(request, *args, **kwargs)
                from apps.datasources.source_mutations import source_binding_mutation
                name = kwargs.get("name") or request.POST.get("name") or ""
                names = [name]
                if request.POST.get("id"):
                    owned = DataSource.objects.filter(pk=request.POST["id"]).filter(
                        Q(org=request.org) | Q(studio=studio) if studio else Q(org=request.org)
                    ).values_list("name", flat=True).first()
                    if owned:
                        names.append(owned)
                with source_binding_mutation(org_id=request.org.pk, name=name, names=names):
                    _fresh_source_admin(request, studio)
                    return view(request, *args, **kwargs)
            except ValidationError as exc:
                from apps.datasources.source_mutations import SourceBindingConflict
                return settings_error(request, " ".join(exc.messages), status=409 if isinstance(exc, SourceBindingConflict) else 400)
    return guarded


def _store_upload(request, ds: DataSource, name: str) -> JsonResponse:
    # Serialize replacements and clears so another request cannot leave an
    # unreferenced file or restore a path removed by a concurrent upload.
    try:
        # The file guard surrounds the commit too: a failed save, audit or
        # commit must restore the bytes as well as roll back the database.
        with UploadChange() as change:
            with transaction.atomic(durable=True):
                from apps.datasources.source_mutations import source_binding_mutation
                with source_binding_mutation(org_id=request.org.pk, name=name):
                    ds = DataSource.objects.select_for_update().get(pk=ds.pk)
                    return _store_upload_locked(request, ds, name, change)
    except ValidationError as exc:
        from apps.datasources.source_mutations import SourceBindingConflict
        return settings_error(request, " ".join(exc.messages), status=409 if isinstance(exc, SourceBindingConflict) else 400)
    except UploadRecoveryError:
        message = "The file change could not be confirmed. The previous contents need administrator recovery."
        return settings_error(request, message, errors={"__all__": [message]}, status=500)
    except FileExistsError:
        return settings_error(request, "Another file already uses that destination. The current file was kept.", status=409)
    except OSError:
        return settings_error(request, "The file could not be changed. The current file was kept.", status=500)


def _store_upload_locked(request, ds: DataSource, name: str, change: UploadChange) -> JsonResponse:
    """Write one uploaded file for ``ds``. Shared by the studio and org routes.

    Three things this does that the bare chunk-loop it replaces did not:
    refuse what the instance and the org's quota do not allow, keep the stored
    path in step with the uploaded file's extension (the framework dispatches
    on it), and stage through ``.part`` so a failed 200 MB upload leaves the
    previous file intact instead of truncating it.
    """
    _fresh_source_admin(request, getattr(request, "studio", None), minimum=roles.DEVELOPER)
    if not (ds.config or {}).get("upload"):
        return JsonResponse(
            {"ok": False, "error": f"Data source '{name}' does not allow uploads"}, status=403
        )
    current = stored_file(ds)
    problem = file_mutation_problem(ds, current)
    if problem:
        return settings_error(request, problem, errors={"__all__": [problem]}, status=409)
    if request.POST.get("action") == "remove":
        _fresh_source_admin(request, getattr(request, "studio", None), minimum=roles.DEVELOPER)
        change.remove(current)
        ds.config = {**(ds.config or {}), "path": ""}
        ds.last_check_at = ds.last_check_ok = None
        ds.last_check_error = ""
        ds.save(update_fields=["config", "updated_at", "last_check_at", "last_check_ok", "last_check_error"])
        audit(request, "datasource.remove_file", target=ds, name=name)
        return settings_success(
            request, "File removed. Takes effect on the next build.",
            source_id=ds.pk, revision=check_revision(ds), removed=True,
            badge="warn", label="Needs upload", detail="No file uploaded.",
        )
    files = list(request.FILES.values())
    if not files:
        return JsonResponse({"ok": False, "error": "No file found in request"}, status=400)
    upload = files[0]
    if ds.type not in INLINE_TYPES:
        return JsonResponse({"ok": False, "error": "Only file sources accept uploads."}, status=400)
    if ds.type == "file":
        extension = os.path.splitext(upload.name or "")[1].lower()
        config = ds.config or {}
        studio = getattr(request, "studio", None)
        if studio is not None:
            declaration = RepoDataSource.objects.filter(studio=studio, name=ds.name, present=True).first()
            config = effective_fields(declaration, ds)
        mode = config.get("mode", "table")
        allowed = {".txt", ".json", ".yaml", ".yml"} if mode == "text" else {".csv", ".xlsx", ".xls", ".parquet"}
        if extension not in allowed:
            return JsonResponse({"ok": False, "error": "Choose a " + mode + " file: " + ", ".join(sorted(allowed)) + "."}, status=400)
    incoming = int(upload.size or 0)

    cap = instance_config.max_upload_bytes()
    if cap and incoming > cap:
        return JsonResponse(
            {
                "ok": False,
                "error": f"That file is {fmt_size(incoming)}; this portal accepts "
                         f"at most {fmt_size(cap)} per data source.",
            },
            status=413,
        )

    org = ds.owner_org
    replacing = current.stat().st_size if current and current.is_file() else 0
    decision = quotas.check_upload_allowed(org, incoming, replacing_bytes=replacing)
    if not decision.allowed:
        return JsonResponse({"ok": False, "error": decision.reason}, status=413)
    if incoming - replacing > max(0, health.free_bytes() - health.FREE_SPACE_RESERVE_BYTES):
        return JsonResponse(
            {"ok": False, "error": "Not enough free space on the portal's data volume."},
            status=507,
        )

    try:
        rel = upload_rel_path(ds, upload.name or "")
        target = resolve_path(ds, rel)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
    written = 0
    try:
        with open(staged, "wb") as fh:
            for chunk in upload.chunks():
                written += len(chunk)
                # Content-Length is the client's claim; this is the fact.
                if cap and written > cap:
                    raise ValueError(f"upload exceeded {fmt_size(cap)}")
                fh.write(chunk)
    except Exception as exc:  # noqa: BLE001 - the live file must survive this
        staged.unlink(missing_ok=True)
        status = 413 if isinstance(exc, ValueError) else 500
        return JsonResponse({"ok": False, "error": str(exc)}, status=status)

    try:
        change.replace(staged, target, current)
    finally:
        staged.unlink(missing_ok=True)
    _fresh_source_admin(request, getattr(request, "studio", None), minimum=roles.DEVELOPER)
    ds.config = {**(ds.config or {}), "path": rel}
    ds.last_check_at = ds.last_check_ok = None
    ds.last_check_error = ""
    ds.save(update_fields=["config", "updated_at", "last_check_at", "last_check_ok", "last_check_error"])

    size = target.stat().st_size
    audit(request, "datasource.upload", target=ds, name=name, size=size)
    check_binding(ds)
    state = binding_state(ds, getattr(request, "studio", None))
    badge, label = _badge(state)
    return JsonResponse(
        {
            "ok": True,
            "filename": target.name,
            "size": size,
            "size_label": fmt_size(size),
            "uploaded_at": timezone.now().isoformat(),
            "source_id": ds.pk,
            "revision": check_revision(ds),
            "download_url": _file_urls(ds, {"status": "available", "upload": True}, True, studio=getattr(request, "studio", None))["download_url"],
            "badge": badge,
            "label": label,
            "detail": _status_detail(state),
            "message": "File uploaded. Takes effect on the next build.",
        }
    )


def _download(request, ds: DataSource, name: str):
    if ds.type not in INLINE_TYPES:
        return JsonResponse(
            {"ok": False, "error": "Download only supported for file sources"}, status=400
        )
    target = stored_file(ds)
    if target is None:
        raise Http404
    if not target.is_file():
        return JsonResponse({"ok": False, "error": "File not found"}, status=404)
    # Only the actual-bytes-served path is audited -- a 400/404 above never
    # touched the file, so there is nothing to record as downloaded.
    audit(request, "datasource.download", target=ds, name=name)
    return FileResponse(open(target, "rb"), as_attachment=True, filename=target.name)


@require_studio_role(roles.DEVELOPER)
@require_POST
@_file_settings_lock
def api_upload(request, org_slug, studio_slug, name):  # noqa: ARG001
    ds = _upload_target(request.studio, name)
    if ds is None or ds.org_id is not None:
        # An org source's bytes are shared: only an org admin may replace them,
        # through the organization's own route.
        return JsonResponse({"ok": False, "error": f"Unknown data source: {name}"}, status=404)
    return _store_upload(request, ds, name)


@require_studio_role(roles.DEVELOPER)
@require_POST
def api_test(request, org_slug, studio_slug, name):  # noqa: ARG001
    ds = _resolve_source(request.studio, name)
    if ds is None:
        return JsonResponse({"ok": False, "error": f"Unknown data source: {name}"}, status=404)
    return _test_response(request, ds, name, request.studio)


def _test_response(request, ds, name, studio=None):
    revision = check_revision(ds, studio)
    if request.POST.get("revision") and request.POST["revision"] != revision:
        return JsonResponse({"ok": False, "stale": True, "detail": STALE_CHECK, "revision": revision}, status=409)
    ok, detail = check_binding(ds, studio, expected_revision=revision)
    audit(request, "datasource.test", target=ds, name=name, ok=ok)
    stale = getattr(ds, "_check_stale", False)
    state = binding_state(ds, studio)
    badge, label = _badge(state)
    return JsonResponse({"ok": ok, "detail": detail, "stale": stale, "revision": revision,
                         "badge": badge, "label": label}, status=409 if stale else 200)


@require_studio_role(roles.DEVELOPER)
def api_download(request, org_slug, studio_slug, name):  # noqa: ARG001
    """Any source the studio resolves — including the org's shared files,
    which its reports read anyway."""
    ds = _resolve_source(request.studio, name)
    if ds is None:
        return JsonResponse({"ok": False, "error": f"Unknown data source: {name}"}, status=404)
    return _download(request, ds, name)


# ── Management UI ───────────────────────────────────────────────────────────

def _owned_file(ds: DataSource | None):
    """The file the portal owns for this source right now, if any.

    Resolve this BEFORE saving an edit: the returned owner and path are a
    snapshot, while the row they came from is about to change underneath.
    """
    if ds is None or not ds.is_uploaded:
        return None
    path = stored_file(ds)
    return (copy(ds), path) if path is not None and path.is_file() else None


def _discard_orphan(before, ds: DataSource | None) -> None:
    """Delete an uploaded file the source no longer points at.

    Switching a source to a repo path, or deleting it outright, would otherwise
    leave bytes on the data volume that nothing references and that still count
    against the org's storage quota.
    """
    if before is None:
        return
    owner, path = before
    after = _owned_file(ds) if ds is not None else None
    if after is not None and after[1] == path:
        return
    if file_mutation_problem(owner, path, ignore_own_declaration=False):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _file_urls(ds: DataSource, info: dict, can_manage: bool, studio=None, org=None) -> dict:
    """Per-row upload/download endpoints.

    The two halves resolve differently on purpose. WRITING a shared file always
    goes through the ORG route, so replacing it needs an org admin wherever the
    row is rendered. READING it goes through the page's own route: a studio
    developer may download every source their reports already read, without
    being an org admin.
    """
    want_upload = bool(can_manage and info["upload"])
    want_download = info.get("status") == "available"
    if not want_upload and not want_download:
        return {"upload_url": "", "download_url": ""}
    org_slug = org.slug if org is not None else (studio.org.slug if studio is not None else ds.owner_org.slug)
    studio_slug = (
        studio.slug if (studio is not None and ds.studio_id == studio.pk)
        else (ds.studio.slug if ds.studio_id else "")
    )
    write_base = (
        f"/orgs/{org_slug}/settings/datasources/{ds.name}" if ds.org_id
        else f"/s/{org_slug}/{studio_slug}/api/datasources/{ds.name}"
    )
    read_base = (
        f"/s/{org_slug}/{studio.slug}/api/datasources/{ds.name}" if studio is not None
        else write_base
    )
    return {
        "upload_url": f"{write_base}/upload" if want_upload else "",
        "download_url": f"{read_base}/download" if want_download else "",
    }


def _saved_message(ds: DataSource) -> str:
    """Saving an uploaded source is only half the job — say what is left."""
    where = "organization-level" if ds.org_id else "studio-level"
    if ds.is_uploaded and _owned_file(ds) is None and not ds.path_is_git_managed:
        return (
            f"Data source “{ds.name}” saved ({where}). Upload its file from the "
            f"table above — nothing needs to be committed to git."
        )
    return f"Data source “{ds.name}” saved ({where})."


def _editable_source(request, pk) -> DataSource:
    """A source this admin may edit from the studio page: the studio's own,
    or an org-level one when they are also an org admin."""
    ds = get_object_or_404(DataSource, pk=pk)
    if ds.studio_id == request.studio.pk:
        return ds
    if ds.org_id == request.org.pk and request.org_roles.is_org_admin:
        return ds
    raise Http404


#: Status badge per source state: (.ui-badge colour class, label). ``unknown``
#: has no row -- it is listed under "Referenced but not declared".
_BADGES = {
    SourceState.NEEDS_CREDENTIALS: ("fail", "Needs credentials"),
    SourceState.NEEDS_UPLOAD: ("warn", "Needs upload"),
    SourceState.CHECKING: ("info", "Checking…"),
    SourceState.CONNECTED: ("ok", "Connected"),
    SourceState.SAVED: ("ok", "Saved"),
    SourceState.EMPTY: ("", "Empty"),
    SourceState.REFERENCED: ("info", "Referenced"),
    SourceState.FAILING: ("fail", "Failing"),
    SourceState.NOT_IN_REPO: ("", "Not in repository"),
}
NEEDS_STATES = (SourceState.NEEDS_CREDENTIALS, SourceState.NEEDS_UPLOAD)
_TYPE_LABELS = dict(DataSource.TYPES)
_TYPE_LABELS.update(file="Data file", json="JSON")


def _type_label(kind, fields):
    if kind == "file":
        return "Text file" if fields.get("mode") == "text" else "Table file"
    return _TYPE_LABELS.get(kind, kind or "—")


def _badge(st):
    if st.state == SourceState.CONNECTED or st.last_check_at and st.state == SourceState.FAILING:
        return ("ok" if st.last_check_ok else "fail" if st.last_check_ok is False else ""), st.check_label
    return _BADGES.get(st.state, ("", st.state))


def _editor_url(request, name, *, org_page=False):
    base = (f"/orgs/{request.org.slug}" if org_page
            else f"/s/{request.org.slug}/{request.studio.slug}")
    return base + "/settings/datasources/" + quote(name, safe="") + "/edit"


def _status_detail(st: SourceState) -> str:
    """The muted text beside the badge."""
    if st.state == SourceState.NEEDS_CREDENTIALS:
        return st.detail.removeprefix("missing: ")
    if st.state == SourceState.NEEDS_UPLOAD:
        return "upload allowed"
    if st.state == SourceState.FAILING:
        since = f" · since {timesince(st.last_check_at)} ago" if st.last_check_at else ""
        return st.detail[:80] + since
    if st.state == SourceState.NOT_IN_REPO:
        return st.detail if st.missing else "portal-only"
    if st.state == SourceState.CHECKING:
        return ""
    return st.detail


def _credential_keys(type_: str) -> list[str]:
    return [k for k in TYPE_FIELDS.get(type_, []) if k in CREDENTIAL_KEYS]


def credential_fields(decl) -> list[str]:
    """The secrets the Configure form (and the assistant's card) asks for:
    the type's credential keys, the tunnel's only when the declaration
    tunnels."""
    cfg = decl.config or {}
    return [k for k in _credential_keys(decl.type) if cfg.get("ssh_host") or not k.startswith("ssh_")]


def _fresh_source_admin(request, studio=None, *, minimum=roles.ADMIN):
    from django.contrib.auth import get_user_model
    from apps.core.request_access import request_org_access
    from apps.orgs.models import Organization

    actor = get_user_model().objects.filter(pk=request.user.pk, is_active=True).first()
    org = Organization.objects.filter(pk=request.org.pk, is_active=True).first()
    if actor is None or org is None:
        raise PermissionDenied("Source administration is no longer authorized.")
    key = getattr(request, "api_key", None)
    if key is not None:
        from apps.accounts.models import ApiKey
        key = ApiKey.objects.filter(pk=key.pk, org=org, user=actor).first()
        if key is None or not key.is_active or not key.can_write or not org.api_keys_enabled:
            raise PermissionDenied("A current write API key is required.")
        request.api_key = key
    request.user = actor
    request._bi_request_org_access = {}
    access = request_org_access(request, org)
    if (studio is None and not access.is_org_admin) or (studio is not None and not roles.at_least(access.role_for(studio), minimum)):
        raise PermissionDenied("Source administration is no longer authorized.")
    return access


def credential_target(request, decl, *, org_level):
    """Resolve only the requested owner; never turn shared secrets into local ones."""
    if decl.studio_id != request.studio.pk or request.studio.org_id != request.org.pk:
        raise PermissionDenied("Invalid declaration context.")
    access = _fresh_source_admin(request, request.studio)
    if org_level:
        if not access.is_org_admin:
            raise PermissionDenied("Only organization admins may change shared credentials.")
        return DataSource.objects.filter(org=request.org, name=decl.name).first()
    if access.role_for(request.studio) != roles.ADMIN:
        raise PermissionDenied("Studio administration is required.")
    return DataSource.objects.filter(studio=request.studio, name=decl.name).first()


def credential_candidate(request, decl, secrets, *, org_level,
                         new_connection_per_query=None, allow_post=None, allowed_post_paths=None):
    existing = credential_target(request, decl, org_level=org_level)
    ds = copy(existing) if existing else DataSource(
        name=decl.name, org=request.org if org_level else None,
        studio=None if org_level else request.studio,
    )
    if ds.type != decl.type:
        ds.credentials = None
        if ds.type in BETA_TYPES or decl.type in BETA_TYPES:
            ds.config = {}
    ds.type = decl.type
    config = dict(ds.config or {})
    relevant = TYPE_FIELDS.get(decl.type, [])
    if existing is None and not org_level and "new_connection_per_query" in relevant:
        # Preserve the nonsecret lifecycle option, never shared credentials or endpoints.
        shared_config = DataSource.objects.filter(
            org=request.org, name=decl.name, type=decl.type,
        ).values_list("config", flat=True).first() or {}
        if "new_connection_per_query" in shared_config:
            config["new_connection_per_query"] = shared_config["new_connection_per_query"]
    for opt, val in (("new_connection_per_query", new_connection_per_query), ("allow_post", allow_post)):
        if opt in relevant:
            if val is not None:
                config[opt] = val
        else:
            config.pop(opt, None)
    if "allowed_post_paths" in relevant:
        if allowed_post_paths is not None:
            config["allowed_post_paths"] = list(allowed_post_paths)
    else:
        config.pop("allowed_post_paths", None)
    if decl.type in BETA_TYPES:
        supplied = {key: str(secrets.get(key) or "").strip() for key in BETA_SECRET_FIELDS[decl.type]}
        resource = beta_resource(decl.type, config, decl.config)
        confirm_beta_resource(decl.type, resource, config, ds.credentials, supplied)
        stored = beta_credentials(decl.type, ds.credentials or {}, supplied)
        config = {**resource, "credential_binding": resource}
        fields = {**resource, **stored}
    else:
        stored = dict(ds.credentials or {})
        for key in _credential_keys(decl.type):
            value = str(secrets.get(key) or "").strip()
            if value:
                stored[key] = value  # blank = keep current
        fields = {**config, **(decl.config or {}), **stored}
    from apps.datasources.models import missing_required
    missing = [k for k in missing_required(decl.type, stored) if k in CREDENTIAL_KEYS]
    if decl.type == "http_api":
        mode = str(fields.get("auth_mode") or "none").lower()
        required = ["access_token"] if mode in {"bearer", "header", "query_param"} else ["user", "password"] if mode == "basic" else []
        missing.extend(k for k in required if not str(stored.get(k) or "").strip())
        bound = (ds.config or {}).get("credential_binding")
        snap = credential_binding_for(fields)
        if bound and bound != snap and any(not str(secrets.get(k) or "").strip() for k in required):
            raise ValidationError("Supply new credentials for the changed endpoint or authentication mode.")
    if missing:
        raise ValidationError("Supply credentials for this owner: " + ", ".join(sorted(set(missing))) + ".")
    if decl.type == "firebase_analytics":
        validate_firebase_credentials(stored["credentials_json"])
    if decl.type in BETA_TYPES:
        validate_beta_credentials(decl.type, fields)
    if decl.type == "http_api":
        if has_http_api_credentials(stored):
            binding_snap = credential_binding_for({**config, **(decl.config or {}), **stored})
            if binding_snap is not None:
                config["credential_binding"] = binding_snap
        else:
            config.pop("credential_binding", None)
    elif decl.type not in BETA_TYPES:
        config.pop("credential_binding", None)
    ds.config = config
    ds.credentials = stored or None
    return ds


def persist_credentials(request, decl, secrets, *, org_level,
                        new_connection_per_query=None, allow_post=None, allowed_post_paths=None,
                        **audit_meta):
    from apps.datasources.source_mutations import source_binding_mutation

    with source_binding_mutation(org_id=request.org.pk, name=decl.name):
        decl = get_object_or_404(RepoDataSource, pk=decl.pk, studio=request.studio, present=True)
        ds = credential_candidate(request, decl, secrets, org_level=org_level,
                                  new_connection_per_query=new_connection_per_query,
                                  allow_post=allow_post, allowed_post_paths=allowed_post_paths)
        ds.updated_by = request.user
        ds.last_check_at = ds.last_check_ok = None
        ds.last_check_error = ""
        ds.save()
        audit(request, "datasource.update", target=ds, name=ds.name, scope=ds.scope, **audit_meta)
        return ds


def save_credentials(
    request, decl, secrets: dict, *, org_level: bool,
    new_connection_per_query: bool | None = None,
    allow_post: bool | None = None,
    allowed_post_paths: list[str] | None = None,
    **audit_meta,
) -> tuple[bool, str]:
    """Keep the assistant and native form's synchronous save-and-test contract."""
    ds = persist_credentials(
        request, decl, secrets, org_level=org_level,
        new_connection_per_query=new_connection_per_query,
        allow_post=allow_post,
        allowed_post_paths=allowed_post_paths,
        **audit_meta,
    )
    name, studio = decl.name, request.studio
    ds._check_studio = None if ds.org_id else studio
    ds._admit_unblock = True

    ok, detail = run_state_check(binding_state(ds, None if ds.org_id else studio))
    if not ok:
        return False, f"“{name}” saved but the connection test failed: {detail}"
    # Waiting reports are queued by the worker, not on this request.
    return True, f"“{name}” connected."


def _row(request, st: SourceState, *, studio) -> dict:
    """One table row. ``studio`` is None on the organization page, where
    every row is the org's own binding."""
    ds = st.binding
    is_org_admin = request.org_roles.is_org_admin
    can_manage = ds is not None and (studio is None or ds.studio_id == studio.pk)
    badge, label = _badge(st)
    info = _source_info(ds, st) if ds is not None else {"upload": False, "status": ""}
    urls = {"upload_url": "", "download_url": ""}
    if ds is not None:
        urls = _file_urls(ds, info, can_manage, studio=studio, org=request.org)
    elif studio is not None and st.type in INLINE_TYPES and (st.declaration.config or {}).get("upload"):
        # No binding yet: the studio route creates it on the first upload.
        urls["upload_url"] = f"/s/{request.org.slug}/{studio.slug}/api/datasources/{st.name}/upload"
    declared_in = ""
    if st.declaration is not None and not st.declaration.source_file.startswith("data-sources/"):
        declared_in = st.declaration.source_file.removeprefix("reports/")
    manage_url = (
        _editor_url(request, ds.name, org_page=True)
        if ds is not None and ds.scope == "org" and is_org_admin and studio is not None
        else ""
    )
    record_url = (
        manage_url or _editor_url(request, st.name, org_page=studio is None)
        if can_manage or st.declared and bool(_credential_keys(st.type))
        else ""
    )
    return {
        "state": st,
        "scalar": st.type in SCALAR_TYPES,
        "ds": ds,
        "name": st.name,
        # Element-id suffix: the row's pk where a binding exists (the tested JS
        # contract), else the name.
        "key": ds.pk if ds is not None else f"n-{st.name}",
        "icon": source_icon(st.type),
        "beta": st.type in BETA_TYPES,
        "type_label": _type_label(st.type, effective_fields(st.declaration, ds)),
        "badge": badge,
        "label": label,
        "detail": _status_detail(st),
        "description": ds.description if ds is not None else "",
        "declared_in": declared_in,
        "can_manage": can_manage,
        "manage_url": manage_url,
        "record_url": record_url,
        # The configure form applies to declared sources that take credentials.
        "configurable": st.declared and bool(_credential_keys(st.type)),
        "edit_url": _editor_url(request, st.name, org_page=studio is None),
        "file_available": info.get("status") == "available",
        "file_accept": (".txt,.json,.yaml,.yml" if effective_fields(st.declaration, ds).get("mode") == "text"
                        else ".csv,.xlsx,.xls,.parquet") if st.type == "file" else "",
        "filename": info.get("filename", ""),
        "used_by": len(st.used_by),
        **urls,
    }


def _configure(request, name: str):
    """Save the credentials posted for a declared source, at studio level or
    (when asked, by an org admin) at organization level, then test them and
    queue whatever the passing test unblocks."""
    studio = request.studio
    decl = get_object_or_404(RepoDataSource, studio=studio, name=name, present=True)
    if decl.type in SCALAR_TYPES:
        return settings_error(request, "Use the source editor to change scalar values.")
    org_target = bool(request.POST.get("org_level"))
    credential_target(request, decl, org_level=org_target)
    if request.POST.get("action") == "remove_credentials":
        ds = credential_target(request, decl, org_level=org_target)
        if ds is None:
            messages.info(request, "Shared credentials are managed in Organization settings.")
        else:
            audit(request, "datasource.delete", target=ds, name=name, scope=ds.scope)
            ds.delete()
            messages.success(request, f"Credentials for “{name}” removed.")
        return redirect(request.path)

    relevant_fields = TYPE_FIELDS.get(decl.type, [])
    post_toggle = (
        request.POST.get("allow_post") in {"true", "on"}
        if ("allow_post" in request.POST and "allow_post" in relevant_fields)
        else None
    )
    post_paths = None
    if "allowed_post_paths" in request.POST and "allowed_post_paths" in relevant_fields:
        from trellum.data.assistant_http_api import ApiRequestRejected, parse_post_paths, validate_post_paths

        raw_paths = request.POST.get("allowed_post_paths")
        parsed_paths = parse_post_paths(raw_paths)
        if post_toggle or parsed_paths:
            try:
                post_paths = validate_post_paths(raw_paths if post_toggle else parsed_paths)
            except ApiRequestRejected as exc:
                if is_settings_request(request):
                    return settings_error(request, str(exc))
                messages.error(request, str(exc))
                return redirect(request.path)
        else:
            post_paths = []

    if is_settings_request(request):
        ds = persist_credentials(
            request, decl, {k: request.POST.get(k) for k in _credential_keys(decl.type)},
            org_level=bool(request.POST.get("org_level")),
            new_connection_per_query=(
                request.POST.get("new_connection_per_query") in {"true", "on"}
                if (
                    "new_connection_per_query" in request.POST
                    and "new_connection_per_query" in relevant_fields
                ) else None
            ),
            allow_post=post_toggle,
            allowed_post_paths=post_paths,
        )
        return _saved_response(request, ds, request.studio, configured=True)
    ok, text = save_credentials(
        request, decl, {k: request.POST.get(k) for k in _credential_keys(decl.type)},
        org_level=bool(request.POST.get("org_level")),
        new_connection_per_query=(
            request.POST.get("new_connection_per_query") in {"true", "on"}
            if (
                "new_connection_per_query" in request.POST
                and "new_connection_per_query" in relevant_fields
            ) else None
        ),
        allow_post=post_toggle,
        allowed_post_paths=post_paths,
    )
    (messages.success if ok else messages.error)(request, text)
    return redirect(request.path)


def _saved_response(request, ds, studio=None, *, configured=False, redirect_to=None):
    base = (
        f"/orgs/{request.org.slug}/settings/datasources/" if ds.org_id
        else f"/s/{request.org.slug}/{ds.studio.slug}/api/datasources/"
    )
    # An org binding may be shadowed in this studio; test the actual saved row.
    test_studio = None if ds.org_id else studio
    state = binding_state(ds, test_studio)
    info = _source_info(ds, state)
    manage_path = (
        f"/orgs/{request.org.slug}/settings/datasources" if ds.org_id
        else f"/s/{request.org.slug}/{ds.studio.slug}/settings/datasources"
    )
    values = {"id": ds.pk}
    if ds.type == "firebase_analytics":
        values["credentials_json"] = ""
    if ds.type in BETA_TYPES:
        values.update(dict.fromkeys(BETA_SECRET_FIELDS[ds.type], ""))
    if ds.type in SCALAR_TYPES:
        values.update(clear_value=False, secret_reference=(ds.config or {}).get("secret_reference", ""))
        if ds.type == "secret" or (ds.config or {}).get("secret") or (ds.config or {}).get("secret_reference"):
            values["value"] = ""
        else:
            values["value"] = (ds.credentials or {}).get("value", "")
    scalar = ds.type in SCALAR_TYPES
    return settings_success(
        request, "Saved." if scalar else ("Saved. Use Test to verify the connection." if redirect_to else "Saved. Testing connection…"),
        source_id=ds.pk, source_name=ds.name,
        test_url="" if scalar else base + ds.name + "/test", revision=check_revision(ds, test_studio),
        source_type=ds.type, source_beta=ds.type in BETA_TYPES, type_label=_type_label(ds.type, effective_fields(state.declaration, ds)),
        source_icon_url=static(source_icon(ds.type)),
        source_scope=ds.scope, description=ds.description,
        upload_url=base + ds.name + "/upload" if (ds.config or {}).get("upload") else "",
        values=values, redirect_url=redirect_to,
        download_url=_file_urls(ds, info, True, studio=test_studio)["download_url"],
        edit_url=manage_path + f"/{quote(ds.name, safe='')}/edit", delete_url=manage_path,
        declared=state.declared, configured=configured,
        can_edit=not (state.declared and studio is not None and state.type not in SCALAR_TYPES),
        configure_url=(_editor_url(request, ds.name) if configured and ds.studio_id else ""),
        remove_credentials=bool(configured and ds.studio_id),
        badge=_badge(state)[0], label=_badge(state)[1], detail=_status_detail(state),
        editor_revision=(draft_revision(_editor_state(request, ds.name, studio)) if configured else check_revision(ds, test_studio)),
        org_revision=(draft_revision(_editor_state(request, ds.name, studio, org_target=True)) if configured else ""),
    )


def _source_supports_ai(st_type: str, fields: dict) -> bool:
    from apps.assistant.source_models import SQL_SOURCE_TYPES, SUPPORTED_ASSISTANT_TYPES

    if st_type not in SUPPORTED_ASSISTANT_TYPES:
        return False
    if st_type in SQL_SOURCE_TYPES and any(fields.get(k) for k in SSH_FIELDS):
        return False
    return True


def _principal_counts_label(user_count: int, group_count: int) -> str:
    """Format concise human counts for AI source access summary rows."""
    p = "person" if user_count == 1 else "people"
    g = "group" if group_count == 1 else "groups"
    return f"{user_count} {p}, {group_count} {g}"


def _ai_access_summaries(request, rows, *, studio) -> list[dict]:
    """Attach batched AI access status to table rows and return up to 25 pending requests."""
    from apps.assistant.models import OrgSourcePolicy, SourceAccessRequest, SourceReadGrant
    from apps.orgs.models import PermissionGroupMembership

    ds_ids = [r["ds"].pk for r in rows if r["ds"] is not None]
    org_ds_ids = [r["ds"].pk for r in rows if r["ds"] is not None and r["ds"].studio_id is None]

    org_policies = {}
    if org_ds_ids:
        for p in OrgSourcePolicy.objects.filter(org=request.org, datasource_id__in=org_ds_ids).annotate(
            user_count=Count("users", distinct=True),
            group_count=Count("groups", distinct=True),
        ):
            org_policies[p.datasource_id] = p

    studio_grants = {}
    studio_grant_counts = {}
    if ds_ids:
        if studio is not None:
            for g in SourceReadGrant.objects.filter(studio=studio, datasource_id__in=ds_ids).annotate(
                user_count=Count("users", distinct=True),
                group_count=Count("groups", distinct=True),
            ):
                studio_grants[g.datasource_id] = g
        else:
            for ds_id, cnt in (
                SourceReadGrant.objects.filter(datasource_id__in=ds_ids, enabled=True)
                .values_list("datasource_id")
                .annotate(c=Count("pk"))
            ):
                studio_grant_counts[ds_id] = cnt

    pending_counts = {}
    if ds_ids:
        pending_filter = Q(org=request.org) if studio is None else Q(studio=studio)
        pending_counts = dict(
            SourceAccessRequest.objects.filter(pending_filter, datasource_id__in=ds_ids, status=SourceAccessRequest.PENDING)
            .values_list("datasource_id")
            .annotate(c=Count("pk"))
        )

    for r in rows:
        ds = r["ds"]
        fields = effective_fields(r["state"].declaration, ds)
        supported = ds is not None and _source_supports_ai(r["state"].type, fields)
        r["ai_supported"] = supported
        r["ai_pending"] = pending_counts.get(ds.pk, 0) if ds is not None else 0
        r["ai_hidden"] = bool(ds is not None and ds.ai_discoverable is False)
        has_existing_ai = bool(
            ds is not None
            and (
                (studio is None and ds.pk in org_policies)
                or (studio is not None and ds.pk in studio_grants)
                or r["ai_pending"]
            )
        )
        if not supported and not has_existing_ai:
            r.update(ai_badge="", ai_label="—", ai_detail="", ai_url="")
            continue
        if studio is None:
            r["ai_url"] = f"/orgs/{request.org.slug}/settings/assistant/sources?source={ds.pk}"
            p = org_policies.get(ds.pk)
            if p and p.enabled:
                sc = studio_grant_counts.get(ds.pk, 0)
                detail = "Everyone in this organization" if p.all_members else _principal_counts_label(p.user_count, p.group_count)
                if sc:
                    detail += f" · {sc} studio{'s' if sc != 1 else ''}"
                if not supported:
                    r.update(ai_badge="warn", ai_label="Unsupported", ai_detail=detail)
                else:
                    r.update(ai_badge="ok", ai_label="Approved", ai_detail=detail)
            else:
                r.update(ai_badge="", ai_label="Not approved" if supported else "Unsupported", ai_detail="")
        else:
            if ds.studio_id == studio.pk:
                r["ai_url"] = f"/s/{request.org.slug}/{studio.slug}/settings/assistant/sources?source={ds.pk}"
            else:
                r["ai_url"] = f"/s/{request.org.slug}/{studio.slug}/settings/assistant/sources?source={ds.pk}"
            g = studio_grants.get(ds.pk)
            p = org_policies.get(ds.pk) if ds.studio_id is None else None
            if not supported:
                r.update(
                    ai_badge="warn" if (g and g.enabled) else "",
                    ai_label="Unsupported",
                    ai_detail=("Everyone in this studio" if g.all_members else _principal_counts_label(g.user_count, g.group_count)) if (g and g.enabled) else "",
                )
            elif ds.studio_id is None and (p is None or not p.enabled):
                r.update(
                    ai_badge="warn" if (g and g.enabled) else "",
                    ai_label="Org approval required",
                    ai_detail="",
                )
            elif g and g.enabled:
                r.update(
                    ai_badge="ok",
                    ai_label="Enabled",
                    ai_detail=("Everyone in this studio" if g.all_members else _principal_counts_label(g.user_count, g.group_count)),
                )
            else:
                r.update(
                    ai_badge="",
                    ai_label="Not enabled",
                    ai_detail="Authorized by org ceiling" if (p and p.enabled) else "",
                )

    pending_qs = (
        SourceAccessRequest.objects.filter(
            org=request.org,
            datasource__org=request.org,
            datasource__studio__isnull=True,
            status=SourceAccessRequest.PENDING,
        )
        if studio is None
        else SourceAccessRequest.objects.filter(studio=studio, status=SourceAccessRequest.PENDING)
    )
    pending_rows = list(pending_qs.select_related("datasource", "requester", "studio").order_by("created_at")[:25])
    if not pending_rows:
        return []

    req_org_ids = [req.datasource_id for req in pending_rows if req.datasource.studio_id is None]
    req_user_ids = [req.requester_id for req in pending_rows]

    req_policies = {i: org_policies[i] for i in req_org_ids if i in org_policies}
    missing_req_org_ids = [i for i in req_org_ids if i not in req_policies]
    if missing_req_org_ids:
        for p in OrgSourcePolicy.objects.filter(org=request.org, datasource_id__in=missing_req_org_ids).annotate(
            user_count=Count("users", distinct=True),
            group_count=Count("groups", distinct=True),
        ):
            req_policies[p.datasource_id] = p
    missing_studio_ids = [
        req.datasource_id for req in pending_rows
        if studio is not None and req.datasource_id not in studio_grants
    ]
    if missing_studio_ids and studio is not None:
        for g in SourceReadGrant.objects.filter(studio=studio, datasource_id__in=missing_studio_ids).annotate(
            user_count=Count("users", distinct=True),
            group_count=Count("groups", distinct=True),
        ):
            studio_grants[g.datasource_id] = g
    policy_user_pairs = set(
        OrgSourcePolicy.users.through.objects.filter(
            orgsourcepolicy__datasource_id__in=req_org_ids, user_id__in=req_user_ids
        ).values_list("orgsourcepolicy__datasource_id", "user_id")
    ) if req_org_ids else set()
    user_group_map: dict[int, set[int]] = {}
    for uid, gid in PermissionGroupMembership.objects.filter(
        group__org=request.org, user_id__in=req_user_ids
    ).values_list("user_id", "group_id"):
        user_group_map.setdefault(uid, set()).add(gid)
    policy_group_pairs = set(
        OrgSourcePolicy.groups.through.objects.filter(
            orgsourcepolicy__datasource_id__in=req_org_ids
        ).values_list("orgsourcepolicy__datasource_id", "permissiongroup_id")
    ) if req_org_ids else set()

    out = []
    for req in pending_rows:
        ds = req.datasource
        configure_url = (
            f"/orgs/{request.org.slug}/settings/assistant/sources?source={ds.pk}&approve_request={req.pk}"
            if (ds.studio_id is None and request.org_roles.is_org_admin)
            else f"/s/{request.org.slug}/{req.studio.slug}/settings/assistant/sources?source={ds.pk}&approve_request={req.pk}"
        )
        decide_url = (
            f"/orgs/{request.org.slug}/settings/datasources/access-requests/{req.pk}/decide"
            if studio is None
            else f"/s/{request.org.slug}/{studio.slug}/settings/assistant-sources/access-requests/{req.pk}/decide"
        )
        can_quick_approve = False
        blocked_reason = ""
        if studio is None:
            pol = req_policies.get(ds.pk)
            if pol is not None and not pol.enabled and (pol.all_members or pol.user_count or pol.group_count):
                blocked_reason = "Disabled org policy has existing people or groups; review and re-enable below."
                configure_url = f"/orgs/{request.org.slug}/settings/assistant/sources?source={ds.pk}&approve_request={req.pk}"
            else:
                can_quick_approve = True
        else:
            if ds.studio_id is None:
                pol = req_policies.get(ds.pk)
                pol_groups = {gid for d_id, gid in policy_group_pairs if d_id == ds.pk}
                covered = bool(
                    pol is not None
                    and pol.enabled
                    and (pol.all_members or (ds.pk, req.requester_id) in policy_user_pairs or (user_group_map.get(req.requester_id, set()) & pol_groups))
                )
                if covered:
                    can_quick_approve = True
                else:
                    blocked_reason = "Requires Org Admin approval"
                    configure_url = f"/orgs/{request.org.slug}/settings/assistant/sources?source={ds.pk}&approve_request={req.pk}" if request.org_roles.is_org_admin else ""
            else:
                can_quick_approve = True
            if can_quick_approve:
                grant = studio_grants.get(ds.pk)
                if grant is not None and not grant.enabled and (grant.all_members or grant.user_count or grant.group_count):
                    can_quick_approve = False
                    blocked_reason = "Disabled grant has existing people or groups; review and re-enable before approving."
                    configure_url = f"/s/{request.org.slug}/{req.studio.slug}/settings/assistant/sources?source={ds.pk}&approve_request={req.pk}"
        out.append({
            "req": req,
            "decide_url": decide_url,
            "configure_url": configure_url,
            "can_quick_approve": can_quick_approve,
            "blocked_reason": blocked_reason,
        })
    return out


def _added_connector_types(org, studio, available):
    if studio is None:
        return set(DataSource.objects.filter(org=org, type__in=available).order_by().values_list("type", flat=True).distinct())
    declarations = RepoDataSource.objects.filter(studio=studio, present=True)
    bindings = effective_bindings(studio).exclude(Exists(declarations.filter(name=OuterRef("name"))))
    return set(
        bindings.filter(type__in=available).order_by().values_list("type", flat=True).union(
            declarations.filter(type__in=available).order_by().values_list("type", flat=True),
        ).order_by()
    )


def _source_recommendations(org, studio):
    available = available_for(studio is None)
    return recommended_for(available, _added_connector_types(org, studio, available))


@require_studio_role(roles.ADMIN)
@_file_settings_lock
def settings_page(request, org_slug, studio_slug):  # noqa: ARG001
    from apps.studios.models import StudioRepo

    # Org-wide sources are created and edited in Organization settings; this
    # page only creates studio-scoped ones and lists shared ones read-only.
    form_kwargs = dict(allow_secret_reference=request.org_roles.is_org_admin, studio=request.studio, org=request.org, fixed_scope="studio")

    editing = None
    if request.GET.get("edit"):
        editing = _editable_source(request, request.GET["edit"])
        return redirect(_editor_url(request, editing.name, org_page=editing.scope == "org"))
    if request.method == "GET" and request.GET.get("configure"):
        name = request.GET["configure"]
        if RepoDataSource.objects.filter(studio=request.studio, name=name, present=True).exists():
            return redirect(_editor_url(request, name))
        if DataSource.objects.filter(studio=request.studio, name=name).exists():
            return redirect(_editor_url(request, name))
        if (DataSource.objects.filter(org=request.org, name=name).exists()
                and request.org_roles.is_org_admin):
            return redirect(_editor_url(request, name, org_page=True))
        return redirect(request.path + "/new?name=" + quote(name, safe=""))
    if request.method == "POST" and request.POST.get("name") and request.POST.get("action") in (
        "configure", "remove_credentials"
    ):
        return _configure(request, request.POST["name"])
    if request.method == "POST":
        if request.POST.get("action") == "delete":
            ds = _editable_source(request, request.POST.get("id"))
            if ds.scope == "org":
                # Shared sources are read-only here — managed at org level.
                messages.info(request, "Shared sources are managed in Organization settings.")
                return redirect(f"/orgs/{request.org.slug}/settings/datasources")
            owned = _owned_file(ds)
            audit(request, "datasource.delete", target=ds, name=ds.name, scope=ds.scope)
            ds.delete()
            _discard_orphan(owned, None)
            messages.success(request, "Data source deleted.")
            return redirect(request.path)
        instance = None
        if request.POST.get("id"):
            instance = _editable_source(request, request.POST["id"])
            if instance.scope == "org":
                messages.info(request, "Shared sources are managed in Organization settings.")
                return redirect(
                    f"/orgs/{request.org.slug}/settings/datasources?edit={instance.pk}"
                )
        owned = _owned_file(instance)
        form = DataSourceForm(request.POST, instance=instance, **form_kwargs)
        if form.is_valid():
            ds = form.save(user=request.user)
            _discard_orphan(owned, ds)
            audit(request, "datasource.update", target=ds, name=ds.name, scope=ds.scope)
            if is_settings_request(request):
                return _saved_response(
                    request, ds, request.studio,
                    redirect_to=f"/s/{request.org.slug}/{request.studio.slug}/settings/datasources",
                )
            check_binding(ds, request.studio)
            messages.success(request, _saved_message(ds))
            return redirect(request.path)
        if is_settings_request(request):
            return settings_error(request, form=form)
        editing = instance
    else:
        form = DataSourceForm(instance=editing, **form_kwargs)

    has_repo = StudioRepo.objects.filter(studio=request.studio, repo_url__gt="").exists()

    q = (request.GET.get("q") or "").strip()
    page = paginate(request, catalog.studio_names(request.studio, q))
    names = list(page.object_list)
    by_name = catalog.states_for(request.studio, names)
    rows = [_row(request, by_name[n], studio=request.studio) for n in names]
    pending_access_requests = _ai_access_summaries(request, rows, studio=request.studio)
    total = page.paginator.count
    unknown_names = catalog.unknown_names(request.studio)
    unknown_more = len(unknown_names) > catalog.UNKNOWN_PAGE
    unknown_names = unknown_names[:catalog.UNKNOWN_PAGE]
    unknown = list(catalog.states_for(request.studio, unknown_names).values())

    return render(
        request,
        "datasources/settings.html",
        {
            "org": request.org,
            "studio": request.studio,
            "rows": rows,
            "recommended_connectors": _source_recommendations(request.org, request.studio) if not q and page.number == 1 else [],
            "pending_access_requests": pending_access_requests,
            "unknown": unknown,
            "unknown_more": unknown_more,
            "banner": catalog.banner(request.studio),
            "has_repo": has_repo,
            "form": form,
            "editing": editing,
            "type_fields": TYPE_FIELDS,
            "test_url_base": f"/s/{request.org.slug}/{request.studio.slug}/api/datasources/",
            "org_page": False,
            "max_upload_bytes": instance_config.max_upload_bytes(),
            "page": page,
            "q": q,
            "total": total,
        },
    )


@require_org_role(roles.ORG_ADMIN)
@_file_settings_lock
def org_settings_page(request, org_slug):  # noqa: ARG001
    """Organization settings → Data sources: shared connections every studio
    in the org can use (a studio source with the same name shadows them)."""
    form_kwargs = dict(allow_secret_reference=request.org_roles.is_org_admin, studio=None, org=request.org, fixed_scope="org")

    editing = None
    if request.GET.get("edit"):
        editing = get_object_or_404(DataSource, org=request.org, pk=request.GET["edit"])
        return redirect(_editor_url(request, editing.name, org_page=True))
    if request.method == "POST":
        if request.POST.get("action") == "delete":
            ds = get_object_or_404(DataSource, org=request.org, pk=request.POST.get("id"))
            owned = _owned_file(ds)
            audit(request, "datasource.delete", target=ds, name=ds.name, scope="org")
            ds.delete()
            _discard_orphan(owned, None)
            messages.success(request, "Data source deleted.")
            return redirect(request.path)
        instance = None
        if request.POST.get("id"):
            instance = get_object_or_404(DataSource, org=request.org, pk=request.POST["id"])
        owned = _owned_file(instance)
        form = DataSourceForm(request.POST, instance=instance, **form_kwargs)
        if form.is_valid():
            ds = form.save(user=request.user)
            _discard_orphan(owned, ds)
            audit(request, "datasource.update", target=ds, name=ds.name, scope="org")
            if is_settings_request(request):
                return _saved_response(
                    request, ds,
                    redirect_to=f"/orgs/{request.org.slug}/settings/datasources",
                )
            check_binding(ds)
            messages.success(request, _saved_message(ds))
            return redirect(request.path)
        if is_settings_request(request):
            return settings_error(request, form=form)
        editing = instance
    else:
        form = DataSourceForm(instance=editing, **form_kwargs)

    q = (request.GET.get("q") or "").strip()
    page = paginate(request, catalog.org_bindings(request.org, q))
    bindings = list(page.object_list)
    declared = catalog.org_declarations(request.org, [ds.name for ds in bindings])
    rows = []
    for ds in bindings:
        decl, declared_by = declared.get(ds.name, (None, 0))
        row = _row(request, _state(ds.name, decl, ds, []), studio=None)
        row["declared_by"] = declared_by
        rows.append(row)
    pending_access_requests = _ai_access_summaries(request, rows, studio=None)
    total = page.paginator.count

    return render(
        request,
        "datasources/settings.html",
        {
            "org": request.org,
            "studio": None,
            "rows": rows,
            "recommended_connectors": _source_recommendations(request.org, None) if not q and page.number == 1 else [],
            "pending_access_requests": pending_access_requests,
            "form": form,
            "editing": editing,
            "type_fields": TYPE_FIELDS,
            "test_url_base": f"/orgs/{request.org.slug}/settings/datasources/",
            "org_page": True,
            "max_upload_bytes": instance_config.max_upload_bytes(),
            "page": page,
            "q": q,
            "total": total,
        },
    )


def _create_page(request, studio=None):
    org_page = studio is None
    list_url = (
        f"/orgs/{request.org.slug}/settings/datasources" if org_page
        else f"/s/{request.org.slug}/{studio.slug}/settings/datasources"
    )
    create_url = f"{list_url}/new"
    available = available_for(org_page)
    context = {"org": request.org, "studio": studio, "org_page": org_page, "list_url": list_url,
               "create_url": create_url}
    query = request.GET.get("q", "").strip()[:120]
    search_suffix = "&" + urlencode({"q": query}) if query else ""
    context["catalogue_url"] = f"{create_url}?catalog=1{search_suffix}"
    context["custom_url"] = f"{create_url}?custom=1{search_suffix}"
    if any(mode in request.GET for mode in ("catalog", "preview", "custom")):
        if request.method not in ("GET", "HEAD"):
            return HttpResponseNotAllowed(["GET", "HEAD"])
        if "custom" in request.GET:
            return render(request, "datasources/custom_connector.html", {
                **context,
                "http_api_url": f"{create_url}?type=http_api&from=custom{search_suffix}",
                "secret_url": f"{create_url}?type=secret&from=custom{search_suffix}",
            })
        if "preview" in request.GET:
            kind = request.GET["preview"]
            if kind == "firebase":
                kind = "firebase_analytics"
            if kind not in available or (kind not in BETA_TYPES and kind != "firebase_analytics"):
                raise Http404
            return redirect(f"{create_url}?type={kind}{search_suffix}")
        added = _added_connector_types(request.org, studio, available)
        recommended = recommended_for(available, added)
        recommended_kinds = {connector.kind for connector in recommended}
        return render(request, "datasources/connector_catalogue.html", {
            **context,
            "connector_query": query,
            "added_connector_types": added,
            "recommended_connectors": recommended,
            "available_connectors": [connector for kind, connector in available.items()
                                     if kind not in recommended_kinds and kind not in SCALAR_TYPES],
            "value_connectors": [connector for kind, connector in available.items()
                                 if kind not in recommended_kinds and kind in SCALAR_TYPES],
        })
    selected = available.get(request.GET.get("type"))
    if request.method in ("GET", "HEAD") and "type" in request.GET and selected is None:
        raise Http404
    initial = {"name": request.GET.get("name", "")}
    if selected is not None:
        initial["type"] = selected.kind
    form_kwargs = dict(allow_secret_reference=request.org_roles.is_org_admin,
        studio=studio, org=request.org,
        fixed_scope="org" if org_page else "studio",
    )
    form = DataSourceForm(
        request.POST if request.method == "POST" else None,
        initial=initial if request.method != "POST" else None,
        **form_kwargs,
    )
    if request.method == "POST":
        if form.is_valid():
            ds = form.save(user=request.user)
            audit(request, "datasource.create", target=ds, name=ds.name, scope=ds.scope)
            if is_settings_request(request):
                return _saved_response(request, ds, studio, redirect_to=list_url)
            messages.success(request, _saved_message(ds) + ("" if ds.type in SCALAR_TYPES else " Use Test to verify the connection."))
            return redirect(list_url)
        if is_settings_request(request):
            return settings_error(request, form=form)
    _prepare_form_errors(form)
    guidance = {
        kind: {"icon": static(connector.icon),
               "name": connector.name,
               "text": connector.guidance,
               "beta": connector.beta}
        for kind, connector in available.items()
    } if selected else {}
    return render(request, "datasources/create.html", {
        **context, "form": form, "type_fields": TYPE_FIELDS,
        "selected_connector": available.get(form["type"].value()) if selected else None,
        "connector_guidance": guidance,
        "from_custom": request.GET.get("from") == "custom",
        "max_upload_bytes": instance_config.max_upload_bytes(),
    })


@require_studio_role(roles.ADMIN)
@_file_settings_lock
def create_page(request, org_slug, studio_slug):  # noqa: ARG001
    return _create_page(request, request.studio)


@require_org_role(roles.ORG_ADMIN)
@_file_settings_lock
def org_create_page(request, org_slug):  # noqa: ARG001
    return _create_page(request)


def _editor_state(request, name, studio, *, org_target=False):
    if studio is None:
        ds = get_object_or_404(DataSource, org=request.org, name=name)
        return binding_state(ds)
    state = states_for(studio, [name])[name]
    if state is None or state.state == SourceState.UNKNOWN:
        raise Http404
    if org_target:
        shared = DataSource.objects.filter(org=request.org, name=name).first()
        state = replace(state, binding=shared)
    return state


_EDITOR_FIELD_GROUPS = (
    ("Source", ("name", "type", "description", "scope")),
    ("Value", ("value", "secret", "secret_reference", "clear_value")),
    ("Connection", (
        "host", "port", "database", "path", "upload", "mode", "project", "account",
        "warehouse", "schema", "catalog", "http_path", "secure",
        "new_connection_per_query", "tenant_id", "client_id", "site_url",
        "credentials_path", "base_url", "auth_mode", "auth_param", "allow_post",
        "allowed_post_paths", "property_id", "stream_id", *sorted(BETA_CONFIG_KEYS),
    )),
    ("Credentials", (
        "user", "password", "credentials_json", "access_token", "client_secret",
        *sorted(BETA_SECRET_KEYS - {"credentials_json", "access_token"}),
    )),
    ("SSH tunnel", (
        "ssh_host", "ssh_port", "ssh_user", "ssh_private_key", "ssh_password",
        "ssh_host_key",
    )),
)
_WIDE_EDITOR_FIELDS = {
    "value", "description", "path", "credentials_json", "http_path", "site_url",
    "base_url", "allowed_post_paths", "ssh_private_key", "ssh_host_key",
}
_SECRET_EDITOR_FIELDS = {
    *BETA_SECRET_KEYS,
    "password", "client_secret", "credentials_json", "access_token",
    "ssh_password", "ssh_private_key",
}


def _prepare_form_errors(form):
    """Connect rendered field errors and help text to their controls."""
    for field in form:
        if field.is_hidden:
            continue
        described_by = []
        if field.help_text:
            described_by.append(f"{field.auto_id}_help")
        if field.errors:
            described_by.append(f"{field.auto_id}_errors")
            field.field.widget.attrs["aria-invalid"] = "true"
        if described_by:
            field.field.widget.attrs["aria-describedby"] = " ".join(described_by)


def _editor_field_groups(form):
    groups = []
    for title, names in _EDITOR_FIELD_GROUPS:
        fields = [form[name] for name in names if name in form.fields and not form[name].is_hidden]
        if fields:
            groups.append({"title": title, "fields": fields})
    return groups


def _editor(request, name, studio=None, *, ai_access_form_override=None):
    org_page = studio is None
    state = _editor_state(request, name, studio)
    scalar = state.type in SCALAR_TYPES
    credentials_only = studio is not None and state.declared and not scalar and bool(_credential_keys(state.type))
    if studio is not None and not credentials_only and state.binding and state.binding.org_id:
        if not request.org_roles.is_org_admin:
            raise Http404
        return redirect(_editor_url(request, name, org_page=True))
    form_kwargs = dict(
        allow_secret_reference=request.org_roles.is_org_admin,
        instance=(credential_target(request, state.declaration, org_level=bool(request.POST.get("org_level")))
                  if credentials_only else state.binding),
        studio=studio,
        org=request.org,
        fixed_scope="org" if org_page else "studio",
        declared_type=state.type if credentials_only else None,
        declared_config=(state.declaration.config or {}) if (credentials_only and state.declaration) else None,
    )
    scalar_initial = {"name": name, "type": state.type, **{k: v for k, v in (state.declaration.config or {}).items() if k not in {"value", "secret_reference"}}} if scalar and state.declaration else {}
    if scalar and state.declared and (
        state.type == "secret" or scalar_initial.get("secret")
        or (state.binding and (state.binding.type == "secret" or (state.binding.config or {}).get("secret")))
    ):
        # A declaration may strengthen protection, but cannot silently remove
        # the saved binding's classification during an ordinary editor save.
        scalar_initial["secret"] = True
    form = DataSourceForm(
        request.POST if (request.method == "POST" and ai_access_form_override is None) else None,
        initial=scalar_initial,
        **form_kwargs,
    )
    if scalar and state.declared:
        form.initial.update(scalar_initial)
        for key in ("name", "type"):
            form.fields[key].disabled = True
        if state.type == "secret" or scalar_initial.get("secret"):
            form.fields["secret"].disabled = True
            from apps.datasources.forms import SecretTextarea
            form.initial.pop("value", None)
            form.fields["value"].widget = (SecretTextarea(attrs={"rows": 5}) if state.type in {"text", "json"}
                                            else forms.PasswordInput(render_value=False))
    if credentials_only:
        # The declaration owns identity/config; only credentials + operator overrides may change.
        eff = effective_fields(state.declaration, state.binding)
        keys = list(credential_fields(state.declaration))
        if state.type == "http_api":
            eff_mode = str(eff.get("auth_mode") or "none").strip().lower() or "none"
            if eff_mode == "none":
                keys = [k for k in keys if k not in ("access_token", "user", "password")]
            elif eff_mode in ("bearer", "header", "query_param"):
                keys = [k for k in keys if k not in ("user", "password")]
            elif eff_mode == "basic":
                keys = [k for k in keys if k != "access_token"]
        for opt in ("new_connection_per_query", "allow_post", "allowed_post_paths"):
            if opt in TYPE_FIELDS.get(state.type, []):
                keys.append(opt)
        form.fields = {k: form.fields[k] for k in keys if k in form.fields}
        if "new_connection_per_query" in form.fields:
            form.initial["new_connection_per_query"] = eff.get("new_connection_per_query", False)
        if "allow_post" in form.fields:
            form.initial["allow_post"] = eff.get("allow_post", False)
        if "allowed_post_paths" in form.fields:
            raw_paths = eff.get("allowed_post_paths") or []
            form.initial["allowed_post_paths"] = (
                "\n".join(str(p) for p in raw_paths) if isinstance(raw_paths, (list, tuple)) else str(raw_paths)
            )
    if request.method == "POST" and ai_access_form_override is None:
        if request.POST.get("action") not in {"save", "test_draft", "remove_credentials"}:
            return settings_error(request, "Unknown data source action.")
        if request.POST.get("action") == "remove_credentials" and not credentials_only:
            return settings_error(request, "This source has no separate credential binding to remove.")
        if request.POST.get("action") == "remove_credentials" and credentials_only:
            return _configure(request, name)
        if form.is_valid():
            org_target = credentials_only and bool(request.POST.get("org_level"))
            if org_target and not request.org_roles.is_org_admin:
                return settings_error(request, "Only organization admins may change shared credentials.", status=403)
            target_state = _editor_state(request, name, studio, org_target=org_target)
            if credentials_only:
                candidate = credential_candidate(
                    request, state.declaration, form.cleaned_data, org_level=org_target,
                    **{opt: form.cleaned_data.get(opt) for opt in
                       ("new_connection_per_query", "allow_post", "allowed_post_paths") if opt in form.fields},
                )
            else:
                candidate = form.candidate()
            if request.POST.get("action") == "test_draft":
                revision = request.POST.get("revision")
                ok, detail, stale = check_draft(
                    candidate, target_state,
                    lambda: _editor_state(request, name, studio, org_target=org_target),
                    expected_revision=revision,
                )
                return JsonResponse({"ok": ok, "detail": detail, "stale": stale, "revision": revision,
                                     "draft": True}, status=409 if stale else 200)
            if credentials_only:
                ds = persist_credentials(
                    request,
                    state.declaration,
                    form.cleaned_data,
                    org_level=org_target,
                    new_connection_per_query=form.cleaned_data.get("new_connection_per_query"),
                    allow_post=form.cleaned_data.get("allow_post") if "allow_post" in form.fields else None,
                    allowed_post_paths=form.cleaned_data.get("allowed_post_paths") if "allowed_post_paths" in form.fields else None,
                )
            else:
                owned = _owned_file(state.binding)
                ds = form.save(user=request.user)
                _discard_orphan(owned, ds)
                audit(request, "datasource.update", target=ds, name=ds.name, scope=ds.scope)
            if is_settings_request(request):
                return _saved_response(request, ds, studio, configured=credentials_only)
            ok, detail = (True, "") if scalar else check_binding(ds, None if ds.org_id else studio)
            (messages.success if ok else messages.error)(request, _saved_message(ds) + " " + detail)
            return redirect(f"/orgs/{request.org.slug}/settings/datasources" if ds.org_id
                            else f"/s/{request.org.slug}/{studio.slug}/settings/datasources")
        if is_settings_request(request) or request.POST.get("action") == "test_draft":
            return settings_error(request, form=form)
    _prepare_form_errors(form)
    badge, label = _badge(state)
    test_studio = None if state.binding and state.binding.org_id else studio
    test_base = (f"/orgs/{request.org.slug}/settings/datasources" if state.binding and state.binding.org_id
                 else f"/s/{request.org.slug}/{studio.slug}/api/datasources" if studio else "")
    ai_access_form = None
    ai_access_action = ""
    ai_pending_requests = []
    ai_org_ceiling = None
    eff_state_fields = effective_fields(state.declaration, state.binding)
    binding_mismatch = credential_binding_mismatch(state.declaration, state.binding)
    if state.binding is not None:
        from apps.assistant.models import OrgSourcePolicy, SourceAccessRequest, SourceReadGrant
        from apps.assistant.source_grant_forms import OrgSourcePolicyForm, SourceGrantForm

        ai_supported = _source_supports_ai(state.type, eff_state_fields)
        if org_page:
            ai_org_ceiling = OrgSourcePolicy.objects.filter(datasource=state.binding, org=request.org).first()
            pending_qs = SourceAccessRequest.objects.filter(org=request.org, datasource=state.binding, status=SourceAccessRequest.PENDING)
            has_ai_record = ai_supported or ai_org_ceiling is not None or pending_qs.exists()
        elif state.binding.studio_id == studio.pk:
            studio_grant = SourceReadGrant.objects.filter(studio=studio, datasource=state.binding).first()
            pending_qs = SourceAccessRequest.objects.filter(studio=studio, datasource=state.binding, status=SourceAccessRequest.PENDING)
            has_ai_record = ai_supported or studio_grant is not None or pending_qs.exists()
        else:
            studio_grant = None
            pending_qs = SourceAccessRequest.objects.none()
            has_ai_record = False

        if has_ai_record:
            raw_req_id = request.GET.get("approve_request")
            approve_req = None
            if raw_req_id:
                try:
                    req_uuid = uuid.UUID(str(raw_req_id))
                except (ValueError, TypeError):
                    req_uuid = None
                if req_uuid is not None:
                    req_filter = Q(pk=req_uuid, datasource=state.binding, status=SourceAccessRequest.PENDING)
                    req_filter &= Q(org=request.org) if org_page else Q(studio=studio)
                    approve_req = SourceAccessRequest.objects.filter(req_filter).select_related("requester", "studio").first()

            if org_page:
                if ai_access_form_override is not None:
                    ai_access_form = ai_access_form_override
                else:
                    ai_access_form = OrgSourcePolicyForm(
                        org=request.org,
                        datasource=state.binding,
                        policy=ai_org_ceiling,
                        base_url=f"/orgs/{request.org.slug}/settings/datasources/principals",
                        approve_request=approve_req,
                        auto_id="id_ai_%s",
                    )
                _prepare_form_errors(ai_access_form)
                ai_access_action = f"/orgs/{request.org.slug}/settings/datasources/{quote(name, safe='')}/access"
                soc3_blocked = bool(
                    ai_org_ceiling is not None
                    and not ai_org_ceiling.enabled
                    and (ai_org_ceiling.users.exists() or ai_org_ceiling.groups.exists())
                )
                ai_pending_requests = [
                    {
                        "req": req,
                        "decide_url": f"/orgs/{request.org.slug}/settings/datasources/access-requests/{req.pk}/decide",
                        "configure_url": f"?approve_request={req.pk}#ai-access",
                        "can_quick_approve": not soc3_blocked,
                        "blocked_reason": "Disabled org policy has existing people or groups; review and save changes below." if soc3_blocked else "",
                    }
                    for req in pending_qs.select_related("requester", "studio").order_by("created_at")[:25]
                ]
            elif state.binding.studio_id == studio.pk:
                ai_access_form = SourceGrantForm(
                    studio=studio,
                    grant=studio_grant,
                    base_url=f"/s/{request.org.slug}/{studio.slug}/settings/assistant-sources",
                    approve_request=approve_req,
                    initial={"datasource": state.binding.pk},
                    auto_id="id_ai_%s",
                )
                _prepare_form_errors(ai_access_form)
                ai_access_action = f"/s/{request.org.slug}/{studio.slug}/settings/assistant-sources"
                soc3_blocked = bool(
                    studio_grant is not None
                    and not studio_grant.enabled
                    and (studio_grant.users.exists() or studio_grant.groups.exists())
                )
                ai_pending_requests = [
                    {
                        "req": req,
                        "decide_url": f"/s/{request.org.slug}/{studio.slug}/settings/assistant-sources/access-requests/{req.pk}/decide",
                        "configure_url": f"?approve_request={req.pk}#ai-access",
                        "can_quick_approve": not soc3_blocked,
                        "blocked_reason": "Disabled grant has existing people or groups; review and save changes below." if soc3_blocked else "",
                    }
                    for req in pending_qs.select_related("requester", "studio").order_by("created_at")[:25]
                ]
    render_status = 400 if (ai_access_form_override is not None and ai_access_form_override.errors) else 200
    return render(request, "datasources/edit.html", {
        "org": request.org, "studio": studio, "org_page": org_page, "state": state,
        "form": form, "credentials_only": credentials_only, "scalar": scalar, "beta": state.type in BETA_TYPES,
        "field_groups": _editor_field_groups(form),
        "wide_fields": _WIDE_EDITOR_FIELDS,
        "secret_fields": _SECRET_EDITOR_FIELDS,
        "can_org": credentials_only and request.org_roles.is_org_admin,
        "facts": [
            (
                k.replace("_", " ").title(),
                ", ".join(str(x) for x in v) if isinstance(v, (list, tuple)) else v,
            )
            for k, v in eff_state_fields.items()
            if k not in CREDENTIAL_KEYS and k != "credential_binding"
        ],
        "approved_beta_config": (
            beta_resource(state.binding.type, (state.binding.config or {}).get("credential_binding") or {})
            if binding_mismatch and state.binding and state.binding.type in BETA_TYPES else {}
        ),
        "credential_binding_mismatch": binding_mismatch,
        "badge": badge, "label": label, "detail": _status_detail(state),
        "revision": draft_revision(state),
        "saved_revision": check_revision(state.binding, test_studio) if state.binding else "",
        "saved_test_url": test_base + f"/{quote(name, safe='')}/test" if state.binding else "",
        "org_revision": draft_revision(_editor_state(request, name, studio, org_target=True)) if credentials_only else "",
        "list_url": request.path.rsplit("/", 2)[0], "type_fields": TYPE_FIELDS,
        "max_upload_bytes": instance_config.max_upload_bytes(),
        "ai_access_form": ai_access_form,
        "ai_access_action": ai_access_action,
        "ai_pending_requests": ai_pending_requests,
        "ai_org_ceiling": ai_org_ceiling,
    }, status=render_status)


@require_studio_role(roles.ADMIN)
@_file_settings_lock
def editor_page(request, org_slug, studio_slug, name):  # noqa: ARG001
    return _editor(request, name, request.studio)


@require_org_role(roles.ORG_ADMIN)
@_file_settings_lock
def org_editor_page(request, org_slug, name):  # noqa: ARG001
    return _editor(request, name)


@require_org_role(roles.ORG_ADMIN)
@require_POST
def api_org_test(request, org_slug, name):  # noqa: ARG001
    ds = DataSource.objects.filter(org=request.org, name=name).first()
    if ds is None:
        return JsonResponse({"ok": False, "error": f"Unknown data source: {name}"}, status=404)
    return _test_response(request, ds, name)


@require_org_role(roles.ORG_ADMIN)
@require_POST
@_file_settings_lock
def api_org_upload(request, org_slug, name):  # noqa: ARG001
    ds = DataSource.objects.filter(org=request.org, name=name).first()
    if ds is None:
        return JsonResponse({"ok": False, "error": f"Unknown data source: {name}"}, status=404)
    return _store_upload(request, ds, name)


@require_org_role(roles.ORG_ADMIN)
def api_org_download(request, org_slug, name):  # noqa: ARG001
    ds = DataSource.objects.filter(org=request.org, name=name).first()
    if ds is None:
        return JsonResponse({"ok": False, "error": f"Unknown data source: {name}"}, status=404)
    return _download(request, ds, name)
