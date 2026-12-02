"""Stateless direct OpenAI Responses, using only text and local function tools.

Schemas: https://developers.openai.com/api/docs/guides/migrate-to-responses
https://developers.openai.com/api/docs/guides/function-calling
https://developers.openai.com/api/docs/guides/streaming-responses
"""
from __future__ import annotations

import json

from .transport import (
    TransportError, _QUOTA_CODES, _STREAM_RATE_LIMIT_CODES, _STREAM_SERVER_CODES,
    _tool_input, _value, closing_client, event_size,
)

MAX_BYTES = 262144
MAX_ITEMS = 128


def _bounded(value):
    from .storage import serialized, StorageError
    try:
        # Prove compact size first. The historic spaced representation can add
        # only bounded separators, and retains its original protocol ceiling.
        serialized(value, maximum=MAX_BYTES)
        size = len(json.dumps(value, ensure_ascii=True, allow_nan=False).encode())
    except (StorageError, ValueError, TypeError, RecursionError):
        size = MAX_BYTES + 1
    if size > MAX_BYTES:
        raise TransportError("protocol", "The provider response exceeds its bounds.")
    return value


def _items(raw):
    """Allowlist replayable output, never browser-visible reasoning or hosted tools."""
    if not isinstance(raw, list) or len(raw) > MAX_ITEMS:
        raise TransportError("protocol", "The provider returned invalid output items.")
    output = []
    for item in raw:
        kind = _value(item, "type")
        if kind == "reasoning":
            encrypted = _value(item, "encrypted_content")
            if not isinstance(encrypted, str) or not encrypted:
                raise TransportError("protocol", "The provider omitted encrypted reasoning context.")
            # Summaries are not requested; replay only the opaque encrypted item.
            output.append({"type": kind, "id": _value(item, "id"), "summary": [], "encrypted_content": encrypted})
        elif kind == "function_call":
            # id/status are optional in the function-call schema; the enclosing
            # completed response (or output_item.done) supplies finality.
            output.append({"type": kind,
                           **({"id": _value(item, "id")} if _value(item, "id") is not None else {}),
                           "call_id": _value(item, "call_id"), "name": _value(item, "name"),
                           "arguments": _value(item, "arguments"), "status": _value(item, "status") or "completed"})
        elif kind == "message":
            content = []
            parts = _value(item, 'content', []) or []
            if not isinstance(parts, list) or len(parts) > MAX_ITEMS:
                raise TransportError('protocol', 'The provider returned invalid message content.')
            for part in parts:
                part_type = _value(part, "type")
                if part_type == "refusal":
                    content.append({"type": "refusal", "refusal": "The provider declined this request."})
                elif part_type == "output_text" and isinstance(_value(part, "text"), str):
                    content.append({"type": part_type, "text": _value(part, "text"), "annotations": []})
                else:
                    raise TransportError("protocol", "The provider returned unsupported content.")
            output.append({"type": kind, "id": _value(item, "id"), "role": "assistant",
                           "status": _value(item, "status", "completed"), "content": content})
        else:
            raise TransportError("protocol", "The provider returned an unsupported output item.")
    return _bounded(output)


def input_items(messages):
    output = []
    for entry in messages:
        role, content = entry.get("role"), entry.get("content")
        private = entry.get("_provider") or {}
        if role == "assistant" and "responses_items" in private:
            output.extend(_items(private["responses_items"]))
        elif role in {"user", "assistant"}:
            if isinstance(content, str):
                output.append({"role": role, "content": content})
            elif role == "assistant":
                for block in content or []:
                    if block.get("type") == "text":
                        output.append({"role": role, "content": block["text"]})
                    elif block.get("type") == "tool_use":
                        output.append({"type": "function_call", "call_id": block["id"],
                                       "name": block["name"], "arguments": json.dumps(block.get("input") or {})})
        elif role == "tool" and entry.get("tool_use_id"):
            output.append({"type": "function_call_output", "call_id": entry["tool_use_id"],
                           "output": str(entry.get("result", ""))})
    # Runtime bounds history; signed per-message context has a separate bound.
    return output


def _usage(raw):
    from .transport import _usage as normalize
    return normalize({"prompt_tokens": _value(raw, "input_tokens"),
                      "completion_tokens": _value(raw, "output_tokens"),
                      "prompt_tokens_details": _value(raw, "input_tokens_details")}, openai=True)


def stream_responses(config, messages, system_blocks, schemas, *, max_tokens,
                     force_tool=None, timeout=None, purpose="chat"):
    from . import llm
    from .openai_protocol import validate_selection
    validate_selection(config)
    kwargs = dict(model=config.model, input=input_items(messages),
                  instructions="\n\n".join(b["text"] for b in system_blocks),
                  max_output_tokens=max_tokens, store=False, stream=True,
                  include=["reasoning.encrypted_content"])
    if schemas:
        kwargs["tools"] = [{"type": "function", "name": s["name"],
                            "description": s["description"], "parameters": s["input_schema"],
                            "strict": False} for s in schemas]
    if force_tool:
        kwargs["tool_choice"] = {"type": "function", "name": force_tool}
    if timeout is not None:
        kwargs["timeout"] = timeout
    from .storage import serialized, INPUT_BYTES, FRAME_BYTES
    serialized(kwargs, maximum=INPUT_BYTES)
    with closing_client(llm._openai_client(config)) as client:
        # Mark admission before opening the request: never replay an uncertain
        # Responses write, including a server error before the first SSE event.
        yield {"type": "keepalive"}
        stream = client.responses.create(**kwargs)
        final, terminal, streamed_bytes, refused = None, None, 0, False
        event_bytes = 0
        try:
            for event in stream:
                event_bytes += event_size(event, FRAME_BYTES - event_bytes)
                yield {"type": "keepalive"}
                kind = _value(event, "type", "")
                if terminal is not None:
                    raise TransportError("protocol", "The provider returned events after completion.")
                if kind == "response.output_text.delta":
                    delta = _value(event, "delta")
                    if not isinstance(delta, str):
                        raise TransportError("protocol", "The provider returned invalid text.")
                    if len(delta) > MAX_BYTES - streamed_bytes:
                        raise TransportError('protocol', 'The provider response exceeds its bounds.')
                    streamed_bytes += len(delta.encode())
                    if streamed_bytes > MAX_BYTES:
                        raise TransportError("protocol", "The provider response exceeds its bounds.")
                    if delta:
                        yield {"type": "text_delta", "text": delta}
                elif kind in {"response.function_call_arguments.delta", "response.reasoning_text.delta", "response.reasoning_summary_text.delta", "response.refusal.delta"}:
                    delta = _value(event, 'delta', '')
                    if not isinstance(delta, str) or len(delta) > MAX_BYTES - streamed_bytes:
                        raise TransportError('protocol', 'The provider response exceeds its bounds.')
                    streamed_bytes += len(delta.encode())
                    refused = refused or kind == "response.refusal.delta"
                    if streamed_bytes > MAX_BYTES:
                        raise TransportError("protocol", "The provider response exceeds its bounds.")
                elif kind == "response.output_item.done":
                    _items([_value(event, "item")])
                elif kind in {"response.completed", "response.incomplete", "response.failed"}:
                    final, terminal = _value(event, "response"), kind
                elif kind == "error":
                    err = _value(event, "error")
                    code = str(_value(err, "code", "") or "").lower()
                    etype = str(_value(err, "type", "") or "").lower()
                    if code in _QUOTA_CODES or (not code and etype == "insufficient_quota"):
                        raise TransportError("quota", "The provider account has reached a credit, spend, or usage limit.")
                    if code in _STREAM_RATE_LIMIT_CODES or etype in _STREAM_RATE_LIMIT_CODES:
                        raise TransportError("rate_limit", "The provider is rate limiting requests.")
                    if code in _STREAM_SERVER_CODES or etype in _STREAM_SERVER_CODES:
                        raise TransportError("server", "The provider is temporarily unavailable.")
                    raise TransportError("protocol", "The provider could not complete this response.")
            if final is None:
                raise TransportError("protocol", "The stream ended before a final response.")
            blocks, private, failure = [], None, None
            if terminal != "response.completed" or _value(final, "status") != "completed":
                details = _value(final, "incomplete_details")
                reason = _value(details, "reason") if details is not None else None
                if reason == "max_output_tokens":
                    failure = "The provider response reached the output token limit before completing. No tools were executed; ask again with a narrower scope."
                else:
                    failure = "The provider response did not complete. No tools were executed; ask again explicitly."
            else:
                items = _items(_value(final, "output", []))
                for item in items:
                    if item["type"] in {"function_call", "message"} and item.get("status") != "completed":
                        failure = "The provider returned an unfinished output item."
                    if item["type"] == "function_call":
                        blocks.append({"type": "tool_use", "id": item["call_id"], "name": item["name"], "input": _tool_input(item["arguments"])})
                    elif item["type"] == "message":
                        for part in item["content"]:
                            if part["type"] == "refusal":
                                refused = True
                            else:
                                blocks.append({"type": "text", "text": part["text"]})
                if refused:
                    failure = "The provider declined this request. No tools were executed."
                private = {"responses_items": items}
            yield {"type": "response", "response_id": _value(final, "id"),
                   "blocks": [] if failure else blocks, "stop_reason": "stop" if not failure else "incomplete",
                   "usage": _usage(_value(final, "usage")), "provider_data": private if not failure else None,
                   **({"failure": failure} if failure else {})}
        finally:
            if callable(getattr(stream, "close", None)):
                stream.close()
