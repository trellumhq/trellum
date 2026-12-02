from pathlib import Path
import re

import pytest
from playwright.sync_api import expect, sync_playwright

from apps.alerts.tests.test_views import _form

pytestmark = pytest.mark.django_db
ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("success", [True, False])
def test_rendered_alert_edit_preserves_scroll_focus_draft_and_duplicate_submit(rule, login, success):
    url = f"/s/{rule.org.slug}/{rule.studio.slug}/alerts/{rule.pk}/edit"
    html = login(rule.created_by).get(url).content.decode()
    html = html.replace('<form method="post" id="alertForm"',
                        '<div style="height:900px"></div><form method="post" id="alertForm"')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.route("https://example.test" + url, lambda route: route.fulfill(body=html, content_type="text/html"))
        page.goto("https://example.test" + url)
        page.add_script_tag(content=(ROOT / "static/settings-forms.js").read_text(encoding="utf-8"))
        pending = []
        page.route("https://example.test" + url, lambda route: pending.append(route))
        page.locator('[name="notification_policy"]').select_option("transition")
        page.locator('[name="instructions"]').fill("EUR net drain over 48 hours")
        page.locator('[name="instructions"]').focus()
        page.evaluate("window.marker = document; window.scrollTo(0, 850)")
        before = page.evaluate("scrollY")
        page.locator("#alertForm").evaluate("f => { f.requestSubmit(); f.requestSubmit(); }")
        page.wait_for_timeout(50)
        assert len(pending) == 1
        if success:
            pending[0].fulfill(json={"ok": True, "message": "Saved."})
            expect(page.locator("#alertForm [data-settings-dirty-status]")).to_have_text("Saved.")
        else:
            pending[0].fulfill(status=400, json={"ok": False, "message": "Invalid draft.",
                                               "errors": {"instructions": ["Specify coverage."]}})
            expect(page.locator('[name="instructions"]')).to_have_attribute("aria-invalid", "true")
        assert page.evaluate("document === window.marker")
        assert abs(page.evaluate("scrollY") - before) < 2
        assert page.evaluate("document.activeElement.name") == "instructions"
        assert page.locator('[name="notification_policy"]').input_value() == "transition"
        assert page.locator('[name="instructions"]').input_value() == "EUR net drain over 48 hours"
        browser.close()


def test_enhanced_alert_edit_and_native_save_share_validation(rule, login):
    url = f"/s/{rule.org.slug}/{rule.studio.slug}/alerts/{rule.pk}/edit"
    client = login(rule.created_by)
    enhanced = {"HTTP_X_TRELLUM_FORM": "1", "HTTP_ACCEPT": "application/json"}
    response = client.post(url, _form(rule, notification_policy="transition"), **enhanced)
    assert response.status_code == 200 and response.json()["ok"]
    rule.refresh_from_db()
    assert rule.notification_policy == "transition"
    response = client.post(url, _form(rule, notification_policy="invalid"), **enhanced)
    assert response.status_code == 400 and "notification_policy" in response.json()["errors"]
    native = client.post(url, _form(rule, notification_policy="invalid"))
    assert native.status_code == 200 and "notification_policy" in native.context["form"].errors
    rule.refresh_from_db()
    assert rule.notification_policy == "transition"


def test_canceling_delivery_reconciliation_sends_no_request(rule, login, settings):
    from apps.alerts.tests.test_condition_semantics import unresolved_claim
    settings.CSP_REPORT_ONLY = False
    unresolved_claim(rule)
    url = f"/s/{rule.org.slug}/{rule.studio.slug}/alerts/{rule.pk}"
    response = login(rule.created_by).get(url)
    csp = response.headers["Content-Security-Policy"]
    html = response.content.decode()
    mgmt_js = (ROOT / "static/management.js").read_text(encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.route(
            "https://example.test" + url,
            lambda route: route.fulfill(body=html, content_type="text/html", headers={"Content-Security-Policy": csp}),
        )
        page.route(
            re.compile(r"https://example\.test/static/.*management.*\.js(\?.*)?$"),
            lambda route: route.fulfill(body=mgmt_js, content_type="application/javascript"),
        )
        csp_errors = []
        page.on("console", lambda msg: csp_errors.append(msg.text) if msg.type == "error" and "Content Security Policy" in msg.text else None)
        page.goto("https://example.test" + url)
        requests = []
        page.on("request", lambda request: requests.append(request.method))
        page.on("dialog", lambda dialog: dialog.dismiss())
        page.get_by_role("button", name="Confirm nothing was accepted").click()
        assert "POST" not in requests and page.url == "https://example.test" + url
        assert not csp_errors, csp_errors
        browser.close()


def test_alerts_new_csp_schedule_toggle_double_submit_and_preview_status(rule, login, settings):
    settings.CSP_REPORT_ONLY = False
    base = f"/s/{rule.org.slug}/{rule.studio.slug}/alerts"
    url = f"{base}/new"
    response = login(rule.created_by).get(url)
    csp = response.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "script-src 'self' 'unsafe-inline'" not in csp
    html = response.content.decode()
    scripts = {
        name: (ROOT / "static" / name).read_text(encoding="utf-8")
        for name in ("alert-editor.js", "management.js", "settings-forms.js", "choice-picker.js", "recipient-picker.js")
    }
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.route(
            "https://example.test" + url,
            lambda route: route.fulfill(body=html, content_type="text/html", headers={"Content-Security-Policy": csp}),
        )
        def _js_route(content):
            return lambda route: route.fulfill(body=content, content_type="application/javascript")

        for name, body in scripts.items():
            page.route(
                re.compile(rf"https://example\.test/static/.*{re.escape(name)}(\?.*)?$"),
                _js_route(body),
            )
        csp_errors, pageerrors = [], []
        page.on("pageerror", lambda err: pageerrors.append(str(err)))
        page.on("console", lambda msg: csp_errors.append(msg.text) if msg.type == "error" and ("Content Security Policy" in msg.text or "Refused to" in msg.text) else None)
        page.goto("https://example.test" + url)
        assert not csp_errors and not pageerrors, (csp_errors, pageerrors)

        # Default trigger is after_build: schedule inputs must be hidden and disabled under CSP.
        expect(page.locator("[data-schedule]").first).to_be_hidden()
        assert page.locator('[name="freq"]').is_disabled()

        # Premature "Draft changed" status must NOT appear when typing before any preview.
        page.locator('[name="name"]').fill("New alert")
        expect(page.locator("[data-alert-preview-status]")).to_have_count(0)

        # Non-JSON error from preview must not leak raw SyntaxError parser internals.
        posts = []
        def handle_post(route):
            post_data = route.request.post_data or ""
            posts.append(post_data)
            if "action=preview" in post_data or 'name="action"\r\n\r\npreview' in post_data:
                route.fulfill(status=500, body="<html><body>Server Error</body></html>", content_type="text/html")
            else:
                route.fulfill(status=302, headers={"Location": base})

        page.route("https://example.test" + url, handle_post)
        page.locator("[data-alert-preview]").click()
        expect(page.locator("[data-alert-preview-status]")).to_have_text("Could not test this draft. Please try again.")

        # Switching to schedule enables schedule fields.
        page.locator('input[name="trigger"][value="schedule"]').check()
        expect(page.locator('[name="freq"]')).to_be_visible()
        expect(page.locator('[name="freq"]')).to_be_enabled()

        # Double submitting Create alert sends only one POST.
        posts.clear()
        page.locator("#alertForm").evaluate("""f => {
            const btn = f.querySelector('button.ui-btn.primary[type="submit"]');
            f.requestSubmit(btn);
            f.requestSubmit(btn);
        }""")
        page.wait_for_timeout(50)
        assert len(posts) == 1
        assert not csp_errors and not pageerrors
        browser.close()


def test_alerts_list_delete_confirm_under_enforced_csp(rule, login, settings):
    settings.CSP_REPORT_ONLY = False
    url = f"/s/{rule.org.slug}/{rule.studio.slug}/alerts"
    response = login(rule.created_by).get(url)
    csp = response.headers["Content-Security-Policy"]
    html = response.content.decode()
    mgmt_js = (ROOT / "static/management.js").read_text(encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.route(
            "https://example.test" + url,
            lambda route: route.fulfill(body=html, content_type="text/html", headers={"Content-Security-Policy": csp}),
        )
        page.route(
            re.compile(r"https://example\.test/static/.*management.*\.js(\?.*)?$"),
            lambda route: route.fulfill(body=mgmt_js, content_type="application/javascript"),
        )
        requests = []
        page.on("request", lambda req: requests.append((req.method, req.url)))
        dialogs = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        page.goto("https://example.test" + url)
        page.get_by_role("button", name="Delete").click()
        assert len(dialogs) == 1
        assert not any(m == "POST" for m, _ in requests)
        browser.close()


def test_alert_detail_test_now_shows_animated_feedback_under_enforced_csp(rule, login, settings):
    settings.CSP_REPORT_ONLY = False
    url = f"/s/{rule.org.slug}/{rule.studio.slug}/alerts/{rule.pk}"
    response = login(rule.created_by).get(url)
    csp = response.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "script-src 'self' 'unsafe-inline'" not in csp
    html = response.content.decode()
    script = (ROOT / "static/alert-detail.js").read_text(encoding="utf-8")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.route(
            "https://example.test" + url,
            lambda route: route.fulfill(body=html, content_type="text/html", headers={"Content-Security-Policy": csp}),
        )
        page.route(
            re.compile(r"https://example\.test/static/.*alert-detail.*\.js(\?.*)?$"),
            lambda route: route.fulfill(body=script, content_type="application/javascript"),
        )
        posts = []

        def _handle_test_post(route):
            posts.append(route.request.method)
            route.fulfill(status=204)

        page.route(
            f"https://example.test{url}/test",
            _handle_test_post,
        )
        pageerrors = []
        csp_errors = []
        page.on("pageerror", lambda err: pageerrors.append(str(err)))
        page.on(
            "console",
            lambda msg: csp_errors.append(msg.text)
            if msg.type == "error"
            and ("Content Security Policy" in msg.text or "Refused to" in msg.text)
            else None,
        )

        page.goto("https://example.test" + url)
        btn = page.locator("form[data-test-now] button[type='submit']")
        btn.click(no_wait_after=True)
        pending_row = page.locator("[data-al-pending]")
        expect(pending_row).to_be_visible()
        page.locator("form[data-test-now]").evaluate("f => f.requestSubmit()")
        page.wait_for_timeout(50)

        assert not pageerrors and not csp_errors, (pageerrors, csp_errors)
        assert posts == ["POST"]
        expect(btn).to_be_disabled()
        expect(btn).to_have_attribute("aria-busy", "true")
        expect(btn).to_contain_text("Testing\u2026")
        expect(btn.locator(".al-spin")).to_be_visible()

        expect(pending_row).to_be_visible()
        expect(pending_row).to_contain_text("Testing alert rule\u2026")
        expect(pending_row.locator(".al-spin")).to_be_visible()
        expect(page.locator("[data-al-empty]")).to_be_hidden()
        browser.close()
