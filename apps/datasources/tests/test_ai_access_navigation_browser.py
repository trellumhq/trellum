"""Data sources expose AI access alongside connection management."""
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from playwright.sync_api import expect, sync_playwright

from apps.core import roles
from apps.datasources.models import DataSource

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "width", [1440, pytest.param(390, marks=pytest.mark.heavy)], ids=["desktop", "mobile"],
)
def test_datasource_ai_access_actions(
    width, login, org_admin, org, studio, tmp_path,
):
    DataSource.objects.create(studio=studio, name="accounts", type="postgres", config={"host": "db.internal.example"})
    source = DataSource.objects.create(
        studio=studio, name="warehouse", type="postgres", config={"host": "db.internal.example"},
        credentials={"user": "reader", "password": "never-render-this"},
    )
    client = login(org_admin)
    base = f"/s/{org.slug}/{studio.slug}/settings"
    listing = base + "/datasources"
    ai_settings = base + "/assistant/sources"
    selected = ai_settings + f"?source={source.pk}"
    # Render through Django before entering Playwright's async context.
    responses = {path: client.get(path) for path in (listing, ai_settings, selected)}
    assert all(response.status_code == 200 for response in responses.values())
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 1000})

        def respond(route):
            url = urlsplit(route.request.url)
            path = url.path
            if path.startswith("/static/"):
                asset = finders.find(path.removeprefix("/static/"))
                if asset:
                    route.fulfill(
                        body=Path(asset).read_bytes(),
                        content_type=mimetypes.guess_type(asset)[0] or "application/octet-stream",
                    )
                    return
            response = responses.get(path + ("?" + url.query if url.query else ""))
            if response is not None:
                route.fulfill(body=response.content, content_type="text/html")
            else:
                route.abort()

        page.route("**/*", respond)
        page.goto("http://portal.test" + listing)
        add_source = page.get_by_role("link", name="Add data source", exact=True)
        manage = page.get_by_role("region", name="AI access to source data").get_by_role("link", name="Manage AI access", exact=True)
        row_action = page.get_by_role("link", name="Manage AI access for warehouse", exact=True)
        expect(add_source).to_be_visible()
        expect(add_source).to_have_class("ui-btn primary")
        expect(manage).to_be_visible()
        expect(manage).to_have_class("ui-btn primary")
        expect(manage).to_have_attribute("data-console-nav", "")
        expect(row_action).to_be_visible()
        expect(row_action).to_have_attribute("href", selected)
        expect(row_action).to_have_attribute("data-console-nav", "")
        assert row_action.evaluate("e => !e.closest('[popover]')")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert "never-render-this" not in page.content()
        if width == 390:
            assert manage.bounding_box()["height"] >= 44
            assert row_action.bounding_box()["height"] >= 44
        artifacts = Path(os.environ.get("TRELLUM_UI_ARTIFACTS", tmp_path))
        artifacts.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(artifacts / f"datasource-ai-access-{width}.png"), full_page=True, animations="disabled")
        row_action.click()
        expect(page).to_have_url("http://portal.test" + selected)
        expect(page.locator('select[name="datasource"]')).to_have_value(str(source.pk))
        page.goto("http://portal.test" + listing)
        manage.click()
        expect(page).to_have_url("http://portal.test" + ai_settings)
        browser.close()


@pytest.mark.parametrize("role", [roles.DEVELOPER, roles.VIEWER])
def test_datasource_ai_access_keeps_admin_gate(role, login, make_user, org, studio, grant_studio):
    user = make_user(f"{role}@example.test", org=org)
    grant_studio(user, studio, role)
    client = login(user)
    for path in ("datasources", "assistant/sources"):
        response = client.get(f"/s/{org.slug}/{studio.slug}/settings/{path}")
        assert response.status_code == 403
