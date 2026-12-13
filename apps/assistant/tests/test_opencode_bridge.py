"""Exercise the shipped OpenCode tool loop with a deterministic local provider."""
from dataclasses import replace
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import struct
import threading
import time
from types import SimpleNamespace
import zlib

import pytest

from apps.assistant import llm, opencode_runtime as bridge
from apps.assistant.transport import TransportError

TOOL = {"name": "lookup", "description": "Retrieve a receipt.", "input_schema": {
    "type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}}
SYSTEM = [{"type": "text", "text": "Use the lookup tool."}]
NATIVE_ID = "call-abc__thought__private-signature"


@pytest.fixture
def model():
    requests, options = [], {}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            options.setdefault("headers", []).append({k.lower(): v for k, v in self.headers.items()})
            if options.get("error_status"):
                self.send_response(options["error_status"])
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"private gateway diagnostic"}}')
                return
            if options.get("redirect"):
                self.send_response(307)
                self.send_header("Location", options["redirect"])
                self.end_headers()
                return
            if options.get("hold"):
                time.sleep(2)
                return
            self.send_response(200)
            self.send_header("Content-Type", options.get("mime", "text/event-stream"))
            self.end_headers()
            first = len(requests) == 1
            if "frames" in options:
                self.wfile.write(options["frames"](first))
                return
            if self.path == "/v1/responses":
                from apps.assistant.tests.test_openai_responses import REASONING, call, events, message

                output = ([REASONING, call("lookup", {"key": "abc"})] if first else [message("receipt-unique")])
                if options.get("missing_encrypted"):
                    output[0] = dict(REASONING, encrypted_content=None)
                frames = events(output, status=options.get("status", "completed"))
                for frame in frames:
                    if frame["type"] == "response.output_item.added" and frame["item"]["type"] == "function_call":
                        frame["item"]["arguments"] = ""
                    if frame["type"] == "response.completed" and options.get("mismatch"):
                        frame["response"]["output"] = [call("lookup", {"key": "other"})]
                    if frame["type"] == "response.completed" and options.get("malformed"):
                        frame["response"]["output"][-1]["arguments"] = "{"
                    self.wfile.write(("event: " + frame["type"] + "\ndata: " + json.dumps(frame) + "\n\n").encode())
                return
            if options.get("query_calls"):
                name, args = "query_source", options["query_calls"][len(requests) - 1]
                delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": f"query-{len(requests)}",
                         "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
            elif first:
                delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": NATIVE_ID, "type": "function",
                         "function": {"name": "lookup", "arguments": '{"key":"abc"}'}}]}
                delta["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": "canonical-private-signature"}}
                if options.get("private_field"):
                    delta["tool_calls"][0]["function"]["provider_specific_fields"] = {"thought_signature": "cannot-replay"}
            else:
                delta = {"role": "assistant", "content": "receipt-unique"}
            content = [{"choices": [{"index": 0, "delta": delta}]},
                       {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}]},
                       {"choices": [], "usage": {"prompt_tokens": 64 if first else 80,
                        "completion_tokens": 6 if first else 3, "prompt_tokens_details": {"cached_tokens": 12}}}]
            for frame in content:
                self.wfile.write(("data: " + json.dumps(frame) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    config = llm.LLMConfig(provider="custom", auth_mode="none", model="qa-model",
                           base_url=f"http://127.0.0.1:{server.server_port}/v1")
    try:
        yield config, requests, options
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def step(turn, config, history, tools=(TOOL,), timeout=15):
    events = list(turn(config, history, SYSTEM, list(tools), max_tokens=50, timeout=timeout))
    return next(event for event in events if event["type"] == "response")


@pytest.mark.heavy
def test_missing_query_body_restarts_without_replaying_invalid_tool(model):
    from apps.assistant.source_tools import SOURCE_SCHEMAS

    config, requests, options = model
    valid = {"source_id": 7, "day_lookup": {
        "relation": "analytics.orders", "date_column": "business_date",
        "measure_column": "net_sales_cad", "day": "today",
    }}
    options["query_calls"] = [{"source_id": 7}, valid]
    query = next(tool for tool in SOURCE_SCHEMAS if tool["name"] == "query_source")
    history = [{"role": "user", "content": "What were today's net sales?"}]
    with bridge.OpenCodeTurn() as turn:
        incomplete = step(turn, config, history, [query])
        with pytest.raises(TransportError) as error:
            llm._validate_response(incomplete, [query])
        assert error.value.kind == "tool_arguments"
        assert llm._one_incomplete_read(incomplete)
        history.append({"role": "user", "content": "The read did not run. " + str(error.value)})
        corrected = step(turn, config, history, [query])
        llm._validate_response(corrected, [query])
        assert corrected["blocks"][0]["input"] == valid
        assert turn.continued_steps == 0
    assert len(requests) == 2
    assert all(m["role"] in {"system", "user"} for m in requests[1][1]["messages"])


def history_after_tool(turn, config):
    history = [{"role": "user", "content": "Retrieve the receipt."}]
    first = step(turn, config, history)
    call, = first["blocks"]
    assert call["name"] == "lookup" and call["input"] == {"key": "abc"}
    assert NATIVE_ID not in json.dumps(call)
    assert first["usage"] == dict(input_tokens=52, output_tokens=6,
                                  cache_read_input_tokens=12, cache_creation_input_tokens=0)
    history.extend([{"role": "assistant", "content": first["blocks"], "_provider": first["provider_data"]},
                    {"role": "tool", "tool_use_id": call["id"], "name": call["name"], "result": "receipt-unique"}])
    return history


@pytest.mark.heavy
@pytest.mark.parametrize("changed", [False, True])
def test_upstream_callback_and_reauthorized_history(model, changed):
    config, requests, _ = model
    with bridge.OpenCodeTurn() as turn:
        history = history_after_tool(turn, config)
        assert len(requests) == 1
        final = step(turn, config, history, [] if changed else [TOOL])
        assert final["blocks"] == [{"type": "text", "text": "receipt-unique"}]
        assert final["usage"]["input_tokens"] == 68 and final["usage"]["output_tokens"] == 3
        assert turn.continued_steps == int(not changed)
    assert len(requests) == 2 and requests[1][0] == "/v1/chat/completions"
    wire = requests[1][1]
    assert [tool["function"]["name"] for tool in wire.get("tools", [])] == ([] if changed else ["lookup"])
    assert "max_completion_tokens" not in wire and wire["max_tokens"] == 50
    call = wire["messages"][-2]["tool_calls"][0]
    assert call["id"] == NATIVE_ID
    assert call["extra_content"]["google"]["thought_signature"] == "canonical-private-signature"
    result = wire["messages"][-1]
    assert result["role"] == "tool" and result["tool_call_id"] == NATIVE_ID and result["content"] == "receipt-unique"


@pytest.mark.heavy
def test_first_party_openai_token_parameter(model):
    endpoint, requests, _ = model
    # Exercise the first-party selection while directing every byte to the local recorder.
    config = SimpleNamespace(**{**vars(endpoint), "provider": "openai", "custom_endpoint": False,
                                "auth_mode": "api_key", "api_key": "test-key"})
    with bridge.OpenCodeTurn() as turn:
        step(turn, config, [{"role": "user", "content": "probe"}])
    _, wire = requests[0]
    assert wire["max_completion_tokens"] == 50 and "max_tokens" not in wire


@pytest.mark.heavy
def test_gateway_only_signature_fails_before_tool_authorization(model):
    config, requests, options = model
    options["private_field"] = True
    with bridge.OpenCodeTurn() as turn:
        first = step(turn, config, [{"role": "user", "content": "probe"}])
        with pytest.raises(TransportError, match="signature format unsupported"):
            llm._validate_response(first, [TOOL])
    assert len(requests) == 1 and first["usage"]["output_tokens"] == 6


@pytest.mark.heavy
def test_redirect_does_not_send_second_provider_request(model):
    config, requests, options = model
    options["redirect"] = config.base_url + "/redirected"
    with bridge.OpenCodeTurn() as turn, pytest.raises(TransportError):
        step(turn, config, [{"role": "user", "content": "probe"}])
    assert [path for path, _ in requests] == ["/v1/chat/completions"]


@pytest.mark.heavy
@pytest.mark.django_db
@pytest.mark.parametrize("status", [401, 404, 429])
def test_real_probe_failure_keeps_native_runtime_and_hides_provider_details(model, status, org, org_admin, login):
    from apps.orgs import workspace_runtime
    from apps.orgs.models import OrgAssistantConfig

    config, requests, options = model
    options["error_status"] = status
    cfg = OrgAssistantConfig.objects.create(org=org, enabled=True, provider=config.provider, model=config.model,
        auth_mode=config.auth_mode, base_url=config.base_url, connection_check={"revision": 1, "checks": {"chat": {"ok": True}}})
    client = login(org_admin)
    url = f"/orgs/{org.slug}/settings/assistant"
    response = client.post(url, {"section": "workspace-runtime", "workspace_runtime": "opencode",
                                 "runtime_revision": 1, "switch_token": ""}, HTTP_X_TRELLUM_FORM="1")
    assert response.status_code == 202
    assert workspace_runtime.process_next() and not workspace_runtime.process_next()
    check = client.get(url, {"section": "workspace-runtime"}).json()
    assert check["active"] == check["selected"] == "trellum"
    assert not check["pending"] and check["assistant_ready"]
    assert "private gateway diagnostic" not in str(check)
    assert ("authentication" if status == 401 else f"HTTP {status}") in check["message"]
    assert [path for path, _ in requests] == ["/v1/chat/completions"]
    cfg.refresh_from_db()
    assert cfg.effective_workspace_runtime == "trellum" and "opencode_chat" not in cfg.connection_check["checks"]


@pytest.mark.heavy
def test_deadline_reaps_pending_runtime(model):
    config, _, options = model
    options["hold"] = True
    with bridge.OpenCodeTurn() as turn, pytest.raises(TransportError, match="deadline"):
        step(turn, config, [{"role": "user", "content": "probe"}], timeout=0.1)
    assert turn._process is None


def test_rejects_unqualified_protocol_and_foreign_private_history():
    config = llm.LLMConfig(provider="litellm", openai_api="responses", model="gpt")
    assert "direct OpenAI" in bridge.support_error(config)
    with pytest.raises(TransportError, match="private model history"):
        bridge._messages([{"role": "assistant", "content": "", "_provider": {"responses_items": [{}]}}])


@pytest.fixture
def responses_model(model, monkeypatch):
    endpoint, requests, options = model
    # Redirect the official endpoint selection to this test's loopback recorder.
    monkeypatch.setattr("apps.assistant.openai_protocol.effective_base_url", lambda provider: endpoint.base_url)
    config = llm.LLMConfig(provider="openai", openai_api="responses", api_key="test-key",
                           model="qa-model", base_url=endpoint.base_url)
    return config, requests, options


@pytest.mark.heavy
@pytest.mark.parametrize("restart", [False, True])
def test_stateless_responses_loop_and_private_tool_resume(responses_model, restart):
    config, requests, _ = responses_model
    if restart:
        config = replace(config, reasoning_effort="high")
    history = [{"role": "user", "content": "Retrieve the receipt."}]
    with bridge.OpenCodeTurn() as turn:
        first = step(turn, config, history)
        llm._validate_response(first, [TOOL])
        assert first["usage"] == dict(input_tokens=18, output_tokens=9, cache_read_input_tokens=12,
                                      cache_creation_input_tokens=0)
        assert first["response_id"] == "resp_A"
        assert "__ENCRYPTED_PRIVATE__" not in json.dumps(first["blocks"])
        call, = first["blocks"]
        history.extend([{"role": "assistant", "content": first["blocks"], "_provider": first["provider_data"]},
                        {"role": "tool", "tool_use_id": call["id"], "name": call["name"], "result": "receipt-unique"}])
        if restart:
            turn.close()
        final = step(turn, config, history)
        llm._validate_response(final, [TOOL])
        assert final["blocks"] == [{"type": "text", "text": "receipt-unique"}]
        assert turn.continued_steps == int(not restart)
    assert len(requests) == 2
    for path, body in requests:
        assert path == "/v1/responses" and body["store"] is False
        assert body["include"] == ["reasoning.encrypted_content"] and "previous_response_id" not in body
        assert body.get("reasoning", {}).get("effort") == ("high" if restart else None)
        assert body["max_output_tokens"] == 50 and body["tools"][0]["strict"] is False
    items = requests[1][1]["input"]
    assert any(item.get("encrypted_content") == "__ENCRYPTED_PRIVATE__" for item in items)
    assert items[-1]["type"] == "function_call_output" and items[-1]["call_id"] == "call_A"
    assert "receipt-unique" in json.dumps(items[-1]["output"])


@pytest.mark.heavy
@pytest.mark.parametrize("bad_response", [{"status": "incomplete"}, {"missing_encrypted": True}, {"mismatch": True}])
def test_invalid_responses_cannot_execute_an_action(responses_model, bad_response):
    config, requests, options = responses_model
    options.update(bad_response)
    with bridge.OpenCodeTurn() as turn:
        with pytest.raises(TransportError):
            llm._validate_response(step(turn, config, [{"role": "user", "content": "probe"}]), [TOOL])
    assert len(requests) == 1


@pytest.mark.heavy
def test_malformed_terminal_arguments_preserve_metering(responses_model):
    config, requests, options = responses_model
    options["malformed"] = True
    with bridge.OpenCodeTurn() as turn:
        final = step(turn, config, [{"role": "user", "content": "probe"}])
        assert final["usage"]["output_tokens"] == 9
        with pytest.raises(TransportError):
            llm._validate_response(final, [TOOL])
    assert len(requests) == 1


def _sse(frames):
    return "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames).encode()


def _anthropic(first, *, signed=True):
    frames = [{"type": "message_start", "message": {"id": "assistant", "role": "assistant", "usage": {
        "input_tokens": 52, "output_tokens": 1, "cache_read_input_tokens": 12, "cache_creation_input_tokens": 5}}}]
    if first:
        frames.extend([
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "private thought"}},
            {"type": "content_block_delta", "index": 0, "delta": {
                "type": "signature_delta", "signature": "private signature" if signed else ""}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {
                "type": "tool_use", "name": "lookup", "id": "call_one", "input": {}}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"key":"abc"}'}},
            {"type": "content_block_stop", "index": 1},
        ])
    else:
        frames.extend([
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "receipt-unique"}},
            {"type": "content_block_stop", "index": 0},
        ])
    frames.extend([
        {"type": "message_delta", "delta": {"stop_reason": "tool_use" if first else "end_turn"}, "usage": {"output_tokens": 6}},
        {"type": "message_stop"},
    ])
    return _sse(frames)


def _vertex(first, *, partial=False):
    parts = [{"text": "private thought", "thought": True, "thoughtSignature": "private signature"},
             {"functionCall": {"name": "lookup", "args": {"key": "abc"}}, "thoughtSignature": "private tool"}]
    if partial:
        parts[1]["functionCall"]["willContinue"] = True
    content = {"role": "model", "parts": parts if first else [{"text": "receipt-unique", "thoughtSignature": "private text"}]}
    return _sse([{"candidates": [{"content": content, "finishReason": "STOP"}],
                  "usageMetadata": {"promptTokenCount": 64, "cachedContentTokenCount": 12,
                                    "candidatesTokenCount": 4, "thoughtsTokenCount": 2}}])


def _aws_event(name, payload):
    """Frame an AWS event with standard string headers and both required CRCs."""
    headers = b"".join(struct.pack("!B", len(key)) + key + struct.pack("!BH", 7, len(value)) + value
                       for key, value in [(b":message-type", b"event"), (b":event-type", name.encode())])
    data = json.dumps(payload).encode()
    prelude = struct.pack("!II", len(headers) + len(data) + 16, len(headers))
    message = prelude + struct.pack("!I", zlib.crc32(prelude)) + headers + data
    return message + struct.pack("!I", zlib.crc32(message))


def _bedrock(first):
    frames = [_aws_event("messageStart", {"role": "assistant"})]
    if first:
        frames.extend([
            _aws_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "private thought"}}}),
            _aws_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "private signature"}}}),
            _aws_event("contentBlockStop", {"contentBlockIndex": 0}),
            _aws_event("contentBlockStart", {"contentBlockIndex": 1, "start": {"toolUse": {"name": "lookup", "toolUseId": "one"}}}),
            _aws_event("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"key":"abc"}'}}}),
            _aws_event("contentBlockStop", {"contentBlockIndex": 1}),
        ])
    else:
        frames.extend([_aws_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "receipt-unique"}}),
                       _aws_event("contentBlockStop", {"contentBlockIndex": 0})])
    frames.extend([_aws_event("messageStop", {"stopReason": "tool_use" if first else "end_turn"}),
                   _aws_event("metadata", {"usage": {"inputTokens": 52, "outputTokens": 6,
                                                   "cacheReadInputTokens": 12, "cacheWriteInputTokens": 5}})])
    return b"".join(frames)


def _local_cloud(model, monkeypatch, provider):
    endpoint, _, options = model
    if provider == "anthropic":
        options["frames"] = _anthropic
        return llm.LLMConfig(provider=provider, api_key="test-key", base_url=endpoint.base_url, model="claude-sonnet-4-6")
    if provider == "bedrock":
        options.update(frames=_bedrock, mime="application/vnd.amazon.eventstream")
        monkeypatch.setattr(bridge.cloud, "aws_endpoint", lambda config, service: endpoint.base_url)
        return llm.LLMConfig(provider=provider, model="anthropic.claude-sonnet-4-6:0", auth_mode="access_key",
                             cloud_config={"region": "eu-west-1"}, cloud_credentials={
                                 "access_key_id": "test-key", "secret_access_key": "test-secret", "session_token": "test-session"})

    def token(self, config, deadline):
        yield from ()
        return {"accessToken": "test-bearer"}
    monkeypatch.setattr(bridge.OpenCodeTurn, "_credentials", token)
    options["frames"] = _vertex
    monkeypatch.setattr(bridge.cloud, "vertex_endpoint", lambda config: endpoint.base_url.removesuffix("/v1"))
    return llm.LLMConfig(provider=provider, model="gemini-3-test", auth_mode="service_account",
                         cloud_config={"project": "demo", "location": "global"})


@pytest.mark.heavy
@pytest.mark.parametrize("provider", ["anthropic", "bedrock", "vertex"])
@pytest.mark.parametrize("restart", [False, True])
def test_native_provider_replays_signed_history(model, monkeypatch, provider, restart):
    _, requests, options = model
    config = _local_cloud(model, monkeypatch, provider)
    config = replace(config, reasoning_effort="low")
    history = [{"role": "user", "content": "Retrieve the receipt."}]
    with bridge.OpenCodeTurn() as turn:
        first = step(turn, config, history)
        llm._validate_response(first, [TOOL])
        assert first["usage"] == dict(input_tokens=52, output_tokens=6, cache_read_input_tokens=12,
                                      cache_creation_input_tokens=0 if provider == "vertex" else 5)
        assert "private" not in str(first["blocks"])
        call, = first["blocks"]
        assert call["input"] == {"key": "abc"}
        history.extend([{"role": "assistant", "content": first["blocks"], "_provider": first["provider_data"]},
                        {"role": "tool", "tool_use_id": call["id"], "name": call["name"], "result": "receipt-unique"}])
        if restart:
            turn.close()
        final = step(turn, config, history)
        llm._validate_response(final, [TOOL])
        assert final["blocks"] == [{"type": "text", "text": "receipt-unique"}]
        assert turn.continued_steps == int(not restart)
    assert len(requests) == 2 and requests[0][0] == requests[1][0]
    path, body = requests[1]
    assert all(value in str(body) for value in ("private thought", "private signature", "receipt-unique"))
    headers = options["headers"][1]
    if provider == "anthropic":
        assert path == "/v1/messages?beta=true" and headers["x-api-key"] == "test-key"
        assert body["output_config"]["effort"] == "low"
    elif provider == "bedrock":
        assert path == "/v1/model/anthropic.claude-sonnet-4-6%3A0/converse-stream"
        assert headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=test-key/")
        assert headers["x-amz-security-token"] == "test-session" and "test-secret" not in str(body)
        assert body["additionalModelRequestFields"]["output_config"]["effort"] == "low"
    else:
        assert path == "/v1/projects/demo/locations/global/publishers/google/models/gemini-3-test:streamGenerateContent?alt=sse"
        assert headers["authorization"] == "Bearer test-bearer"
        assert body["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "LOW"
        assert "private tool" in str(body) and "private text" in str(final["provider_data"])


@pytest.mark.heavy
@pytest.mark.parametrize("provider", ["anthropic", "vertex"])
def test_native_provider_rejects_unsigned_or_incomplete_arguments(model, monkeypatch, provider):
    _, requests, options = model
    config = _local_cloud(model, monkeypatch, provider)
    options["frames"] = (lambda first: _anthropic(first, signed=False)) if provider == "anthropic" else (
        lambda first: _vertex(first, partial=True))
    with bridge.OpenCodeTurn() as turn:
        first = step(turn, config, [{"role": "user", "content": "probe"}])
        assert first["usage"]["output_tokens"] == 6
        with pytest.raises(TransportError):
            llm._validate_response(first, [TOOL])
    assert len(requests) == 1


@pytest.mark.heavy
@pytest.mark.parametrize("provider", ["azure", "deepseek", "openrouter", "openai"])
def test_chat_provider_options_and_authorization(model, monkeypatch, provider):
    endpoint, requests, options = model
    if provider == "azure":
        monkeypatch.setattr(bridge.cloud, "azure_endpoint", lambda config: endpoint.base_url + "/")
    cfg = llm.LLMConfig(provider=provider, model="test-deployment", api_key="test-key",
                        base_url=endpoint.base_url, reasoning_effort="medium")
    with bridge.OpenCodeTurn() as turn:
        history = history_after_tool(turn, cfg)
        llm._validate_response(step(turn, cfg, history), [TOOL])
        assert turn.continued_steps == 1
    assert len(requests) == 2
    for (path, body), headers in zip(requests, options["headers"]):
        assert path == "/v1/chat/completions"
        if provider == "azure":
            assert headers["api-key"] == "test-key" and "authorization" not in headers
        else:
            assert headers["authorization"] == "Bearer test-key"
        if provider == "openrouter":
            assert body["usage"] == {"include": True} and body["reasoning"]["effort"] == "medium"
        else:
            assert body["reasoning_effort"] == "medium"
    assert requests[1][1]["messages"][-2]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "canonical-private-signature"


@pytest.mark.parametrize("provider", ["azure", "vertex", "bedrock"])
def test_native_cloud_endpoint_and_workload_fences(provider, settings):
    settings.ASSISTANT_WORKLOAD_IDENTITY_ORGS = {provider: ["other"]}
    config = llm.LLMConfig(provider=provider, model="qa-model", org_id="this", auth_mode="workload",
                           base_url="https://arbitrary.invalid", cloud_config={
                               "region": "us-east-1", "project": "project-name", "location": "global"})
    assert "not authorized" in bridge.support_error(config)
    settings.ASSISTANT_WORKLOAD_IDENTITY_ORGS = {provider: ["this"]}
    with pytest.raises(TransportError, match="trusted|custom endpoint"):
        bridge._connection(config)


def test_native_cloud_identity_returns_only_scoped_tokens(monkeypatch):
    from unittest.mock import Mock
    from apps.assistant import opencode_cloud

    azure = llm.LLMConfig(provider="azure", auth_mode="client_secret", model="qa-deployment",
                          base_url="https://qa.openai.azure.com", cloud_credentials={"client_secret": "saved-secret"})
    credential = Mock()
    monkeypatch.setattr(bridge.cloud, "azure_auth", lambda config, timeout: (lambda: "scoped-token", credential))
    assert bridge._connection(azure) == {"baseURL": "https://qa.openai.azure.com/openai/v1"}
    assert opencode_cloud.resolve(azure, 1) == {"accessToken": "scoped-token"}
    credential.close.assert_called_once()

    vertex = llm.LLMConfig(provider="vertex", auth_mode="service_account", model="gemini-test",
                           cloud_config={"location": "europe-west4", "project": "demo"})
    credentials = Mock(token="scoped-token")
    monkeypatch.setattr(bridge.cloud, "vertex_credentials", lambda config, timeout: credentials)
    assert bridge._connection(vertex)["baseURL"] == (
        "https://europe-west4-aiplatform.googleapis.com/v1/projects/demo/locations/europe-west4/publishers/google")
    assert opencode_cloud.resolve(vertex, 1) == {"accessToken": "scoped-token"}
    credentials.refresh.assert_called_once()
    with pytest.raises(TransportError):
        bridge._connection(replace(vertex, model="../unrelated"))

    bedrock = llm.LLMConfig(provider="bedrock", auth_mode="access_key", model="qa-model",
                            cloud_config={"region": "cn-north-1"})
    assert bridge._connection(bedrock)["baseURL"] == "https://bedrock-runtime.cn-north-1.amazonaws.com.cn"


@pytest.mark.heavy
def test_chat_provider_azure_bearer_only(model, monkeypatch):
    endpoint, requests, options = model
    monkeypatch.setattr(bridge.cloud, "azure_endpoint", lambda config: endpoint.base_url + "/")

    def token(self, config, deadline):
        yield from ()
        return {"accessToken": "test-scoped-token"}

    monkeypatch.setattr(bridge.OpenCodeTurn, "_credentials", token)
    cfg = llm.LLMConfig(provider="azure", model="qa-deployment", auth_mode="client_secret",
                        cloud_credentials={"client_secret": "test-secret"}, base_url="https://qa.openai.azure.com")
    with bridge.OpenCodeTurn() as turn:
        history_after_tool(turn, cfg)
    assert len(requests) == 1
    headers, = options["headers"]
    assert headers["authorization"] == "Bearer test-scoped-token" and "api-key" not in headers
    assert "test-secret" not in str(requests) and "test-secret" not in str(headers)
