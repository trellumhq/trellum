"""Fresh source-specific authorization, independent of toolbox prechecks."""
from __future__ import annotations

import hashlib
import hmac
import json

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, OuterRef, Prefetch, Q

from apps.assistant.models import AssistantSession, OrgSourcePolicy, SourceAccessRequest, SourceReadGrant
from apps.assistant.source_models import (
    MAX_PRINCIPALS,
    SUPPORTED_ASSISTANT_TYPES,
    TABULAR_TYPES,
    source_wildcard_targets,
    validate_source_eligible,
)
from apps.core.request_access import actor_studio_access
from apps.datasources.catalog import effective_bindings
from apps.datasources.models import SSH_FIELDS
from apps.orgs.models import OrgAssistantConfig, PermissionGroupMembership
from apps.studios.models import Studio

DENIED = "Source read access is unavailable."
STUDIO_CONVERSATION = "Start a studio conversation to explore data sources."


def eligible_context(studio, actor, *, session=None):
    """Load current database authority; never trust a cached user/session/config."""
    if session is None or not getattr(session, "pk", None):
        raise PermissionDenied("Source reads require a persisted studio conversation; API-key and MCP calls are unavailable.")
    if not getattr(actor, "pk", None) or not getattr(actor, "is_authenticated", False):
        raise PermissionDenied(DENIED)
    user = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    current = Studio.objects.select_related("org").filter(pk=studio.pk).first()
    if user is None or current is None or not current.org.is_active:
        raise PermissionDenied(DENIED)
    conversation = AssistantSession.objects.defer("state").filter(pk=session.pk, user=user, studio=current, org_id=current.org_id).first()
    if conversation is None:
        raise PermissionDenied(DENIED)
    if (conversation.scope != AssistantSession.SCOPE_FULL or conversation.report_id is not None
            or conversation.purpose not in (None, "workspace", "portal")):
        raise PermissionDenied(STUDIO_CONVERSATION)
    access = actor_studio_access(user, current, org=current.org)
    if not access.role or not access.full:
        raise PermissionDenied(DENIED)
    if not OrgAssistantConfig.objects.filter(org_id=current.org_id, enabled=True).exists():
        raise PermissionDenied(DENIED)
    return current, user, conversation


def org_ceiling_for(datasource) -> OrgSourcePolicy | None:
    """Return the cached/attached organization ceiling policy for an org source, if any."""
    if datasource is None or datasource.studio_id is not None:
        return None
    try:
        return datasource.org_assistant_policy
    except OrgSourcePolicy.DoesNotExist:
        return None


def effective_relations(grant: SourceReadGrant) -> list[str]:
    """Full source-level target after checking any organization ceiling policy.

    Organization-scoped sources fail closed unless an enabled OrgSourcePolicy exists.
    """
    ds = grant.datasource
    if ds.studio_id is None:
        policy = org_ceiling_for(ds)
        if policy is None or not policy.enabled or policy.org_id != grant.studio.org_id:
            raise PermissionDenied(DENIED)
    return source_wildcard_targets(ds.type)


def grants_for(studio, actor, *, session=None):
    """Eligible grants, SQL filtered and ordered; callers must slice their list."""
    studio, actor, _ = eligible_context(studio, actor, session=session)
    group_member = PermissionGroupMembership.objects.filter(
        user=actor, group__org_id=studio.org_id, group__source_read_grants=OuterRef("pk")
    )
    direct = SourceReadGrant.users.through.objects.filter(
        sourcereadgrant_id=OuterRef("pk"), user_id=actor.pk
    )
    org_direct = OrgSourcePolicy.users.through.objects.filter(
        orgsourcepolicy__datasource_id=OuterRef("datasource_id"),
        orgsourcepolicy__org_id=studio.org_id,
        orgsourcepolicy__enabled=True,
        user_id=actor.pk,
    )
    org_group = PermissionGroupMembership.objects.filter(
        user=actor,
        group__org_id=studio.org_id,
        group__org_source_policies__datasource_id=OuterRef("datasource_id"),
        group__org_source_policies__org_id=studio.org_id,
        group__org_source_policies__enabled=True,
    )
    from apps.datasources.models import RepoDataSource
    return (SourceReadGrant.objects.filter(studio=studio, enabled=True, datasource__type__in=SUPPORTED_ASSISTANT_TYPES)
            .alias(
                _direct=Exists(direct),
                _group=Exists(group_member),
                _org_direct=Exists(org_direct),
                _org_group=Exists(org_group),
            )
            .filter(
                Q(datasource__studio=studio)
                | (
                    Q(datasource__studio__isnull=True, datasource__org_id=studio.org_id)
                    & (Q(_org_direct=True) | Q(_org_group=True))
                )
            )
            .filter(Q(_direct=True) | Q(_group=True))
            .select_related("studio__org__assistant_config", "datasource", "datasource__org_assistant_policy")
            .prefetch_related(
                "users", "groups",
                "datasource__org_assistant_policy__users",
                "datasource__org_assistant_policy__groups",
                Prefetch(
                    "studio__repo_sources",
                    queryset=RepoDataSource.objects.filter(present=True),
                    to_attr="_prefetched_repo_sources",
                ),
            ).order_by("datasource__name", "pk"))


def resolve_grant(studio, actor, grant_id, *, session=None):
    try:
        grant = grants_for(studio, actor, session=session).filter(pk=grant_id).first()
    except (ValueError, TypeError, ValidationError):
        raise PermissionDenied(DENIED) from None
    if grant is None:
        raise PermissionDenied(DENIED)
    return validate_grant(grant)


def _declaration_for(ds, studio=None):
    if studio is not None:
        cached = getattr(studio, "_prefetched_repo_sources", None)
        if cached is not None:
            for item in cached:
                if item.name == ds.name:
                    return item
            return None
    from apps.datasources.status import declaration_for
    return declaration_for(ds, studio=studio)


def resolved_fields(ds, studio=None) -> dict:
    """Merge any RepoDataSource declaration with the DataSource binding/credentials."""
    from apps.datasources.status import effective_fields
    decl = _declaration_for(ds, studio=studio)
    return effective_fields(decl, ds)


def validate_grant(grant):
    """Validate an already freshly authorized grant, including bulk readers."""
    try:
        effective_relations(grant)
        validate_source_eligible(grant.datasource, studio=grant.studio)
        if grant.datasource.type == "file":
            from apps.datasources.materialize import resolve_path
            fields = resolved_fields(grant.datasource, grant.studio)
            path = str(fields.get("path") or "").strip()
            try:
                resolve_path(grant.datasource, path)
            except ValueError:
                raise PermissionDenied(DENIED) from None
    except ValidationError:
        raise PermissionDenied(DENIED) from None
    return grant


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hmac.new(settings.SECRET_KEY.encode(), encoded, hashlib.sha256).hexdigest()


def policy_fingerprint(grant):
    """Opaque policy pin; callers must resolve a fresh grant before using it."""
    users = sorted(u.pk for u in grant.users.all())
    groups = sorted(g.pk for g in grant.groups.all())
    if len(users) > MAX_PRINCIPALS or len(groups) > MAX_PRINCIPALS:
        raise PermissionDenied(DENIED)
    try:
        provider = grant.studio.org.assistant_config
    except OrgAssistantConfig.DoesNotExist:
        raise PermissionDenied(DENIED) from None
    config = {name: getattr(provider, name) for name in (
        "enabled", "provider", "model", "base_url", "auth_mode", "config_revision",
        "api_key", "cloud_config", "cloud_credentials",
    )}
    if not config or not config["enabled"]:
        raise PermissionDenied(DENIED)
    ds = grant.datasource
    org_meta = None
    if ds.studio_id is None:
        org_policy = org_ceiling_for(ds)
        if org_policy is None or not org_policy.enabled or org_policy.org_id != grant.studio.org_id:
            raise PermissionDenied(DENIED)
        org_users = sorted(u.pk for u in org_policy.users.all())
        org_groups = sorted(g.pk for g in org_policy.groups.all())
        if len(org_users) > MAX_PRINCIPALS or len(org_groups) > MAX_PRINCIPALS:
            raise PermissionDenied(DENIED)
        org_meta = {
            "id": org_policy.pk,
            "enabled": org_policy.enabled,
            "revision": org_policy.revision,
            "users": org_users,
            "groups": org_groups,
        }
    eff = effective_relations(grant)
    decl = _declaration_for(ds, studio=grant.studio)
    decl_meta = (
        {"id": decl.pk, "type": decl.type, "config": _digest(decl.config)}
        if decl is not None else None
    )
    return _digest({
        "grant": grant.pk, "studio": grant.studio_id, "enabled": grant.enabled,
        "revision": grant.revision,
        "effective_targets": sorted(eff), "org_policy": org_meta,
        "users": users, "groups": groups, "provider": _digest(config),
        "datasource": {"id": ds.pk, "studio": ds.studio_id, "org": ds.org_id,
                       "type": ds.type, "updated_at": ds.updated_at,
                       "config": _digest(ds.config), "credentials": _digest(ds.credentials),
                       "declaration": decl_meta},
    })


def supported_sources_queryset(studio):
    """Effective studio/org DataSources of assistant-supported types without SSH tunnels."""
    pg = Q(type="postgres")
    for field in SSH_FIELDS:
        if field not in {"ssh_password", "ssh_private_key"}:
            pg &= Q(**{f"config__{field}__isnull": True}) | Q(**{f"config__{field}": ""})
    return effective_bindings(studio).filter(pg | Q(type__in=("http_api", *TABULAR_TYPES)))


def actor_has_source_grant(studio, actor, datasource) -> bool:
    """Return True if *actor* currently holds a valid, enabled AI read grant on *datasource*."""
    if not getattr(actor, "pk", None) or not getattr(actor, "is_authenticated", False):
        return False
    if datasource is None:
        return False
    if not (datasource.studio_id == studio.pk or (datasource.studio_id is None and datasource.org_id == studio.org_id)):
        return False
    if not OrgAssistantConfig.objects.filter(org_id=studio.org_id, enabled=True).exists():
        return False
    access = actor_studio_access(actor, studio, org=studio.org)
    if not access.role or not access.full:
        return False
    group_member = PermissionGroupMembership.objects.filter(
        user=actor, group__org_id=studio.org_id, group__source_read_grants=OuterRef("pk")
    )
    direct = SourceReadGrant.users.through.objects.filter(
        sourcereadgrant_id=OuterRef("pk"), user_id=actor.pk
    )
    qs = (
        SourceReadGrant.objects.filter(studio=studio, datasource=datasource, enabled=True, datasource__type__in=SUPPORTED_ASSISTANT_TYPES)
        .alias(_direct=Exists(direct), _group=Exists(group_member))
        .filter(Q(_direct=True) | Q(_group=True))
        .select_related("studio__org__assistant_config", "datasource", "datasource__org_assistant_policy")
    )
    if datasource.studio_id is None:
        org_direct = OrgSourcePolicy.users.through.objects.filter(
            orgsourcepolicy__datasource_id=OuterRef("datasource_id"),
            orgsourcepolicy__org_id=studio.org_id,
            orgsourcepolicy__enabled=True,
            user_id=actor.pk,
        )
        org_group = PermissionGroupMembership.objects.filter(
            user=actor,
            group__org_id=studio.org_id,
            group__org_source_policies__datasource_id=OuterRef("datasource_id"),
            group__org_source_policies__org_id=studio.org_id,
            group__org_source_policies__enabled=True,
        )
        qs = qs.alias(_org_direct=Exists(org_direct), _org_group=Exists(org_group)).filter(
            Q(_org_direct=True) | Q(_org_group=True)
        )
    grant = qs.first()
    if grant is None:
        return False
    try:
        validate_grant(grant)
    except (PermissionDenied, ValidationError):
        return False
    return True


def discoverable_restricted_sources(studio, actor, *, session=None, search="", authorized_ds_ids=None, exact_name=None, limit=25):
    """Return strict safe metadata for AI-discoverable sources the actor cannot currently read."""
    studio, actor, _ = eligible_context(studio, actor, session=session)
    if authorized_ds_ids is None:
        valid_ids = set()
        for g in grants_for(studio, actor, session=session)[:50]:
            try:
                validate_grant(g)
            except (PermissionDenied, ValidationError):
                continue
            valid_ids.add(g.datasource_id)
        authorized_ds_ids = valid_ids
    qs = supported_sources_queryset(studio).exclude(ai_discoverable=False)
    if authorized_ds_ids:
        qs = qs.exclude(pk__in=list(authorized_ds_ids))
    if exact_name is not None:
        qs = qs.filter(name=exact_name)
    elif search:
        qs = qs.filter(Q(name__icontains=search) | Q(description__icontains=search))
    rows = list(qs.order_by("name", "pk")[:limit + 1])
    truncated = len(rows) > limit
    rows = rows[:limit]
    if not rows:
        return [], False

    # Filter out any postgres source whose RepoDataSource declaration adds an SSH tunnel.
    pg_names = [ds.name for ds in rows if ds.type == "postgres"]
    if pg_names:
        from apps.datasources.models import RepoDataSource
        pg_no_ssh = Q()
        for field in SSH_FIELDS:
            if field not in {"ssh_password", "ssh_private_key"}:
                pg_no_ssh &= Q(**{f"config__{field}__isnull": True}) | Q(**{f"config__{field}": ""})
        ssh_repo_names = set(
            RepoDataSource.objects.filter(studio=studio, present=True, name__in=pg_names)
            .exclude(pg_no_ssh)
            .values_list("name", flat=True)
        )
        if ssh_repo_names:
            rows = [ds for ds in rows if not (ds.type == "postgres" and ds.name in ssh_repo_names)]
    if not rows:
        return [], False

    row_ids = [ds.pk for ds in rows]
    org_ds_ids = [ds.pk for ds in rows if ds.studio_id is None]
    org_covered_ids: set[int] = set()
    if org_ds_ids:
        org_covered_ids = set(
            OrgSourcePolicy.objects.filter(org_id=studio.org_id, datasource_id__in=org_ds_ids, enabled=True)
            .filter(Q(users=actor) | Q(groups__memberships__user=actor))
            .values_list("datasource_id", flat=True)
        )
    pending_by_ds = {
        ds_id: str(req_id)
        for ds_id, req_id in SourceAccessRequest.objects.filter(
            studio=studio, requester=actor, datasource_id__in=row_ids, status=SourceAccessRequest.PENDING
        ).values_list("datasource_id", "pk")
    }
    items = []
    for ds in rows:
        if ds.studio_id is None:
            if ds.pk in org_covered_ids:
                access_status, approver_role = "studio_approval_required", "studio_admin"
            else:
                access_status, approver_role = "org_approval_required", "organization_admin"
        else:
            access_status, approver_role = "access_required", "studio_admin"
        pending_id = pending_by_ds.get(ds.pk)
        items.append({
            "name": ds.name,
            "type": ds.type,
            "scope": ds.scope,
            "description": (ds.description or "")[:200],
            "access_status": access_status,
            "approver_role": approver_role,
            "request_status": "pending" if pending_id else "none",
            "pending_request_id": pending_id,
        })
    return items, truncated
