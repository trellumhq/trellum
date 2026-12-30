"""A real Chromium session exercises queued status and repository selection."""
import threading

import pytest
from playwright.sync_api import sync_playwright

from apps.studios import provider_api as api, provider_operations as operations
from apps.studios.tests.test_provider_onboarding import KEY, provider_config, start, studio_url  # noqa: F401


@pytest.mark.django_db(transaction=True)
def test_provider_picker_and_operation_poll(
    settings, live_server, monkeypatch, tmp_path, provider_config, studio_url, login, org_admin,
):
    settings.SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    settings.CSRF_TRUSTED_ORIGINS = [live_server.url]
    client = login(org_admin)
    state = start(client, studio_url, "gitlab")
    callback = client.get("/repository-provider/callback", {"state": state, "code": "fixture"}, secure=True)
    assert callback.status_code == 302
    monkeypatch.setattr(api, "exchange", lambda *_a, **_kw: {"token": "synthetic-token", "expires": None})
    monkeypatch.setattr(api, "list_repos", lambda *_a: [KEY])
    monkeypatch.setattr(api, "repo_info", lambda *_a: {
        "key": KEY, "branch": "", "write": True, "installation": None, "github_repo_id": None,
    })

    posts = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(
            viewport={"width": 1440, "height": 900}, extra_http_headers={"X-Forwarded-Proto": "https"},
        )
        context.add_cookies([{
            "name": "sessionid", "value": client.cookies["sessionid"].value, "url": live_server.url,
        }])
        page = context.new_page()
        page.on("request", lambda request: posts.append(request.post_data) if request.method == "POST" else None)
        assert page.goto(live_server.url + studio_url).status == 202
        assert "Waiting for a studio worker" in page.get_by_role("status").inner_text()
        worker = threading.Thread(target=lambda: operations.run_once([]))
        worker.start()
        worker.join(timeout=10)
        select = page.locator("#provider-repository")
        page.get_by_role("heading", name="Choose an existing repository").wait_for()
        assert select.locator("option").all_text_contents() == ["Choose a repository", KEY]
        assert page.locator("#provider-repository").evaluate("(el) => !!el._trellumChoice")
        page.screenshot(path=tmp_path / "hosted-repository-desktop.png")
        mobile = browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
            extra_http_headers={"X-Forwarded-Proto": "https"},
        )
        mobile.add_cookies(context.cookies())
        mobile_page = mobile.new_page()
        assert mobile_page.goto(live_server.url + studio_url).status == 200
        mobile_page.get_by_role("heading", name="Choose an existing repository").wait_for()
        mobile_page.screenshot(path=tmp_path / "hosted-repository-mobile.png", animations="disabled")
        bounds = mobile_page.locator("#repository-provider-status").bounding_box()
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 390, bounds
        assert bounds["width"] >= 320, bounds
        mobile.close()
        page.get_by_role("button", name="Authorized repositories: Choose a repository").click()
        page.get_by_role("button", name=KEY, exact=True).click()
        assert select.input_value() == KEY
        page.get_by_role("button", name="Inspect repository", exact=True).click()
        assert "Waiting for a studio worker" in page.get_by_role("status").inner_text()
        worker = threading.Thread(target=lambda: operations.run_once([]))
        worker.start()
        worker.join(timeout=10)
        page.get_by_text("Add a first commit in GitLab before connecting this repository.").wait_for()
        assert len(posts) == 1 and "repository=owner%2Fanalysis" in posts[0]
        browser.close()
