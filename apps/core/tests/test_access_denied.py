"""Permission failures keep a usable console without changing authorization."""
import pytest
from django.core.exceptions import PermissionDenied
from django.urls import path
from django.http import HttpResponse
from apps.core.permissions import require_superuser

from apps.core import roles
from apps.orgs.models import PermissionGroupGrant
from trellum_portal.urls import urlpatterns as portal_patterns


def denied_view(request):
    raise PermissionDenied("private backend detail <script>unsafe()</script>")


urlpatterns = [
    path("denied-test/", denied_view),
    path("operator-denied/", require_superuser(lambda request: HttpResponse("OK"))),
    path("api/operator-denied/", require_superuser(lambda request: HttpResponse("OK"))),
    *portal_patterns,
]
handler403 = "apps.core.permissions.permission_denied"
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("path, reason, copy, destination", [
    ("/s/demo/casino/settings/members", "studio admin required", "studio administrators", "/s/demo/casino/"),
    ("/s/demo/casino/operations", "studio developer required", "developer or administrator", "/s/demo/casino/"),
    ("/orgs/demo/settings/members", "organization admin required", "organization administrators", "/orgs/demo/"),
    ("/operator-denied/", "instance operator required", "instance operators", "/"),
])
def test_guard_page_and_json(login, member, studio, grant_studio, path, reason, copy, destination, settings):
    settings.ROOT_URLCONF = __name__
    grant_studio(member, studio, roles.VIEWER)
    client = login(member)
    response = client.get(path, HTTP_REFERER="https://untrusted.example/", data={"next": "https://untrusted.example/"})
    assert response.status_code == 403
    assert "403.html" in [template.name for template in response.templates]
    assert response.context["console_page_title"] == "Access restricted"
    assert response.context["access_return_url"] == destination
    html = response.content.decode()
    assert copy in html
    assert member.email in html
    assert "data-console-shell" in html
    assert "untrusted.example" not in html
    assert response["Cache-Control"] == "private, no-store"
    assert client.get(destination, follow=True).status_code == 200
    response = client.get(path, HTTP_ACCEPT="application/json")
    assert response.status_code == 403
    assert response.json() == {"error": reason}


def test_selected_report_access_returns_to_permitted_catalog(login, member, studio, make_group, attach_group, settings):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    group = make_group("Selected", grants=[(studio, roles.VIEWER)])
    group.grants.update(viewer_scope=PermissionGroupGrant.REPORT_SCOPE_SELECTED)
    attach_group(member, group)
    client = login(member)
    response = client.get("/s/demo/casino/metrics")
    assert response.status_code == 403
    assert b"Your access covers selected reports" in response.content
    assert client.get(response.context["access_return_url"]).status_code == 200
    response = client.get("/s/demo/casino/metrics", HTTP_ACCEPT="application/json")
    assert response.json() == {"error": "full studio access required"}


def test_generic_permission_denied_hides_exception(login, member, settings):
    settings.ROOT_URLCONF = __name__
    response = login(member).get("/denied-test/")
    assert response.status_code == 403
    assert b"private backend detail" not in response.content
    assert b"unsafe()" not in response.content
    assert b"You don" in response.content
    assert response.context["access_return_url"] == "/"


def test_api_path_keeps_json_without_accept_header(login, member, settings):
    settings.ROOT_URLCONF = __name__
    response = login(member).get("/api/operator-denied/")
    assert response.status_code == 403
    assert response.json() == {"error": "instance operator required"}
