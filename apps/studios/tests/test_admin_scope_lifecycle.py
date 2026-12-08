"""Organization authority follows current grants without materialized studio roles."""
import pytest

from apps.core.permissions import effective_roles
from apps.core.request_access import actor_studio_access
from apps.orgs.models import OrgMembership
from apps.studios.models import Studio, StudioMembership


@pytest.mark.django_db
@pytest.mark.parametrize("origin", ["direct", "group"])
def test_new_studio_and_demotion_preserve_only_remaining_authority(
    org, studio, member, make_group, attach_group, login, origin,
):
    membership = OrgMembership.objects.get(org=org, user=member)
    group = make_group("Inherited administration", org_role="admin" if origin == "group" else "")
    attach_group(member, group)
    if origin == "direct":
        membership.role = "admin"
        membership.save(update_fields=["role"])
    StudioMembership.objects.create(user=member, studio=studio, role="admin")
    future = Studio.objects.create(org=org, slug="created-after-role", name="Created after role")
    assert not StudioMembership.objects.filter(studio=future, user=member).exists()
    client = login(member)
    future_url = f"/s/{org.slug}/{future.slug}/settings/datasources"
    org_url = f"/orgs/{org.slug}/settings/datasources"
    assert client.get(future_url).status_code == 200
    assert client.get(org_url).status_code == 200
    assert effective_roles(member, org).role_for(future) == actor_studio_access(member, future).role == "admin"

    if origin == "direct":
        membership.role = "member"
        membership.save(update_fields=["role"])
    else:
        group.org_role = ""
        group.save(update_fields=["org_role"])
    assert client.get(org_url).status_code == 403
    assert client.get(future_url).status_code in (403, 404)
    assert actor_studio_access(member, future).role is None
    assert client.get(f"/s/{org.slug}/{studio.slug}/settings/datasources").status_code == 200

    group.default_studio_role = "admin"
    group.save(update_fields=["default_studio_role"])
    assert client.get(future_url).status_code == 200
    assert effective_roles(member, org).role_for(future) == actor_studio_access(member, future).role == "admin"
    assert client.get(org_url).status_code == 403
    assert not StudioMembership.objects.filter(studio=future, user=member).exists()
