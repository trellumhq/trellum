"""Admin-only source-read policy settings, org ceilings, bounded choice reads, and request approvals."""
import uuid
from urllib.parse import quote

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from apps.assistant.models import OrgSourcePolicy, SourceAccessRequest, SourceReadGrant
from apps.assistant.source_grant_forms import (
    OrgSourcePolicyForm,
    SourceGrantForm,
    SourceSelectionForm,
    org_principal_choices,
    principal_choices,
    source_choices,
)
from apps.assistant.source_models import MAX_PRINCIPALS, source_wildcard_targets
from apps.core import roles
from apps.core.audit import audit
from apps.core.choice_requests import choice_id, choice_request_params, choice_response, search_page, selected_by_id
from apps.core.form_responses import is_settings_request, settings_error, settings_success
from apps.core.permissions import require_org_role, require_studio_role
from apps.datasources.models import DataSource
from apps.datasources.source_mutations import SourceBindingConflict, source_binding_mutation, validate_effective_binding
from apps.core.request_access import request_org_access
from apps.orgs.models import OrgMembership, PermissionGroup, PermissionGroupMembership
from apps.studios.models import Studio


def _fresh_admin(request, *, studio=None):
    from django.contrib.auth import get_user_model
    from apps.orgs.models import Organization
    actor = get_user_model().objects.filter(pk=request.user.pk, is_active=True).first()
    org = Organization.objects.get(pk=request.org.pk)
    if actor is None or not org.is_active:
        raise PermissionDenied
    request.user = actor
    request._bi_request_org_access = {}
    access = request_org_access(request, org)
    if studio is None:
        permitted = access.is_org_admin
    else:
        current = Studio.objects.get(pk=studio.pk, org=org)
        facts = access.studio_access(current)
        permitted = facts.role == roles.ADMIN and facts.full
    if not permitted:
        raise PermissionDenied


def _parse_approve_request(raw_id, **filters):
    """Parse a UUID request parameter and fetch a matching pending SourceAccessRequest."""
    if not raw_id:
        return None
    try:
        req_uuid = uuid.UUID(str(raw_id))
    except (ValueError, TypeError):
        return None
    return (
        SourceAccessRequest.objects.filter(pk=req_uuid, status=SourceAccessRequest.PENDING, **filters)
        .select_related("datasource", "requester", "studio")
        .first()
    )


def _has_existing_principals(policy_or_grant) -> bool:
    return bool(
        policy_or_grant is not None
        and (policy_or_grant.all_members or policy_or_grant.users.exists() or policy_or_grant.groups.exists())
    )


def _apply_m2m_after_save(obj, users, groups):
    obj.users.set(users)
    obj.groups.set(groups)


def _update_discoverability(ds: DataSource, raw_value: str | None):
    if raw_value in ("true", "false"):
        new_disc = raw_value == "true"
        if ds.ai_discoverable != new_disc:
            ds.ai_discoverable = new_disc
            ds.save(update_fields=["ai_discoverable"])


def _safe_redirect(candidate: str, *, prefix: str, default: str):
    if candidate and candidate.startswith(prefix) and not candidate.startswith("//") and "\n" not in candidate and "\r" not in candidate:
        return candidate
    return default


def _requester_covered_by(user_id: int, users, groups) -> bool:
    user_ids = {getattr(u, "pk", u) for u in users}
    if user_id in user_ids:
        return True
    group_ids = [getattr(g, "pk", g) for g in groups]
    if not group_ids:
        return False
    return PermissionGroupMembership.objects.filter(user_id=user_id, group_id__in=group_ids).exists()


def _requester_covered_by_policy(user_id: int, policy: OrgSourcePolicy) -> bool:
    if policy.all_members:
        return True
    if policy.users.filter(pk=user_id).exists():
        return True
    return PermissionGroupMembership.objects.filter(user_id=user_id, group__org_source_policies=policy).exists()


def _policy_requester_ids(policy, user_ids):
    if policy is None or not policy.enabled:
        return set()
    if policy.all_members:
        return set(user_ids)
    direct = set(policy.users.filter(pk__in=user_ids).values_list("pk", flat=True))
    return direct | set(PermissionGroupMembership.objects.filter(
        user_id__in=user_ids, group__org_source_policies=policy,
    ).values_list("user_id", flat=True))


def _ensure_studio_grant_for_user(studio, ds: DataSource, user, *, request, lock_studio: bool = False) -> SourceReadGrant:
    """Create or update a studio SourceReadGrant so *user* can read *ds* at source level.

    Fails closed (SOC-3) if a disabled grant already holds other principals.
    """
    validate_effective_binding(studio, ds)
    if lock_studio:
        type(studio).objects.select_for_update().get(pk=studio.pk)
    targets = source_wildcard_targets(ds.type)
    grant = SourceReadGrant.objects.select_for_update().filter(studio=studio, datasource=ds).first()
    if grant is None:
        grant = SourceReadGrant(studio=studio, datasource=ds, enabled=True, relations=targets, revision=1)
        grant.save()
        grant.users.add(user)
    else:
        if not grant.enabled and _has_existing_principals(grant):
            raise ValidationError(
                "This studio grant is currently disabled with existing people or groups; "
                "review and re-enable it in AI access settings before approving requests."
            )
        grant.enabled = True
        if not grant.relations:
            grant.relations = targets
        grant.revision += 1
        grant.save()
        covered = grant.all_members or grant.users.filter(pk=user.pk).exists() or PermissionGroupMembership.objects.filter(
            user=user, group__source_read_grants=grant
        ).exists()
        if not covered:
            if grant.users.count() >= MAX_PRINCIPALS:
                raise ValidationError("Studio grant already has 500 direct users.")
            grant.users.add(user)
    audit(
        request,
        "assistant.source_grant.update",
        target=grant,
        revision=grant.revision,
        source_id=grant.datasource_id,
        enabled=grant.enabled,
    )
    return grant


def _principals_json(request, users, groups, params):
    query = str(params.get("q", ""))[:200]
    payload = {"selected": {}, "pagination": {}}
    for key, rows, fields, selected_key in [
        ("members", users, ("name", "email"), "selected_people"),
        ("groups", groups, ("name",), "selected_groups"),
    ]:
        page = search_page(rows, query, fields=fields)
        raw = str(params.get(selected_key, ""))
        ids = [pk for value in raw.split(",")[:500] if (pk := choice_id(value))]

        def item(row):
            if key == "members":
                return {"id": row.pk, "name": row.name or row.email, "email": row.email}
            return {"id": row.pk, "name": row.name}

        payload[key] = [item(row) for row in page.object_list]
        payload["selected"][key] = [item(row) for row in rows.filter(pk__in=ids)[:500]]
        payload["pagination"][key] = {
            "page": 1,
            "per_page": 25,
            "total": page.paginator.count,
            "has_previous": False,
            "has_next": page.has_next(),
        }
    response = JsonResponse(payload)
    response["Cache-Control"] = "private, no-store"
    return response


@require_studio_role(roles.ADMIN)
@require_http_methods(["GET", "POST"])
def settings_page(request, org_slug, studio_slug):
    studio = request.studio
    base = f"/s/{org_slug}/{studio_slug}/settings/assistant/sources"
    raw_req_id = request.POST.get("approve_request") if request.method == "POST" else request.GET.get("approve_request")
    approve_req = _parse_approve_request(raw_req_id, studio=studio)
    source_id = choice_id(request.POST.get("datasource") if request.method == "POST" else request.GET.get("source"))
    if source_id is None and approve_req is not None:
        source_id = approve_req.datasource_id
    if source_id is None and request.method != "POST":
        first_source = source_choices(studio).first()
        if first_source is not None:
            source_id = first_source.pk
    grant = SourceReadGrant.objects.filter(studio=studio, datasource_id=source_id).first() if source_id else None
    form = SourceGrantForm(
        request.POST if request.method == "POST" else None,
        studio=studio,
        grant=grant,
        base_url=base,
        approve_request=approve_req,
        initial={"datasource": source_id} if source_id else {},
    )
    conflict = False
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            with source_binding_mutation(org_id=studio.org_id, name=data["datasource"].name, studio_id=studio.pk):
                _fresh_admin(request, studio=studio)
                validate_effective_binding(studio, data["datasource"])
                # Canonical lock order: DataSource -> OrgSourcePolicy -> Studio -> SourceReadGrant -> SourceAccessRequest
                ds = DataSource.objects.select_for_update().get(pk=data["datasource"].pk)
                policy = None
                if ds.studio_id is None:
                    policy = OrgSourcePolicy.objects.select_for_update().filter(datasource=ds, org=request.org).first()
                    if data["enabled"] and (policy is None or not policy.enabled):
                        raise ValidationError(
                            "An organization administrator must approve AI access on the organization data source before enabling it in this studio."
                        )
                type(studio).objects.select_for_update().get(pk=studio.pk)
                current = SourceReadGrant.objects.select_for_update().filter(studio=studio, datasource=ds).first()
                fresh_form = SourceGrantForm(request.POST, studio=studio, grant=current, base_url=base,
                                             approve_request=approve_req, initial={"datasource": ds.pk})
                if not fresh_form.is_valid():
                    raise SourceBindingConflict("Source access or its audience changed. Review the current policy before saving your draft.")
                data = fresh_form.cleaned_data
                if data["revision"] != (current.revision if current else 0):
                    conflict = True
                    transaction.set_rollback(True)
                    form.add_error(None, "This grant changed in another window. Reopen this source before saving your draft.")
                else:
                    current = current or SourceReadGrant(studio=studio, datasource=ds, revision=0)
                    current.enabled = data["enabled"]
                    current.all_members = data.get("audience") == "everyone"
                    current.relations = source_wildcard_targets(ds.type)
                    current.revision += 1
                    preserve_missing_ceiling_principals = (
                        not current.enabled
                        and ds.studio_id is None
                        and (policy is None or not policy.enabled)
                    )
                    if current.pk and not preserve_missing_ceiling_principals:
                        _apply_m2m_after_save(current, data["users"], data["groups"])
                    current.save()
                    if not preserve_missing_ceiling_principals:
                        _apply_m2m_after_save(current, data["users"], data["groups"])
                    if ds.studio_id == studio.pk:
                        _update_discoverability(ds, request.POST.get("ai_discoverable"))
                    audit(
                        request,
                        "assistant.source_grant.update",
                        target=current,
                        revision=current.revision,
                        source_id=current.datasource_id,
                        enabled=current.enabled,
                        all_members=bool(current.all_members),
                    )
                    if current.enabled:
                        pending_to_check = list(
                            SourceAccessRequest.objects.select_for_update()
                            .filter(studio=studio, datasource=ds, status=SourceAccessRequest.PENDING)
                            .order_by("created_at")[:50]
                        )
                        allowed_requesters = (_policy_requester_ids(policy, [r.requester_id for r in pending_to_check])
                                              if ds.studio_id is None else {r.requester_id for r in pending_to_check})
                        now = timezone.now()
                        for req in pending_to_check:
                            if req.requester_id in allowed_requesters and (current.all_members or _requester_covered_by(req.requester_id, data["users"], data["groups"])):
                                req.status = SourceAccessRequest.APPROVED
                                req.decided_by = request.user
                                req.decided_at = now
                                req.save(update_fields=["status", "decided_by", "decided_at"])
                                audit(
                                    request,
                                    "datasource.access_request.approve",
                                    target=req,
                                    source_id=ds.pk,
                                    requester_id=req.requester_id,
                                )
        except ValidationError as exc:
            conflict = conflict or isinstance(exc, SourceBindingConflict)
            form.add_error(None, exc)
        if not conflict and not form.errors:
            if is_settings_request(request):
                return settings_success(
                    request,
                    "Source access saved.",
                    values={"revision": current.revision, "approve_request": ""},
                    refresh=["source-pending-requests", "source-grant-editor"],
                )
            messages.success(request, "Source access saved.")
            next_dest = _safe_redirect(
                request.POST.get("next", ""),
                prefix=f"/s/{org_slug}/{studio_slug}/",
                default=base + f"?source={current.datasource_id}",
            )
            return redirect(next_dest)
    if request.method == "POST" and is_settings_request(request):
        return settings_error(request, form=form, status=409 if conflict else 400)
    selected_ds = form.selected_source
    current_grant = (
        grant
        if (grant is not None and selected_ds is not None and grant.datasource_id == selected_ds.pk)
        else (
            SourceReadGrant.objects.filter(studio=studio, datasource=selected_ds).first()
            if selected_ds is not None
            else None
        )
    )
    pending_rows = (
        list(
            SourceAccessRequest.objects.filter(studio=studio, datasource=selected_ds, status=SourceAccessRequest.PENDING)
            .select_related("requester", "datasource", "studio")
            .order_by("created_at")[:25]
        )
        if selected_ds is not None else []
    )
    org_edit_url = (
        f"/orgs/{org_slug}/settings/assistant/sources?source={selected_ds.pk}"
        if selected_ds is not None and selected_ds.studio_id is None and request.org_roles.is_org_admin
        else ""
    )
    soc3_blocked = bool(
        current_grant is not None
        and not current_grant.enabled
        and _has_existing_principals(current_grant)
    )
    org_user_ids: set[int] = set()
    if pending_rows and selected_ds is not None and selected_ds.studio_id is None and form.org_policy and form.org_policy.enabled:
        req_uids = [r.requester_id for r in pending_rows]
        org_user_ids = _policy_requester_ids(form.org_policy, req_uids)
    pending_requests = []
    for req in pending_rows:
        configure_url = f"{base}?source={selected_ds.pk}&approve_request={req.pk}"
        blocked_reason = ""
        can_quick = True
        if selected_ds.studio_id is None and req.requester_id not in org_user_ids:
            can_quick = False
            blocked_reason = "Requires Org Admin approval"
            configure_url = (
                f"/orgs/{org_slug}/settings/assistant/sources?source={selected_ds.pk}&approve_request={req.pk}"
                if request.org_roles.is_org_admin else ""
            )
        elif soc3_blocked:
            can_quick = False
            blocked_reason = "Disabled grant has existing people or groups; review and re-enable below."
        pending_requests.append({
            "req": req,
            "decide_url": f"{base}/access-requests/{req.pk}/decide",
            "configure_url": configure_url,
            "can_quick_approve": can_quick,
            "blocked_reason": blocked_reason,
        })
    capability = _capability(selected_ds, studio=studio)
    if capability and not capability["supported"] and not (current_grant and current_grant.enabled):
        form.fields["enabled"].widget.attrs["disabled"] = True
    return render(
        request,
        "assistant/source_grants.html",
        {
            "org": request.org,
            "studio": studio,
            "form": form,
            "base_url": base,
            "has_sources": source_choices(studio).exists(),
            "selected_source": selected_ds,
            "source_capability": capability,
            "org_policy": form.org_policy,
            "org_ceiling_missing": form.org_ceiling_missing,
            "saved_grant_enabled": bool(current_grant and current_grant.enabled),
            "org_edit_url": org_edit_url,
            "pending_requests": pending_requests,
            "approve_request": approve_req,
        },
        status=409 if conflict else 200,
    )


@require_studio_role(roles.ADMIN)
@require_http_methods(["GET", "POST"])
def sources(request, org_slug, studio_slug):
    try:
        params = choice_request_params(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    rows = source_choices(request.studio)
    page = search_page(rows, str(params.get("q", ""))[:200], fields=("name",))
    return choice_response(
        page,
        lambda ds: {"value": str(ds.pk), "label": f"{ds.name} · {ds.get_type_display()}"},
        selected=selected_by_id(rows, params.get("selected")),
        pagination={
            "page": 1,
            "per_page": 25,
            "total": page.paginator.count,
            "has_previous": False,
            "has_next": page.has_next(),
        },
    )


@require_studio_role(roles.ADMIN)
@require_http_methods(["GET", "POST"])
def principals(request, org_slug, studio_slug):
    try:
        params = choice_request_params(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    source_pk = choice_id(params.get("source"))
    org_policy = None
    empty_for_missing_ceiling = False
    if source_pk is not None:
        org_ds = source_choices(request.studio).filter(pk=source_pk, studio__isnull=True).first()
        if org_ds is not None:
            org_policy = OrgSourcePolicy.objects.filter(datasource=org_ds, org=request.org, enabled=True).first()
            if org_policy is None:
                empty_for_missing_ceiling = True
    if empty_for_missing_ceiling:
        from django.contrib.auth import get_user_model
        users, groups = get_user_model().objects.none(), PermissionGroup.objects.none()
    elif org_policy is not None:
        users, groups = principal_choices(request.studio, org_policy=org_policy)
    else:
        users, groups = principal_choices(request.studio)
    return _principals_json(request, users, groups, params)


@require_org_role(roles.ORG_ADMIN)
@require_http_methods(["GET", "POST"])
def org_principals(request, org_slug):
    try:
        params = choice_request_params(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    users, groups = org_principal_choices(request.org)
    return _principals_json(request, users, groups, params)


def _capability(source, *, studio=None):
    from apps.assistant.source_capabilities import source_capability
    return source_capability(source, studio=studio) if source is not None else None


@require_org_role(roles.ORG_ADMIN)
@require_http_methods(["GET"])
def org_settings_page(request, org_slug):
    sources = DataSource.objects.filter(org=request.org, studio__isnull=True).order_by("name", "pk")
    source_id = choice_id(request.GET.get("source"))
    selected = sources.filter(pk=source_id).first() if source_id else sources.first()
    base = f"/orgs/{org_slug}/settings/assistant/sources"
    form = None
    action = ""
    pending = []
    policy = None
    if selected is not None:
        policy = OrgSourcePolicy.objects.filter(datasource=selected, org=request.org).first()
        approve = _parse_approve_request(request.GET.get("approve_request"), org=request.org, datasource=selected)
        form = OrgSourcePolicyForm(
            org=request.org, datasource=selected, policy=policy,
            base_url=f"/orgs/{org_slug}/settings/datasources/principals", approve_request=approve,
        )
        action = f"/orgs/{org_slug}/settings/datasources/{quote(selected.name, safe='')}/access"
        for req in SourceAccessRequest.objects.filter(
            org=request.org, datasource=selected, status=SourceAccessRequest.PENDING,
        ).select_related("requester", "studio").order_by("created_at", "pk")[:25]:
            pending.append({
                "req": req,
                "configure_url": f"{base}?source={selected.pk}&approve_request={req.pk}",
                "decide_url": f"/orgs/{org_slug}/settings/datasources/access-requests/{req.pk}/decide",
                "blocked_reason": "Review selected people and save approval below.",
            })
    capability = _capability(selected)
    if form and not capability["supported"] and not (policy and policy.enabled):
        form.fields["enabled"].widget.attrs["disabled"] = True
    return render(request, "assistant/org_sources.html", {
        "org": request.org, "org_page": True, "selected_source": selected,
        "source_capability": capability,
        "saved_org_approval": bool(policy and policy.enabled),
        "selection_form": SourceSelectionForm(sources=sources, selected=selected, choice_url=base + "/sources"),
        "ai_access_form": form, "ai_access_action": action, "ai_pending_requests": pending,
    })


@require_org_role(roles.ORG_ADMIN)
@require_http_methods(["GET", "POST"])
def org_sources(request, org_slug):
    try:
        params = choice_request_params(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    rows = DataSource.objects.filter(org=request.org, studio__isnull=True).order_by("name", "pk")
    page = search_page(rows, str(params.get("q", ""))[:200], fields=("name",))
    return choice_response(page, lambda ds: {"value": str(ds.pk), "label": f"{ds.name} · {ds.get_type_display()}"},
                           selected=selected_by_id(rows, params.get("selected")),
                           pagination={"page": 1, "per_page": 25, "total": page.paginator.count,
                                       "has_previous": False, "has_next": page.has_next()})


@require_org_role(roles.ORG_ADMIN)
@require_POST
def org_policy_save(request, org_slug, name):
    ds = get_object_or_404(DataSource, org=request.org, name=name)
    policy = OrgSourcePolicy.objects.filter(datasource=ds, org=request.org).first()
    form = OrgSourcePolicyForm(
        request.POST,
        org=request.org,
        datasource=ds,
        policy=policy,
        base_url=f"/orgs/{org_slug}/settings/datasources/principals",
    )
    edit_url = _safe_redirect(request.POST.get("next", ""), prefix=f"/orgs/{org_slug}/settings/",
                              default=f"/orgs/{org_slug}/settings/assistant/sources?source={ds.pk}")
    conflict = False
    if form.is_valid():
        data = form.cleaned_data
        req_studio_ids = sorted(
            set(
                SourceAccessRequest.objects.filter(
                    org=request.org, datasource=ds, status=SourceAccessRequest.PENDING
                ).values_list("studio_id", flat=True)
            )
        )
        try:
            with source_binding_mutation(org_id=request.org.pk, name=ds.name):
                _fresh_admin(request)
                # Canonical lock order: DataSource -> OrgSourcePolicy -> Studio -> SourceReadGrant -> SourceAccessRequest
                ds = DataSource.objects.select_for_update().get(pk=ds.pk)
                current = OrgSourcePolicy.objects.select_for_update().filter(datasource=ds, org=request.org).first()
                fresh_form = OrgSourcePolicyForm(request.POST, org=request.org, datasource=ds, policy=current,
                                                 base_url=f"/orgs/{org_slug}/settings/datasources/principals")
                if not fresh_form.is_valid():
                    raise SourceBindingConflict("Source policy or its audience changed. Review the current policy before saving your draft.")
                data = fresh_form.cleaned_data
                if data["revision"] != (current.revision if current else 0):
                    conflict = True
                    transaction.set_rollback(True)
                    form.add_error(None, "This policy changed in another window. Reload before saving.")
                else:
                    current = current or OrgSourcePolicy(datasource=ds, org=request.org, revision=0)
                    current.enabled = data["enabled"]
                    current.all_members = data.get("audience") == "everyone"
                    current.relations = source_wildcard_targets(ds.type)
                    current.revision += 1
                    if current.pk:
                        _apply_m2m_after_save(current, data["users"], data["groups"])
                    current.save()
                    _apply_m2m_after_save(current, data["users"], data["groups"])
                    _update_discoverability(ds, request.POST.get("ai_discoverable"))
                    audit(
                        request,
                        "assistant.org_source_policy.update",
                        target=current,
                        revision=current.revision,
                        source_id=ds.pk,
                        enabled=current.enabled,
                        all_members=bool(current.all_members),
                    )
                    if current.enabled and req_studio_ids:
                        list(Studio.objects.select_for_update().filter(pk__in=req_studio_ids).order_by("pk"))
                        grants_by_studio = {
                            g.studio_id: g
                            for g in SourceReadGrant.objects.select_for_update()
                            .filter(datasource=ds, studio_id__in=req_studio_ids)
                            .order_by("pk")
                        }
                        pending_reqs = list(
                            SourceAccessRequest.objects.select_for_update()
                            .select_related("studio", "requester")
                            .filter(org=request.org, datasource=ds, status=SourceAccessRequest.PENDING)
                            .order_by("created_at", "pk")
                        )
                        now = timezone.now()
                        approve_uuid = data.get("approve_request")
                        for req in pending_reqs:
                            if not current.all_members and not _requester_covered_by(req.requester_id, data["users"], data["groups"]):
                                continue
                            try:
                                validate_effective_binding(req.studio, ds)
                            except SourceBindingConflict:
                                if approve_uuid and req.pk == approve_uuid:
                                    raise
                                continue
                            if approve_uuid and req.pk == approve_uuid:
                                grants_by_studio[req.studio_id] = _ensure_studio_grant_for_user(
                                    req.studio, ds, req.requester, request=request
                                )
                            else:
                                sg = grants_by_studio.get(req.studio_id)
                                if sg is None or not sg.enabled:
                                    continue
                                sg_covered = sg.all_members or sg.users.filter(pk=req.requester_id).exists() or PermissionGroupMembership.objects.filter(
                                    user_id=req.requester_id, group__source_read_grants=sg
                                ).exists()
                                if not sg_covered:
                                    continue
                            req.status = SourceAccessRequest.APPROVED
                            req.decided_by = request.user
                            req.decided_at = now
                            req.save(update_fields=["status", "decided_by", "decided_at"])
                            audit(
                                request,
                                "datasource.access_request.approve",
                                target=req,
                                source_id=ds.pk,
                                requester_id=req.requester_id,
                            )
        except ValidationError as exc:
            conflict = conflict or isinstance(exc, SourceBindingConflict)
            form.add_error(None, exc)
        if not conflict and not form.errors:
            if is_settings_request(request):
                return settings_success(
                    request,
                    "Organization AI source access saved.",
                    values={"revision": current.revision, "approve_request": ""},
                    refresh=["source-pending-requests", "source-grant-editor", "source-studio-handoff", "datasources"],
                )
            messages.success(request, "Organization AI source access saved.")
            return redirect(edit_url)
    if is_settings_request(request):
        return settings_error(request, form=form, status=409 if conflict else 400)
    from apps.datasources.views import _editor
    return _editor(request, ds.name, ai_access_form_override=form)


def _decide_access_request(request, *, request_id, org_slug: str, studio_slug: str | None = None, org_level: bool):
    default_url = (
        f"/orgs/{org_slug}/settings/datasources"
        if org_level
        else f"/s/{org_slug}/{studio_slug}/settings/datasources"
    )
    action = request.POST.get("action")
    if action not in ("approve", "deny"):
        return JsonResponse({"error": "Invalid action."}, status=400) if is_settings_request(request) else redirect(default_url)
    note = " ".join(str(request.POST.get("decision_note") or "").split())[:500]
    prefix = f"/orgs/{org_slug}/" if org_level else f"/s/{org_slug}/{studio_slug}/"
    next_url = _safe_redirect(request.POST.get("next", ""), prefix=prefix, default=default_url)

    scope_filters = (
        {"pk": request_id, "org": request.org, "datasource__org": request.org, "datasource__studio__isnull": True}
        if org_level
        else {"pk": request_id, "studio": request.studio}
    )
    probe = get_object_or_404(
        SourceAccessRequest.objects.values("datasource_id", "datasource__name", "studio_id"),
        **scope_filters,
    )

    def _fail(msg: str, status: int = 400):
        transaction.set_rollback(True)
        if is_settings_request(request):
            return settings_error(request, msg, status=status)
        (messages.info if status == 409 else messages.error)(request, msg)
        return redirect(next_url)

    try:
        with source_binding_mutation(org_id=request.org.pk, name=probe["datasource__name"], studio_id=probe["studio_id"]):
            _fresh_admin(request, studio=None if org_level else request.studio)
            # Canonical lock order: DataSource -> OrgSourcePolicy -> Studio -> SourceReadGrant -> SourceAccessRequest
            ds = DataSource.objects.select_for_update().filter(pk=probe["datasource_id"]).first()
            policy = None
            if ds is not None and ds.studio_id is None:
                policy = OrgSourcePolicy.objects.select_for_update().filter(datasource=ds, org=request.org).first()
            studio_obj = Studio.objects.select_for_update().filter(pk=probe["studio_id"]).first()
            if ds is not None and studio_obj is not None:
                SourceReadGrant.objects.select_for_update().filter(studio=studio_obj, datasource=ds).first()
            req = get_object_or_404(
                SourceAccessRequest.objects.select_for_update().select_related("datasource", "requester", "studio"),
                **scope_filters,
            )
            if req.status != SourceAccessRequest.PENDING:
                return _fail("This access request was already handled.", status=409)
            if action == "deny":
                req.status = SourceAccessRequest.DENIED
                req.decision_note = note
                req.decided_by = request.user
                req.decided_at = timezone.now()
                req.save(update_fields=["status", "decision_note", "decided_by", "decided_at"])
                audit(
                    request,
                    "datasource.access_request.deny",
                    target=req,
                    source_id=req.datasource_id,
                    requester_id=req.requester_id,
                )
                if is_settings_request(request):
                    return settings_success(
                        request,
                        "Access request denied.",
                        refresh=["source-pending-requests", "source-grant-editor", "source-studio-handoff", "datasources"],
                    )
                messages.success(request, "Access request denied.")
                return redirect(next_url)

            if not OrgMembership.objects.filter(org=request.org, user=req.requester, user__is_active=True).exists():
                return _fail("Requester is no longer an active organization member.", status=400)

            try:
                validate_effective_binding(studio_obj, ds)
                if org_level:
                    if policy is not None and not policy.enabled and _has_existing_principals(policy):
                        raise ValidationError(
                            "This organization policy is currently disabled with existing people or groups; "
                            "review and re-enable it in AI access settings before approving requests."
                        )
                    if policy is None:
                        policy = OrgSourcePolicy(datasource=ds, org=request.org, revision=0)
                    policy.enabled = True
                    policy.relations = source_wildcard_targets(ds.type)
                    policy.revision += 1
                    policy.save()
                    if not _requester_covered_by_policy(req.requester_id, policy):
                        if policy.users.count() >= MAX_PRINCIPALS:
                            raise ValidationError("Organization policy already has 500 direct users.")
                        policy.users.add(req.requester)
                    audit(
                        request,
                        "assistant.org_source_policy.update",
                        target=policy,
                        revision=policy.revision,
                        source_id=ds.pk,
                        enabled=policy.enabled,
                    )
                    _ensure_studio_grant_for_user(studio_obj, ds, req.requester, request=request)
                else:
                    if ds.studio_id is None:
                        if policy is None or not policy.enabled or not _requester_covered_by_policy(req.requester_id, policy):
                            raise ValidationError(
                                "An organization administrator must approve AI access on the organization data source first."
                            )
                    _ensure_studio_grant_for_user(studio_obj, ds, req.requester, request=request)
            except ValidationError as exc:
                return _fail("; ".join(exc.messages), status=409 if isinstance(exc, SourceBindingConflict) else 400)

            req.status = SourceAccessRequest.APPROVED
            req.decision_note = note
            req.decided_by = request.user
            req.decided_at = timezone.now()
            req.save(update_fields=["status", "decision_note", "decided_by", "decided_at"])
            audit(
                request,
                "datasource.access_request.approve",
                target=req,
                source_id=ds.pk,
                requester_id=req.requester_id,
            )
    except SourceBindingConflict as exc:
        if is_settings_request(request):
            return settings_error(request, "; ".join(exc.messages), status=409)
        messages.error(request, "; ".join(exc.messages))
        return redirect(next_url)
    if is_settings_request(request):
        return settings_success(
            request,
            "Access request approved.",
            refresh=["source-pending-requests", "source-grant-editor", "source-studio-handoff", "datasources"],
        )
    messages.success(request, f"Approved AI access to “{ds.name}”.")
    return redirect(next_url)


@require_studio_role(roles.ADMIN)
@require_POST
def studio_decide_access_request(request, org_slug, studio_slug, request_id):
    return _decide_access_request(
        request, request_id=request_id, org_slug=org_slug, studio_slug=studio_slug, org_level=False
    )


@require_org_role(roles.ORG_ADMIN)
@require_POST
def org_decide_access_request(request, org_slug, request_id):
    return _decide_access_request(request, request_id=request_id, org_slug=org_slug, org_level=True)
