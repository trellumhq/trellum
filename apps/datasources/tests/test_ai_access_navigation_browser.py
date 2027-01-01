"""Data sources expose AI access alongside connection management."""
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from playwright.sync_api import expect, sync_playwright

from apps.assistant.source_models import SourceReadGrant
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
    shared = DataSource.objects.create(
        org=org, name="shared_warehouse", type="postgres", config={"host": "db.internal.example"},
        description="Shared reporting database for the studio's sales, marketing, and customer operations. " * 4,
    )
    legacy = DataSource.objects.create(studio=studio, name="legacy", type="mysql")
    SourceReadGrant.objects.create(studio=studio, datasource=legacy, enabled=False)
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
        expect(row_action).to_have_css("padding-inline-start", "8px")
        expect(row_action).to_have_css("padding-inline-end", "8px")
        row_action.scroll_into_view_if_needed()
        action_box = row_action.bounding_box()
        assert action_box["height"] == (24 if width == 1440 else 44)
        row_action.hover()
        expect(row_action).to_have_css("text-decoration-line", "none")
        assert row_action.bounding_box() == action_box
        legacy_action = page.get_by_role("link", name="Manage AI access for legacy", exact=True)
        expect(legacy_action).to_have_attribute("href", ai_settings + f"?source={legacy.pk}")
        shared_row = page.locator("#ds-row-shared_warehouse")
        expect(shared_row.get_by_text("Org approval required", exact=True)).to_be_visible()
        expect(shared_row.get_by_text("Needs Org Admin approval", exact=True)).to_have_count(0)
        short_row = page.locator("#ds-row-warehouse")
        for row in (short_row, shared_row):
            badge = row.locator(".ds-ai-badges .ui-badge").first.bounding_box()
            action = row.locator("[data-ds-ai-access]").bounding_box()
            if width == 1440:
                assert badge["x"] + badge["width"] / 2 == pytest.approx(action["x"] + action["width"] / 2, abs=1)
            else:
                assert badge["x"] == pytest.approx(action["x"], abs=1)
        description = shared_row.locator("[data-ds-description]")
        summary = shared_row.locator("summary")
        expect(description).to_be_hidden()
        if width == 1440:
            headings = page.locator("table.ds-table th")
            more_x = headings.nth(5).bounding_box()
            assert shared_row.bounding_box()["height"] <= short_row.bounding_box()["height"] + 20
            for row in (short_row, shared_row):
                row_box = row.bounding_box()
                more_box = row.locator("[data-ds-more]").bounding_box()
                assert more_box["y"] + more_box["height"] / 2 == pytest.approx(
                    row_box["y"] + row_box["height"] / 2, abs=1,
                )
                assert more_box["x"] + more_box["width"] / 2 == pytest.approx(
                    more_x["x"] + more_x["width"] / 2, abs=1,
                )
        summary.press("Space")
        expect(description).to_be_visible()
        expect(description).to_contain_text("sales, marketing, and customer operations")
        expect(summary).to_be_focused()
        if width == 1440:
            identity = shared_row.locator(".ds-source-identity").bounding_box()
            more = shared_row.locator("[data-ds-more]").bounding_box()
            assert more["y"] == pytest.approx(identity["y"], abs=1)
        summary.press("Enter")
        expect(description).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert "never-render-this" not in page.content()
        if width == 390:
            assert manage.bounding_box()["height"] >= 44
        more = short_row.get_by_role("button", name="More actions for warehouse")
        more.press("Enter")
        expect(short_row.get_by_role("group", name="Actions for warehouse")).to_be_visible()
        page.keyboard.press("Escape")
        expect(more).to_be_focused()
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
