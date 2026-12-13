"""Rendered provider settings use shared saves and reject obsolete probe results."""
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from apps.orgs.models import OrgAssistantConfig

ROOT = Path(__file__).resolve().parents[3]
pytestmark = pytest.mark.django_db


@pytest.fixture
def page(login, org_admin, org):
    OrgAssistantConfig.objects.create(org=org, enabled=True, provider="openai", api_key="stored", model="gpt-4o")
    html = login(org_admin).get(f"/orgs/{org.slug}/settings/assistant").content.decode()
    html = re.sub(r'<script\b[^>]*\bsrc=[^>]*>.*?</script>', '', html, flags=re.S)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        current = browser.new_page(viewport={"width": 1280, "height": 900})
        def route(request):
            path = request.request.url.split("portal.example", 1)[-1]
            if path == "/settings":
                request.fulfill(body=html, content_type="text/html")
            elif path.startswith("/static/"):
                file = ROOT / "static" / path.removeprefix("/static/").split("?", 1)[0]
                if file.is_file():
                    request.fulfill(path=file, content_type="text/css" if file.suffix == ".css" else "application/octet-stream")
                else:
                    request.abort()
            else:
                request.abort()
        current.route("**/*", route)
        current.goto("https://portal.example/settings")
        current.add_script_tag(content=(ROOT / "static/settings-forms.js").read_text(encoding="utf-8"))
        current.add_script_tag(content=(ROOT / "static/assistant-settings.js").read_text(encoding="utf-8"))
        yield current
        browser.close()


def fake_fetch(page):
    # Deliberately ignores abort so stale response suppression is exercised.
    page.evaluate("() => {window.requests = []; window.fetch = (url, options) => new Promise(resolve => requests.push({url, options, resolve}));}")


def test_offline_hints_follow_model_and_endpoint_without_sending_a_probe(page):
    fake_fetch(page)
    expect(page.locator("#assistant-initial-runtime")).to_be_hidden()
    page.fill("#id_model", "gpt-6.2-sol")
    expect(page.locator("#assistant-model-info")).to_contain_text("Responses recommended")
    page.select_option("#id_opencode_effort", "high")
    expect(page.locator("#assistant-test")).to_be_disabled()
    page.fill("#id_model", "gpt-4o")
    expect(page.locator("#id_opencode_effort")).to_have_value("")
    expect(page.locator("#assistant-model-info")).to_contain_text("default effort only")
    page.locator('#orgAssistantForm details > summary').first.click()
    page.fill("#id_base_url", "https://gateway.invalid/v1")
    expect(page.locator("#assistant-model-info")).not_to_contain_text("Catalog estimate")
    assert page.evaluate("requests.length") == 0


def resolve(page, index, payload, status=200):
    page.evaluate("args => requests[args.index].resolve(new Response(JSON.stringify(args.payload), {status: args.status, headers: {'Content-Type':'application/json'}}))", {"index": index, "payload": payload, "status": status})


def connection(provider="openai", **changes):
    result = {"provider": provider, "base_url": "https://api.openai.com/v1", "auth_mode": "api_key", "cloud_config": {}, "model": "gpt-4o"}
    result.update(changes)
    return result


def test_conditional_fields_and_actual_rendered_screenshots(page, tmp_path):
    screenshots = tmp_path / "provider-settings-review"
    page.locator('#orgAssistantForm details > summary').first.click()
    page.locator('[name="base_url"]').fill('https://draft-gateway.example/v1')
    page.select_option('[name="provider"]', 'azure')
    assert page.locator('[name="base_url"]').input_value() == ''
    assert page.locator('[name="model"]').input_value() == ''
    page.select_option('[name="auth_mode"]', 'client_secret')
    expect(page.locator('[name="tenant_id"]')).to_be_visible()
    expect(page.locator('[name="client_secret"]')).to_be_visible()
    expect(page.locator('[name="secret_access_key"]')).to_be_hidden()
    expect(page.locator('#assistant-models')).to_be_disabled()
    screenshots.mkdir(exist_ok=True)
    page.screenshot(path=str(screenshots / "azure-settings.png"), full_page=True)
    page.locator('[name="base_url"]').fill('https://draft-resource.openai.azure.com')
    page.select_option('[name="provider"]', 'vertex')
    assert page.locator('[name="base_url"]').input_value() == ''
    expect(page.locator('[name="project"]')).to_be_visible()
    expect(page.locator('[name="service_account"]')).to_be_visible()
    expect(page.locator('[data-endpoint-fields]')).to_be_hidden()
    page.screenshot(path=str(screenshots / "vertex-settings.png"), full_page=True)


def test_enhanced_save_preserves_scroll_focus_neighbor_draft_and_newer_edits(page):
    fake_fetch(page)
    page.evaluate("document.body.insertAdjacentHTML('beforeend', '<form data-settings-form id=neighbor><input name=notes value=original></form>'); TrellumSettingsForms.init(document.getElementById('neighbor'));")
    page.locator('#neighbor input').fill('neighbor draft')
    model = page.locator('[name="model"]')
    model.fill('submitted-model')
    model.evaluate("field => {field.focus({preventScroll:true}); scrollTo(0, scrollY + field.getBoundingClientRect().top - 200);}")
    position = page.evaluate('scrollY')
    assert position > 0
    page.locator('#orgAssistantForm').evaluate('form => {form.requestSubmit(); form.requestSubmit();}')
    expect(page.locator('#orgAssistantForm')).to_have_attribute('aria-busy', 'true')
    assert page.evaluate('requests.length') == 1
    model.fill('newer-model')
    assert page.evaluate('scrollY') == position
    resolve(page, 0, {"ok": True, "message": "Saved.", "config_revision": 2,
                     "saved_connection": connection(model="submitted-model"), "assistant_ready": False,
                     "values": {"api_key": ""}, "updates": {"assistant-readiness-reason": "Needs test"}})
    expect(page.locator('#orgAssistantForm [data-settings-dirty-status]')).to_contain_text('Newer changes are still unsaved')
    expect(page.locator('#neighbor [data-settings-dirty-status]')).to_have_text('Unsaved changes')
    expect(page.locator('#chatStorageForm [data-settings-dirty-status]')).to_be_empty()
    assert model.input_value() == 'newer-model'
    assert page.locator('#neighbor input').input_value() == 'neighbor draft'
    assert page.evaluate('document.activeElement.name') == 'model'
    assert page.evaluate('scrollY') == position
    assert page.url == 'https://portal.example/settings'
    page.locator('#orgAssistantForm').evaluate('form => form.requestSubmit()')
    resolve(page, 1, {"ok": False, "message": "Enter a model", "errors": {"model": ["Invalid model"]}}, 400)
    expect(model).to_have_attribute('aria-invalid', 'true')
    assert model.input_value() == 'newer-model'
    assert page.locator('#neighbor input').input_value() == 'neighbor draft'


def test_discovery_failure_allows_manual_entry_and_keeps_catalog_while_typing(page):
    fake_fetch(page)
    page.locator('#assistant-models').click()
    resolve(page, 0, {"ok": False, "message": "Discovery failed; enter manually.", "models": [], "config_revision": 1})
    expect(page.locator('#assistant-model-status')).to_contain_text('enter manually')
    page.locator('[name="model"]').fill('manual-model')
    expect(page.locator('#assistant-models')).to_be_enabled()
    page.locator('#assistant-models').click()
    resolve(page, 1, {"ok": True, "message": "Loaded", "models": [{"id": "model-one"}], "config_revision": 1})
    expect(page.locator('#assistant-model-list option')).to_have_count(1)
    page.locator('[name="model"]').fill('model-')
    expect(page.locator('#assistant-model-list option')).to_have_count(1)
    page.select_option('[name="provider"]', 'litellm')
    expect(page.locator('#assistant-models')).to_be_disabled()
    expect(page.locator('#assistant-model-list option')).to_have_count(0)


def test_late_test_and_discovery_ignored_and_current_check_updates_readiness(page):
    fake_fetch(page)
    page.evaluate("document.getElementById('assistant-readiness').classList.remove('success');")
    page.locator('#assistant-test').click()
    page.locator('[name="model"]').fill('draft-model')
    resolve(page, 0, {"ok": True, "message": "OBSOLETE", "config_revision": 1, "checks": {"chat": {"ok": True}}})
    expect(page.locator('#assistant-test-result')).to_be_hidden()
    page.locator('[name="model"]').fill('gpt-4o')
    page.locator('#assistant-test').click()
    resolve(page, 1, {"ok": True, "message": "Verified", "config_revision": 1, "assistant_available": True, "assistant_reason": "",
                     "checks": {"chat": {"ok": True, "message": "Streamed tools"}, "alerts": {"ok": False, "message": "Unsupported forced tool"}, "usage": {"ok": True, "message": "Metered"}}})
    expect(page.locator('#assistant-readiness')).to_have_class(re.compile('success'))
    expect(page.locator('[data-settings-text="assistant-alerts-check"]')).to_contain_text('Unavailable')
    page.locator('#assistant-models').click()
    page.select_option('[name="provider"]', 'azure')
    resolve(page, 2, {"ok": True, "message": "OBSOLETE", "config_revision": 1, "models": [{"id": "old-provider-model"}]})
    expect(page.locator('#assistant-model-list option')).to_have_count(0)
    expect(page.locator('#assistant-model-status')).not_to_contain_text('OBSOLETE')


def test_explicit_responses_selection_requires_save_and_invalidates_probe(page):
    fake_fetch(page)
    expect(page.locator('[name="openai_api"]')).to_be_visible()
    assert page.locator('[name="openai_api"]').input_value() == 'chat_completions'
    page.locator('#assistant-test').click()
    page.select_option('[name="openai_api"]', 'responses')
    expect(page.locator('#assistant-test')).to_be_disabled()
    expect(page.locator('#assistant-models')).to_be_disabled()
    resolve(page, 0, {"ok": True, "message": "OLD PROTOCOL", "config_revision": 1})
    expect(page.locator('#assistant-test-result')).to_be_hidden()
    page.locator('#orgAssistantForm').evaluate('form => form.requestSubmit()')
    resolve(page, 1, {"ok": True, "message": "Saved", "config_revision": 2,
                     "saved_connection": connection(openai_api='responses'), "assistant_ready": True})
    expect(page.locator('#assistant-test')).to_be_enabled()
    assert page.locator('[name="openai_api"]').input_value() == 'responses'
    page.select_option('[name="provider"]', 'litellm')
    expect(page.locator('[name="openai_api"]')).to_be_hidden()
    assert page.locator('[name="openai_api"]').input_value() == 'chat_completions'
    page.select_option('[name="provider"]', 'openai')
    assert page.locator('[name="openai_api"]').input_value() == 'responses'


def test_responses_settings_desktop_visual(page):
    import os
    artifact = os.environ.get('TRELLUM_REVIEW_ARTIFACTS')
    if artifact:
        page.select_option('[name="openai_api"]', 'responses')
        page.locator('[name="openai_api"]').scroll_into_view_if_needed()
        page.screenshot(path=str(Path(artifact) / 'provider-desktop.png'))
    expect(page.locator('[name="openai_api"]')).to_be_visible()


@pytest.mark.heavy
def test_responses_settings_mobile_visual(page):
    import os
    page.set_viewport_size({'width': 390, 'height': 844})
    page.select_option('[name="openai_api"]', 'responses')
    expect(page.locator('[name="openai_api"]')).to_be_visible()
    artifact = os.environ.get('TRELLUM_REVIEW_ARTIFACTS')
    if artifact:
        page.locator('[name="openai_api"]').scroll_into_view_if_needed()
        page.screenshot(path=str(Path(artifact) / 'provider-mobile.png'))
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_runtime_change_saves_independently_and_shows_active_model_check(page):
    fake_fetch(page)
    expect(page.locator('#workspaceRuntimeSetup')).to_be_hidden()
    page.locator('#orgAssistantForm [name="model"]').fill('unsaved draft')
    runtime = page.locator('#workspaceRuntimeForm [name="workspace_runtime"]')
    runtime.select_option("opencode")
    expect(page.locator('#workspaceRuntimeForm')).to_have_attribute('aria-busy', 'true')
    assert page.evaluate("requests[0].options.body.get('section')") == 'workspace-runtime'
    assert page.evaluate("requests[0].options.body.has('model')") is False
    resolve(page, 0, {"ok": True, "active": "opencode", "selected": "opencode", "pending": False,
                      "runtime_revision": 1, "switch_token": "6f67d1ff-8e95-4470-88d5-1071a368caba",
                      "message": "Workspace runtime saved."})
    expect(page.locator('#workspaceRuntimeActive')).to_have_text('Active runtime · OpenCode')
    assert page.locator('#orgAssistantForm [name="model"]').input_value() == 'unsaved draft'
    expect(page.locator('#orgAssistantForm [data-settings-dirty-status]')).to_contain_text('Unsaved changes')
    runtime.select_option("trellum")
    assert page.evaluate("requests[1].options.body.get('workspace_runtime')") == 'trellum'


def test_failed_runtime_qualification_keeps_previous_selection(page):
    fake_fetch(page)
    choice = page.locator('#workspaceRuntimeForm [name="workspace_runtime"]')
    choice.select_option("opencode")
    state = {"ok": True, "active": "trellum", "runtime_revision": 1,
             "switch_token": "6f67d1ff-8e95-4470-88d5-1071a368caba"}
    resolve(page, 0, {**state, "pending": True, "selected": "opencode",
                      "message": "Checking the saved model with OpenCode…"}, 202)
    expect(page.locator('#workspaceRuntimeActive')).to_have_text('Active runtime · Trellum')
    page.wait_for_function('requests.length === 2')
    assert page.evaluate('requests[1].url') == '?section=workspace-runtime'
    resolve(page, 1, {**state, "pending": False, "selected": "trellum",
                      "message": "The model did not call the test tool."})
    expect(choice).to_have_value('trellum')
    expect(page.locator('#workspaceRuntimeForm [role=status]')).to_have_text('The model did not call the test tool.')
