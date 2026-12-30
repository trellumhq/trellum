"""Exercise the fresh studio's repository choices in Chromium."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connections
from playwright.sync_api import expect, sync_playwright

from apps.studios.models import StudioRepo


def run_in_db_thread(operation, *args, **kwargs):
    # Playwright runs a loop in this thread. Django ORM calls use a separate connection.
    def query():
        try:
            return operation(*args, **kwargs)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(query).result()


@pytest.mark.django_db(transaction=True)
def test_fresh_repository_choices_keep_draft_and_submit_through_settings(
    settings, live_server, login, org_admin, studio,
):
    settings.TRELLUM_REPO_PROVIDERS = {}
    client = login(org_admin)
    path = f"/s/{studio.org.slug}/{studio.slug}/settings/repo"
    url = live_server.url + path
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        context.route("**/*", lambda route: (
            route.continue_() if route.request.url.startswith(live_server.url + "/") else route.abort()
        ))
        context.add_cookies([{
            "name": "sessionid", "value": client.cookies["sessionid"].value, "url": live_server.url,
        }])
        page = context.new_page()
        assert page.goto(url).status == 200
        question = page.get_by_role("heading", name="Do you have a repository ready?")
        yes = page.get_by_role("button", name="Yes Use an existing repository")
        no = page.get_by_role("button", name="No Create a repository")
        clone = page.get_by_label("HTTPS clone URL")
        back = page.get_by_role("button", name="Back", exact=False)
        expect(question).to_be_visible()
        expect(yes).to_have_css("display", "grid")
        expect(no).to_have_css("display", "grid")
        expect(clone).to_be_hidden()
        expect(page.get_by_role("heading", name="Default audiences")).to_be_hidden()
        yes.focus()
        yes.press("Enter")
        expect(page.get_by_role("heading", name="Connect by HTTPS")).to_be_focused()
        clone.fill("http://git.example.test/team/report.git")
        page.get_by_role("button", name="Connect repository", exact=True).click()
        expect(page.get_by_text("Enter an HTTPS clone URL", exact=False)).to_be_visible()
        expect(clone).to_have_attribute("aria-invalid", "true")

        back.click()
        expect(yes).to_be_focused()
        no.click()
        expect(page.get_by_role("heading", name="Create a private repository")).to_be_focused()
        for host in ("GitHub", "GitLab", "Bitbucket"):
            expect(page.get_by_role("link", name=f"{host} (opens in a new tab)")).to_have_attribute("target", "_blank")
        assert not run_in_db_thread(StudioRepo.objects.filter(studio=studio).exists)
        paste = page.get_by_role("button", name="Paste HTTPS URL")
        paste.click()
        expect(clone).to_have_value("http://git.example.test/team/report.git")
        expect(clone).to_have_attribute("aria-invalid", "true")
        back.click()
        expect(paste).to_be_focused()
        paste.click()

        clone.fill("https://git.example.test/team/report.git")
        token = page.get_by_label("Access token")
        token.fill("draft-token")
        authentication = page.get_by_label("Authentication")
        authentication.select_option("none")
        expect(token).to_be_hidden()
        expect(token).to_be_disabled()
        authentication.select_option("https_token")
        expect(token).to_have_value("draft-token")
        authentication.select_option("none")
        page.get_by_text("Connection options", exact=True).click()
        branch = page.get_by_label("Branch", exact=True)
        expect(branch).to_have_value("main")
        branch.fill("feature..invalid")
        page.get_by_text("Connection options", exact=True).click()
        page.get_by_role("button", name="Connect repository", exact=True).click()
        expect(branch).to_be_visible()
        expect(page.get_by_text("unsafe branch", exact=False)).to_be_visible()
        branch.fill("main")
        with page.expect_response(lambda response: response.request.method == "POST") as saved:
            page.get_by_role("button", name="Connect repository", exact=True).click()
        assert saved.value.status == 200 and saved.value.json()["sync_requested"]
        assert "draft-token" not in saved.value.request.post_data
        repo = run_in_db_thread(StudioRepo.objects.get, studio=studio)
        assert repo.sync_requested and repo.auth_method == "none" and not repo.token
        run_in_db_thread(StudioRepo.objects.filter(pk=repo.pk).update, sync_requested=False)
        expect(page.get_by_role("heading", name="Connection settings")).to_be_visible()

        run_in_db_thread(StudioRepo.objects.filter(pk=repo.pk).update, repo_url="", last_synced_sha="a" * 40)
        assert page.goto(url).status == 200
        expect(page.get_by_role("heading", name="Reconnect your repository")).to_be_visible()
        expect(no).to_have_count(0)
        page.goto(url + "#default-audiences")
        expect(page.get_by_role("heading", name="Default audiences")).to_be_visible()
        browser.close()
