"""Effective-permission resolution and view guards.

The rules (see the plan's permission spec):

- Instance superuser: everything, everywhere.
- Org admin (direct role, or any permission group with ``org_role="admin"``):
  implicit admin on every studio in the org, plus org management.
- Org member: sees exactly the studios where something grants them a role —
  a direct StudioMembership, a group's per-studio grant, or a group's
  ``default_studio_role`` (which covers all studios in the org).
- Studio roles rank viewer < developer < admin; the effective role is the MAX
  over every applicable source.
- No org membership at all ⇒ the org's URLs 404 (existence is not leaked).
  Insufficient role within the org ⇒ 403.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.db.models import Prefetch
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse

from apps.core import roles


@dataclass
class EffectiveRoles:
    org_role: str | None = None          # "admin" / "member" / None (not a member)
    is_org_admin: bool = False
    studio_roles: dict[int, str] = field(default_factory=dict)  # explicit grants by studio id
    default_studio_role: str | None = None  # best group-default across all studios
    full_report_studios: set[int] = field(default_factory=set)
    report_ids_by_studio: dict[int, set[int]] = field(default_factory=dict)
    studio_report_ids: dict[int, set[int]] = field(default_factory=dict)
    private_report_ids: dict[int, set[int]] = field(default_factory=dict)
    studio_audience_studios: set[int] = field(default_factory=set)
    org_id: int | None = None

    @property
    def is_member(self) -> bool:
        return self.org_role is not None

    def role_for(self, studio) -> str | None:
        """Effective role on a studio in the resolved organization."""
        if not self.is_member:
            return None
        if self.org_id is not None and getattr(studio, "org_id", None) != self.org_id:
            return None
        if self.is_org_admin:
            return roles.ADMIN
        return roles.max_role(self.studio_roles.get(studio.pk), self.default_studio_role)

    def report_scope_for(self, studio) -> frozenset[int] | None:
        """Visible report ids, or ``None`` when every report is visible."""
        role = self.role_for(studio)
        if role is None:
            return frozenset()
        if roles.at_least(role, roles.DEVELOPER):
            return None
        if self.default_studio_role or studio.pk in self.full_report_studios:
            private = self.private_report_ids.get(studio.pk)
            if not private:
                return None
            return frozenset(
                (self.studio_report_ids.get(studio.pk, set()) - private)
                | self.report_ids_by_studio.get(studio.pk, set())
            )
        return frozenset(self.report_ids_by_studio.get(studio.pk, ()))

    def has_full_studio_visibility(self, studio) -> bool:
        return self.role_for(studio) is not None and self.report_scope_for(studio) is None

    def has_studio_audience_access(self, studio) -> bool:
        """A studio-wide grant for Studio reports, independent of Private rows.

        This does not authorize private reports or studio-wide aggregates.
        """
        role = self.role_for(studio)
        return role is not None and (
            roles.at_least(role, roles.DEVELOPER)
            or bool(self.default_studio_role)
            or studio.pk in self.studio_audience_studios
        )


def _bulk_effective_roles(users, org) -> dict[int, EffectiveRoles]:
    """Resolve many users with a bounded membership / report / group walk.

    Callers handle superusers and inactive organizations.
    """
    from apps.orgs.models import OrgMembership, PermissionGroupMembership, PermissionGroupGrant
    from apps.reports.models import Report
    from apps.studios.models import StudioMembership

    ids = [u.pk for u in users]
    result: dict[int, EffectiveRoles] = {}
    if not ids:
        return result

    for uid, role in OrgMembership.objects.filter(org=org, user_id__in=ids).values_list(
        "user_id", "role"
    ):
        result[uid] = EffectiveRoles(org_role=role, is_org_admin=role == roles.ORG_ADMIN, org_id=org.pk)
    if not result:
        return result

    member_ids = {uid for uid, er in result.items() if not er.is_org_admin}
    if not member_ids:
        return result

    report_rows = {
        pk: (studio_id, audience)
        for pk, studio_id, audience in Report.objects.filter(studio__org=org).values_list(
            "pk", "studio_id", "audience"
        )
    }
    studio_report_ids: dict[int, set[int]] = {}
    private_report_ids: dict[int, set[int]] = {}
    for pk, (studio_id, audience) in report_rows.items():
        studio_report_ids.setdefault(studio_id, set()).add(pk)
        if audience == Report.AUDIENCE_PRIVATE:
            private_report_ids.setdefault(studio_id, set()).add(pk)
    for uid in member_ids:
        er = result[uid]
        er.studio_report_ids = studio_report_ids
        er.private_report_ids = private_report_ids

    for uid, studio_id, role in StudioMembership.objects.filter(
        user_id__in=member_ids, studio__org=org
    ).values_list("user_id", "studio_id", "role"):
        er = result[uid]
        er.studio_roles[studio_id] = roles.max_role(er.studio_roles.get(studio_id), role)
        er.full_report_studios.add(studio_id)
        if role in (roles.VIEWER, roles.DEVELOPER, roles.ADMIN):
            er.studio_audience_studios.add(studio_id)

    memberships = (
        PermissionGroupMembership.objects.filter(group__org=org, user_id__in=member_ids)
        .select_related("group")
        .prefetch_related(
            Prefetch("group__grants", queryset=PermissionGroupGrant.objects.filter(studio__org=org)),
            "group__grants__report_grants",
        )
    )
    for membership in memberships:
        group = membership.group
        er = result[membership.user_id]
        if group.org_role == roles.ORG_ADMIN:
            er.is_org_admin = True
        if group.default_studio_role:
            er.default_studio_role = roles.max_role(
                er.default_studio_role, group.default_studio_role
            )
        for grant in group.grants.all():
            er.studio_roles[grant.studio_id] = roles.max_role(
                er.studio_roles.get(grant.studio_id), grant.role
            )
            if grant.role == roles.VIEWER:
                er.report_ids_by_studio.setdefault(grant.studio_id, set()).update(
                    row.report_id for row in grant.report_grants.all()
                    if row.report_id in report_rows
                    and report_rows[row.report_id][0] == grant.studio_id
                    and (grant.viewer_scope == grant.REPORT_SCOPE_SELECTED
                         or report_rows[row.report_id][1] == Report.AUDIENCE_PRIVATE)
                )
            if grant.viewer_scope != grant.REPORT_SCOPE_SELECTED or grant.role != roles.VIEWER:
                er.full_report_studios.add(grant.studio_id)
                if grant.role in (roles.DEVELOPER, roles.ADMIN) or (
                    grant.role == roles.VIEWER and grant.viewer_scope == grant.REPORT_SCOPE_ALL
                ):
                    er.studio_audience_studios.add(grant.studio_id)
    return result


def bulk_effective_roles(users, org) -> dict[int, EffectiveRoles]:
    """Resolve a batch once per organization, including denied user ids.

    This user-based API is for cross-user eligibility. Request authorization
    must use ``get_effective`` to enforce API-key organization scope.
    """
    users = list(users)
    result = {user.pk: EffectiveRoles() for user in users}
    if not org.is_active:
        return result
    authenticated = [user for user in users if user.is_authenticated and user.is_active]
    for user in authenticated:
        if user.is_superuser:
            result[user.pk] = EffectiveRoles(org_role=roles.ORG_ADMIN, is_org_admin=True, org_id=org.pk)
    result.update(_bulk_effective_roles(
        [user for user in authenticated if not user.is_superuser], org
    ))
    return result


def effective_roles(user, org) -> EffectiveRoles:
    """Resolve a user's effective roles with a bounded set of queries."""
    if user is None or not user.is_authenticated:
        return EffectiveRoles()
    return bulk_effective_roles([user], org)[user.pk]


def bulk_role_for_studio(users, studio) -> dict:
    """Effective role on ``studio`` for every user in ``users`` -- exactly
    ``{u.pk: effective_roles(u, org).role_for(studio) for u in users}``, but
    computed with a handful of queries total rather than several per user.

    Intended for call sites that used to fan out ``effective_roles`` over a
    whole studio's membership, a whole permission group's membership, or a
    schedule's whole picked-recipients list (see
    ``apps.reports.notify.intersect_with_studio`` and
    ``apps.reports.views.api_studio_members``).

    Returns a ``{user_id: role_or_None}`` dict covering every id in
    ``users`` (``None`` for anyone with no access at all)."""
    users = list(users)
    if not users:
        return {}
    resolved = bulk_effective_roles(users, studio.org)
    return {uid: er.role_for(studio) for uid, er in resolved.items()}


def get_effective(request, org) -> EffectiveRoles:
    """Per-request cache around :func:`effective_roles`.

    A request authenticated with an API key (``request.api_key``) resolves
    as a non-member of every org but the key's own, so a key never crosses
    orgs -- even for a user who is a member of both. Both view guards below
    go through here, so this is the one place that rule lives.
    """
    cache = getattr(request, "_bi_effective_roles", None)
    if cache is None:
        cache = request._bi_effective_roles = {}
    from apps.core.request_context import actor_key

    cache_key = (actor_key(request), org.pk, org.is_active)
    if cache_key not in cache:
        key = getattr(request, "api_key", None)
        crosses = key is not None and key.org_id != org.pk
        cache[cache_key] = EffectiveRoles() if crosses else effective_roles(request.user, org)
    return cache[cache_key]


def visible_studios(user, org, *, request=None):
    """Queryset of studios in ``org`` the user may at least view."""
    from apps.studios.models import Studio

    if request is not None:
        if user is not request.user:
            raise ValueError("request visibility must use request.user")
        from apps.core.shell_scope import studio_choices

        return studio_choices(request, org)
    else:
        er = effective_roles(user, org)
    qs = Studio.objects.filter(org=org).order_by("slug")
    if not er.is_member:
        return qs.none()
    if er.is_org_admin or er.default_studio_role:
        return qs
    return qs.filter(pk__in=er.studio_roles.keys())


def _request_org(request, slug):
    from apps.orgs.models import Organization

    org = getattr(request, "org", None)
    if org is None or org.slug != slug or not org.is_active:
        org = get_object_or_404(Organization, slug=slug, is_active=True)
    return org


# ── View guards ──────────────────────────────────────────────────────────────

def wants_json(request) -> bool:
    """Would this caller rather have JSON than a page?

    Public because every guard has to answer it the same way rather than
    inventing a second definition of "this is an API call".
    """
    return "/api/" in request.path or request.headers.get("Accept", "").startswith(
        "application/json"
    )


_wants_json = wants_json  # in-module callers below


def _unauthenticated(request):
    if _wants_json(request):
        return JsonResponse({"error": "authentication required"}, status=401)
    return redirect_to_login(request.get_full_path())


def _forbidden(request, why: str = "forbidden"):
    if _wants_json(request):
        return JsonResponse({"error": why}, status=403)
    explanations = {
        "studio admin required": "This page is only available to studio administrators.",
        "studio developer required": "This page requires developer or administrator access to this studio.",
        "organization admin required": "This page is only available to organization administrators.",
        "instance operator required": "This page is only available to instance operators.",
        "full studio access required": "Your access covers selected reports. This page requires access to all reports in the studio.",
    }
    studio = getattr(request, "studio", None)
    org = getattr(request, "org", None)
    if studio is not None:
        return_url = reverse("studio-dashboard", args=[studio.org.slug, studio.slug])
        return_label = "Back to reports"
    elif org is not None:
        return_url = reverse("org-home", args=[org.slug])
        return_label = "Back to studios"
    else:
        return_url = reverse("home")
        return_label = "Go to your studios"
    response = render(request, "403.html", {
        "console_page_title": "Access restricted",
        "access_explanation": explanations.get(why, "Your account doesn't have permission to open this page or perform this action."),
        "access_help": (
            "Contact your instance operator if you need access."
            if why == "instance operator required" else
            "Ask your studio or organization administrator if you need access."
            if why.startswith("studio ") else
            "Ask your organization administrator if you need access."
        ),
        "access_return_url": return_url,
        "access_return_label": return_label,
    }, status=403)
    response["Cache-Control"] = "private, no-store"
    return response


def permission_denied(request, exception):
    # Exception text can contain internal details; show only our own safe copy.
    return _forbidden(request)


def require_org_role(minimum: str):
    """Guard a view keyed by ``org_slug``. ``minimum``: "member" or "admin".

    Attaches ``request.org`` and ``request.org_roles``.
    """

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, org_slug: str, **kwargs):
            if not request.user.is_authenticated:
                return _unauthenticated(request)
            org = _request_org(request, org_slug)
            from apps.core.request_access import request_org_access

            er = request_org_access(request, org)
            if not er.is_member:
                raise Http404
            request.org = org
            request.org_roles = er
            if minimum == roles.ORG_ADMIN and not er.is_org_admin:
                return _forbidden(request, "organization admin required")
            return view(request, *args, org_slug=org_slug, **kwargs)

        return wrapper

    return decorator


def require_studio_role(minimum: str):
    """Guard a view keyed by ``org_slug``/``studio_slug``.

    Attaches ``request.org``, ``request.org_roles``, ``request.studio`` and
    ``request.studio_role``.
    """

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, org_slug: str, studio_slug: str, **kwargs):
            from apps.studios.models import Studio

            if not request.user.is_authenticated:
                return _unauthenticated(request)
            org = _request_org(request, org_slug)
            from apps.core.request_access import request_org_access

            er = request_org_access(request, org)
            if not er.is_member:
                raise Http404
            studio = getattr(request, "studio", None)
            if studio is None or studio.org_id != org.pk or studio.slug != studio_slug:
                studio = get_object_or_404(Studio, org=org, slug=studio_slug)
            studio.org = org
            role = er.role_for(studio)
            if role is None:
                # A member with no grant on this studio: hide its existence.
                raise Http404
            request.org = org
            request.org_roles = er
            request.studio = studio
            request.studio_role = role
            if not roles.at_least(role, minimum):
                return _forbidden(request, f"studio {minimum} required")
            # Readiness is report-specific. Catalogs filter with visible_reports;
            # content and aggregate routes enforce their own narrower guards.
            return view(request, *args, org_slug=org_slug, studio_slug=studio_slug, **kwargs)

        return wrapper

    return decorator


def require_superuser(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return _unauthenticated(request)
        if not request.user.is_superuser:
            return _forbidden(request, "instance operator required")
        return view(request, *args, **kwargs)

    return wrapper


def require_operator(view):
    """Guard the cross-organization operator console.

    Broader than an org admin (it spans every org) and narrower than a
    superuser (no Django admin), so support staff can be given the fleet view
    without handing over the database. The console's existence is not
    advertised: non-operators get a 404, not a 403.
    """

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return _unauthenticated(request)
        if not getattr(request.user, "is_operator", False):
            raise Http404
        return view(request, *args, **kwargs)

    return wrapper
