"""Workspace runtime selection uses a single bounded, actor-authorized check."""
from datetime import timedelta

from django.utils import timezone
import pytest

from apps.assistant import llm
from apps.assistant.transport import TransportError
from apps.orgs import workspace_runtime as runtime
from apps.orgs.models import OrgAssistantConfig, WorkspaceRuntimeSwitch

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("prefer", [True, False])
def test_first_activation_requires_disclosed_selection(org, org_admin, login, probe, prefer):
    client = login(org_admin)
    url = f"/orgs/{org.slug}/settings/assistant"
    data = {"provider": "openai", "auth_mode": "api_key", "api_key": "test-key", "model": "gpt-6.2-sol",
            "openai_api": "responses", "opencode_effort": "high"}
    if prefer:
        data["prefer_opencode"] = "on"
    headers = {"HTTP_X_TRELLUM_FORM": "1"}
    assert client.post(url, data, **headers).json()["show_initial_runtime"]
    assert not WorkspaceRuntimeSwitch.objects.exists()
    result = client.post(url, {**data, "api_key": "", "enabled": "on"}, **headers).json()
    assert not result["show_initial_runtime"]
    cfg = OrgAssistantConfig.objects.get(org=org)
    assert cfg.effective_workspace_runtime == "trellum"
    assert cfg.opencode_effort == "high"
    assert WorkspaceRuntimeSwitch.objects.exists() == prefer
    if prefer:
        assert result["workspace_runtime_check"]["pending"]
        def verify(config, **kwargs):
            assert config.reasoning_effort == "high"
            return {"ok": True, "message": "Test passed", "metered": True}
        probe(verify)
        assert runtime.process_next()
        cfg.refresh_from_db()
        assert cfg.effective_workspace_runtime == "opencode"
    else:
        disabled = client.post(url, {**data, "api_key": ""}, **headers).json()
        assert not disabled["show_initial_runtime"]
        client.post(url, {**data, "api_key": "", "enabled": "on", "prefer_opencode": "on"}, **headers)
        cfg.refresh_from_db()
        assert cfg.workspace_runtime == "trellum" and not WorkspaceRuntimeSwitch.objects.exists()


def test_effort_change_preserves_key_and_invalidates_proof(org):
    from apps.orgs.forms import AssistantConfigForm
    cfg = OrgAssistantConfig.objects.create(org=org, enabled=True, provider="openai", model="gpt-6.2-sol",
        auth_mode="api_key", api_key="fixture", connection_check={"revision": 1})
    data = {"enabled": "on", "provider": "openai", "auth_mode": "api_key", "model": cfg.model,
            "opencode_effort": "high"}
    form = AssistantConfigForm(data, org=org, instance=cfg)
    assert form.is_valid(), form.errors
    cfg = form.save()
    assert cfg.config_revision == 2 and cfg.api_key == "fixture" and cfg.connection_check == {}
    assert llm.LLMConfig.from_config(cfg).reasoning_effort == "high"
    other = AssistantConfigForm({**data, "model": "gpt-4o"}, org=org, instance=cfg)
    assert not other.is_valid() and "opencode_effort" in other.errors
    gateway = AssistantConfigForm({**data, "model": "gpt-4o", "api_key": "new", "base_url": "https://proxy.invalid/v1"},
                                  org=org, instance=cfg)
    assert gateway.is_valid(), gateway.errors


@pytest.fixture
def switch(org, org_admin, login):
    cfg = OrgAssistantConfig.objects.create(org=org, enabled=True, model="qa-model", api_key="fixture",
        connection_check={"revision": 1, "checks": {"chat": {"ok": True}}})
    client = login(org_admin)
    url = f"/orgs/{org.slug}/settings/assistant"

    def choose(value, **data):
        state = client.get(url, {"section": "workspace-runtime"}).json()
        return client.post(url, {
            "section": "workspace-runtime", "workspace_runtime": value,
            "runtime_revision": state["runtime_revision"], "switch_token": state["switch_token"], **data,
        }, HTTP_X_TRELLUM_FORM="1")
    return cfg, choose


@pytest.fixture
def probe(monkeypatch):
    def ready(config):
        checks = config.connection_check.get("checks", {})
        valid = checks.get("opencode_chat", {}).get("tested_model") == config.model
        return valid, "" if valid else "Needs test"
    monkeypatch.setattr(llm, "opencode_ready", ready, raising=False)

    def install(fn):
        monkeypatch.setattr(llm, "check_workspace_runtime", fn, raising=False)
    return install


def test_stale_runtime_proof_does_not_show_verified(switch, monkeypatch):
    from apps.orgs.views import _assistant_check_updates

    cfg, _ = switch
    cfg.connection_check["checks"]["opencode_chat"] = {"ok": True, "message": "Old model passed"}
    monkeypatch.setattr(llm, "opencode_ready", lambda config: (False, "Recheck the current model."))
    updates = _assistant_check_updates(cfg)
    assert updates["assistant-opencode_chat-check"] == "OpenCode workspace Chat: Unavailable — Recheck the current model."
    assert "Verified" in updates["assistant-chat-check"]


def test_switch_runs_once_then_reuses_exact_qualification(switch, probe, org_admin):
    cfg, choose = switch
    calls = []

    def successful(config, **kwargs):
        assert kwargs["actor"] == org_admin and kwargs["org"] == cfg.org
        kwargs["before_step"]()
        calls.append(config.model)
        return {"ok": True, "message": "Test passed", "qualification": "tested", "metered": True}
    probe(successful)
    first = choose("opencode")
    assert first.status_code == 202 and first.json()["active"] == "trellum"
    duplicate = choose("opencode")
    assert duplicate.json()["switch_token"] == first.json()["switch_token"]
    assert runtime.process_next()
    assert not runtime.process_next()
    cfg.refresh_from_db()
    assert cfg.workspace_runtime == "opencode" and cfg.config_revision == 1
    assert cfg.connection_check["checks"]["chat"]["ok"]
    assert cfg.connection_check["checks"]["opencode_chat"]["tested_model"] == cfg.model
    assert choose("trellum").json()["active"] == "trellum"
    assert choose("opencode").json()["active"] == "opencode"
    assert calls == [cfg.model]


@pytest.mark.parametrize("event", ["failed", "provider-changed", "effort-changed", "cancelled", "role-revoked", "lease-expired"])
def test_failed_or_obsolete_result_cannot_activate(switch, probe, org_admin, event):
    cfg, choose = switch
    def changed(config, **kwargs):
        if event == "provider-changed":
            OrgAssistantConfig.objects.filter(pk=cfg.pk).update(config_revision=2)
        elif event == "effort-changed":
            OrgAssistantConfig.objects.filter(pk=cfg.pk).update(opencode_effort="low")
        elif event == "cancelled":
            assert choose("trellum").json()["active"] == "trellum"
        elif event == "role-revoked":
            type(org_admin).objects.filter(pk=org_admin.pk).update(is_active=False)
        elif event == "lease-expired":
            WorkspaceRuntimeSwitch.objects.update(changed_at=timezone.now() - timedelta(minutes=5))
        if event != "failed":
            with pytest.raises(TransportError):
                kwargs["before_step"]()
        return {"ok": event != "failed", "message": "Model did not return the required tool."}
    probe(changed)
    assert choose("opencode").status_code == 202
    assert runtime.process_next()
    cfg.refresh_from_db()
    assert cfg.effective_workspace_runtime == "trellum"
    assert "opencode_chat" not in cfg.connection_check["checks"]
    assert not runtime.snapshot(cfg.org)["pending"]


def test_stale_selection_and_unsupported_runtime(switch, probe):
    cfg, choose = switch
    assert choose("other").status_code == 400
    assert choose("opencode", runtime_revision=2).status_code == 409
    choose("trellum")
    assert choose("opencode", switch_token="").status_code == 409
    assert not runtime.process_next()


def test_expired_unclaimed_check_never_dispatches(switch, probe):
    cfg, choose = switch
    choose("opencode")
    WorkspaceRuntimeSwitch.objects.update(changed_at=timezone.now() - timedelta(minutes=5))
    probe(lambda *args, **kwargs: pytest.fail("Expired check reached provider"))
    assert not runtime.snapshot(cfg.org)["pending"]
    assert runtime.process_next()
    assert not runtime.process_next()
    assert cfg.effective_workspace_runtime == "trellum"


def test_runtime_selection_requires_admin_and_csrf(login, member, org, org_admin):
    from django.test import Client
    url = f"/orgs/{org.slug}/settings/assistant"
    data = {"section": "workspace-runtime", "workspace_runtime": "opencode", "runtime_revision": 1}
    client = login(member)
    assert client.get(url, {"section": "workspace-runtime"}).status_code == 403
    assert client.post(url, data).status_code == 403
    client = Client(enforce_csrf_checks=True)
    client.force_login(org_admin)
    assert client.post(url, data).status_code == 403
    assert not WorkspaceRuntimeSwitch.objects.exists()


def test_native_connection_check_keeps_cached_opencode_evidence(switch, probe, org_admin, login, monkeypatch):
    cfg, choose = switch
    probe(lambda *args, **kwargs: {"ok": True, "message": "Test passed", "qualification": "tested"})
    choose("opencode")
    runtime.process_next()
    choose("trellum")
    monkeypatch.setattr(llm, "check_connection", lambda config: {
        "ok": True, "checks": {"chat": {"ok": True}, "usage": {"ok": True}}})
    client = login(org_admin)
    result = client.post(f"/orgs/{cfg.org.slug}/settings/assistant/test").json()
    cfg.refresh_from_db()
    assert result["checks"] == cfg.connection_check["checks"]
    assert cfg.connection_check["checks"]["opencode_chat"]["tested_model"] == cfg.model
    assert choose("opencode").json()["active"] == "opencode"


@pytest.mark.parametrize("event", ["success", "failed", "cancelled", "missing_usage", "cap", "expired"])
def test_opencode_only_connection_checks_native_before_switch(switch, probe, org_admin, monkeypatch, event):
    from apps.assistant import budget
    cfg, choose = switch
    cfg.provider, cfg.model, cfg.openai_api = "openai", "gpt-6.2-sol", "responses"
    cfg.workspace_runtime = "opencode"
    cfg.monthly_budget_usd = 1
    cfg.opencode_effort = "high"
    cfg.price_in_per_mtok, cfg.price_out_per_mtok = 1, 2
    evidence = {"ok": True, "tested_model": cfg.model, "metered": True}
    cfg.connection_check = {"revision": 1, "checks": {"opencode_chat": evidence}}
    cfg.save()
    charges, calls = [], []
    monkeypatch.setattr(budget, "record", lambda org, user, cost: charges.append((org.pk, user.pk, cost)))
    if event == "cap":
        monkeypatch.setattr(budget, "precheck", lambda *a, **k: (False, "Cap reached"))

    def stream(config, messages, system, tools, **kwargs):
        assert config.workspace_runtime == "trellum" and config.reasoning_effort == ""
        calls.append(kwargs["purpose"])
        if event == "cancelled" and len(calls) == 1:
            assert choose("opencode").json()["active"] == "opencode"
        if len(messages) == 1 and event != "failed":
            block = {"type": "tool_use", "name": "connection_probe", "id": "test", "input": {"value": "probe"}}
        else:
            block = {"type": "text", "text": "OK"}
            yield {"type": "text_delta", "text": "OK"}
        usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        yield {"type": "response", "blocks": [block], "stop_reason": "stop",
               "usage": None if event == "missing_usage" else usage}

    monkeypatch.setattr(llm, "_adapter", lambda provider: stream)
    first = choose("trellum")
    pending = first.json()
    assert first.status_code == 202 and pending["pending"]
    assert pending["active"] == "opencode" and pending["selected"] == "trellum"
    assert choose("trellum").json()["switch_token"] == pending["switch_token"]
    if event == "expired":
        WorkspaceRuntimeSwitch.objects.update(changed_at=timezone.now() - timedelta(minutes=5))
    assert runtime.process_next()
    assert not runtime.process_next()
    cfg.refresh_from_db()
    assert cfg.connection_check["checks"]["opencode_chat"] == evidence
    assert not runtime.snapshot(cfg.org)["pending"]
    if event == "success":
        assert calls == ["chat", "chat", "alert"]
        assert charges == [(cfg.org_id, org_admin.pk, 0.000020)] * 3
        assert cfg.workspace_runtime == "trellum" and llm.is_available(cfg.org, "workspace")[0]
        assert choose("opencode").json()["active"] == "opencode"
        assert choose("trellum").json()["active"] == "trellum"
        assert not runtime.process_next()
    else:
        assert cfg.workspace_runtime == "opencode"
        assert "chat" not in cfg.connection_check["checks"]
        if event in ("cap", "expired"):
            assert not calls and not charges
        if event in ("cancelled", "missing_usage"):
            assert calls == ["chat"]


def test_native_probe_cannot_publish_across_a_runtime_switch(switch, probe, org_admin, login, monkeypatch):
    cfg, choose = switch
    original = cfg.connection_check
    def changed(config):
        choose("opencode")
        return {"ok": False, "checks": {"chat": {"ok": False}}}
    monkeypatch.setattr(llm, "check_connection", changed)
    result = login(org_admin).post(f"/orgs/{cfg.org.slug}/settings/assistant/test").json()
    cfg.refresh_from_db()
    assert result["stale"] and cfg.connection_check == original


def test_saved_model_change_checks_new_model_before_use(switch, probe, org_admin, login):
    cfg, choose = switch
    calls = []
    def succeed(config, **kwargs):
        calls.append(config.model)
        return {"ok": True, "message": "Test passed", "qualification": "tested"}
    probe(succeed)
    choose("opencode")
    runtime.process_next()
    result = login(org_admin).post(f"/orgs/{cfg.org.slug}/settings/assistant", {
        "provider": cfg.provider, "auth_mode": "api_key", "enabled": "on",
        "model": "new-qa-model", "api_key": "", "config_revision": 1,
    }, HTTP_X_TRELLUM_FORM="1").json()
    assert result["workspace_runtime_check"]["pending"]
    cfg.refresh_from_db()
    assert cfg.workspace_runtime == "opencode" and cfg.connection_check == {}
    assert runtime.process_next()
    cfg.refresh_from_db()
    assert calls == ["qa-model", "new-qa-model"]
    assert cfg.connection_check["checks"]["opencode_chat"]["tested_model"] == "new-qa-model"


def test_retesting_active_runtime_is_durable_and_failed_evidence_blocks_use(switch, probe, org_admin, login, monkeypatch):
    cfg, choose = switch
    probe(lambda *args, **kwargs: {"ok": True, "message": "Test passed", "qualification": "tested"})
    choose("opencode")
    runtime.process_next()
    monkeypatch.setattr(llm, "check_connection", lambda config: {"ok": True, "checks": {"chat": {"ok": True}}})
    probe(lambda *args, **kwargs: {"ok": False, "message": "Model failed the test."})
    response = login(org_admin).post(f"/orgs/{cfg.org.slug}/settings/assistant/test").json()
    assert response["workspace_runtime_check"]["pending"]
    assert runtime.process_next()
    cfg.refresh_from_db()
    assert cfg.connection_check["checks"]["opencode_chat"]["ok"] is False
    assert choose("trellum").json()["active"] == "trellum"
