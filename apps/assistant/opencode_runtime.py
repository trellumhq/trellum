"""One private OpenCode tool loop per live workspace turn, with Trellum-owned tool execution."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit

from . import cloud, storage
from .opencode_catalog import efforts
from .provider_registry import PROVIDERS
from .transport import TransportError

RUNTIME_ID = "opencode-ai-2.5.1-4"
ROOT = Path(__file__).resolve().parents[2] / "runtime" / "opencode"
_NODE = Path("/opt/trellum-opencode/bin/node")
_CHAT = {"openai", "litellm", "custom", "openrouter", "deepseek", "azure"}


def _node():
    return str(_NODE) if _NODE.is_file() else shutil.which("node")


def _connection(config):
    """Resolve the route without fetching credentials or consulting any SDK defaults."""
    provider = config.provider
    if provider not in _CHAT | {"anthropic", "bedrock", "vertex"} or config.auth_mode not in PROVIDERS[provider]["auth_modes"]:
        raise TransportError("unsupported", "Choose a supported OpenCode provider and authentication mode.")
    if config.auth_mode == "workload":
        cloud._workload(config)
    if provider == "azure":
        return {"baseURL": cloud.azure_endpoint(config).rstrip("/")}
    if provider in {"bedrock", "vertex"} and config.base_url:
        raise TransportError("unsupported", "Cloud model endpoints are selected by region. Remove the custom endpoint.")
    if provider == "bedrock":
        base = cloud.aws_endpoint(config, "bedrock-runtime")
        if not config.model or config.model in {".", ".."}:
            raise TransportError("unsupported", "Select a Bedrock model or inference profile.")
        return {"baseURL": base, "region": config.cloud_config["region"]}
    if provider == "vertex":
        host = cloud.vertex_endpoint(config)
        project, location = config.cloud_config["project"], config.cloud_config["location"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._@-]*", config.model):
            raise TransportError("unsupported", "Use a Google publisher model ID for Vertex AI.")
        return {"baseURL": f"{host}/v1/projects/{project}/locations/{location}/publishers/google",
                "project": project, "location": location}
    try:
        url = urlsplit(config.base_url)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.port == 0 or re.search(r"[\s\\?#]", config.base_url)):
            raise ValueError
    except ValueError:
        raise TransportError("unsupported", "Set a valid model API endpoint for OpenCode.") from None
    base = config.base_url.rstrip("/")
    if provider == "anthropic" and not base.endswith("/v1"):
        base += "/v1"
    return {"baseURL": base}


def support_error(config):
    from .openai_protocol import direct
    if config.openai_api == "responses":
        if not direct(config) or config.auth_mode != "api_key":
            return "OpenCode Responses requires the direct OpenAI endpoint and an API key."
    elif config.openai_api != "chat_completions":
        return "Choose a supported OpenCode connection."
    if config.reasoning_effort and config.reasoning_effort not in efforts(config.provider, config.model, config.base_url):
        return "Choose a supported reasoning effort for this OpenCode provider."
    try:
        _connection(config)
    except TransportError as error:
        return str(error)
    try:
        installed = json.loads((ROOT / "node_modules/@opencode/ai/package.json").read_bytes())
    except (OSError, ValueError):
        return "Install the pinned OpenCode runtime in both the web and worker environments."
    if installed.get("version") != "2.5.1" or not _node() or not (ROOT / "workspace.mjs").is_file():
        return "Install the pinned OpenCode runtime in both the web and worker environments."
    return ""


def _messages(transcript):
    result, names = [], {}
    for entry in transcript:
        role = entry["role"]
        if role == "user":
            result.append({"role": role, "content": entry["content"]})
        elif role == "assistant":
            blocks = entry["content"]
            if isinstance(blocks, str):
                blocks = [{"type": "text", "text": blocks}]
            private = entry.get("_provider") or {}
            if set(private) - {"opencode"}:
                raise TransportError("protocol", "Start a new workspace chat to switch private model history.")
            message = {"role": role, "content": blocks}
            if private.get("opencode"):
                message["private"] = private["opencode"]
            result.append(message)
            for block in blocks:
                if block.get("type") == "tool_use":
                    names[block["id"]] = block["name"]
        elif role == "tool" and entry.get("tool_use_id"):
            call_id = entry["tool_use_id"]
            name = names.get(call_id)
            if not name:
                raise TransportError("protocol", "OpenCode could not match the saved tool result to its request.")
            result.append({"role": role, "name": name, "id": call_id, "content": entry.get("result") or ""})
    return result


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False, separators=(",", ":")).encode()).digest()


class OpenCodeTurn:
    """Hold the SDK loop at the tool boundary until the caller submits authoritative results."""

    def __init__(self):
        self._process = None
        self._buffer = bytearray()
        self._config = None
        self._history = None
        self._tools = []
        self.continued_steps = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        process = self._process
        self._process = self._history = self._config = None
        self._buffer.clear()
        if process is not None:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.stdin.close()
            process.stdout.close()
            process.wait(timeout=3)

    def _continuation(self, signature, messages, force_tool):
        if not self._history or signature != self._config or force_tool:
            return None
        count, digest = self._history
        if len(messages) != count + len(self._tools) or _digest(messages[:count]) != digest:
            return None
        results = messages[count:]
        if [(e.get("id"), e.get("name")) for e in results if e["role"] == "tool"] != self._tools:
            return None
        return results

    def _start(self, command, **options):
        self._process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, start_new_session=True, **options,
        )
        for pipe in (self._process.stdin, self._process.stdout):
            os.set_blocking(pipe.fileno(), False)

    def _credentials(self, config, deadline):
        if config.auth_mode in {"api_key", "none"}:
            return {"apiKey": config.api_key if config.auth_mode == "api_key" else None}
        # A cloud SDK can block while locating or refreshing credentials. Share the
        # step's deadline, keepalives and process-group cleanup with the model.
        self._start([sys.executable, "-m", "apps.assistant.opencode_cloud"], cwd=ROOT.parents[1])
        payload = {"config": {name: getattr(config, name) for name in (
            "provider", "org_id", "auth_mode", "cloud_config", "cloud_credentials",
        )}, "timeout": max(0.001, deadline - time.monotonic())}
        try:
            return (yield from self._exchange(payload, deadline, authenticating=True))
        finally:
            self.close()

    def _exchange(self, payload, deadline, *, authenticating=False):
        process = self._process
        wire = _encode(payload) + b"\n"
        if len(wire) > 2 * storage.INPUT_BYTES:
            raise TransportError("protocol", "OpenCode input exceeds the workspace limit.")
        offset = 0
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stdin, selectors.EVENT_WRITE)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TransportError("connection", "OpenCode exceeded the workspace deadline.")
                ready = selector.select(min(1, left))
                if not ready:
                    yield {"type": "keepalive"}
                for key, _ in ready:
                    if key.fileobj is process.stdin:
                        offset += os.write(process.stdin.fileno(), wire[offset:offset + 65536])
                        if offset == len(wire):
                            selector.unregister(process.stdin)
                        continue
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        raise TransportError("protocol", "The OpenCode runtime stopped before completing the request.")
                    self._buffer.extend(chunk)
                    if len(self._buffer) > storage.FRAME_BYTES + 65536:
                        raise TransportError("protocol", "OpenCode returned an oversized event.")
                    while (end := self._buffer.find(b"\n")) != -1:
                        event = json.loads(self._buffer[:end])
                        del self._buffer[:end + 1]
                        kind = event.get("type")
                        if authenticating and kind == "credentials":
                            return event["auth"]
                        if kind == "error":
                            status = event.get("status")
                            if authenticating:
                                raise TransportError("authentication", "OpenCode could not authenticate the selected cloud identity.")
                            if status in {401, 403}:
                                raise TransportError("authentication", "The configured OpenCode model rejected authentication.")
                            if type(status) is int and status >= 400:
                                kind = "rate_limit" if status == 429 else "server" if status >= 500 else "unsupported"
                                raise TransportError(kind, f"The OpenCode model endpoint returned HTTP {status}.")
                            stage = event.get("stage")
                            if stage == "connect":
                                raise TransportError("connection", "OpenCode could not connect to the configured model endpoint.")
                            messages = {
                                "stream": "OpenCode could not read a complete response stream from the model.",
                                "callback": "OpenCode could not complete the authorized tool callback.",
                                "dispatch": "OpenCode blocked an unexpected model request.",
                                "setup": "OpenCode could not initialize the configured model or tool definitions.",
                            }
                            raise TransportError("protocol", messages.get(stage, "OpenCode could not complete the configured model request."))
                        if authenticating or kind not in {"response", "text_delta"}:
                            raise TransportError("protocol", "OpenCode returned an unknown event.")
                        yield event
                        if kind == "response":
                            return

    def __call__(self, config, messages, system_blocks, schemas, *, max_tokens, force_tool=None,
                 timeout=None, purpose="chat"):
        from .llm import _connection_identity, _validate_credentials
        problem = support_error(config)
        if problem:
            raise TransportError("unsupported", problem)
        _validate_credentials(config)
        history = _messages(messages)
        params = {
            **_connection(config), "model": config.model, "provider": config.provider,
            "api": config.openai_api, "effort": config.reasoning_effort or None,
            "maxTokens": max_tokens,
            "tokenField": "max_completion_tokens" if config.provider == "openai" and not config.custom_endpoint else "max_tokens",
            "tools": schemas,
            "system": "\n\n".join(block["text"] for block in system_blocks),
        }
        signature = _digest([_connection_identity(config, runtime="opencode"), params])
        results = self._continuation(signature, history, force_tool)
        deadline = time.monotonic() + min(600, timeout if timeout is not None else 60)
        try:
            if results is None:
                self.close()
                auth = yield from self._credentials(config, deadline)
                self._start(
                    [_node(), "--max-old-space-size=192", "--use-openssl-ca", str(ROOT / "workspace.mjs")],
                    cwd=ROOT, env={"LANG": "C.UTF-8"},
                )
                payload = {**params, **auth, "messages": history, "force": force_tool}
            else:
                payload = {"results": results}
            self._history = None
            for event in self._exchange(payload, deadline):
                if event["type"] == "response":
                    if results is not None:
                        self.continued_steps += 1
                    self._tools = [(b["id"], b["name"]) for b in event["blocks"] if b["type"] == "tool_use"]
                    if self._tools and not event.get("failure") and event["stop_reason"] == "tool_use":
                        assistant = {"role": "assistant", "content": event["blocks"]}
                        if event.get("provider_data"):
                            assistant["private"] = event["provider_data"]["opencode"]
                        self._history = (len(history) + 1, _digest([*history, assistant]))
                        self._config = signature
                yield event
        except (OSError, ValueError, RecursionError, KeyError):
            self.close()
            raise TransportError("protocol", "The OpenCode runtime could not complete this tool step.") from None
        except BaseException:
            self.close()
            raise


def stream(config, messages, system_blocks, schemas, **kwargs):
    with OpenCodeTurn() as turn:
        yield from turn(config, messages, system_blocks, schemas, **kwargs)
