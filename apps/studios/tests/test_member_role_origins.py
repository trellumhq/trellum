"""Role summaries show retained authority without loading report audiences."""
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.core.permissions import effective_roles
from apps.orgs.models import OrgMembership, PermissionGroup, PermissionGroupGrant, PermissionGroupMembership
from apps.studios.member_roles import describe_role, inherited_members, member_role_summaries
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db


def test_role_origins_match_authority_and_survive_direct_removal(org, studio, make_user, login, org_admin):
    user = make_user("origins@example.test", org=org)
    group = PermissionGroup.objects.create(org=org, name="Administrators", org_role="admin", default_studio_role="admin")
    PermissionGroupMembership.objects.create(user=user, group=group)
    PermissionGroupGrant.objects.create(group=group, studio=studio, role="developer")
    direct = StudioMembership.objects.create(user=user, studio=studio, role="viewer")
    member = member_role_summaries(studio).get(user=user)
    summary = describe_role(member, studio, direct.role)
    assert summary["effective_role"] == effective_roles(user, org).role_for(studio) == "admin"
    assert len(summary["role_origins"]) == 4
    client = login(org_admin)
    response = client.get(f"/s/{org.slug}/{studio.slug}/settings/members")
    assert "Organization admin (permission group)" in response.content.decode()
    setter = f"/s/{org.slug}/{studio.slug}/settings/members/set"
    response = client.post(setter, {"user_id": user.pk, "role": "developer"}, HTTP_X_TRELLUM_FORM="1")
    assert response.json()["refresh"] == [f"member-role-{user.pk}"]
    client.post(setter, {"user_id": user.pk, "role": ""})
    assert inherited_members(studio).filter(user=user).exists()
    group.org_role = ""
    group.save()
    member = member_role_summaries(studio).get(user=user)
    assert describe_role(member, studio)["effective_role"] == "admin"  # group default remains
    group.default_studio_role = ""
    group.save()
    member = member_role_summaries(studio).get(user=user)
    assert describe_role(member, studio)["effective_role"] == "developer"


def test_inherited_admins_visible_and_sql_paged_without_reports(org, studio, make_user, login, org_admin):
    OrgMembership.objects.bulk_create([
        OrgMembership(org=org, user=make_user(f"inherited{i:02}@example.test"), role="admin")
        for i in range(27)
    ])
    with CaptureQueriesContext(connection) as queries:
        members = list(inherited_members(studio)[:25])
        summaries = [describe_role(member, studio) for member in members]
    assert len(queries) == 1 and len(summaries) == 25
    assert 'reports_report' not in queries[0]["sql"]
    response = login(org_admin).get(f"/s/{org.slug}/{studio.slug}/settings/members")
    assert len(response.context["inherited_page"]) == 25
    assert response.context["inherited_page"].paginator.count == 28
    assert "Organization admin (direct)" in response.content.decode()


def test_studio_admin_assignment_does_not_change_organization_role(org, studio, make_user, login):
    admin = make_user("localadmin@example.test", org=org)
    user = make_user("member@example.test", org=org)
    StudioMembership.objects.create(user=admin, studio=studio, role="admin")
    client = login(admin)
    response = client.post(f"/s/{org.slug}/{studio.slug}/settings/members/set", {
        "user_id": user.pk, "role": "admin", "org_role": "admin",
    })
    assert response.status_code == 302
    assert OrgMembership.objects.get(org=org, user=user).role == "member"
