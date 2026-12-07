"""Bounded role-origin summaries for the members screen, never authorization."""
from django.db.models import Exists, OuterRef, Q

from apps.core import roles
from apps.core.permissions import EffectiveRoles
from apps.orgs.models import OrgMembership, PermissionGroupGrant, PermissionGroupMembership


def member_role_summaries(studio):
    groups = PermissionGroupMembership.objects.filter(user_id=OuterRef("user_id"), group__org=studio.org)
    grants = PermissionGroupGrant.objects.filter(
        studio=studio, group__org=studio.org, group__memberships__user_id=OuterRef("user_id")
    )
    annotations = {"group_org_admin": Exists(groups.filter(group__org_role=roles.ORG_ADMIN))}
    for role, _ in roles.STUDIO_ROLE_CHOICES:
        annotations[f"group_{role}"] = Exists(grants.filter(role=role))
        annotations[f"default_{role}"] = Exists(groups.filter(group__default_studio_role=role))
    return OrgMembership.objects.filter(org=studio.org).select_related("user").annotate(**annotations)


def inherited_members(studio):
    from .models import StudioMembership

    members = member_role_summaries(studio).annotate(
        has_direct=Exists(StudioMembership.objects.filter(studio=studio, user_id=OuterRef("user_id")))
    )
    accessible = Q(role=roles.ORG_ADMIN) | Q(group_org_admin=True) | Q(user__is_superuser=True)
    for role, _ in roles.STUDIO_ROLE_CHOICES:
        accessible |= Q(**{f"group_{role}": True}) | Q(**{f"default_{role}": True})
    return members.filter(has_direct=False).filter(accessible).order_by("user__email", "pk")


def describe_role(member, studio, direct_role=None):
    origins = []
    is_org_admin = member.role == roles.ORG_ADMIN or member.group_org_admin
    if member.role == roles.ORG_ADMIN:
        origins.append("Organization admin (direct)")
    if member.group_org_admin:
        origins.append("Organization admin (permission group)")
    er = EffectiveRoles(org_role=member.role, is_org_admin=is_org_admin)
    if direct_role:
        er.studio_roles[studio.pk] = direct_role
        origins.append(f"Direct studio assignment: {direct_role}")
    for role, _ in roles.STUDIO_ROLE_CHOICES:
        if getattr(member, f"group_{role}"):
            er.studio_roles[studio.pk] = roles.max_role(er.studio_roles.get(studio.pk), role)
            origins.append(f"Permission group studio grant: {role}")
        if getattr(member, f"default_{role}"):
            er.default_studio_role = roles.max_role(er.default_studio_role, role)
            origins.append(f"Permission group default for all studios: {role}")
    if member.user.is_superuser:
        er.is_org_admin = True
        origins.append("Instance superuser")
    return {"effective_role": er.role_for(studio), "role_origins": origins,
            "organization_role": "admin" if is_org_admin else member.role}
