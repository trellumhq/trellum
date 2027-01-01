"""Portal labels remain compact and centered when a data source status wraps."""

import mimetypes
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from playwright.sync_api import expect, sync_playwright

from apps.datasources.models import DataSource


@pytest.mark.django_db
def test_datasource_badges_fit_content_and_center_wrapped_text(login, org_admin, org, studio):
    DataSource.objects.create(
        studio=studio,
        name="warehouse",
        type="postgres",
        config={"host": "db.example.test"},
        credentials={"user": "reader", "password": "test-only"},
        last_check_ok=True,
        last_check_at=datetime(2026, 12, 30, 14, 44, tzinfo=timezone.utc),
    )
    listing = f"/s/{org.slug}/{studio.slug}/settings/datasources"
    response = login(org_admin).get(listing)
    assert response.status_code == 200

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == listing:
            route.fulfill(body=response.content, content_type="text/html")
            return
        asset = finders.find(path.removeprefix("/static/")) if path.startswith("/static/") else None
        if asset:
            route.fulfill(body=Path(asset).read_bytes(), content_type=mimetypes.guess_type(asset)[0])
        else:
            route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.route("**/*", respond)
        page.goto("http://portal.test" + listing)
        page.evaluate("document.fonts.ready.then(() => undefined)")

        row = page.locator("#ds-row-warehouse")
        scope = row.locator(".scope-chip")
        expect(scope).to_have_text("Studio-owned")
        expect(scope).to_have_css("border-radius", "4px")
        assert scope.bounding_box()["width"] < row.locator('[data-label="Scope"]').bounding_box()["width"]

        status = row.locator("[data-ds-badge]")
        expect(status).to_have_text("Last confirmed at 2026-12-30 14:44 UTC")
        expect(status).to_have_class("ui-badge ok")
        expect(status).to_have_css("border-radius", "4px")
        expect(status).to_have_css("text-wrap-style", "balance")
        # Reproduce the narrow status area while keeping the real page and CSS.
        limit = page.add_style_tag(content="#ds-row-warehouse [data-ds-badge] { max-width: 158px; }")
        layout = status.evaluate("""
            badge => {
                const box = badge.getBoundingClientRect();
                const range = document.createRange();
                const walker = document.createTreeWalker(badge, NodeFilter.SHOW_TEXT);
                const lines = new Map();
                for (let text; text = walker.nextNode();) {
                    range.selectNodeContents(text);
                    for (const rect of range.getClientRects()) {
                        const line = lines.get(rect.top) ?? {left: rect.left, right: rect.right};
                        line.left = Math.min(line.left, rect.left);
                        line.right = Math.max(line.right, rect.right);
                        line.bottom = rect.bottom;
                        lines.set(rect.top, line);
                    }
                }
                return {
                    insets: [...lines.values()].map(line => ({
                        left: line.left - box.left, right: box.right - line.right,
                    })),
                    top: lines.keys().next().value - box.top,
                    bottom: box.bottom - [...lines.values()].at(-1).bottom,
                };
            }
        """)
        assert len(layout["insets"]) == 2
        for line in layout["insets"]:
            assert min(line.values()) >= 8
            assert line["left"] == pytest.approx(line["right"], abs=1)
        assert layout["top"] == pytest.approx(layout["bottom"], abs=1)

        limit.evaluate("style => style.remove()")
        page.set_viewport_size({"width": 810, "height": 900})
        parts = status.locator(".ds-status-part")
        expect(parts).to_have_text(["2026-12-30", "14:44 UTC"])
        count_lines = """
            part => {
                const range = document.createRange();
                range.selectNodeContents(part);
                return range.getClientRects().length;
            }
        """
        assert [part.evaluate(count_lines) for part in parts.all()] == [1, 1]

        row.evaluate("row => dsBadge(row, 'fail', 'Failed at 2026-12-30 14:55 UTC')")
        assert status.text_content() == "Failed at 2026-12-30 14:55 UTC"
        expect(parts).to_have_text(["2026-12-30", "14:55 UTC"])
        assert [part.evaluate(count_lines) for part in parts.all()] == [1, 1]

        row.evaluate("row => dsBadge(row, 'info', 'Testing…')")
        expect(status).to_have_text("Testing…")
        expect(parts).to_have_count(0)
        browser.close()
