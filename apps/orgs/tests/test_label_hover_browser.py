"""Clickable portal labels give feedback across the full box."""

import mimetypes
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from playwright.sync_api import expect, sync_playwright


@pytest.mark.django_db
def test_clickable_labels_highlight_without_moving(login, org_admin, org, member, make_group, attach_group):
    attach_group(member, make_group("Data team"))
    audit = f"/orgs/{org.slug}/settings/audit"
    members = f"/orgs/{org.slug}/settings/members"
    client = login(org_admin)
    pages = {path: client.get(path).content for path in (audit, members)}

    def respond(route):
        path = urlsplit(route.request.url).path
        if path in pages:
            route.fulfill(body=pages[path], content_type="text/html")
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
        page.goto("http://portal.test" + audit)
        page.evaluate("document.fonts.ready.then(() => undefined)")

        for selector in (".ui-pill:not(.active)", ".ui-pill.active"):
            pill = page.locator(selector).first
            original_box = pill.bounding_box()
            original_background = pill.evaluate("node => getComputedStyle(node).backgroundColor")
            # Move onto the padding so the test exercises the whole hit area.
            pill.hover(position={"x": 4, "y": original_box["height"] / 2})
            expect(pill).not_to_have_css("background-color", original_background)
            expect(pill).to_have_css("text-decoration-line", "none")
            expect(pill.locator(".n")).to_have_css("text-decoration-line", "none")
            assert pill.bounding_box() == original_box

        export = page.get_by_role("link", name="Export CSV")
        export.hover()
        expect(export).to_have_css("text-decoration-line", "none")

        # Reach the active filter with the keyboard from the preceding action.
        export.focus()
        page.keyboard.press("Tab")
        active = page.locator(".ui-pill.active")
        expect(active).to_be_focused()
        expect(active).to_have_css("outline-style", "solid")
        expect(active).to_have_css("outline-width", "2px")
        page.emulate_media(reduced_motion="reduce")
        durations = active.evaluate("node => getComputedStyle(node).transitionDuration")
        assert all(float(duration.strip().removesuffix("s")) < 0.001 for duration in durations.split(","))

        page.goto("http://portal.test" + members)
        badge = page.get_by_role("link", name="Data team")
        background = badge.evaluate("node => getComputedStyle(node).backgroundColor")
        badge.hover()
        expect(badge).not_to_have_css("background-color", background)
        expect(badge).to_have_css("text-decoration-line", "none")

        status = page.locator("span.ui-badge").first
        colors = status.evaluate("node => [getComputedStyle(node).backgroundColor, getComputedStyle(node).borderTopColor]")
        status.hover()
        expect(status).to_have_css("background-color", colors[0])
        expect(status).to_have_css("border-top-color", colors[1])

        text_link = page.get_by_role("link", name="permission groups", exact=True)
        text_link.hover()
        expect(text_link).to_have_css("text-decoration-line", "underline")
        browser.close()
