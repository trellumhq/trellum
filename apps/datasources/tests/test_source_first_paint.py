"""Connector pages render their critical layout before editor enhancement."""
import mimetypes
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from playwright.sync_api import expect, sync_playwright


@pytest.mark.django_db
def test_cold_create_page_paints_only_selected_fields(login, org_admin, org, studio):
    client = login(org_admin)
    create = f"/s/{org.slug}/{studio.slug}/settings/datasources/new"
    pages = {
        kind: client.get(f"{create}?type={kind}").content
        for kind in ("snowflake", "google_sheets")
    }
    stylesheet = "/static/datasources/catalogue.css"
    editor = "/static/datasource-editor.js"

    def fulfill_asset(route):
        path = urlsplit(route.request.url).path
        asset = finders.find(path.removeprefix("/static/")) if path.startswith("/static/") else None
        if asset:
            route.fulfill(body=Path(asset).read_bytes(), content_type=mimetypes.guess_type(asset)[0])
        else:
            route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for kind, body in pages.items():
            held = {}
            page = browser.new_page(viewport={"width": 1200, "height": 850})

            def respond(route):
                path = urlsplit(route.request.url).path
                if path == create:
                    route.fulfill(body=body, content_type="text/html")
                elif path in (stylesheet, editor):
                    held[path] = route
                else:
                    fulfill_asset(route)

            page.route("**/*", respond)
            page.goto(f"http://portal.test{create}?type={kind}", wait_until="commit")
            expect(page.locator(f'head link[rel="stylesheet"][href="{stylesheet}"]')).to_have_count(1)
            expect(page.locator("#ds-form")).to_be_attached()
            assert not page.evaluate("performance.getEntriesByName('first-contentful-paint').length")

            fulfill_asset(held[stylesheet])
            page.wait_for_function("performance.getEntriesByName('first-contentful-paint').length > 0")
            assert editor in held
            expect(page.get_by_label("Type", exact=True)).to_have_value(kind)
            expect(page.get_by_label("Host", exact=True)).to_be_hidden()
            expect(page.get_by_role("heading", name="SSH tunnel")).to_be_hidden()
            expect(page.get_by_role("heading", name="Value", exact=True)).to_be_hidden()
            if kind == "snowflake":
                expect(page.get_by_label("Warehouse", exact=True)).to_be_visible()
                expect(page.get_by_label("AI chat visibility")).to_be_hidden()
            else:
                expect(page.get_by_label("Spreadsheet URL or ID")).to_be_visible()
                expect(page.get_by_label("AI chat visibility")).to_be_visible()

            visible_fields = page.locator("#ds-form [data-f]:visible")
            before = visible_fields.evaluate_all("(fields) => fields.map((row) => row.dataset.f)")
            submit = page.get_by_role("button", name="Create source")
            page.evaluate("document.fonts.ready.then(() => undefined)")
            before_bounds = submit.bounding_box()

            fulfill_asset(held[editor])
            page.wait_for_load_state("domcontentloaded")
            assert visible_fields.evaluate_all("(fields) => fields.map((row) => row.dataset.f)") == before
            assert submit.bounding_box() == before_bounds
            page.get_by_label("Type", exact=True).select_option("file")
            expect(page.get_by_label("Path in the studio project")).to_be_visible()
            expect(page.get_by_label("Allow replacing this file from the portal")).to_be_visible()
            expect(page.get_by_label("Warehouse", exact=True)).to_be_hidden()
            page.close()
        browser.close()
