"""Everyone is an explicit saved audience, never an expanded user list."""
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import pytest
from django.conf import settings
from playwright.sync_api import expect, sync_playwright

from apps.assistant.models import OrgSourcePolicy, SourceAccessRequest, SourceReadGrant
from apps.assistant.tests.test_source_grants_views import grant_editor  # noqa: F401
from apps.datasources.models import DataSource

pytestmark = pytest.mark.django_db


def test_studio_everyone_save_and_return_to_selected(grant_editor, viewer):
    client, source, path = grant_editor
    payload = {"datasource": source.pk, "revision": 0, "enabled": "on", "audience": "everyone"}
    saved = client.post(path, payload, HTTP_X_TRELLUM_FORM="1")
    assert saved.status_code == 200, saved.content
    grant = SourceReadGrant.objects.get(datasource=source)
    assert grant.enabled and grant.all_members and not grant.users.exists() and not grant.groups.exists()
    payload.update(revision=grant.revision, audience="selected")
    assert client.post(path, payload, HTTP_X_TRELLUM_FORM="1").status_code == 400
    grant.refresh_from_db()
    assert grant.all_members
    payload["users"] = [viewer.pk]
    assert client.post(path, payload, HTTP_X_TRELLUM_FORM="1").status_code == 200
    grant.refresh_from_db()
    assert not grant.all_members and list(grant.users.all()) == [viewer]
    assert client.post(path, {**payload, "audience": "everyone"}, HTTP_X_TRELLUM_FORM="1").status_code == 409
    grant.refresh_from_db()
    assert not grant.all_members


def test_everyone_does_not_store_hidden_individual_choices(grant_editor, viewer):
    client, source, path = grant_editor
    assert client.post(path, {"datasource": source.pk, "revision": 0, "enabled": "on",
                             "audience": "everyone", "users": [viewer.pk, 999999]},
                       HTTP_X_TRELLUM_FORM="1").status_code == 200
    grant = SourceReadGrant.objects.get(datasource=source)
    assert grant.all_members and not grant.users.exists()
    invalid = client.post(path, {"datasource": source.pk, "revision": 1, "enabled": "on",
                                "audience": "public-internet"}, HTTP_X_TRELLUM_FORM="1")
    assert invalid.status_code == 400


def test_shared_everyone_requires_organization_approval(grant_editor):
    client, local, path = grant_editor
    shared = DataSource.objects.create(org=local.studio.org, name="shared", type="postgres")
    blocked = client.get(path, {"source": shared.pk})
    assert b"Review organization approval" in blocked.content
    assert b"Save source access" not in blocked.content
    data = {"datasource": shared.pk, "revision": 0, "enabled": "on", "audience": "everyone"}
    assert client.post(path, data, HTTP_X_TRELLUM_FORM="1").status_code == 400
    org_path = f"/orgs/{local.studio.org.slug}/settings/datasources/{shared.name}/access"
    approved = client.post(org_path, {"revision": 0, "enabled": "on", "audience": "everyone"},
                           HTTP_X_TRELLUM_FORM="1")
    assert approved.status_code == 200, approved.content
    policy = OrgSourcePolicy.objects.get(datasource=shared)
    assert policy.all_members and not policy.users.exists() and not policy.groups.exists()
    ready = client.get(path, {"source": shared.pk})
    assert b"All organization members are eligible" in ready.content
    assert b"Save source access" in ready.content
    assert not SourceReadGrant.objects.filter(datasource=shared).exists()
    assert client.post(path, data, HTTP_X_TRELLUM_FORM="1").status_code == 200
    assert SourceReadGrant.objects.get(datasource=shared).all_members


def test_studio_everyone_does_not_approve_requests_outside_org_audience(grant_editor, viewer, other_viewer):
    client, local, path = grant_editor
    shared = DataSource.objects.create(org=local.studio.org, name="shared", type="postgres")
    policy = OrgSourcePolicy.objects.create(org=local.studio.org, datasource=shared, enabled=True)
    policy.users.add(viewer)
    requests = [SourceAccessRequest.objects.create(org=local.studio.org, studio=local.studio,
                datasource=shared, requester=actor) for actor in (viewer, other_viewer)]
    response = client.post(path, {"datasource": shared.pk, "revision": 0, "enabled": "on", "audience": "everyone"},
                           HTTP_X_TRELLUM_FORM="1")
    assert response.status_code == 200, response.content
    for request in requests:
        request.refresh_from_db()
    assert [r.status for r in requests] == [SourceAccessRequest.APPROVED, SourceAccessRequest.PENDING]


@pytest.mark.parametrize("width", [1440, pytest.param(390, marks=pytest.mark.heavy)])
@pytest.mark.django_db(transaction=True)
def test_everyone_editor_hides_picker_saves_and_reopens(grant_editor, tmp_path, width):
    client, source, old_path = grant_editor
    path = old_path.replace("assistant-sources", "assistant/sources")
    posts = []
    html = {"value": client.get(path, {"source": source.pk}).content}
    def save(data, content_type):
        from django.db import connections
        try:
            response = client.generic("POST", path, data=data, content_type=content_type, HTTP_X_TRELLUM_FORM="1")
            assert response.status_code == 200, response.content
            refreshed = client.get(path, {"source": source.pk}).content
            grant = SourceReadGrant.objects.get(datasource=source)
            return response.status_code, response.content, refreshed, bool(grant.all_members and grant.enabled and not grant.users.exists())
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as server, sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": width, "height": 900})
        def route(request):
            parsed = urlparse(request.request.url)
            if parsed.path.startswith("/static/"):
                asset = settings.BASE_DIR / parsed.path.lstrip("/")
                request.fulfill(path=str(asset)) if asset.is_file() else request.fulfill(status=204)
            elif parsed.path == path:
                if request.request.method == "POST":
                    posts.append((request, request.request.post_data, request.request.headers["content-type"]))
                else:
                    request.fulfill(body=html["value"], content_type="text/html")
            else:
                request.fulfill(status=204)
        page.route("**/*", route)
        try:
            page.goto("http://portal.test" + path + f"?source={source.pk}")
            page.evaluate("window.audienceDocument = 'original'")
            picker = page.locator("[data-source-selected-principals]")
            expect(picker).to_be_visible()
            page.locator("#id_audience").select_option("everyone")
            expect(picker).not_to_be_visible()
            page.locator("#id_enabled").check()
            page.get_by_role("button", name="Save source access", exact=True).click()
            page.wait_for_function("document.querySelector('#source-grant-form').getAttribute('aria-busy') === 'true'")
            held, data, content_type = posts[0]
            status, body, refreshed, everyone_saved = server.submit(save, data, content_type).result(timeout=20)
            assert status == 200, body
            html["value"] = refreshed
            held.fulfill(body=body, content_type="application/json")
            expect(page.locator("#id_revision")).to_have_value("1")
            assert page.evaluate("window.audienceDocument") == "original"
            assert everyone_saved
            page.reload()
            expect(page.locator("#id_audience")).to_have_value("everyone")
            expect(picker).not_to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(tmp_path / f"source-everyone-{width}.png"), full_page=True)
            page.locator("#id_audience").select_option("selected")
            expect(picker).to_be_visible()
            picker.locator(".ui-picker-trigger").click()
            expect(picker.locator(".ui-picker-popup")).to_be_visible()
        finally:
            browser.close()
