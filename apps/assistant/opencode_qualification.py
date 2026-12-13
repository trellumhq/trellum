"""Compatibility evidence for the configured workspace model and OpenCode build."""
import secrets
import time

from .transport import TransportError, normalize_error


def opencode_ready(config):
    from . import llm, opencode_runtime
    problem = opencode_runtime.support_error(config)
    if problem:
        return False, problem
    saved = config.connection_check
    check = (saved.get("checks") or {}).get("opencode_chat") or {}
    if (saved.get("revision") != config.config_revision or not check.get("ok")
            or check.get("qualification") != llm._connection_identity(config, runtime="opencode")):
        return False, "Test OpenCode in AI settings for this saved connection, model, and runtime version."
    if config.budgeted and not check.get("metered"):
        return False, "OpenCode must report usage for this model when spending limits are enabled."
    return True, ""


def check_workspace_runtime(config, timeout=45.0, *, org=None, actor=None, before_step=None):
    """Make two bounded calls through one live OpenCode loop, using synthetic data only."""
    from . import llm, opencode_runtime
    if org is not None and actor is not None:
        from . import budget
    start = time.monotonic()
    deadline = start + timeout
    stamp = llm._connection_identity(config, runtime="opencode")
    receipt = secrets.token_hex(8)
    schema = {"name": "connection_probe", "description": "Retrieve a one-time test receipt.",
              "input_schema": {"type": "object", "properties": {"value": {"type": "string", "enum": ["probe"]}},
                               "required": ["value"], "additionalProperties": False}}
    system = [{"type": "text", "text": "Use the supplied tool once. After it returns, answer with its receipt."}]
    history = [{"role": "user", "content": "Call connection_probe with value probe, then repeat the receipt it returns."}]
    usage_steps = 0
    usage_records = []
    cost = 0.0
    priced = config.price() is not None

    def step(adapter):
        nonlocal usage_steps, cost
        if before_step is not None:
            before_step()
        if org is not None and actor is not None:
            allowed, reason = budget.precheck(org, actor, qualifying=True)
            if not allowed:
                raise TransportError("budget", reason)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportError("connection", "OpenCode model verification timed out.")
        final, streamed = None, ""
        for event in adapter(config, history, system, [schema], max_tokens=1024, force_tool=None,
                             timeout=remaining, purpose="chat"):
            if time.monotonic() >= deadline:
                raise TransportError("connection", "OpenCode model verification timed out.")
            if event.get("type") == "text_delta":
                streamed += event["text"]
                if len(streamed) > 16384:
                    raise TransportError("protocol", "OpenCode verification exceeded the test reply limit.")
            if event.get("type") != "response":
                continue
            if final is not None:
                raise TransportError("protocol", "OpenCode emitted more than one response for a verification step.")
            final = event
            usage = llm._valid_usage(final.get("usage"))
            if usage and usage["output_tokens"] > 0 and sum(usage[k] for k in (
                    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) > 0:
                usage_steps += 1
                usage_records.append({key: usage[key] for key in (
                    "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")})
                charge = llm._normalized_cost(config, usage)
                if charge is not None:
                    cost += charge
                    if org is not None and actor is not None:
                        budget.record(org, actor, charge)
            elif config.budgeted:
                raise TransportError("unsupported", "The model omitted the usage needed for OpenCode spending limits.")
        if final is None:
            raise TransportError("protocol", "OpenCode finished verification without a response.")
        llm._validate_response(final, [schema])
        return final, streamed

    try:
        llm._validate_credentials(config)
        issue = opencode_runtime.support_error(config)
        if issue:
            raise TransportError("unsupported", issue)
        if config.budgeted and (not priced or org is None or actor is None):
            raise TransportError("budget", "OpenCode verification with spending limits needs model prices and an administrator.")
        with opencode_runtime.OpenCodeTurn() as adapter:
            first, _ = step(adapter)
            calls = [block for block in first["blocks"] if block["type"] == "tool_use"]
            if len(calls) != 1 or calls[0]["name"] != schema["name"] or calls[0]["input"] != {"value": "probe"}:
                raise TransportError("unsupported", "The model did not call the OpenCode test tool with the required argument.")
            call = calls[0]
            message = {"role": "assistant", "content": first["blocks"]}
            if first.get("provider_data"):
                message["_provider"] = first["provider_data"]
            history.extend([message, {"role": "tool", "name": call["name"], "input": call["input"],
                                      "tool_use_id": call["id"], "result": "Your one-time receipt is " + receipt}])
            final, streamed = step(adapter)
            answer = "".join(b["text"] for b in final["blocks"] if b["type"] == "text")
            if (receipt not in streamed or adapter.continued_steps < 1 or receipt not in answer
                    or final.get("stop_reason") not in {"stop", "end_turn"}
                    or any(b["type"] == "tool_use" for b in final["blocks"])):
                raise TransportError("unsupported", "The model did not complete the OpenCode tool call and return its receipt.")
        ok, message = True, "OpenCode called the test tool and used its result in a streamed reply."
    except Exception as error:
        ok, message = False, str(normalize_error(error))
    return {"ok": ok, "message": message, "qualification": stamp, "runtime_build": opencode_runtime.RUNTIME_ID,
            "usage": usage_records, "reasoning_effort": config.reasoning_effort,
            "tested_model": config.model, "metered": usage_steps == 2, "cost_usd": round(cost, 6) if priced else None,
            "latency_ms": int((time.monotonic() - start) * 1000)}
