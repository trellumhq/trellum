"""Run with Playwright and Chrome against a static export: python tests/check_homepage.py dist."""

import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect, sync_playwright


def check_authoring_paths(page: Page) -> None:
    flow = page.locator("#git-flow")
    tabs = flow.locator("[data-path]")
    expect(tabs).to_have_count(4)
    panels = flow.locator("div.terminal, .routes")
    expect(panels).to_have_count(2)
    measure = "els => els.map(el => [el.offsetTop, el.offsetHeight])"
    initial = panels.evaluate_all(measure)
    page.evaluate("navigator.clipboard.writeText = async text => { window.copiedRecipe = text }")
    recipes = set()
    for tab in tabs.all():
        tab.click()
        expect(tab).to_have_attribute("aria-pressed", "true")
        recipe = flow.locator("#recipe pre:not([inert])").inner_text()
        assert recipe and recipe not in recipes
        recipes.add(recipe)
        flow.locator("#copyRecipe").click()
        assert page.evaluate("window.copiedRecipe") == recipe
        layout = panels.evaluate_all(measure)
        assert layout == initial, (tab.inner_text(), initial, layout)


def check_feature_image(page: Page) -> str:
    image = page.locator("#featureImg")
    expect(image).to_be_visible()
    image.evaluate("img => img.decode()")
    assert image.evaluate("img => img.naturalWidth >= 1280")
    return image.evaluate("img => img.currentSrc")


def check_homepage(root: Path) -> None:
    def serve(route):
        path = urlsplit(route.request.url).path
        asset = (root / (path.lstrip("/") or "index.html")).resolve()
        if not asset.is_relative_to(root) or not asset.is_file():
            route.fulfill(status=404)
        else:
            route.fulfill(path=asset)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1440, "height": 940})
        errors = []
        page.on("pageerror", lambda error: errors.append(error))
        page.route("https://site.test/**", serve)
        page.goto("https://site.test/")
        chapters = page.locator("#scenes button")
        expect(chapters).to_have_count(9)
        page.locator('[data-tour="1"]').click()
        expect(chapters).to_have_count(14)
        expect(page.locator("video track")).to_have_attribute("kind", "captions")
        chapters.first.press("ArrowRight")
        expect(chapters.nth(1)).to_be_focused()

        page.locator('[data-source="1"]').click()
        expect(page.locator("#reader")).to_contain_text("read_source")
        page.locator("#joinButton").click()
        expect(page.locator("#joined")).to_be_visible()
        page.locator("#north").click()
        page.locator("#evidence").click()
        page.locator("#zoom").press("Enter")
        page.locator("#flip").get_by_role("button", name="Revision").click()
        expect(page.locator("#zoom")).to_have_attribute("aria-pressed", "true")
        page.locator("#big").evaluate("img => img.decode()")
        page.set_viewport_size({"width": 844, "height": 390})
        expect(page.locator("#flip")).to_be_in_viewport(ratio=1)
        page.keyboard.press("Escape")
        page.set_viewport_size({"width": 1440, "height": 940})
        check_authoring_paths(page)
        page.set_viewport_size({"width": 390, "height": 844})
        check_authoring_paths(page)
        page.set_viewport_size({"width": 1440, "height": 940})
        page.locator("#advance").click()
        expect(page.locator("#measure")).to_contain_text("Direct 26%")
        page.locator('[data-device="1"]').click()
        expect(page.locator("#rate")).to_have_text("5.24%")
        page.locator('[data-device="0"]').click()
        expect(page.locator("#rate")).to_have_text("1.80%")
        features = page.locator("#features .features button")
        expect(features).to_have_count(9)
        for feature in features.all():
            feature.click()
            check_feature_image(page)
        variants = page.locator("#featureVariants button")
        for label in ("Email & PDF delivery", "Live queries"):
            features.filter(has_text=label).click()
            expect(variants.first).to_have_attribute("aria-pressed", "true")
            first = check_feature_image(page)
            assert page.locator("#samplePdf").is_visible() == (label == "Email & PDF delivery")
            variants.nth(1).click()
            expect(variants.first).to_have_attribute("aria-pressed", "false")
            expect(variants.nth(1)).to_have_attribute("aria-pressed", "true")
            assert check_feature_image(page) != first, label
            page.locator("#features .shot").click()
            expect(page.locator("#big")).to_have_attribute("src", check_feature_image(page))
            page.keyboard.press("Escape")
        assert page.locator("#governance ul li:visible").count() >= 8
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    check_homepage(Path(sys.argv[1]).resolve())
