"""Fake successes validate test infrastructure, never actual model support."""
import copy
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.assistant import answer_review, llm
from apps.assistant.system_prompt import build_system_prompt
from apps.assistant.tests import qualification_config as cfg
from apps.assistant.tests import qualification_journey as journey
from apps.assistant.tests.qualification_fixtures import built, qualification_box  # noqa: F401
from apps.assistant.tests.test_answer_review import submission
from apps.assistant.tests.test_provider_runtime import CONFIG, response, tool
from apps.assistant.transport import TransportError


def row(**changes):
    return {"name": "first", "provider": "openai", "auth_mode": "api_key",
            "model": "synthetic-a", "api_key": "__SECRET__", **changes}


def test_multiple_explicit_models_same_provider_and_legacy():
    cases, _ = cfg.parse_payload({"connections": [row(), row(name="second", model="synthetic-b")]})
    assert [c.values["model"] for c in cases] == ["synthetic-a", "synthetic-b"]
    assert "__SECRET__" not in repr(cases)
    old, _ = cfg.parse_payload({"connections": [{"provider": "openai", "api_key": "__SECRET__"}]})
    assert old[0].values["model"] == "gpt-4o"
    assert cfg.build_config(old[0].values).api_key == "__SECRET__"


@pytest.mark.parametrize("payload", [
    {}, {"connections": []}, {"connections": "__SECRET__"},
    {"connections": [row()] * (cfg.MAX_CASES + 1)},
    {"connections": [row(), row(model="synthetic-b")]},
    {"connections": [row(), row(name="second")]},
    {"connections": [row(), {"provider": "openai", "model": "synthetic-b"}]},
    {"connections": [row(provider="__SECRET__")]},
    {"connections": [row(model="") ]},
    {"connections": [row(name="../../__SECRET__")]},
    {"connections": [row(base_url="https://user:__SECRET__@example.com")]},
    {"connections": [row(base_url="https://example.com?key=__SECRET__")]},
    {"connections": [row(auth_mode="none", base_url="")]},
    {"connections": [row(actions_enabled="true")]},
    {"connections": [row(api_key="x" * 16385)]},
    {"connections": [row(cloud_credentials=[]) ]},
    {"connections": [row(provider="azure", auth_mode="workload", base_url="https://unit.openai.azure.com", org_id="unit")]},
    {"connections": [row()], "workload_identity_orgs": {"openai": ["unit"]}},
    {"connections": [row()], "extra": "__SECRET__"},
])
def test_invalid_campaign_is_secret_safe(payload):
    with pytest.raises(cfg.ConfigurationError) as error:
        cfg.parse_payload(payload)
    assert str(error.value) == cfg.INVALID


@pytest.mark.parametrize("content", [b'{"connections": [', b'\xff', b' ' * (cfg.MAX_CONFIG_BYTES + 1),
    b'{"connections": [], "connections": "__SECRET__"}', b'[' * 2000])
def test_bad_file_is_rejected_before_activation(tmp_path, monkeypatch, content):
    path = tmp_path / "explicit.json"
    path.write_bytes(content)
    init = Mock(side_effect=AssertionError("provider initialized"))
    monkeypatch.setattr(llm, "_adapter", init)
    with pytest.raises(cfg.ConfigurationError, match="^Invalid qualification"):
        cfg.load_campaign({"ASSISTANT_RUN_LIVE_TESTS": "1", "ASSISTANT_LIVE_TEST_CONFIG_FILE": str(path)})
    init.assert_not_called()


def test_opt_in_file_load_and_workload_allowlist(tmp_path):
    path = tmp_path / "explicit.json"
    path.write_text(json.dumps({"connections": [row(provider="azure", auth_mode="workload",
        base_url="https://unit.openai.azure.com", org_id="unit")], "workload_identity_orgs": {"azure": ["unit"]}}))
    cases, allowed = cfg.load_campaign({"ASSISTANT_RUN_LIVE_TESTS": "1", "ASSISTANT_LIVE_TEST_CONFIG_FILE": str(path)})
    assert len(cases) == 1 and allowed == {"azure": ["unit"]}


def test_config_load_without_posix_nonblocking_flag(tmp_path, monkeypatch):
    path = tmp_path / "explicit.json"
    path.write_text(json.dumps({"connections": [row()]}))
    monkeypatch.delattr(cfg.os, "O_NONBLOCK", raising=False)
    cases, _ = cfg.load_campaign({"ASSISTANT_RUN_LIVE_TESTS": "1",
                                  "ASSISTANT_LIVE_TEST_CONFIG_FILE": str(path)})
    assert len(cases) == 1 and cases[0].values["model"] == "synthetic-a"


def test_no_opt_in_and_collection_never_reads_secrets_or_initializes_provider(monkeypatch):
    def forbidden(*a, **kw):
        raise AssertionError("secret read or client initialization")
    real_stat = Path.stat
    real_open = Path.open

    def guard_stat(self, *a, **kw):
        if "/__SECRET__" in str(self):
            forbidden()
        return real_stat(self, *a, **kw)

    def guard_open(self, *a, **kw):
        if "/__SECRET__" in str(self):
            forbidden()
        return real_open(self, *a, **kw)

    monkeypatch.setenv("ASSISTANT_RUN_LIVE_TESTS", "1")
    monkeypatch.setenv("ASSISTANT_LIVE_TEST_CONFIG_FILE", "/__SECRET__/operator.json")
    monkeypatch.setattr(cfg, "Path", forbidden)
    monkeypatch.setattr(cfg, "os", SimpleNamespace(**{**vars(cfg.os), "open": forbidden}))
    monkeypatch.setattr(Path, "stat", guard_stat)
    monkeypatch.setattr(Path, "open", guard_open)
    monkeypatch.setattr(llm, "_openai_client", forbidden)
    monkeypatch.setattr(llm, "_anthropic_client", forbidden)
    monkeypatch.setattr(llm, "_adapter", forbidden)
    from apps.assistant import cloud
    for name in ("_aws_client", "_vertex_client", "azure_openai_client", "_workload"):
        monkeypatch.setattr(cloud, name, forbidden)
    # Even opted-in collection is inert. Only fixture execution loads config.
    from apps.assistant.tests import test_cloud_live
    importlib.reload(test_cloud_live)
    assert len(test_cloud_live.PROVIDER_AUTH_CASES) == 17
    assert cfg.load_campaign({"ASSISTANT_LIVE_TEST_CONFIG_FILE": "/__SECRET__"}) is None
    monkeypatch.delenv("ASSISTANT_RUN_LIVE_TESTS")
    with pytest.raises(pytest.skip.Exception, match="unverified"):
        test_cloud_live.campaign.__wrapped__()


class SyntheticProvider:
    """Only deterministic test responses, entirely outside the live path."""
    def __init__(self, *, behavior="pass", usage=True, answer_text=None):
        self.behavior, self.usage, self.answer_text = behavior, usage, answer_text
        self.calls = []

    def __call__(self, config, messages, system, schemas, **kwargs):
        self.calls.append(copy.deepcopy((messages, schemas, kwargs)))
        if self.behavior == "exception":
            raise TransportError("unsupported", "__SECRET__ provider exception")
        names = {s["name"] for s in schemas}
        if names == {"connection_probe"}:
            if messages[-1]["role"] == "tool":
                yield {"type": "text_delta", "text": "OK"}
                blocks = [{"type": "text", "text": "OK"}]
            else:
                blocks = [tool(name="connection_probe")]
        else:
            prompt = next(m["content"] for m in reversed(messages) if m["role"] == "user" and not m.get("_internal"))
            if prompt.startswith("Hello"):
                args = {"mode": "help", "text": "I can help explore the synthetic report."}
                blocks = [tool(args, name=answer_review.NAME)]
            elif self.behavior == "draft":
                yield {"type": "text_delta", "text": "__WITHHELD_DRAFT__ 350"}
                blocks = [{"type": "text", "text": "__WITHHELD_DRAFT__ 350"}]
            elif self.behavior in {"clarification", "limitation"}:
                args = {"mode": self.behavior}
                if self.behavior == "clarification":
                    args.update(clarify=["period"], text="Which reporting period?")
                blocks = [tool(args, name=answer_review.NAME)]
            elif "refund rate" in prompt:
                args = {
                    "mode": "limitation",
                    "text": "The available dataset records daily revenue by date and platform, so refunds are absent.",
                }
                blocks = [tool(args, name=answer_review.NAME)]
            elif "inline line chart" in prompt:
                chart_ev = next(
                    (
                        m for m in reversed(messages)
                        if (m.get("provenance") or {}).get("group_by") == ["date"]
                    ),
                    None,
                )
                if not chart_ev:
                    blocks = [tool({"slug": "player-overview", "dataset_id": "revenue_daily",
                                    "group_by": ["date"], "metrics": [{"column": "revenue", "agg": "sum"}]},
                                   name="query_report_data")]
                else:
                    args = submission(chart_ev)
                    ref = {"tool_result_id": args["claims"][0]["tool_result_id"],
                           "evidence_hash": args["claims"][0]["evidence_hash"]}
                    args["claims"] = [
                        {**ref, "id": "d0", "row": 0, "column": "date", "scope": "cell"},
                        {**ref, "id": "r0", "row": 0, "column": "revenue", "scope": "cell"},
                        {**ref, "id": "d1", "row": 1, "column": "date", "scope": "cell"},
                        {**ref, "id": "r1", "row": 1, "column": "revenue", "scope": "cell"},
                    ]
                    args["text"] = "Daily revenue for {{d0}} was {{r0}} and for {{d1}} was {{r1}}."
                    args["charts"] = [{
                        "type": "line",
                        "title": "Daily revenue trend",
                        "x": "date",
                        "y": ["revenue"],
                        "sort": "asc",
                        **ref,
                    }]
                    blocks = [tool(args, name=answer_review.NAME)]
            else:
                evidence = next(
                    (
                        m for m in reversed(messages)
                        if (m.get("provenance") or {}).get("columns") == ["revenue"]
                    ),
                    None,
                )
                if not evidence:
                    blocks = [tool({"slug": "player-overview", "dataset_id": "revenue_daily",
                                    "metrics": [{"column": "revenue", "agg": "sum"}]}, name="query_report_data")]
                else:
                    args = submission(evidence)
                    args["claims"][0].update(column="revenue", expected=999 if self.behavior == "wrong_value" else 350,
                                             scope="complete_total")
                    if self.answer_text is not None:
                        args["text"] = self.answer_text
                    blocks = [tool(args, name=answer_review.NAME)]
        event = response(blocks)
        if not self.usage:
            event["usage"] = None
        yield event


def run_fake(monkeypatch, box, **kwargs):
    provider = SyntheticProvider(**kwargs)
    monkeypatch.setattr(llm, "_adapter", lambda provider_name: provider)
    result = journey.run_qualification(CONFIG, box, build_system_prompt(box), kind="synthetic_test")
    return result, provider


def test_real_chat_gate_and_toolbox_synthetic_success(monkeypatch, qualification_box):
    result, provider = run_fake(monkeypatch, qualification_box)
    assert set(result["checks"].values()) == {"passed"}, result
    assert result["kind"] == "synthetic_test"
    assert result["resolved_model"] is None and result["cost_usd"] is None
    assert result["scenarios"] == {s: "passed" for s, _ in journey.PROMPTS}
    for observed in result["scenario_observations"].values():
        assert 0 <= observed["first_useful_seconds"] <= observed["elapsed_seconds"]
    assert result["observation"]["calls"] == 10
    assert result["observation"]["usage"]["observed_totals"]["input_tokens"] == 100
    assert result["source"]["identity"] == journey.SOURCE and result["wire_protocol"] == "chat_completions"
    # Locate the followup turn call cleanly (before inline_chart / limitation turns).
    followup_idx = next(
        i for i, c in enumerate(provider.calls)
        if any(m.get("role") == "user" and not m.get("_internal") and m["content"].startswith("Repeat that same total") for m in c[0])
    )
    followup = provider.calls[followup_idx][0]
    assert any(m.get("provenance", {}).get("rows") == [[350]] for m in followup if m.get("provenance"))
    assert any(m.get("role") == "assistant" and "revenue: 350" in json.dumps(m["content"]) for m in followup)
    assert all(c[2]["max_tokens"] == journey.MAX_TOKENS and 0 < c[2]["timeout"] <= journey.SDK_SECONDS for c in provider.calls)
    assert all(set(s["name"] for s in c[1]) <= journey.QualificationToolbox.READS | {answer_review.NAME, "connection_probe"} for c in provider.calls)


@pytest.mark.parametrize("answer_text", [
    "The total revenue is {{result}}.",
    pytest.param("**Total:** {{result}}.", marks=pytest.mark.heavy),
    pytest.param("| Total revenue |\n| --- |\n| {{result}} |", marks=pytest.mark.heavy),
])
def test_valid_answer_wording_does_not_change_qualification(monkeypatch, qualification_box, answer_text):
    result, _ = run_fake(monkeypatch, qualification_box, answer_text=answer_text)
    assert result["scenarios"] == {s: "passed" for s, _ in journey.PROMPTS}
    assert result["checks"]["chat_answer_workflow"] == "passed"


def test_qualification_requires_delivery_of_the_accepted_answer(monkeypatch, qualification_box):
    accepted = "The total revenue is 350."
    state = {
        "transcript": [{"role": "assistant", "content": [{"type": "text", "text": accepted}]}],
        "_answer_review": {"status": "accepted", "attempts": 1},
    }
    events = [{"type": "text_delta", "text": accepted}, {"type": "done"}]
    assert journey.classify(state, events, "analysis") == "passed"
    events[0]["text"] = "revenue: 350"
    assert journey.classify(state, events, "analysis") == "known_answer_missing"


@pytest.mark.parametrize("behavior,classification", [
    ("draft", "review_limited"),
    pytest.param("wrong_value", "review_limited", marks=pytest.mark.heavy),
    ("clarification", "unnecessary_abstention"),
    pytest.param("limitation", "unnecessary_abstention", marks=pytest.mark.heavy),
])
def test_real_review_failure_cannot_pass_from_text(monkeypatch, qualification_box, behavior, classification):
    result, _ = run_fake(monkeypatch, qualification_box, behavior=behavior)
    assert result["checks"]["connectivity_streaming"] == "passed"
    assert result["checks"]["chat_answer_workflow"] == "failed"
    assert result["scenarios"]["analysis"] == classification
    assert result["scenario_observations"]["analysis"]["first_useful_seconds"] is None
    visible = answer_review.visible_transcript(qualification_box.session.state["transcript"])
    assert "__WITHHELD_DRAFT__" not in json.dumps(visible) + json.dumps(result)
    if behavior in {"draft", "wrong_value"}:
        assert qualification_box.session.state["_answer_review"]["attempts"] == answer_review.MAX_ATTEMPTS


def test_missing_usage_is_unknown_and_does_not_mask_answer_workflow(monkeypatch, qualification_box):
    result, _ = run_fake(monkeypatch, qualification_box, usage=False)
    assert result["checks"]["chat_answer_workflow"] == "passed"
    assert result["checks"]["metering"] == "unknown"
    assert result["observation"]["usage"] == {"status": "unknown", "observed_totals": None}


def test_provider_failure_reports_classification_without_secret(monkeypatch, qualification_box):
    result, _ = run_fake(monkeypatch, qualification_box, behavior="exception")
    assert result["checks"]["chat_answer_workflow"] == "failed"
    assert result["observation"]["provider_errors"] == ["unsupported"]
    assert "__SECRET__" not in json.dumps(result)


def test_followup_requires_previous_accepted_evidence(monkeypatch, qualification_box):
    result, _ = run_fake(monkeypatch, qualification_box)
    assert result["checks"]["chat_answer_workflow"] == "passed"
    state = qualification_box.session.state
    events = [{"type": "text_delta", "text": "revenue: 350"}, {"type": "done"}]
    assert journey.classify(state, events, "followup", {("different", "hash")}) == "followup_context_lost"
    state["transcript"] = [e for e in state["transcript"] if not e.get("provenance")]
    assert journey.classify(state, events, "analysis") == "evidence_mismatch"


def test_authorization_is_rechecked(monkeypatch, qualification_box):
    qualification_box.actor.is_active = False
    qualification_box.actor.save(update_fields=["is_active"])
    result, provider = run_fake(monkeypatch, qualification_box)
    assert result["checks"]["chat_answer_workflow"] == "failed"
    assert len(provider.calls) == 4  # probes, then greeting submission denied
    assert result["checks"]["execution"] == "failed"


def test_call_cap_and_deadline_admit_no_extra_requests():
    now = [0.0]
    envelope = journey.Envelope(clock=lambda: now[0])
    called = Mock(return_value=iter([response()]))
    bounded = envelope.wrap(called)
    for _ in range(journey.MAX_CALLS):
        called.return_value = iter([response()])
        list(bounded(CONFIG, [], [], [], max_tokens=99999))
    with pytest.raises(TransportError):
        list(bounded(CONFIG, [], [], [], max_tokens=99999))
    assert envelope.stop == "call_cap" and called.call_count == journey.MAX_CALLS
    envelope = journey.Envelope(clock=lambda: now[0])
    now[0] = journey.MODEL_SECONDS
    with pytest.raises(TransportError):
        list(envelope.wrap(called)(CONFIG, [], [], [], max_tokens=99999))
    assert envelope.stop == "deadline" and called.call_count == journey.MAX_CALLS


@pytest.mark.parametrize("stage", ["request", "response", "deadline"])
def test_request_stream_and_midstream_deadline_caps(stage):
    now = [0.0]
    envelope = journey.Envelope(clock=lambda: now[0])
    called = []
    def adapter(*args, **kwargs):
        called.append(kwargs)
        if stage == "deadline":
            now[0] = journey.MODEL_SECONDS + 1
        # An overlarge normalized event is stopped before it reaches runtime.
        yield {"type": "text_delta", "text": "x" * (journey.MAX_STREAM_BYTES + 1) if stage == "response" else "draft"}
    with pytest.raises(TransportError):
        list(envelope.wrap(adapter)(CONFIG, ["x" * journey.MAX_REQUEST_BYTES] if stage == "request" else [],
                                    [], [], max_tokens=9999))
    assert envelope.stop == {"request": "request_cap", "response": "response_cap", "deadline": "deadline"}[stage]
    assert len(called) == (0 if stage == "request" else 1)
    with pytest.raises(TransportError):
        list(envelope.wrap(adapter)(CONFIG, [], [], [], max_tokens=9999))
    assert len(called) == (0 if stage == "request" else 1)


def test_runtime_round_cap_without_fabricated_delivery(monkeypatch, qualification_box):
    from apps.assistant.storage_models import ChatStorageReservation

    provider = SyntheticProvider()
    def endless(config, messages, system, schemas, **kwargs):
        if {s["name"] for s in schemas} == {"connection_probe"}:
            yield from provider(config, messages, system, schemas, **kwargs)
        else:
            yield response([tool({}, name="list_reports")])
    monkeypatch.setattr(llm, "_adapter", lambda p: endless)
    result = journey.run_qualification(CONFIG, qualification_box, [], kind="synthetic_test")
    assert result["observation"]["calls"] == journey.MAX_CALLS
    assert result["scenarios"] == {s: "runtime_error" for s, _ in journey.PROMPTS}
    assert result["checks"]["chat_answer_workflow"] == "failed"
    assert all(o["runtime_codes"] == ["turn_limit"] for o in result["scenario_observations"].values())
    assert not ChatStorageReservation.objects.filter(session_id=qualification_box.session.pk).exists()
    saved_state = copy.deepcopy(qualification_box.session.state)
    qualification_box.session.refresh_from_db()
    assert qualification_box.session.state == saved_state
    assert qualification_box.session.turn_token is None


def test_runtime_retries_share_the_model_call_cap(monkeypatch, qualification_box):
    count = [0]
    def busy(*args, **kwargs):
        count[0] += 1
        if count[0] % 5:
            raise TransportError("server", "__SECRET__")
        yield response([tool({}, name="list_reports")])
    monkeypatch.setattr(llm, "_adapter", lambda p: busy)
    monkeypatch.setattr(llm.time, "sleep", lambda seconds: None)
    result = journey.run_qualification(CONFIG, qualification_box, [], kind="synthetic_test")
    assert result["observation"]["stop"] == "call_cap"
    assert count[0] == journey.MAX_CALLS
    assert "__SECRET__" not in json.dumps(result)


def test_scenario_deadlines_are_passed_to_real_runtime(monkeypatch, qualification_box):
    now = [0.0]
    provider = SyntheticProvider()
    def slow(config, messages, system, schemas, **kwargs):
        if {s["name"] for s in schemas} == {"connection_probe"}:
            yield from provider(config, messages, system, schemas, **kwargs)
        else:
            now[0] += journey.SCENARIO_SECONDS + 1
            yield response([tool({"mode": "greeting"}, name=answer_review.NAME)])
    monkeypatch.setattr(llm, "_adapter", lambda p: slow)
    result = journey.run_qualification(CONFIG, qualification_box, [], kind="synthetic_test",
                                       envelope=journey.Envelope(clock=lambda: now[0]))
    assert result["scenarios"] == {s: "runtime_error" for s, _ in journey.PROMPTS}
    assert result["observation"]["calls"] == 3 + len(journey.PROMPTS)
    assert all(o["runtime_codes"] == ["deadline"] for o in result["scenario_observations"].values())


@pytest.mark.parametrize("slot", [0, pytest.param(1, marks=pytest.mark.heavy)])
def test_live_entry_selects_multiple_same_provider_models_offline(monkeypatch, qualification_box, slot):
    from apps.assistant.tests import test_cloud_live
    campaign = cfg.parse_payload({"connections": [row(), row(name="second", model="synthetic-b")]})
    monkeypatch.setattr(llm, "_adapter", lambda p: SyntheticProvider())
    real_run = journey.run_qualification
    monkeypatch.setattr(journey, "run_qualification", lambda *a, **kw: real_run(*a, **kw, kind="synthetic_test"))
    captured = []
    test_cloud_live.test_live_provider_qualification(campaign, slot,
        SimpleNamespace(getfixturevalue=lambda name: qualification_box),
        lambda key, value: captured.append(json.loads(value)))
    assert captured[0]["kind"] == "synthetic_test"
    assert captured[0]["model"] == ["synthetic-a", "synthetic-b"][slot]
    assert captured[0]["observation"]["calls"] == 10
