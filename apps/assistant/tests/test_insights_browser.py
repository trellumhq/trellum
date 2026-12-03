"""Chromium desktop & mobile layout verification for AI insights."""
from __future__ import annotations

from decimal import Decimal
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from apps.assistant.models import AssistantSession, AssistantTurnLog
from apps.assistant.source_models import SourceAccessRequest
from apps.core.tests.test_shell_scope_browser import serve_browser
from apps.datasources.models import DataSource


def _seed_insights_data(org, studio, org_admin, member):
    AssistantTurnLog.objects.create(
        org=org,
        studio=studio,
        user=org_admin,
        purpose="workspace",
        provider="anthropic",
        model="claude-sonnet-4-6",
        outcome=AssistantTurnLog.SUCCEEDED,
        response_mode="analysis",
        duration_ms=1420,
        input_tokens=1500,
        output_tokens=600,
        cost_usd=Decimal("0.013500"),
        tool_calls=2,
        tool_names=["list_reports", "query_source"],
        request_id="req-browser-ok-1",
    )
    AssistantTurnLog.objects.create(
        org=org,
        studio=studio,
        user=member,
        purpose="report_qa",
        provider="anthropic",
        model="claude-sonnet-4-6",
        outcome=AssistantTurnLog.ERROR,
        error_code="deadline",
        error_summary="Stopped after deadline while running tool.",
        duration_ms=2400,
        request_id="req-browser-err-2",
    )
    ds = DataSource.objects.create(studio=studio, name="blackjack_db", type="postgres")
    SourceAccessRequest.objects.create(
        org=org, studio=studio, datasource=ds, requester=member, status=SourceAccessRequest.PENDING
    )
    AssistantSession.objects.create(user=org_admin, org=org, studio=studio, purpose="workspace")


@pytest.mark.django_db(transaction=True)
def test_ai_insights_desktop_navigation_filters_and_details(
    login, org, studio, org_admin, member, monkeypatch, tmp_path
):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    _seed_insights_data(org, studio, org_admin, member)
    client = login(org_admin)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client)
        page = context.new_page()
        page.set_viewport_size({"width": 1280, "height": 800})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)

        page.goto(f"http://shell.test/orgs/{org.slug}/settings/assistant")
        page.get_by_role("link", name="View AI insights").click()
        page.wait_for_url(f"**/orgs/{org.slug}/settings/ai-insights**")

        expect(page.get_by_role("heading", name="AI insights")).to_be_visible()
        expect(page.locator(".insights-attention")).to_contain_text("deadline")
        expect(page.locator(".insights-attention")).to_contain_text("blackjack_db")
        expect(page.get_by_role("button", name="Apply")).to_have_count(0)
        expect(page.get_by_role("button", name="Search")).to_have_count(0)

        # Expand error row details and inspect request ID & failure summary
        err_row = page.locator("details.insights-row", has_text="deadline").first
        err_row.locator("summary").click()
        expect(err_row).to_contain_text("req-browser-err-2")
        expect(err_row).to_contain_text("Stopped after deadline while running tool.")

        # Instant-apply select dropdown filters without an Apply button
        page.locator('select[name="error_code"]').select_option("deadline")
        page.wait_for_url("**error_code=deadline**")
        expect(page.locator("details.insights-row")).to_have_count(1)

        # Clear filters, then verify debounced auto-filter search input
        page.get_by_role("link", name="Clear filters").click()
        page.wait_for_url(f"**/orgs/{org.slug}/settings/ai-insights**")
        expect(page.locator("details.insights-row")).to_have_count(2)
        page.locator('input[name="q"]').fill("req-browser-ok-1")
        page.wait_for_url("**q=req-browser-ok-1**")
        expect(page.locator("details.insights-row")).to_have_count(1)
        expect(page.locator("details.insights-row").first).to_contain_text("succeeded")

        # No horizontal overflow on desktop
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 0, f"Desktop horizontal overflow: {overflow}"
        assert errors == []

        shot_dir = Path(os.environ.get("TRELLUM_INSIGHTS_SCREENSHOT_DIR") or tmp_path)
        shot_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(shot_dir / "ai_insights_desktop.png"), full_page=True)
        context.close()
        browser.close()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_ai_insights_mobile_layout(login, org, studio, org_admin, member, monkeypatch, tmp_path):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    _seed_insights_data(org, studio, org_admin, member)
    client = login(org_admin)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client)
        page = context.new_page()
        page.set_viewport_size({"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(f"http://shell.test/orgs/{org.slug}/settings/ai-insights")
        expect(page.locator(".insights-attention")).to_be_visible()
        select_height = page.locator('select[name="studio"]').bounding_box()["height"]
        assert select_height >= 44, f"Expected >=44px mobile touch target, got {select_height}"
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 0, f"Mobile horizontal overflow: {overflow}"
        assert errors == []

        shot_dir = Path(os.environ.get("TRELLUM_INSIGHTS_SCREENSHOT_DIR") or tmp_path)
        shot_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(shot_dir / "ai_insights_mobile.png"), full_page=True)
        context.close()
        browser.close()
