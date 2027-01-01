"""The portal catalogue presents built-in and custom source setup."""
import mimetypes
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from playwright.sync_api import expect, sync_playwright

from apps.core import roles
from apps.datasources.models import BETA_TYPES, DataSource, RepoDataSource

pytestmark = pytest.mark.django_db


def test_catalogue_uses_visible_source_types_and_local_icons(login, org_admin, org, studio, studio2, other_org):
    DataSource.objects.create(org=org, name="shared", type="google_sheets")
    DataSource.objects.create(studio=studio, name="shared", type="number")
    DataSource.objects.create(studio=studio2, name="other_studio", type="bigquery")
    DataSource.objects.create(org=other_org, name="other_org", type="file")
    RepoDataSource.objects.create(studio=studio, name="warehouse", type="postgres", config={})
    RepoDataSource.objects.create(studio=studio, name="retired", type="mysql", config={}, present=False)
    client = login(org_admin)
    listing = f"/s/{org.slug}/{studio.slug}/settings/datasources"
    response = client.get(listing)
    assert response.status_code == 200
    assert {row["name"] for row in response.context["rows"]} == {"shared", "warehouse"}
    assert [entry.kind for entry in response.context["recommended_connectors"]] == ["google_sheets", "file"]
    assert '/static/datasources/icons/number.svg' in response.content.decode()
    assert '/static/datasources/icons/postgres.svg' in response.content.decode()
    assert not client.get(listing + "?q=postgres").context["recommended_connectors"]

    response = client.get(listing + "/new?catalog=1")
    assert [entry.kind for entry in response.context["recommended_connectors"]] == ["google_sheets", "file"]
    groups = [response.context[key] for key in (
        "recommended_connectors", "available_connectors", "value_connectors",
    )]
    connectors = [connector for group in groups for connector in group]
    assert len({connector.kind for connector in connectors}) == len(connectors)
    assert {connector.kind for connector in connectors} == set(dict(DataSource.TYPES))
    assert all(finders.find(connector.icon) for connector in connectors)
    assert b"Add another" not in response.content

    org_response = client.get(f"/orgs/{org.slug}/settings/datasources/new?catalog=1")
    assert b"Add another" not in org_response.content
    assert [entry.kind for entry in org_response.context["recommended_connectors"]] == ["postgres", "file"]


@pytest.mark.parametrize("org_page", [False, True])
def test_supported_tiles_preselect_native_create_and_previews_never_save(login, org_admin, org, studio, org_page):
    client = login(org_admin)
    listing = (
        f"/orgs/{org.slug}/settings/datasources" if org_page
        else f"/s/{org.slug}/{studio.slug}/settings/datasources"
    )
    create = listing + "/new"
    scope = {"org": org} if org_page else {"studio": studio}
    DataSource.objects.create(**scope, name="app_metrics", type="firebase_analytics")
    catalogue = client.get(create + "?catalog=1")
    firebase, = [entry for entry in catalogue.context["available_connectors"] if entry.kind == "firebase_analytics"]
    assert firebase.query == "type=firebase_analytics"
    assert firebase.icon == "datasources/icons/firebase.svg"
    assert "ga4" in firebase.keywords.split()
    assert {entry.kind for entry in catalogue.context["available_connectors"] if entry.beta} == BETA_TYPES
    response = client.get(create + "?type=number")
    assert response.status_code == 200
    assert response.context["form"]["type"].value() == "number"
    assert response.context["selected_connector"].kind == "number"
    payload = {"name": "threshold", "type": "number", "value": "12"}
    for query in ("?catalog=1", "?preview=firebase", "?custom=1"):
        assert client.post(create + query, payload).status_code == 405
    assert client.get(create + "?type=firebase").status_code == 404
    assert client.get(create + "?preview=cloud/unknown").status_code == 404
    setup_url = create + "?type=firebase_analytics&q=ga4+mobile"
    for request in (client.get, client.head):
        response = request(create + "?preview=firebase&q=ga4+mobile")
        assert response.status_code == 302 and response.url == setup_url
    setup = client.get(setup_url)
    assert setup.context["form"]["type"].value() == "firebase_analytics"
    assert setup.context["form"].fixed_scope == ("org" if org_page else "studio")
    assert setup.context["catalogue_url"] == create + "?catalog=1&q=ga4+mobile"
    assert b"Google Analytics Data API" in setup.content
    assert b"Firebase Analytics (Preview)" not in setup.content
    for kind in BETA_TYPES:
        preview_url = create + f"?preview={kind}&q=mobile+app"
        setup_url = create + f"?type={kind}&q=mobile+app"
        assert client.post(preview_url, payload).status_code == 405
        for request in (client.get, client.head):
            response = request(preview_url)
            assert response.status_code == 302 and response.url == setup_url
        setup = client.get(setup_url)
        assert setup.context["selected_connector"].beta
        assert setup.context["form"]["type"].value() == kind
        assert b'id="ds-form"' in setup.content
    custom = client.get(create + "?custom=1&q=warehouse")
    assert b'id="ds-form"' not in custom.content
    assert custom.context["catalogue_url"] == create + "?catalog=1&q=warehouse"
    for kind in ("http_api", "secret"):
        setup = client.get(create + f"?type={kind}&from=custom&q=warehouse")
        assert setup.context["form"]["type"].value() == kind
        assert setup.context["form"].fixed_scope == ("org" if org_page else "studio")
        assert setup.context["custom_url"] == create + "?custom=1&q=warehouse"
    assert not DataSource.objects.filter(name="threshold").exists()
    response = client.post(create + "?type=number", payload)
    assert response.status_code == 302 and response.url == listing
    source = DataSource.objects.get(name="threshold")
    assert source.scope == ("org" if org_page else "studio")
    assert source.type == "number"


def test_catalogue_and_preview_keep_scope_authorization(login, member, org, studio, other_org, grant_studio):
    listing = f"/s/{org.slug}/{studio.slug}/settings/datasources"
    grant = grant_studio(member, studio, roles.DEVELOPER)
    client = login(member)
    assert client.get(listing + "/new?catalog=1").status_code == 403
    assert client.get(listing + "/new?preview=firebase").status_code == 403
    assert client.get(listing + "/new?type=firebase_analytics").status_code == 403
    assert client.get(listing + "/new?custom=1").status_code == 403
    grant.role = roles.ADMIN
    grant.save(update_fields=["role"])
    assert client.get(listing + "/new?catalog=1").status_code == 200
    assert client.get(listing + "/new?custom=1").status_code == 200
    assert client.get(f"/orgs/{org.slug}/settings/datasources/new?catalog=1").status_code == 403
    assert client.get(f"/orgs/{org.slug}/settings/datasources/new?custom=1").status_code == 403
    assert client.get(f"/orgs/{other_org.slug}/settings/datasources/new?preview=firebase").status_code in (403, 404)


def test_catalogue_search_preview_return_and_guided_form(login, org_admin, org, studio):
    client = login(org_admin)
    listing = f"/s/{org.slug}/{studio.slug}/settings/datasources"
    create = listing + "/new"
    catalogue = create + "?catalog=1"
    play_search = catalogue + "&q=google+play"
    unconfigured_play = client.get(play_search).content
    DataSource.objects.create(studio=studio, name="existing_warehouse", type="postgres")
    DataSource.objects.create(studio=studio, name="existing_play", type="google_play", description="Store acquisition")
    pages = {
        path: client.get(path).content
        for path in (listing, catalogue, catalogue + "&q=ga4", create + "?type=appsflyer",
                     create + "?type=firebase_analytics&q=ga4", create + "?type=file&q=csv", catalogue + "&q=no+such+integration",
                     create + "?custom=1&q=no+such+integration",
                     create + "?type=http_api&from=custom&q=no+such+integration")
    }

    pages[play_search] = unconfigured_play

    def check_play_tile(tile, width):
        tile.evaluate("(tile, width) => { tile.style.width = width + 'px'; }", width)
        layout = tile.evaluate("""tile => {
            const rect = selector => tile.querySelector(selector).getBoundingClientRect();
            const lines = selector => {
                const text = document.createRange();
                text.selectNodeContents(tile.querySelector(selector));
                return Array.from(text.getClientRects());
            };
            const title = lines("strong");
            const summary = lines(".muted");
            const badge = rect(".ds-connector-heading .ui-badge");
            const lastLine = title.at(-1);
            const center = box => box.y + box.height / 2;
            const tileBox = tile.getBoundingClientRect();
            return {
                width: tileBox.width,
                overflows: tile.scrollWidth > tile.clientWidth,
                titleLines: title.length,
                summaryLines: summary.length,
                inlineBadge: badge.left >= lastLine.right
                    && badge.top < lastLine.bottom && badge.bottom > lastLine.top,
                badgeAboveSummary: badge.bottom <= summary[0].top,
                iconOffset: center(rect(".ds-source-icon")) - center(tileBox),
                arrowOffset: center(rect(".ds-connector-arrow")) - center(tileBox),
            };
        }""")
        assert layout["width"] == pytest.approx(width, abs=1)
        assert not layout["overflows"]
        assert layout["inlineBadge"], f"Beta should follow the title at {width}px"
        assert layout["badgeAboveSummary"]
        assert layout["iconOffset"] == pytest.approx(0, abs=1)
        assert layout["arrowOffset"] == pytest.approx(0, abs=1)
        if width >= 250:
            assert layout["titleLines"] == layout["summaryLines"] == 1

    def respond(route):
        url = urlsplit(route.request.url)
        asset = finders.find(url.path.removeprefix("/static/")) if url.path.startswith("/static/") else None
        if asset:
            route.fulfill(body=Path(asset).read_bytes(), content_type=mimetypes.guess_type(asset)[0])
            return
        body = pages.get(url.path + ("?" + url.query if url.query else ""))
        if body is None:
            route.abort()
            return
        route.fulfill(body=body, content_type="text/html")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 950})
        page.add_init_script("localStorage.setItem('mgmt-theme', 'dark')")
        page.route("**/*", respond)
        page.goto("http://portal.test" + play_search)
        page.evaluate("document.fonts.ready")
        beta_tile = page.locator('[data-connector="google_play"]')
        expect(beta_tile.get_by_text("Added", exact=False)).to_have_count(0)
        for width in (240, 250, 265):
            check_play_tile(beta_tile, width)
        page.goto("http://portal.test" + listing)
        expect(page.locator("#ds-row-existing_play").get_by_text("Beta", exact=True).filter(visible=True)).to_have_count(1)
        expect(page.get_by_role("link", name="Explore all")).to_have_attribute("href", catalogue)
        expect(page.get_by_role("link", name="Custom connector", exact=True)).to_have_attribute("href", create + "?custom=1")
        page.get_by_role("link", name="Add data source", exact=True).press("Enter")
        beta_tile = page.locator('[data-connector="google_play"]')
        expect(beta_tile.get_by_text("Beta", exact=True)).to_be_visible()
        expect(beta_tile).to_have_attribute("href", "http://portal.test" + create + "?type=google_play")
        expect(page.locator("[data-connector]").get_by_text("Added", exact=False)).to_have_count(0)
        expect(page.locator("[data-connector]").get_by_text("Add another", exact=True)).to_have_count(0)
        for width in (250, 265):
            check_play_tile(beta_tile, width)
        beta_tile.evaluate("tile => { tile.style.width = ''; }")
        for viewport_width in (1366, 1440, 390):
            layout_page = browser.new_page(viewport={"width": viewport_width, "height": 950})
            layout_page.route("**/*", respond)
            layout_page.goto("http://portal.test" + catalogue)
            layout_page.evaluate("document.fonts.ready")
            layout = layout_page.locator(".ds-connector-tile:visible").evaluate_all("""tiles => {
                const boxes = tiles.map(tile => tile.getBoundingClientRect());
                return {
                    rows: new Set(boxes.map(box => box.top)).size,
                    heights: boxes.map(box => box.height),
                    fits: tiles.every(tile => tile.scrollWidth <= tile.clientWidth
                        && tile.scrollHeight <= tile.clientHeight),
                };
            }""")
            assert layout["rows"] > 1
            heights = layout["heights"]
            assert max(heights) == pytest.approx(min(heights), abs=0.1), f"{viewport_width}px: card heights {sorted(set(heights))}"
            assert layout["fits"]
            layout_page.close()
        preview_tile = page.locator('[data-connector="vercel"]')
        before_hover = preview_tile.evaluate("tile => getComputedStyle(tile).borderColor")
        preview_tile.hover()
        assert preview_tile.evaluate("""tile => [tile, ...tile.querySelectorAll('*')].every(
            element => getComputedStyle(element).textDecorationLine === 'none')""")
        assert preview_tile.evaluate("tile => getComputedStyle(tile).borderColor") != before_hover
        preview_tile.press("Shift+Tab")
        assert page.evaluate("""() => {
            const element = document.activeElement;
            return element.matches('[data-connector]:focus-visible') && getComputedStyle(element).outlineStyle !== 'none';
        }""")
        existing_tile = page.locator('[data-connector="postgres"]')
        existing_tile.evaluate("tile => { tile.style.width = '260px'; }")
        assert existing_tile.locator("strong").evaluate("""title => {
            const text = document.createRange();
            text.selectNodeContents(title);
            return text.getClientRects().length === 1;
        }""")
        page.locator('[data-connector="appsflyer"]').press("Enter")
        expect(page.locator("[data-ds-guide-name]")).to_have_text("AppsFlyer")
        expect(page.locator("[data-ds-guide-beta]")).to_be_visible()
        expect(page.get_by_label("AppsFlyer app ID")).to_be_visible()
        expect(page.get_by_label("Access token", exact=False)).to_be_visible()
        page.get_by_role("link", name="All source types").click()
        search = page.get_by_role("searchbox", name="Search connectors")
        search.fill("no such integration")
        expect(page.get_by_text("No matching providers or source types.")).to_be_visible()
        custom = page.get_by_role("link", name="Custom connector")
        expect(custom).to_be_visible()
        custom.press("Enter")
        expect(page.get_by_role("heading", name="Use your own Python code")).to_be_visible()
        http_card = page.get_by_role("region", name="Connect an HTTPS API")
        python_card = page.get_by_role("region", name="Use your own Python code")
        http_box = http_card.bounding_box()
        python_box = python_card.bounding_box()
        assert http_box["y"] == python_box["y"]
        assert http_box["x"] + http_box["width"] < python_box["x"]
        assert http_box["width"] == pytest.approx(python_box["width"], abs=1)
        for card in (http_card, python_card):
            icon = card.locator(".ds-source-icon").bounding_box()
            heading = card.get_by_role("heading").bounding_box()
            description = card.locator(":scope > p").bounding_box()
            assert heading["x"] > icon["x"] + icon["width"]
            assert heading["y"] + heading["height"] / 2 == pytest.approx(icon["y"] + icon["height"] / 2, abs=1)
            assert description["x"] == icon["x"]
            assert description["y"] > icon["y"] + icon["height"]
        # At this width the option descriptions wrap to different heights.
        page.set_viewport_size({"width": 1150, "height": 950})
        http_summary = http_card.locator("summary")
        python_summary = python_card.locator("summary")
        summary_y = http_summary.bounding_box()["y"]
        assert summary_y == python_summary.bounding_box()["y"]
        assert http_card.get_by_role("link").bounding_box()["y"] == python_card.get_by_role("link").bounding_box()["y"]
        http_height = http_card.bounding_box()["height"]
        python_height = python_card.bounding_box()["height"]
        http_summary.press("Enter")
        expect(http_card.locator("details")).to_have_attribute("open", "")
        assert http_card.bounding_box()["height"] > http_height
        assert python_card.bounding_box()["height"] == python_height
        assert http_summary.bounding_box()["y"] == python_summary.bounding_box()["y"] == summary_y
        page.set_viewport_size({"width": 1440, "height": 950})
        page.get_by_role("link", name="Set up HTTP API").click()
        expect(page.get_by_label("Type", exact=True)).to_have_value("http_api")
        expect(page.get_by_label("Base URL (HTTPS)")).to_be_visible()
        page.get_by_role("link", name="Custom connector").click()
        page.get_by_role("link", name="All source types").click()
        expect(search).to_have_value("no such integration")
        search.fill("ga4")
        expect(page.locator("[data-connector]:visible")).to_have_count(1)
        built_ins = page.get_by_role("region", name="Built-in connectors", exact=True)
        tile = built_ins.locator('[data-connector="firebase_analytics"]')
        expect(tile).to_be_visible()
        expect(tile.get_by_text("Beta", exact=True)).to_have_count(0)
        tile.press("Enter")
        expect(page).to_have_url("http://portal.test" + create + "?type=firebase_analytics&q=ga4")
        expect(page.locator("[data-ds-guide-name]")).to_have_text("Firebase Analytics")
        expect(page.locator("[data-ds-guide-text]")).to_contain_text("Google Analytics Data API")
        expect(page.get_by_label("Type", exact=True)).to_have_value("firebase_analytics")
        expect(page.get_by_label("GA4 property ID")).to_be_visible()
        expect(page.get_by_label("GA4 app stream ID")).to_be_visible()
        expect(page.get_by_label("Service account JSON")).to_be_visible()
        expect(page.get_by_label("Access token", exact=False)).to_be_hidden()
        page.get_by_role("link", name="All source types").click()
        expect(search).to_have_value("ga4")
        search.fill("csv")
        page.get_by_role("link", name="Data file", exact=False).press("Enter")
        expect(page.get_by_label("Type", exact=True)).to_have_value("file")
        expect(page.locator("[data-ds-guide-text]")).to_contain_text("portal upload")
        page.get_by_label("Path in the studio project").fill("reports/sales/data.csv")
        page.get_by_label("Allow replacing this file from the portal").check()
        expect(page.locator("#ds-git-warning")).to_be_visible()
        page.get_by_label("Type", exact=True).select_option("google_sheets")
        expect(page.locator("[data-ds-guide-name]")).to_have_text("Google Sheets")
        expect(page.locator("[data-ds-guide-text]")).to_contain_text("spreadsheet URL or ID")
        expect(page.get_by_label("Spreadsheet URL or ID")).to_be_visible()
        expect(page.locator('[data-f="path"] .helptext')).to_be_hidden()
        expect(page.locator("#ds-git-warning")).to_be_hidden()
        page.goto("http://portal.test" + create + "?type=appsflyer")
        page.locator('[name="access_token"]').fill("synthetic-draft-key")
        page.get_by_label("Type", exact=True).select_option("http_api")
        expect(page.locator('[name="access_token"]')).to_have_value("")
        expect(page.locator("[data-ds-guide-beta]")).to_be_hidden()
        page.get_by_label("Type", exact=True).select_option("stripe")
        expect(page.locator('[name="access_token"]')).to_have_value("")
        expect(page.locator("[data-ds-guide-beta]")).to_be_visible()
        browser.close()
