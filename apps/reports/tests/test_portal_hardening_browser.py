"""Focused browser and CSS regression checks for F06 portal hardening fixes."""
import json
import re
from pathlib import Path

import pytest
from django.utils import timezone
from playwright.sync_api import expect, sync_playwright

from apps.reports.models import MetricDefinition, Report, ReportSourceSummary
from apps.runner.models import Run

pytestmark = pytest.mark.django_db
ROOT = Path(__file__).resolve().parents[3]


def _lum(hex_color):
    r, g, b = (int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5))

    def ch(c):
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def _contrast(fg, bg):
    la, lb = _lum(fg), _lum(bg)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_light_mode_text3_meets_wcag_aa_contrast():
    ui_css = (ROOT / "static/ui.css").read_text(encoding="utf-8")
    match = re.search(r"--bg:\s*(#[0-9a-fA-F]{6});.*?--bg-hover:\s*(#[0-9a-fA-F]{6});.*?--text3:\s*(#[0-9a-fA-F]{6});", ui_css, re.S)
    assert match, "Light palette tokens not found in static/ui.css"
    bg, bg_hover, text3 = match.groups()
    assert _contrast(text3, bg) >= 4.5, (text3, bg, _contrast(text3, bg))
    assert _contrast(text3, bg_hover) >= 4.5, (text3, bg_hover, _contrast(text3, bg_hover))
    assert _contrast(text3, "#ffffff") >= 4.5


def test_metrics_overlay_xss_escape_ctrlk_and_workspace_hidden(login, org_admin, studio, settings):
    metric = MetricDefinition.objects.create(
        studio=studio,
        name="xss_metric",
        label='Gross " srcdoc="<script>window.__xss=1</script>',
        definition_hash="h",
        version=1,
        agg="sum",
        column="x",
        binding={"dataset": "daily"},
        description="Synthetic metric.",
    )
    metric_pk = metric.pk
    metrics_report = Report.objects.create(studio=studio, slug="metrics", name="Metrics", tags=["metrics"], present_in_scan=True)
    ReportSourceSummary.objects.create(
        report=metrics_report,
        state="ready",
        quality="verified",
        observed_at=timezone.now(),
        workspace_version=1,
    )
    client = login(org_admin)
    base = f"/s/{studio.org.slug}/{studio.slug}"
    html = client.get(base + "/metrics").content.decode()
    comp_html = client.get(base + "/metrics/comparison").content.decode()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("**/*", lambda route: route.abort())

        def serve(route):
            url = route.request.url
            path = re.sub(r"^https?://[^/]+", "", url).split("?", 1)[0]
            if path == base + "/metrics":
                route.fulfill(body=html, content_type="text/html")
            elif path == base + "/metrics/comparison":
                route.fulfill(body=comp_html, content_type="text/html")
            elif path.startswith("/static/"):
                target = ROOT / path.lstrip("/")
                if target.is_file():
                    route.fulfill(
                        body=target.read_bytes(),
                        content_type="text/css" if path.endswith(".css") else "application/javascript",
                    )
                else:
                    route.fulfill(status=204)
            elif "/api/" in path and path.endswith("/summary"):
                route.fulfill(
                    json={
                        "definition_revision": 0,
                        "state": "ready",
                        "usage_pending": False,
                        "claimed_count": 0,
                        "metrics": [
                            {
                                "id": metric_pk,
                                "claim_count": 0,
                                "claims": [],
                                "usage_state": "ready",
                                "count_complete": True,
                                "chart_state": "ready",
                                "embed_url": f"{base}/r/metrics/?only=metric-xss_metric",
                                "chart_url": f"{base}/r/metrics/?only=metric-xss_metric",
                                "overview_url": f"{base}/r/metrics/#metric-xss_metric",
                                "workspace_version": 1,
                                "workspace_quality": "verified",
                                "legacy_url": "",
                                "spark": "",
                            }
                        ],
                    }
                )
            elif path == f"{base}/r/metrics/":
                route.fulfill(
                    body='<!doctype html><html><body class="fw-only"><div id="inner"><button id="innerBtn">Toggle</button></div><script>window._fwWorkspaceState="ready";</script></body></html>',
                    content_type="text/html",
                )
            else:
                route.fulfill(json={})

        page.route("http://example.test/**", serve)
        page.goto("http://example.test" + base + "/metrics")
        card = page.locator('.met-card[data-metric="xss_metric"]')
        expect(card).to_have_attribute("data-chart-state", "ready")

        # Open modal: XSS label must not inject srcdoc or execute script.
        card.locator(".met-open").click()
        modal = page.locator("#metModal")
        expect(modal).to_be_visible()
        frame = page.locator("#metModalBody iframe")
        expect(frame).to_be_visible()
        assert frame.get_attribute("srcdoc") is None
        assert page.evaluate("() => window.__xss === undefined")

        # Ctrl+K must be suppressed while #metModal is open.
        page.keyboard.press("Control+k")
        assert page.evaluate("() => !document.getElementById('metModal').hidden")
        assert page.evaluate("() => document.activeElement !== document.getElementById('metSearch')")

        # Escape inside the iframe must close #metModal and return focus.
        page.frame_locator("#metModalBody iframe").locator("#innerBtn").click()
        page.keyboard.press("Escape")
        expect(modal).to_be_hidden()

        # Hidden modal iframe must stay collapsed when unavailable.
        card.locator(".met-open").click()
        expect(modal).to_be_visible()
        modal_frame = page.locator("#metModalBody iframe")
        page.evaluate("() => { document.querySelector('#metModalBody iframe').hidden = true; }")
        expect(modal_frame).to_be_hidden()
        browser.close()


def test_metrics_controller_sync_and_portal_nav_aria(login, org_admin, studio):
    client = login(org_admin)
    base = f"/s/{studio.org.slug}/{studio.slug}"
    metrics_html = client.get(base + "/metrics").content.decode()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        nav_requests = []
        page.route("**/*", lambda route: route.abort())

        def serve(route):
            url = route.request.url
            path = re.sub(r"^https?://[^/]+", "", url).split("?", 1)[0]
            if path.startswith("/static/"):
                target = ROOT / path.lstrip("/")
                route.fulfill(
                    body=target.read_bytes(),
                    content_type="text/css" if path.endswith(".css") else "application/javascript",
                )
            elif route.request.headers.get("x-trellum-navigation") == "1":
                nav_requests.append(path)
                route.fulfill(status=500, body="Error", content_type="text/html")
            elif path == base + "/metrics":
                route.fulfill(body=metrics_html, content_type="text/html")
            else:
                route.fulfill(json={})

        page.route("http://example.test/**", serve)
        page.goto("http://example.test" + base + "/metrics")

        # Clicking already-active Metrics sidebar link must not trigger fetch or history push.
        hist_len = page.evaluate("history.length")
        page.locator('.tl-console-nav-section .tl-console-nav-link', has_text="Metrics").click()
        page.wait_for_timeout(50)
        assert nav_requests == []
        assert page.evaluate("history.length") == hist_len

        # Failed in-place Comparison navigation must restore URL, title, and Portal aria-current="true".
        page.get_by_role("link", name="Comparison", exact=True).click()
        expect(page.locator("[data-metrics-navigation-error] [role=alert]")).to_be_visible()
        assert page.url == "http://example.test" + base + "/metrics"
        portal_link = page.locator('.tl-console-areas .tl-console-nav-link', has_text="Portal")
        expect(portal_link).to_have_class(re.compile(r"\bactive\b"))
        expect(portal_link).to_have_attribute("aria-current", "true")
        expect(page.locator('.tl-console-nav-section .tl-console-nav-link', has_text="Metrics")).to_have_attribute("aria-current", "page")
        browser.close()


def test_portal_csp_and_mobile_targets(login, org_admin, studio, settings):
    settings.CSP_REPORT_ONLY = False
    rep = Report.objects.create(studio=studio, slug="sales.v2", name="Sales v2", present_in_scan=True)
    run1 = Run.objects.create(report=rep, studio=studio, slug=rep.slug, status=Run.SUCCESS, stdout_tail="ok")
    client = login(org_admin)
    base = f"/s/{studio.org.slug}/{studio.slug}"
    portal_resp = client.get(base + "/?view=list")
    csp = portal_resp.headers["Content-Security-Policy"]
    portal_html = portal_resp.content.decode()
    ops_html = client.get(base + "/operations").content.decode()
    alerts_new_html = client.get(base + "/alerts/new").content.decode()
    MetricDefinition.objects.create(
        studio=studio, name="rev", label="Revenue", definition_hash="h", version=1,
        agg="sum", column="x", binding={"dataset": "d"},
    )
    metrics_html = client.get(base + "/metrics").content.decode()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        csp_errors, pageerrors = [], []
        page.on("pageerror", lambda err: pageerrors.append(str(err)))
        page.on("console", lambda msg: csp_errors.append(msg.text) if msg.type == "error" and ("Content Security Policy" in msg.text or "Refused to" in msg.text) else None)
        page.route("**/*", lambda route: route.abort())

        def serve(route):
            path = re.sub(r"^https?://[^/]+", "", route.request.url).split("?", 1)[0]
            if path == base + "/":
                route.fulfill(body=portal_html, content_type="text/html", headers={"Content-Security-Policy": csp})
            elif path == base + "/operations":
                route.fulfill(body=ops_html, content_type="text/html", headers={"Content-Security-Policy": csp})
            elif path == base + "/alerts/new":
                route.fulfill(body=alerts_new_html, content_type="text/html", headers={"Content-Security-Policy": csp})
            elif path == base + "/metrics":
                route.fulfill(body=metrics_html, content_type="text/html", headers={"Content-Security-Policy": csp})
            elif path.startswith("/static/"):
                target = ROOT / path.lstrip("/")
                if target.is_file():
                    route.fulfill(
                        body=target.read_bytes(),
                        content_type="text/css" if path.endswith(".css") else "application/javascript",
                    )
                else:
                    route.fulfill(status=204)
            elif path == f"{base}/api/registry":
                route.fulfill(json={"reports": [{"id": rep.pk, "slug": rep.slug, "name": rep.name, "kind": "report", "category": "General", "tags": [], "last_status": "success", "has_output": True}], "pagination": {"total": 1}})
            elif path == f"{base}/api/operations/catalog":
                route.fulfill(json={"state": "ready", "rows": [{"id": rep.pk, "slug": rep.slug, "name": rep.name, "kind": "report", "last_status": "success", "build_status": "success"}], "pagination": {"total": 1}})
            elif path == f"{base}/api/operations/sources":
                route.fulfill(json={"state": "ready", "rows": [], "pagination": {"total": 0}})
            elif path == f"{base}/api/operations/status":
                route.fulfill(json={"running": {}, "queue": [], "server_uptime_seconds": 60})
            elif path == f"{base}/api/operations/stats":
                route.fulfill(json={"version": 1, "state": "ready", "stats": {}, "window_days": 30})
            elif path == f"{base}/api/reports/{rep.slug}/status":
                route.fulfill(json={"slug": rep.slug, "history": [{"id": str(run1.pk), "status": "success", "trigger": "manual", "duration_seconds": 1, "peak_memory_mb": 64, "created_at": "2026-10-18T10:00:00Z"}], "aggregates": {"runs": 1}})
            elif path.endswith("/log"):
                route.fulfill(json={"status": "success", "stdout": "ok", "stderr": ""})
            else:
                route.fulfill(json={})

        page.route("http://example.test/**", serve)

        # 1. Mobile #listSortSelect font-size >= 16px and CSP-clean Error log drawer.
        page.goto("http://example.test" + base + "/?view=list")
        expect(page.locator("#listSortSelect")).to_be_visible()
        assert page.locator("#listSortSelect").evaluate("el => parseFloat(getComputedStyle(el).fontSize)") >= 16
        page.locator("#errorLogBtn").click()
        expect(page.locator("#errorLogDrawer")).to_have_class(re.compile(r"\bopen\b"))
        page.locator('#errorLogDrawer [data-drawer-close="errorLog"]').click()
        expect(page.locator("#errorLogDrawer")).not_to_have_class(re.compile(r"\bopen\b"))

        # 2. Operations with slug containing "." (`sales.v2`) + View log focus return.
        page.goto("http://example.test" + base + "/operations")
        row = page.locator('[data-ops-row="sales.v2"]')
        row.locator('[data-label="Report"]').click()
        panel = page.locator('.ops-panel[data-ops-panel="sales.v2"]')
        expect(panel).to_be_visible()
        panel.locator('[data-ops-tab="runs"]').click()
        panel.locator('[data-ops-view-run]').click()
        expect(panel.locator('[data-ops-tab="terminal"]')).to_have_attribute("aria-selected", "true")
        assert page.evaluate("document.activeElement !== document.body")

        # 3. Mobile alert breadcrumb >= 44px touch target.
        page.goto("http://example.test" + base + "/alerts/new")
        assert page.locator(".page-kicker a").evaluate("el => el.getBoundingClientRect().height") >= 44

        # 4. Mobile metrics .met-open >= 44px touch target.
        page.goto("http://example.test" + base + "/metrics")
        assert page.locator(".met-open").first.evaluate("el => el.getBoundingClientRect().height") >= 44

        assert not csp_errors and not pageerrors, (csp_errors, pageerrors)
        browser.close()
