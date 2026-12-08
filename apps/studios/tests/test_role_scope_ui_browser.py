"""Focused role/scope presentation with base-render comparison artifacts."""
from pathlib import Path
import subprocess

import pytest
from django.template import engines
from playwright.sync_api import expect, sync_playwright

from apps.datasources.models import DataSource
from apps.orgs.models import PermissionGroup, PermissionGroupMembership
from apps.studios.models import StudioMembership

ROOT = Path(__file__).resolve().parents[3]
CAPTURES = ROOT / "artifacts" / "role-scope-ui"


@pytest.mark.django_db
def test_role_and_source_scope_desktop(org, studio_tree, make_user, login, org_admin):
    user = make_user("studio-admin@example.test", org=org)
    StudioMembership.objects.create(user=user, studio=studio_tree, role="admin")
    neighbor = make_user("neighbor@example.test", org=org)
    StudioMembership.objects.create(user=neighbor, studio=studio_tree, role="viewer")
    group = PermissionGroup.objects.create(org=org, name="All studios", default_studio_role="admin")
    PermissionGroupMembership.objects.create(user=user, group=group)
    DataSource.objects.create(studio=studio_tree, name="local_database", type="postgres", config={"host": "local.example"})
    DataSource.objects.create(org=org, name="shared_database", type="postgres", config={"host": "shared.example"})
    client = login(user)
    screens = {}
    for name in ("members", "datasources"):
        response = client.get(f"/s/{org.slug}/{studio_tree.slug}/settings/{name}")
        assert response.status_code == 200
        template = f"templates/{'studios/members' if name == 'members' else 'datasources/settings'}.html"
        base_source = subprocess.check_output(["git", "show", f"df9af4a5:{template}"], cwd=ROOT, text=True)
        context = {}
        contexts = [response.context] if hasattr(response.context, "flatten") else response.context
        for item in contexts:
            context.update(item.flatten())
        screens[name] = {"candidate": response.content.decode(),
                         "base": engines["django"].from_string(base_source).render(context, response.wsgi_request)}
    assert "Shared by organization" in screens["datasources"]["candidate"]
    assert "Contact an organization admin" in screens["datasources"]["candidate"]
    assert "Manage shared source →" not in screens["datasources"]["candidate"]
    CAPTURES.mkdir(parents=True, exist_ok=True)
    member_path = f"/s/{org.slug}/{studio_tree.slug}/settings/members"
    saved_response = client.post(member_path + "/set", {"user_id": user.pk, "role": "viewer"}, HTTP_X_TRELLUM_FORM="1")
    assert saved_response.status_code == 200
    saved_html = client.get(member_path).content
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        def serve(route):
            path = ROOT / "static" / route.request.url.split("/static/")[-1]
            route.fulfill(status=200, body=path.read_bytes()) if path.is_file() else route.fulfill(status=404, body="")
        page.route("http://portal.test/**", lambda route: route.fulfill(status=200, body=""))
        page.route("http://portal.test/static/**", serve)
        page.goto("http://portal.test/")
        for name, versions in screens.items():
            for version, html in versions.items():
                page.set_content(html, wait_until="load")
                page.add_style_tag(content="*,*::before,*::after{animation:none!important;transition:none!important}")
                page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.screenshot(path=str(CAPTURES / f"{name}-{version}-{page.viewport_size['width']}.png"), full_page=True)
        page.set_content(screens["members"]["candidate"], wait_until="load")
        assert page.get_by_role("heading", name="Access without a direct assignment").is_visible()
        form = page.locator(f"#studio-member-role-{user.pk}")
        form.locator("select").select_option("viewer")
        assert form.locator("select").input_value() == "viewer"
        assert page.locator(f'[data-settings-refresh="member-role-{user.pk}"]').inner_text().startswith("admin")
        failure = [False]
        initial = [True]
        posts = []
        def portal(route):
            if route.request.method == "POST":
                posts.append(route.request.post_data)
                if failure[0]:
                    route.fulfill(status=400, content_type="application/json", body='{"ok":false,"message":"Role save failed.","errors":{"role":["Try another role."]}}')
                else:
                    route.fulfill(status=200, content_type="application/json", body=saved_response.content)
            else:
                html = screens["members"]["candidate"] if initial[0] else saved_html
                initial[0] = False
                route.fulfill(status=200, content_type="text/html", body=html)
        page.route("http://portal.test/s/**", portal)
        page.goto(f"http://portal.test/s/{org.slug}/{studio_tree.slug}/settings/members")
        other = page.locator(f"#studio-member-role-{neighbor.pk}")
        other.locator("select").select_option("developer")
        form = page.locator(f"#studio-member-role-{user.pk}")
        form.locator("select").select_option("viewer")
        save = form.get_by_role("button", name="Save changes")
        save.click()
        expect(form).to_contain_text("Studio member role saved.")
        expect(page.locator(f'[data-settings-refresh="member-role-{user.pk}"]')).to_contain_text("Direct studio assignment: viewer")
        assert other.locator("select").input_value() == "developer"
        assert save.evaluate("element => element === document.activeElement")
        failure[0] = True
        form.locator("select").select_option("developer")
        save.scroll_into_view_if_needed()
        save.focus()
        scroll = page.evaluate("scrollY")
        save.click()
        expect(form).to_contain_text("Role save failed.")
        assert form.locator("select").input_value() == "developer"
        assert other.locator("select").input_value() == "developer"
        assert save.evaluate("element => element === document.activeElement")
        assert abs(page.evaluate("scrollY") - scroll) <= 1
        before_remove = len(posts)
        dialogs = []
        def cancel_remove(dialog):
            dialogs.append(dialog.message)
            dialog.dismiss()
        page.once("dialog", cancel_remove)
        form.locator("xpath=ancestor::tr").get_by_role("button", name="Remove direct assignment").click()
        assert dialogs and "group default roles still apply" in dialogs[0]
        assert len(posts) == before_remove
        assert form.locator("select").input_value() == "developer"
        assert other.locator("select").input_value() == "developer"
        browser.close()


@pytest.mark.heavy
@pytest.mark.django_db
def test_role_scope_mobile_capture(org, studio_tree, make_user, login, org_admin):
    # The same bounded fixture and comparisons at phone width, kept opt-in.
    # Patch only viewport construction so the desktop behavior assertions also run.
    from unittest.mock import patch
    from playwright.sync_api import Browser
    original = Browser.new_page
    def mobile_page(self, **kwargs):
        kwargs["viewport"] = {"width": 390, "height": 844}
        return original(self, **kwargs)
    with patch.object(Browser, "new_page", mobile_page):
        with patch(__name__ + ".CAPTURES", ROOT / "artifacts" / "role-scope-ui-mobile"):
            test_role_and_source_scope_desktop(org, studio_tree, make_user, login, org_admin)
