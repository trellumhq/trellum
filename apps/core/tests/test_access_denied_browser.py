"""A denied settings page remains navigable in Chromium."""
import pytest
from playwright.sync_api import expect, sync_playwright

from apps.core.tests.test_shell_scope_browser import serve_browser
from apps.core import roles


@pytest.mark.django_db(transaction=True)
def test_denied_page_return_flow(login, member, studio, grant_studio, monkeypatch):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    grant_studio(member, studio, roles.VIEWER)
    client = login(member)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = serve_browser(browser, client)
        page = context.new_page()
        response = page.goto(f"http://shell.test/s/{studio.org.slug}/{studio.slug}/settings/members")
        assert response.status == 403
        expect(page.get_by_role("heading", name="You don’t have access to this page")).to_be_visible()
        expect(page.locator(".ui-access-account")).to_contain_text(member.email)
        expect(page.locator(".ui-access-notice")).to_contain_text("studio administrators")
        link = page.get_by_role("link", name="Back to reports", exact=True)
        link.focus()
        page.keyboard.press("Enter")
        page.wait_for_url(f"**/s/{studio.org.slug}/{studio.slug}/")
        expect(page.locator(".ui-access-notice")).to_have_count(0)
        context.close()
        browser.close()
