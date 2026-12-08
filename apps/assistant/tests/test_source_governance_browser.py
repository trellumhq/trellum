"""Real Chromium desktop and mobile E2E checks for Data Source AI governance & access requests."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from django.db import connection
from django.test import Client
from playwright.sync_api import expect, sync_playwright

from apps.assistant import llm, source_tools
from apps.assistant.models import AssistantSession, OrgSourcePolicy, SourceAccessRequest
from apps.assistant.source_access import actor_has_source_grant
from apps.assistant.tools import AssistantToolbox
from apps.core import roles
from apps.datasources.models import DataSource

pytestmark = pytest.mark.django_db(transaction=True)


def _artifacts_dir(tmp_path: Path) -> Path:
    env_dir = os.environ.get("TRELLUM_UI_ARTIFACTS")
    out = Path(env_dir) if env_dir else tmp_path
    out.mkdir(parents=True, exist_ok=True)
    return out


def _add_cookies(context, client, origin):
    context.add_cookies([
        {"name": name, "value": cookie.value, "url": origin}
        for name, cookie in client.cookies.items()
    ])


def _client_for(user, password="pw-Str0ng-pw") -> Client:
    c = Client()
    assert c.login(username=user.email, password=password)
    return c


def _seed_governance_scenario(org, studio, make_user, grant_studio, make_group, attach_group, assistant_config):
    finance_group = make_group("Finance")
    analyst = make_user("dev-analyst@demo.example", org=org)
    grant_studio(analyst, studio, roles.DEVELOPER)
    attach_group(analyst, finance_group)

    requester = make_user("requester@demo.example", org=org)
    grant_studio(requester, studio, roles.DEVELOPER)

    payment_api = DataSource.objects.create(
        org=org,
        name="payment_api",
        type="http_api",
        description="Payment settlement transactions and chargebacks",
        config={"base_url": "https://payments.internal.example/v1", "auth_mode": "bearer"},
        credentials={"access_token": "tok_secret_browser_1"},
    )
    hidden_treasury = DataSource.objects.create(
        org=org,
        name="secret_treasury",
        type="http_api",
        description="Executive treasury reserve transfers",
        ai_discoverable=False,
        config={"base_url": "https://treasury.internal.example/v1", "auth_mode": "none"},
    )
    return finance_group, analyst, requester, payment_api, hidden_treasury


def _install_fake_discovery_turn(monkeypatch):
    def fake_turn(config, state, message, *, toolbox=None, **kwargs):
        transcript = state.setdefault("transcript", [])
        transcript.append({"role": "user", "content": message})
        listed_raw = source_tools.execute(toolbox, "list_data_sources", {})
        transcript.append({
            "role": "tool",
            "tool_use_id": "t_list",
            "name": "list_data_sources",
            "input": {},
            "result": listed_raw,
            "is_error": False,
        })
        suggest_raw = source_tools.execute(
            toolbox,
            "suggest_source_access_request",
            {"datasource_name": "payment_api", "reason": "Need chargeback settlements"},
        )
        card = getattr(toolbox, "source_access_card", None)
        entry = {
            "role": "tool",
            "tool_use_id": "t_suggest",
            "name": "suggest_source_access_request",
            "input": {"datasource_name": "payment_api"},
            "result": suggest_raw,
            "is_error": False,
        }
        if card:
            entry["source_access_card"] = card
        transcript.append(entry)
        reply = (
            "The **payment_api** HTTP API source exists at the organization level "
            "for payment settlement transactions and chargebacks, but you don't "
            "currently have AI read access. An Organization Admin must approve access."
        )
        if card and card["configure_url"]:
            reply = "You can use Configure AI access to grant access to **payment_api**."
        transcript.append({"role": "assistant", "content": [{"type": "text", "text": reply}]})
        yield {"type": "tool_use", "id": "t_suggest", "name": "suggest_source_access_request", "input": {"datasource_name": "payment_api"}}
        if card:
            yield {"type": "source_access_card", **card}
        yield {"type": "text_delta", "text": reply}
        yield {"type": "done"}

    monkeypatch.setattr(llm, "stream_turn", fake_turn)


@pytest.mark.parametrize("width", [1440, pytest.param(390, marks=pytest.mark.heavy)], ids=["desktop", "mobile"])
def test_admin_chat_source_access_card_and_placeholder(
    width, tmp_path, live_server, org, studio, org_admin, assistant_config, monkeypatch,
):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setitem(connection.settings_dict, "CONN_MAX_AGE", 0)
    source = DataSource.objects.create(
        studio=studio, name="payment_api", type="http_api",
        config={"base_url": "https://payments.internal.example/v1", "auth_mode": "none"},
    )
    _install_fake_discovery_turn(monkeypatch)
    base = f"/s/{org.slug}/{studio.slug}"
    destination = base + f"/settings/assistant/sources?source={source.pk}"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900})
        _add_cookies(context, _client_for(org_admin), live_server.url)
        page = context.new_page()
        page.goto(live_server.url + base + "/chat")
        composer = page.locator("#assistantInput")
        expect(composer).to_have_attribute("placeholder", "Type your message…")
        expect(composer).to_have_value("")
        composer.fill("Show me chargebacks from payment_api")
        page.locator("#assistantSend").click()

        card = page.locator(".assistant-source-access-card")
        configure = card.get_by_role("link", name="Configure AI access")
        expect(configure).to_have_attribute("href", destination)
        expect(card).to_contain_text("Your account needs explicit source authorization, even as an administrator.")
        expect(card.get_by_role("button", name="Request access")).to_have_count(0)
        expect(card.get_by_label("Reason for access", exact=False)).to_have_count(0)
        expect(composer).to_be_enabled()
        expect(composer).to_have_value("")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if width == 390:
            assert configure.bounding_box()["height"] >= 44
        page.screenshot(path=str(_artifacts_dir(tmp_path) / f"governance-admin-chat-{width}.png"), full_page=True)

        page.reload()
        expect(configure).to_have_attribute("href", destination)
        configure.click()
        expect(page).to_have_url(live_server.url + destination)
        expect(page.locator("#source-grant-form")).to_be_visible()
        browser.close()


def test_datasource_governance_e2e_desktop_and_group_views(
    tmp_path, live_server, org, studio, org_admin, make_user, grant_studio, make_group, attach_group, assistant_config, login, monkeypatch,
):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setitem(connection.settings_dict, "CONN_MAX_AGE", 0)
    artifacts = _artifacts_dir(tmp_path)

    finance_group, analyst, requester, payment_api, hidden_treasury = _seed_governance_scenario(
        org, studio, make_user, grant_studio, make_group, attach_group, assistant_config
    )
    _install_fake_discovery_turn(monkeypatch)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        admin_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        _add_cookies(admin_ctx, _client_for(org_admin), live_server.url)
        admin_page = admin_ctx.new_page()

        # 1. Org Admin configures OrgSourcePolicy on payment_api edit #ai-access
        admin_page.goto(f"{live_server.url}/orgs/{org.slug}/settings/datasources/payment_api/edit#ai-access")
        ai_form = admin_page.locator("#ds-ai-access-form")
        expect(ai_form).to_be_visible()
        picker = ai_form.locator("[data-recipient-picker]")
        picker.locator(".ui-picker-trigger").click()
        picker.get_by_role("checkbox", name=finance_group.name, exact=False).check()
        admin_page.keyboard.press("Escape")
        ai_form.locator('input[name="enabled"]').check()
        with admin_page.expect_response(lambda r: r.url.endswith("/access") and r.request.method == "POST") as resp_info:
            ai_form.locator('button[type="submit"]').click()
        assert resp_info.value.status == 200
        expect(ai_form.locator("[data-settings-dirty-status]")).to_contain_text("Organization AI source access saved.")
        admin_page.screenshot(path=str(artifacts / "governance-desktop-org-edit.png"), full_page=True)

        # 2. Unauthorized requester opens AI Workspace chat, triggers discovery + Request access card
        dev_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        _add_cookies(dev_ctx, _client_for(requester), live_server.url)
        dev_page = dev_ctx.new_page()
        dev_page.goto(f"{live_server.url}/s/{org.slug}/{studio.slug}/chat")
        expect(dev_page.locator("#assistantInput")).to_be_enabled()
        dev_page.locator("#assistantInput").fill("Show me chargebacks from payment_api")
        dev_page.locator("#assistantSend").click()

        card = dev_page.locator(".assistant-source-access-card")
        expect(card).to_be_visible()
        expect(card).to_contain_text("payment_api")
        expect(card).to_contain_text("Organization Admin approval required")

        # Never leak secret URLs, tokens, or hidden sources into the browser!
        page_text = dev_page.content()
        for secret in ("payments.internal.example", "tok_secret_browser_1", "secret_treasury", "treasury.internal.example"):
            assert secret not in page_text

        dev_page.screenshot(path=str(artifacts / "governance-desktop-chat-card.png"), full_page=True)

        # Submit access request from card
        card.locator(".assistant-source-access-reason").fill("Need chargeback trend by month")
        card.locator("button.assistant-approve").click()
        expect(card).to_have_attribute("data-status", "pending")
        expect(card.locator(".assistant-source-access-status")).to_contain_text("Request pending")
        expect(card.locator("button.assistant-reject")).to_be_visible()
        assert SourceAccessRequest.objects.filter(datasource=payment_api, requester=requester, status="pending").count() == 1
        dev_page.screenshot(path=str(artifacts / "governance-desktop-chat-pending.png"), full_page=True)

        # 3. Org Admin sees pending request banner & AI access column on Org Data Sources -> approves!
        admin_page.goto(f"{live_server.url}/orgs/{org.slug}/settings/datasources")
        expect(admin_page.locator('[data-settings-refresh="source-pending-requests"]')).to_contain_text(requester.email)
        expect(admin_page.locator("#ds-row-secret_treasury")).to_contain_text("Hidden")
        expect(admin_page.locator("#ds-row-payment_api")).to_contain_text("1 pending")
        admin_page.screenshot(path=str(artifacts / "governance-desktop-org-list.png"), full_page=True)
        admin_page.locator('[data-settings-refresh="source-pending-requests"] button[type="submit"]:has-text("Approve")').click()
        expect(admin_page.locator("#ds-row-payment_api")).to_contain_text("1 person, 1 group")

        # 4. Requester reloads chat -> card shows Access granted, runtime grant verified!
        dev_page.reload()
        expect(dev_page.locator(".assistant-source-access-card")).to_have_attribute("data-status", "approved")
        assert actor_has_source_grant(studio, requester, payment_api) is True

        # 5. Permission group views (Overview, Access, Effective) display org AI source cleanly
        admin_page.goto(f"{live_server.url}/orgs/{org.slug}/settings/groups/{finance_group.pk}")
        expect(admin_page.locator('[data-settings-refresh="group-summary"]')).to_contain_text("AI org: payment_api")
        admin_page.goto(f"{live_server.url}/orgs/{org.slug}/settings/groups/{finance_group.pk}?tab=access")
        expect(admin_page.locator("main")).to_contain_text("Data source AI access")
        expect(admin_page.locator("main")).to_contain_text("payment_api")

        # Ensure analyst also has studio grant via group to verify Effective access tab end-to-end
        from apps.assistant.models import SourceReadGrant
        sg, _ = SourceReadGrant.objects.get_or_create(
            studio=studio, datasource=payment_api,
            defaults={"enabled": True},
        )
        if not sg.enabled:
            sg.enabled = True
            sg.save()
        sg.groups.add(finance_group)
        admin_page.goto(f"{live_server.url}/orgs/{org.slug}/settings/groups/{finance_group.pk}?tab=effective&member={analyst.pk}")
        expect(admin_page.locator("main")).to_contain_text("AI data sources")
        expect(admin_page.locator("main")).to_contain_text("payment_api")
        admin_page.screenshot(path=str(artifacts / "governance-desktop-group-effective.png"), full_page=True)

        assert admin_page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        dev_ctx.close()
        admin_ctx.close()
        browser.close()


@pytest.mark.heavy
def test_datasource_governance_mobile_ergonomics(
    tmp_path, live_server, org, studio, org_admin, make_user, grant_studio, make_group, attach_group, assistant_config, login, monkeypatch,
):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setitem(connection.settings_dict, "CONN_MAX_AGE", 0)
    artifacts = _artifacts_dir(tmp_path)

    finance_group, analyst, requester, payment_api, _ = _seed_governance_scenario(
        org, studio, make_user, grant_studio, make_group, attach_group, assistant_config
    )
    _install_fake_discovery_turn(monkeypatch)
    pol = OrgSourcePolicy.objects.create(org=org, datasource=payment_api, enabled=True, relations=["/v1/charges"])
    pol.groups.add(finance_group)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()

        # Mobile Chat Request access card ergonomics
        dev_ctx = browser.new_context(viewport={"width": 390, "height": 844})
        _add_cookies(dev_ctx, login(requester), live_server.url)
        dev_page = dev_ctx.new_page()
        dev_page.goto(f"{live_server.url}/s/{org.slug}/{studio.slug}/chat")
        expect(dev_page.locator("#assistantInput")).to_be_enabled()
        dev_page.locator("#assistantInput").fill("Check payment_api")
        dev_page.locator("#assistantSend").click()

        card = dev_page.locator(".assistant-source-access-card")
        expect(card).to_be_visible()
        btn_box = card.locator("button.assistant-approve").bounding_box()
        assert btn_box is not None and btn_box["height"] >= 44
        font_px = card.locator(".assistant-source-access-reason").evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
        assert font_px >= 16
        assert dev_page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        dev_page.screenshot(path=str(artifacts / "governance-mobile-chat-card.png"), full_page=True)
        dev_ctx.close()

        # Mobile Org Data Sources & #ai-access editor ergonomics
        SourceAccessRequest.objects.create(org=org, studio=studio, datasource=payment_api, requester=requester, reason="Mobile view test")
        admin_ctx = browser.new_context(viewport={"width": 390, "height": 844})
        _add_cookies(admin_ctx, login(org_admin), live_server.url)
        admin_page = admin_ctx.new_page()
        admin_page.goto(f"{live_server.url}/orgs/{org.slug}/settings/datasources")
        assert admin_page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        admin_page.screenshot(path=str(artifacts / "governance-mobile-org-datasources.png"), full_page=True)

        admin_page.goto(f"{live_server.url}/orgs/{org.slug}/settings/datasources/payment_api/edit#ai-access")
        assert admin_page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        admin_page.screenshot(path=str(artifacts / "governance-mobile-org-edit.png"), full_page=True)

        admin_page.goto(f"{live_server.url}/s/{org.slug}/{studio.slug}/settings/assistant-sources?source={payment_api.pk}")
        assert admin_page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        admin_page.screenshot(path=str(artifacts / "governance-mobile-source-grants.png"), full_page=True)

        admin_page.goto(f"{live_server.url}/orgs/{org.slug}/settings/groups/{finance_group.pk}?tab=access")
        assert admin_page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        admin_page.screenshot(path=str(artifacts / "governance-mobile-group-access.png"), full_page=True)
        admin_ctx.close()
        browser.close()
