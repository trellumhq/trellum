"""Real Chromium tests for verified inline chat charts under enforced CSP."""
import os
from pathlib import Path

import pytest
from django.db import connection
from playwright.sync_api import expect, sync_playwright

from apps.assistant import llm
from apps.assistant.models import AssistantSession
from trellum.preview import build_inline_chart

ARTIFACTS = Path(os.environ.get("TRELLUM_UI_ARTIFACTS", "/tmp/trellum-inline-charts"))


def _sample_charts():
    reg_cols = ["region", "direct", "organic", "orders"]
    reg_rows = [
        ["North", 520, 380, 900],
        ["East", 410, 290, 700],
        ["South", 260, 190, 450],
        ["West", 180, 140, 320],
    ]
    ts_cols = ["month", "revenue", "refunds"]
    ts_rows = [
        ["2026-01", 12000, 800],
        ["2026-02", 14500, 950],
        ["2026-03", 16200, 700],
        ["2026-04", 18100, 620],
    ]
    return [
        build_inline_chart(
            {
                "type": "bar",
                "title": "Records by region",
                "x": "region",
                "y": ["orders"],
                "horizontal": True,
                "sort": "desc",
                "y_format": "number",
            },
            reg_cols,
            reg_rows,
        ),
        build_inline_chart(
            {
                "type": "line",
                "title": "Monthly revenue",
                "x": "month",
                "y": ["revenue"],
                "y_format": "currency",
            },
            ts_cols,
            ts_rows,
            currency="EUR",
        ),
        build_inline_chart(
            {
                "type": "area",
                "title": "Revenue vs refunds",
                "x": "month",
                "y": ["revenue", "refunds"],
                "y_labels": ["Revenue", "Refunds"],
                "stacked": True,
                "y_format": "currency",
            },
            ts_cols,
            ts_rows,
            currency="EUR",
        ),
        build_inline_chart(
            {
                "type": "stacked_bar",
                "title": "Channel mix by region",
                "x": "region",
                "y": ["direct", "organic"],
                "y_labels": ["Direct", "Organic"],
                "normalize_toggle": True,
                "value_format": "number",
            },
            reg_cols,
            reg_rows,
        ),
        build_inline_chart(
            {
                "type": "doughnut",
                "title": "Share by region",
                "label": "region",
                "value": "orders",
                "center_total": True,
                "center_label": "Total",
            },
            reg_cols,
            reg_rows,
        ),
    ]


@pytest.mark.django_db(transaction=True)
def test_inline_charts_all_types_click_to_reply_and_csp(
    live_server, viewer, org, studio_tree, login, assistant_config, settings, monkeypatch
):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setitem(connection.settings_dict, "CONN_MAX_AGE", 0)
    settings.CSP_REPORT_ONLY = False

    charts = _sample_charts()
    recorded_replies = []

    def fake_turn(config, state, message, reply_to=None, **kwargs):
        recorded_replies.append({"message": message, "reply_to": reply_to})
        state.setdefault("transcript", []).extend([
            {"role": "user", "content": message, **({"reply_to": reply_to} if reply_to else {})},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Here are the verified breakdowns across regions and months."}],
                "charts": charts[:2],
            },
        ])
        yield {"type": "text_delta", "text": "Here are the verified breakdowns across regions and months."}
        yield {"type": "done", "charts": charts[:2]}

    monkeypatch.setattr(llm, "stream_turn", fake_turn)

    session = AssistantSession.objects.create(
        user=viewer,
        org=org,
        studio=studio_tree,
        purpose="workspace",
        title="Region charts",
        state={
            "transcript": [
                {"role": "user", "content": "Show all chart types for this dataset"},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Visual summary across all chart types."}],
                    "charts": charts,
                },
            ]
        },
    )

    client = login(viewer)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            ctx.add_cookies(
                [{"name": name, "value": cookie.value, "url": live_server.url} for name, cookie in client.cookies.items()]
            )
            page = ctx.new_page()
            errors = []
            console_errors = []
            vendor_requests = []
            message_payloads = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("request", lambda req: vendor_requests.append(req.url) if "/_vendor/chart.umd.min.js" in req.url else None)
            page.on(
                "request",
                lambda req: message_payloads.append(req.post_data_json) if req.url.endswith("/message") else None,
            )

            base = f"{live_server.url}/s/{org.slug}/{studio_tree.slug}"
            page.goto(base + f"/chat?conversation={session.pk}")

            cards = page.locator("#assistantMessages .assistant-inline-chart")
            expect(cards).to_have_count(5)
            # Wait for lazy Chart.js load and all 5 canvases to be painted.
            page.wait_for_function(
                "() => typeof window.Chart === 'function' && "
                "Array.from(document.querySelectorAll('#assistantMessages .assistant-inline-chart canvas'))"
                ".every(c => c.clientWidth > 50 && c.clientHeight > 50 && window.Chart.getChart(c))",
                timeout=10000,
            )
            assert len(vendor_requests) == 1

            # Toggle stacked_bar Absolute -> % scale and back.
            stacked_card = cards.nth(3)
            pct_btn = stacked_card.get_by_role("button", name="%", exact=True)
            abs_btn = stacked_card.get_by_role("button", name="Absolute", exact=True)
            expect(abs_btn).to_have_attribute("aria-pressed", "true")
            pct_btn.click()
            expect(pct_btn).to_have_attribute("aria-pressed", "true")
            abs_btn.click()
            expect(abs_btn).to_have_attribute("aria-pressed", "true")

            # Click the first plotted bar on the horizontal bar chart to populate the reply bar.
            bar_card = cards.nth(0)
            bar_canvas = bar_card.locator("canvas")
            bar_canvas.scroll_into_view_if_needed()
            pt = bar_canvas.evaluate(
                """(canvas) => {
                    const chart = window.Chart.getChart(canvas);
                    const el = chart.getDatasetMeta(0).data[0];
                    const rect = canvas.getBoundingClientRect();
                    return { x: rect.left + (el.base + el.x) / 2, y: rect.top + el.y };
                }"""
            )
            page.mouse.click(pt["x"], pt["y"])
            expect(page.locator("#assistantReplyBar")).to_be_visible()
            expect(page.locator("#assistantReplyExcerpt")).to_contain_text('Chart "Records by region" · North: 900')

            # Submit follow-up question referencing that exact bar.
            page.locator("#assistantInput").fill("Break down North by channel")
            page.locator("#assistantSend").click()
            expect(page.locator("#assistantMessages")).to_contain_text("Here are the verified breakdowns across regions and months.")
            expect(page.locator(".assistant-reply-quote").last).to_contain_text('Chart "Records by region" · North: 900')
            assert message_payloads[-1]["reply_to"] == {
                "index": 0,
                "chart_index": 0,
                "point_index": 0,
                "series_index": 0,
            }
            assert recorded_replies[-1]["reply_to"]["excerpt"] == 'Chart "Records by region" · North: 900'

            # Open expand modal and dismiss with Escape.
            cards.nth(0).get_by_role("button", name="Expand", exact=True).click()
            modal = page.locator(".assistant-inline-chart-modal")
            expect(modal).to_be_visible()
            page.wait_for_function(
                "() => { const c = document.querySelector('.assistant-inline-chart-modal canvas'); "
                "return !!(c && window.Chart.getChart(c)); }"
            )
            page.keyboard.press("Escape")
            expect(modal).to_have_count(0)

            # Inspect collapsible data table fallback.
            details = cards.nth(0).locator(".assistant-inline-chart-table")
            details.locator("summary").click()
            expect(details.locator("tbody tr")).to_have_count(4)

            # Viewers cannot run private authoring, so "Build full report" is omitted cleanly.
            expect(cards.nth(0).get_by_role("button", name="Build full report", exact=True)).to_have_count(0)

            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(ARTIFACTS / "inline-charts-desktop-1440.png"), full_page=False)

            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(150)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(ARTIFACTS / "inline-charts-mobile-390.png"), full_page=False)

            assert errors == []
            assert console_errors == []
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
def test_inline_charts_developer_build_full_report_and_modal_a11y(
    live_server, viewer, org, studio_tree, login, assistant_config, settings, monkeypatch
):
    from apps.assistant.tests.repository_fixtures import ready_repo
    from apps.studios.models import StudioMembership

    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setitem(connection.settings_dict, "CONN_MAX_AGE", 0)
    settings.CSP_REPORT_ONLY = False

    ready_repo(studio_tree)
    StudioMembership.objects.filter(user=viewer, studio=studio_tree).update(role="developer")
    charts = _sample_charts()
    session = AssistantSession.objects.create(
        user=viewer,
        org=org,
        studio=studio_tree,
        purpose="workspace",
        title="Developer region charts",
        state={
            "transcript": [
                {"role": "user", "content": "Show stacked mix"},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Channel mix summary."}],
                    "charts": charts,
                },
            ]
        },
    )

    client = login(viewer)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 860})
            ctx.add_cookies(
                [{"name": name, "value": cookie.value, "url": live_server.url} for name, cookie in client.cookies.items()]
            )
            page = ctx.new_page()
            errors = []
            console_errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

            page.goto(f"{live_server.url}/s/{org.slug}/{studio_tree.slug}/chat?conversation={session.pk}")
            cards = page.locator(".assistant-inline-chart")
            expect(cards).to_have_count(len(charts))

            # Studio developer sees Build full report and it pre-fills the composer.
            expect(page.locator("#assistantSend")).to_be_enabled()
            cards.nth(0).get_by_role("button", name="Build full report", exact=True).click()
            expect(page.locator("#assistantInput")).to_have_value("Build an interactive report from this chart: Records by region")
            page.locator("#assistantInput").fill("")

            # Expand modal supports % toggle on stacked_bar and traps Tab focus inside the modal.
            cards.nth(3).get_by_role("button", name="Expand", exact=True).click()
            modal = page.locator(".assistant-inline-chart-modal")
            expect(modal).to_be_visible()
            modal_pct = modal.get_by_role("button", name="%", exact=True)
            expect(modal_pct).to_be_visible()
            modal_pct.click()
            expect(modal_pct).to_have_attribute("aria-pressed", "true")
            assert modal.evaluate(
                "() => window.Chart.getChart(document.querySelector('.assistant-inline-chart-modal canvas')).options.scales.y.max === 100"
            )

            modal.locator("button").last.focus()
            page.keyboard.press("Tab")
            assert page.evaluate("() => !!document.activeElement?.closest('.assistant-inline-chart-modal')")
            page.keyboard.press("Escape")
            expect(modal).to_have_count(0)

            assert errors == []
            assert console_errors == []
        finally:
            browser.close()
