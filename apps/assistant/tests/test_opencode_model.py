"""Verify runtime selection, paid-model qualification and governed turn boundaries."""
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core.exceptions import PermissionDenied

from apps.assistant import budget, llm, opencode_runtime, source_continuations, source_queries
from apps.assistant.insights_models import AssistantTurnLog
from apps.assistant.tests.test_answer_review import submit_response
from apps.assistant.tests.test_message_sse import frames
from apps.assistant.tests.test_provider_runtime import USAGE, response, run, tool
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_continuations import begin, source_call
from apps.assistant.tests.test_source_queries import executor  # noqa: F401


MODEL = llm.LLMConfig(provider="litellm", model="qa-model", base_url="https://qa.invalid/v1", auth_mode="none")


class Probe:
    def __init__(self, mode):
        self.mode = mode
        self.calls = self.continued_steps = 0

    def __call__(self, config, history, system, schemas, **kwargs):
        assert [s["name"] for s in schemas] == ["connection_probe"]
        self.calls += 1
        usage = None if self.mode == "unmetered" else USAGE
        if self.calls == 1:
            if self.mode == "text_only":
                yield response(usage=usage)
            else:
                args = {"value": "wrong" if self.mode == "wrong_argument" else "probe"}
                yield response([tool(args=args, name="connection_probe")], usage=usage)
            return
        assert self.calls == 2 and history[-1]["tool_use_id"] == history[-2]["content"][0]["id"]
        receipt = history[-1]["result"].split()[-1]
        assert receipt not in str(history[:-1]) and receipt not in str(system)
        self.continued_steps = int(self.mode != "restart")
        text = "another receipt" if self.mode == "wrong_receipt" else receipt
        if self.mode != "no_stream":
            yield {"type": "text_delta", "text": "OK" if self.mode == "unrelated_stream" else text}
        blocks = [{"type": "text", "text": text}]
        if self.mode == "extra_tool":
            blocks.append(tool(name="connection_probe"))
        yield response(blocks, usage=usage)


def install_probe(monkeypatch, mode):
    probe = Probe(mode)
    monkeypatch.setattr(opencode_runtime, "support_error", lambda config: "")
    monkeypatch.setattr(opencode_runtime, "OpenCodeTurn", lambda: nullcontext(probe))
    return probe


@pytest.mark.parametrize("mode,calls,ok", [
    ("ok", 2, True), ("text_only", 1, False), ("wrong_argument", 1, False),
    ("wrong_receipt", 2, False), ("extra_tool", 2, False), ("restart", 2, False),
    ("no_stream", 2, False), ("unrelated_stream", 2, False),
])
def test_qualification_requires_real_tool_result_on_same_stream(monkeypatch, mode, calls, ok):
    probe = install_probe(monkeypatch, mode)
    check = llm.check_workspace_runtime(MODEL)
    assert check["ok"] is ok and probe.calls == calls
    assert check["tested_model"] == MODEL.model and check["runtime_build"] == opencode_runtime.RUNTIME_ID


def test_model_catalog_only_shows_current_runtime_proof(monkeypatch):
    from apps.assistant.openai_protocol import catalog_entry

    install_probe(monkeypatch, "ok")
    config = replace(MODEL, provider="openai", base_url="https://api.openai.com/v1",
                     auth_mode="api_key", api_key="test-key", openai_api="responses",
                     workspace_runtime="opencode", connection_check={"revision": 1, "checks": {"chat": {"ok": True}}})
    assert catalog_entry(config, config.model)["tested"] is False
    config.connection_check["checks"]["opencode_chat"] = llm.check_workspace_runtime(config)
    assert catalog_entry(config, config.model)["tested"] is True
    assert catalog_entry(config, "other")["tested"] is False
    assert catalog_entry(replace(config, config_revision=2), config.model)["tested"] is False
    assert catalog_entry(replace(config, reasoning_effort="high"), config.model)["tested"] is False


def test_proof_bound_to_exact_configuration_and_engine(monkeypatch):
    install_probe(monkeypatch, "ok")
    config = replace(MODEL, org_id="org-a", config_id=7, api_key="test-key", auth_mode="api_key")
    check = llm.check_workspace_runtime(config)
    config = replace(config, connection_check={"revision": 1, "checks": {"opencode_chat": check}})
    assert llm.opencode_ready(config) == (True, "")
    for changed in ({"org_id": "org-b"}, {"config_id": 8}, {"config_revision": 2}, {"model": "other"},
                    {"base_url": "https://another.invalid/v1"}, {"api_key": "rotated"}):
        assert not llm.opencode_ready(replace(config, **changed))[0]
    monkeypatch.setattr(opencode_runtime, "RUNTIME_ID", "different-build")
    assert not llm.opencode_ready(config)[0]


@pytest.mark.parametrize("mode,deny_second,ok,charges", [
    ("ok", False, True, 2), ("wrong_receipt", False, False, 2),
    ("ok", True, False, 1), ("unmetered", False, False, 0),
])
def test_qualification_checks_and_charges_each_model_step(monkeypatch, mode, deny_second, ok, charges):
    probe = install_probe(monkeypatch, mode)
    booked, fences = [], []
    def available(org, actor, *, qualifying):
        assert qualifying
        return (not deny_second or not booked), "Budget exhausted"
    monkeypatch.setattr(budget, "precheck", available)
    monkeypatch.setattr(budget, "record", lambda org, actor, cost: booked.append(cost))
    config = replace(MODEL, price_in=Decimal("3"), price_out=Decimal("7"), budgeted=True)
    check = llm.check_workspace_runtime(config, org=1, actor=2, before_step=lambda: fences.append(True))
    assert check["ok"] is ok and len(booked) == charges
    assert check["cost_usd"] == round(sum(booked), 6)
    assert len(fences) >= probe.calls and probe.calls == max(1, charges)


@pytest.mark.parametrize("purpose", ["chat", "alert"])
def test_other_surfaces_keep_native_adapter(monkeypatch, purpose):
    monkeypatch.setattr(opencode_runtime, "OpenCodeTurn", lambda: pytest.fail("Only workspace Chat uses OpenCode"))
    events, _, _ = run(monkeypatch, [[response()]], config=replace(MODEL, workspace_runtime="opencode"),
                       purpose=purpose)
    assert events[-1]["type"] == "done"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change_runtime", [False, True])
def test_selected_workspace_runtime_owns_message_and_resume(
        source_context, assistant_config, executor, login, monkeypatch, change_runtime):
    studio, _, session, grant = source_context
    assistant_config.provider = "openai"
    assistant_config.model = "gpt-4o"
    assistant_config.workspace_runtime = "opencode"
    config = llm.LLMConfig.from_config(assistant_config)
    assistant_config.connection_check = {"revision": config.config_revision, "checks": {
        "opencode_chat": {"ok": True, "metered": True, "qualification": llm._connection_identity(config, runtime="opencode")}}}
    assistant_config.save()
    monkeypatch.setattr(opencode_runtime, "support_error", lambda config: "")
    monkeypatch.setattr(llm, "_adapter", lambda name: pytest.fail("Unexpected native dispatch"))
    dispatches = []
    def selected(*args, **kwargs):
        dispatches.append(1)
        if len(dispatches) == 1:
            yield source_call(grant)
        else:
            from apps.assistant.tests.test_answer_review import submission
            result = next(m for m in reversed(args[1]) if m.get("tool_use_id") == "read")
            yield from submit_response(submission(result))
    monkeypatch.setattr(opencode_runtime, "OpenCodeTurn", lambda: nullcontext(selected))
    begin(source_context, login)
    if change_runtime:
        assistant_config.workspace_runtime = "trellum"
        assistant_config.save(update_fields=["workspace_runtime"])
    assert source_queries.process_next(worker_id="test")
    assert source_continuations.process_next()
    assert not source_continuations.process_next()
    rows = list(AssistantTurnLog.objects.filter(session=session).order_by("id"))
    assert rows[0].trigger == "message" and rows[0].runtime == "opencode" and rows[0].outcome == "paused"
    if change_runtime:
        assert len(rows) == len(dispatches) == 1
        session.refresh_from_db()
        assert session.state.get("_source_continuation_error")
    else:
        assert rows[-1].runtime == "opencode" and rows[-1].trigger == "source_resume"
        assert rows[-1].outcome == "succeeded"
    assert executor.execute_query.call_count == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("selected", ["trellum", "opencode"])
def test_switch_keeps_visible_chat_and_excludes_previous_private_tool_history(
        source_context, assistant_config, login, monkeypatch, selected):
    studio, actor, session, _ = source_context
    assistant_config.provider = "openai"
    assistant_config.model = "gpt-4o"
    assistant_config.workspace_runtime = selected
    config = llm.LLMConfig.from_config(assistant_config)
    assistant_config.connection_check = {"revision": config.config_revision, "checks": {
        "opencode_chat": {"ok": True, "metered": True, "qualification": llm._connection_identity(config, runtime="opencode")}}}
    assistant_config.save()
    previous = "opencode" if selected == "trellum" else "trellum"
    transcript = [{"role": "user", "content": "What is available?"},
                  {"role": "assistant", "content": [tool(name="list_reports")]},
                  {"role": "tool", "tool_use_id": "tool-1", "name": "list_reports", "result": "PRIVATE_TOOL_OUTPUT"},
                  {"role": "user", "_internal": True, "content": "PRIVATE_REPAIR"},
                  {"role": "assistant", "content": [{"type": "text", "text": "You can explore sales."}]}]
    session.state.update(transcript=transcript, _answer_review={"status": "accepted"},
                         _provider={"identity": llm._connection_identity(config, runtime=previous),
                                    "messages": {"1": {"private": "PRIVATE_REASONING"}}})
    session.save(update_fields=["state"])
    calls = []
    def adapter(config, messages, *args, **kwargs):
        calls.append(messages)
        yield from submit_response({"mode": "help"})
    def wrong(*a):
        pytest.fail("The original runtime received a request after switching")
    monkeypatch.setattr(opencode_runtime, "support_error", lambda c: "")
    monkeypatch.setattr(opencode_runtime, "OpenCodeTurn", (lambda: nullcontext(adapter)) if selected == "opencode" else wrong)
    monkeypatch.setattr(llm, "_adapter", (lambda provider: adapter) if selected == "trellum" else wrong)
    client = login(actor)
    endpoint = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(endpoint, {"message": "Tell me more."}, content_type="application/json"))
    assert events[0][1]["workspace_runtime"] == selected
    assert any(kind == "done" for kind, _ in events) and events[-1][0] == "turn_end"
    assert len(calls) == 1
    assert calls[0][:2] == [{"role": "user", "content": "What is available?"},
                             {"role": "assistant", "content": "You can explore sales."}]
    assert "PRIVATE_" not in str(calls) and len(calls[0]) == 3
    session.refresh_from_db()
    assert session.transcript[:len(transcript)] == transcript


@pytest.mark.django_db
@pytest.mark.parametrize("pinned,runtime,same,expected", [
    (False, "trellum", True, True), (False, "opencode", True, False),
    (True, "trellum", False, False), (True, "opencode", True, True),
])
def test_client_owned_source_results_require_original_runtime_and_connection(monkeypatch, pinned, runtime, same, expected):
    session = SimpleNamespace(state={"_source_pending": {"id": "test-read"}})
    if pinned:
        session.state["_source_provider_identity"] = "original"
    monkeypatch.setattr("apps.assistant.turns.check", lambda s: None)
    consumed = []
    def resume(s, **kwargs):
        consumed.append(kwargs)
        return True
    monkeypatch.setattr("apps.assistant.source_tools.resume", resume)
    args = dict(actor=None, studio=None, query_id="test-read", runtime=runtime,
                provider_identity="original" if same else "other")
    if expected:
        assert source_continuations.consume(session, **args) and len(consumed) == 1
        assert "_source_provider_identity" not in session.state
    else:
        with pytest.raises(PermissionDenied):
            source_continuations.consume(session, **args)
        assert not consumed
