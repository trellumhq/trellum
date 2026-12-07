"""Offline Gemini continuation contracts through real SDK wire parsers."""
import json

import httpx
import openai
import pytest
from google.genai import types

from apps.assistant import cloud, llm
from apps.assistant.tests.test_cloud import config, vertex_chunk, vertex_mock


@pytest.mark.parametrize("signature_format", ["google", "litellm", "litellm_function", "litellm_id", "litellm_id_and_fields"])
@pytest.mark.parametrize("compatibility_seam", [False, True])
def test_gemini_connection_probe_preserves_tool_signatures(monkeypatch, compatibility_seam, signature_format):
    from types import SimpleNamespace

    requests = []
    signature = "c3ludGhldGlj" * 40
    native_id = "call-one" + ("__thought__" + signature if "_id" in signature_format else "")
    def chunk(delta=None, finish=None):
        return {"id": "synthetic", "object": "chat.completion.chunk", "created": 1,
                "model": "synthetic", "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}}
    call = {"index": 0, "id": native_id, "type": "function",
            "function": {"name": "connection_probe", "arguments": '{"value":"probe"}'}}
    if signature_format == "google":
        call["extra_content"] = {"google": {"thought_signature": signature}}
    elif signature_format in ("litellm", "litellm_id_and_fields"):
        call["provider_specific_fields"] = {"thought_signature": signature}
    elif signature_format == "litellm_function":
        call["function"]["provider_specific_fields"] = {"thought_signature": signature}
    first_call = {**call, "function": {**call["function"], "arguments": '{"value":'}}
    final_args = {"index": 0, "function": {"arguments": '"probe"}'}}
    sequences = iter([
        [chunk({"tool_calls": [first_call]}), chunk({"tool_calls": [final_args]}), chunk(finish="tool_calls")],
        [chunk({"content": "OK"}), chunk(finish="stop")],
        [chunk({"tool_calls": [call]}), chunk(finish="tool_calls")],
    ])
    def handler(request):
        requests.append(json.loads(request.content))
        body = "".join("data: " + json.dumps(item) + "\n\n" for item in next(sequences)) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=body)
    def client(config):
        sdk = openai.OpenAI(api_key="synthetic", base_url="https://synthetic.invalid/v1", max_retries=0,
                            http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        if compatibility_seam:
            return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(stream=sdk.chat.completions.stream)), close=sdk.close)
        return sdk
    monkeypatch.setattr(llm, "_openai_client", client)
    cfg = llm.LLMConfig("custom" if signature_format == "google" else "litellm", api_key="synthetic", model="gemini-synthetic", base_url="https://synthetic.invalid/v1")
    result = llm.check_connection(cfg)
    assert result["checks"]["chat"]["ok"] and result["checks"]["alerts"]["ok"]
    assistant = next(m for m in requests[1]["messages"] if m["role"] == "assistant")
    replayed = assistant["tool_calls"][0]
    assert replayed["id"] == native_id
    assert next(m for m in requests[1]["messages"] if m["role"] == "tool")["tool_call_id"] == native_id
    if signature_format == "google":
        assert replayed["extra_content"]["google"]["thought_signature"] == signature
    elif signature_format != "litellm_id":
        assert replayed["provider_specific_fields"]["thought_signature"] == signature
    assert signature not in json.dumps(result)


def test_vertex_does_not_invent_native_ids_for_signed_parallel_calls(monkeypatch):
    parts = [types.Part(function_call=types.FunctionCall(name="lookup", args={"q": "a"}), thought_signature=b"signed"),
             types.Part(function_call=types.FunctionCall(id="native-two", name="lookup", args={"q": "b"}))]
    vertex_mock(monkeypatch, [vertex_chunk(parts, finish="STOP")])
    cfg = config("vertex")
    response = list(cloud.stream_vertex(cfg, [], [], [], max_tokens=50))[-1]
    # Persist/reload exactly as a worker resume does, without keeping SDK objects.
    response = json.loads(json.dumps(response))
    messages = [{"role": "assistant", "content": response["blocks"], "_provider": response["provider_data"]}]
    messages.extend({"role": "tool", "tool_use_id": b["id"], "result": "synthetic"} for b in response["blocks"])
    replay = cloud._vertex_messages(cfg, messages)
    assert replay[0]["parts"] == [p.model_dump(mode="json", exclude_none=True) for p in parts]
    results = replay[1]["parts"]
    assert "id" not in results[0]["function_response"]
    assert results[1]["function_response"]["id"] == "native-two"
    assert types.Content(**replay[0]).parts[0].thought_signature == b"signed"


def test_compatible_signatures_survive_worker_state_reload(monkeypatch):
    from types import SimpleNamespace

    from apps.assistant.tests.test_provider_runtime import Toolbox

    signature = "synthetic-private-signature"
    cfg = llm.LLMConfig("custom", api_key="synthetic", model="gemini-synthetic", base_url="https://synthetic.invalid/v1")
    state = json.loads(json.dumps({
        "transcript": [{"role": "user", "content": "Synthetic"},
                       {"role": "assistant", "content": [{"type": "tool_use", "id": "call-one", "name": "echo", "input": {"value": "probe"}}]},
                       {"role": "tool", "tool_use_id": "call-one", "name": "echo", "input": {"value": "probe"}, "result": "Synthetic"}],
        "_provider": {"identity": llm._connection_identity(cfg),
                      "messages": {"1": {"tool_signatures": {"call-one": signature}}}},
    }))
    captured = []
    def create(**kwargs):
        captured.append(kwargs)
        return iter([{"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 10, "completion_tokens": 2}}])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm, "_openai_client", lambda config: client)
    events = list(llm.stream_turn(cfg, state, "Continue", toolbox=Toolbox(), system_blocks=[]))
    assert events[-1]["type"] == "done"
    assistant = next(m for m in captured[0]["messages"] if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == signature
    assert signature not in json.dumps(events + state["transcript"])


@pytest.mark.parametrize("metadata_format", ["google", "litellm", "litellm_function"])
@pytest.mark.parametrize("signature", ["", 42, "conflicting-signature"])
def test_invalid_tool_signatures_never_retry_or_execute(monkeypatch, signature, metadata_format):
    from types import SimpleNamespace

    from apps.assistant.tests.test_provider_runtime import Toolbox

    dispatched = []
    def metadata(value):
        if metadata_format == "google":
            return {"extra_content": {"google": {"thought_signature": value}}}
        if metadata_format == "litellm_function":
            return {"function": {"provider_specific_fields": {"thought_signature": value}}}
        return {"provider_specific_fields": {"thought_signature": value}}
    def create(**kwargs):
        dispatched.append(kwargs)
        def chunk(call):
            return {"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}
        first = {"index": 0, "id": "call-one", **metadata("original-signature")}
        first["function"] = {**first.get("function", {}), "name": "echo", "arguments": '{"value":"probe"}'}
        return iter([chunk(first), chunk({"index": 0, **metadata(signature)})])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm, "_openai_client", lambda config: client)
    cfg = llm.LLMConfig("custom", api_key="synthetic", model="gemini-synthetic", base_url="https://synthetic.invalid/v1")
    toolbox = Toolbox()
    events = list(llm.stream_turn(cfg, {}, "Synthetic", toolbox=toolbox, system_blocks=[]))
    assert len(dispatched) == 1
    assert toolbox.executed == []
    assert any(e["type"] == "error" for e in events)


@pytest.mark.parametrize("signature_format", ["fields", "encoded_id", "both"])
def test_litellm_signed_parallel_calls_survive_private_worker_reload(monkeypatch, signature_format):
    from apps.assistant import transport
    from apps.assistant.tests.test_provider_runtime import SCHEMA, Toolbox

    signature = "c3ludGhldGlj" * 40
    native_id = "call-one" + ("__thought__" + signature if signature_format != "fields" else "")
    call = {"index": 0, "id": native_id, "type": "function",
            "function": {"name": "echo", "arguments": '{"value":"probe"}'}}
    if signature_format != "encoded_id":
        call["provider_specific_fields"] = {"thought_signature": signature}
    unsigned = {"index": 1, "id": "unsigned-two", "type": "function",
                "function": {"name": "echo", "arguments": '{"value":"second"}'}}
    def chunk(delta, finish):
        return {"id": "synthetic", "object": "chat.completion.chunk", "created": 1,
                "model": "synthetic", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}}
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        response = (chunk({"tool_calls": [call, unsigned]}, "tool_calls") if len(requests) == 1
                    else chunk({"content": "OK"}, "stop"))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text="data: " + json.dumps(response) + "\n\ndata: [DONE]\n\n")
    def client(config):
        return openai.OpenAI(api_key="synthetic", base_url="https://synthetic.invalid/v1", max_retries=0,
                             http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(llm, "_openai_client", client)
    cfg = llm.LLMConfig("litellm", api_key="synthetic", model="gemini-synthetic", base_url="https://synthetic.invalid/v1")
    first = list(transport.stream_openai(cfg, [], [], [SCHEMA], max_tokens=50))[-1]
    llm._validate_response(first, [SCHEMA])
    assert all(len(block["id"]) <= 200 for block in first["blocks"])
    assert signature not in json.dumps(first["blocks"])
    state = json.loads(json.dumps({
        "transcript": [{"role": "user", "content": "Synthetic"}, {"role": "assistant", "content": first["blocks"]},
                       *({"role": "tool", "tool_use_id": b["id"], "name": b["name"],
                          "input": b["input"], "result": "Synthetic"} for b in first["blocks"])],
        "_provider": {"identity": llm._connection_identity(cfg), "messages": {"1": first["provider_data"]}},
    }))
    events = list(llm.stream_turn(cfg, state, "Continue", toolbox=Toolbox(), system_blocks=[]))
    assert events[-1]["type"] == "done" and len(requests) == 2
    assistant = next(m for m in requests[1]["messages"] if m["role"] == "assistant")
    assert [b["id"] for b in assistant["tool_calls"]] == [native_id, "unsigned-two"]
    assert [m["tool_call_id"] for m in requests[1]["messages"] if m["role"] == "tool"] == [native_id, "unsigned-two"]
    if signature_format != "encoded_id":
        assert assistant["tool_calls"][0]["provider_specific_fields"] == {"thought_signature": signature}
    assert signature not in json.dumps(events + state["transcript"])


@pytest.mark.parametrize("native_id", ["__thought__eA==", "call-one__thought__", "x" * 201])
def test_litellm_mapping_does_not_accept_invalid_or_unrelated_long_ids(monkeypatch, native_id):
    from types import SimpleNamespace

    from apps.assistant.tests.test_provider_runtime import Toolbox

    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        return iter([{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": native_id,
            "function": {"name": "echo", "arguments": '{"value":"probe"}'}}]}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2}}])
    monkeypatch.setattr(llm, "_openai_client", lambda config: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    cfg = llm.LLMConfig("litellm", api_key="synthetic", model="gemini-synthetic", base_url="https://synthetic.invalid/v1")
    box = Toolbox()
    events = list(llm.stream_turn(cfg, {}, "Synthetic", toolbox=box, system_blocks=[]))
    assert len(calls) == 1 and not box.executed
    assert any(event["type"] == "error" for event in events)
