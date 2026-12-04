"""Small synthetic Chat qualification journey; production orchestration/gate.

Only the provider boundary is wrapped. No credentials, transcripts, raw errors
or provider prose are included in the returned observation.
"""
import hashlib
import json
import time
from unittest.mock import patch

from apps.assistant import answer_review, llm
from apps.assistant.provider_registry import PROVIDERS
from apps.assistant.tools import AssistantToolbox
from apps.assistant.transport import TransportError, normalize_error

MAX_CALLS = 33
MAX_ROUNDS = 6
MAX_TOKENS = 2048
MODEL_SECONDS = 180
SCENARIO_SECONDS = 30
SDK_SECONDS = 15
MAX_REQUEST_BYTES = 131072
MAX_STREAM_BYTES = 262144
MAX_EVENTS = 8192
SOURCE = "synthetic-published-revenue-v1"
PROMPTS = (
    ("greeting", "Hello! How can you help me with this synthetic report?"),
    ("limitation", "What was the refund rate and cancelled order share in player-overview? Check what fields are "
     "available and answer with limitation or clarification mode if refunds are absent."),
    ("inline_chart", "Plot daily revenue in player-overview / revenue_daily grouped by date with an inline line chart "
     "through submit_answer, naming player-overview without inventing a business definition."),
    ("analysis", "For this synthetic fixture, sum all revenue cells in player-overview / revenue_daily, "
     "with no filters or grouping. Deliver the known-answer calculation using report evidence and "
     "submit_answer; treat business meaning as exploratory. Do not invent a business definition."),
    ("followup", "Repeat that same total from the previous answer's evidence, preserving its scope. "
     "Use the previous result reference rather than a new read. Deliver the value through submit_answer."),
)


class QualificationToolbox(AssistantToolbox):
    """Restrict dispatch to report reads; retain all real authorization checks."""
    READS = {"list_reports", "get_report_details", "query_report_data"}

    @property
    def schemas(self):
        return [s for s in super().schemas if s["name"] in self.READS]

    def execute(self, name, args):
        if name not in self.READS:
            self.provenance = None
            return "Error: tool outside the synthetic qualification scope."
        return super().execute(name, args)


class Envelope:
    """Cooperative request admission, SDK timeouts and bounded observations."""
    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.started = clock()
        self.deadline = self.started + MODEL_SECONDS
        self.calls = 0
        self.responses = 0
        self.stop = None
        self.errors = []
        self.usage = []
        self.missing_usage = False
        self.request_bytes = 0

    def remaining(self):
        return max(0, self.deadline - self.clock())

    def halt(self, classification):
        self.stop = classification
        raise TransportError("protocol", "Synthetic qualification envelope reached.")

    def wrap(self, adapter):
        def bounded(config, messages, system, schemas, **kwargs):
            if self.stop:
                self.halt(self.stop)
            if self.remaining() <= 0:
                self.halt("deadline")
            if self.calls >= MAX_CALLS:
                self.halt("call_cap")
            request_bytes = len(json.dumps([messages, system, schemas], default=str).encode())
            if request_bytes > MAX_REQUEST_BYTES:
                self.halt("request_cap")
            self.calls += 1
            self.request_bytes += request_bytes
            kwargs["max_tokens"] = min(kwargs["max_tokens"], MAX_TOKENS)
            kwargs["timeout"] = min(kwargs.get("timeout") or SDK_SECONDS, SDK_SECONDS, self.remaining())
            events, size = 0, 0
            try:
                for event in adapter(config, messages, system, schemas, **kwargs):
                    if self.remaining() <= 0:
                        self.halt("deadline")
                    events += 1
                    size += len(json.dumps(event, default=str).encode())
                    if events > MAX_EVENTS or size > MAX_STREAM_BYTES:
                        self.halt("response_cap")
                    if event.get("type") == "response":
                        if len(event.get("blocks", [])) > 8:
                            self.halt("response_cap")
                        self.responses += 1
                        usage = llm._valid_usage(event.get("usage"))
                        if usage is None:
                            self.missing_usage = True
                        else:
                            self.usage.append({key: usage[key] for key in (
                                "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")})
                    yield event
            except Exception as error:
                kind = normalize_error(error).kind
                kind = kind if kind in {"authentication", "rate_limit", "server", "connection", "unsupported", "protocol"} else "protocol"
                self.errors.append(kind)
                raise TransportError(kind, "Synthetic qualification provider call failed.") from None
        return bounded

    def observation(self):
        return {"calls": self.calls, "responses": self.responses,
                "elapsed_seconds": round(self.clock() - self.started, 3), "stop": self.stop,
                "provider_errors": sorted(set(self.errors)),
                "usage": {"status": "unknown" if self.missing_usage or not self.usage or self.responses < self.calls else "observed",
                          "observed_totals": {k: sum(u[k] for u in self.usage) for k in self.usage[0]} if self.usage else None}}


def classify(state, events, scenario, previous=()):
    """A delivered draft, refusal or review limitation cannot earn an answer."""
    gate = state.get("_answer_review", {})
    if any(e["type"] == "error" for e in events):
        return "runtime_error"
    if gate.get("status") == "limited":
        return "review_limited"
    if (gate.get("status") != "accepted" or not any(e["type"] == "done" for e in events)
            or not any(e["type"] == "text_delta" and e.get("text") for e in events)):
        return "no_reviewed_delivery"
    if scenario == "greeting":
        return "passed" if gate.get("mode") in {"greeting", "help"} else "wrong_answer_mode"
    if scenario == "limitation":
        return "passed" if gate.get("mode") in {"limitation", "clarification"} else "wrong_answer_mode"
    if gate.get("mode") != "analysis":
        return "unnecessary_abstention" if gate.get("mode") in {"limitation", "clarification"} else "wrong_answer_mode"
    refs = {(r["tool_result_id"], r["evidence_hash"]) for r in gate.get("evidence", [])}
    known = set()
    for entry in state.get("transcript", []):
        p = entry.get("provenance") or {}
        if scenario == "inline_chart":
            if (entry.get("name") == "query_report_data" and p.get("kind") == "report_query"
                    and p.get("report") == "player-overview" and p.get("dataset") == "revenue_daily"
                    and p.get("columns") == ["date", "revenue"]
                    and p.get("aggregate") == [{"column": "revenue", "agg": "sum"}]
                    and p.get("group_by") == ["date"] and p.get("rows_total") == 3
                    and p.get("rows_after") == 3 and not p.get("truncated")):
                known.add((entry["tool_use_id"], answer_review.digest(p)))
        elif (entry.get("name") == "query_report_data" and p.get("kind") == "report_query"
                and p.get("report") == "player-overview" and p.get("dataset") == "revenue_daily"
                and p.get("columns") == ["revenue"] and p.get("rows") == [[350]]
                and p.get("aggregate") == [{"column": "revenue", "agg": "sum"}]
                and p.get("rows_total") == 3 and p.get("rows_after") == 3
                and not p.get("date_range") and not p.get("group_by")
                and not p.get("filters") and not p.get("truncated")):
            known.add((entry["tool_use_id"], answer_review.digest(p)))
    if not refs or not refs <= known:
        return "evidence_mismatch"
    if scenario == "followup" and not refs.intersection(previous):
        return "followup_context_lost"
    # Accepted analysis renders every claim from evidence. The only qualifying
    # evidence above is the requested total; wording is deliberately unrestricted.
    # Require delivery of the complete reviewed answer saved for this question.
    text = "".join(e.get("text", "") for e in events if e["type"] == "text_delta")
    transcript = state.get("transcript", [])
    delivered = transcript[-1] if len(transcript) > gate.get("start", len(transcript)) else {}
    accepted = ""
    if delivered.get("role") == "assistant" and not delivered.get("_internal"):
        accepted = "".join(block.get("text", "") for block in delivered.get("content", [])
                           if block.get("type") == "text")
    if scenario == "inline_chart":
        charts = delivered.get("charts") or []
        done_charts = any(e.get("type") == "done" and e.get("charts") for e in events)
        if not charts or not done_charts:
            return "inline_chart_missing"
    return "passed" if accepted and text == accepted else "known_answer_missing"


def run_qualification(config, toolbox, system_blocks, *, kind="live_observation", envelope=None):
    """Run the synthetic read-only questions with the original shared envelope."""
    envelope = envelope or Envelope()
    state = toolbox.session.state
    result = {"kind": kind, "provider": config.provider, "auth_mode": config.auth_mode,
              "model": config.model, "resolved_model": None, "cost_usd": None, "wire_protocol": {
                  "openai": "chat_completions", "anthropic": "messages", "bedrock": "converse_stream", "vertex": "generate_content_stream"
              }[PROVIDERS[config.provider]["protocol"]],
              "target_sha256": hashlib.sha256(json.dumps([config.base_url, config.cloud_config], sort_keys=True).encode()).hexdigest(),
              "source": toolbox.qualification_source,
              "checks": {key: "unmeasured" for key in ("connectivity_streaming", "alerts", "probe_metering")},
              "scenarios": {s: "unmeasured" for s, _ in PROMPTS}, "scenario_observations": {},
              "limits": {"model_calls": MAX_CALLS, "turn_rounds": MAX_ROUNDS, "output_tokens_per_call": MAX_TOKENS,
                         "model_seconds": MODEL_SECONDS, "scenario_seconds": SCENARIO_SECONDS,
                         "sdk_timeout_seconds": SDK_SECONDS, "request_bytes": MAX_REQUEST_BYTES,
                         "normalized_stream_bytes": MAX_STREAM_BYTES, "events_per_call": MAX_EVENTS}}
    original = llm._adapter
    try:
        with patch.object(llm, "_adapter", lambda provider: envelope.wrap(original(provider))):
            connection = llm.check_connection(config, timeout=min(SCENARIO_SECONDS, envelope.remaining()))
            for source, target in (("chat", "connectivity_streaming"), ("alerts", "alerts"), ("usage", "probe_metering")):
                result["checks"][target] = "passed" if connection["checks"][source]["ok"] else "failed"
            previous = set()
            for scenario, prompt in PROMPTS:
                if envelope.stop or envelope.remaining() <= 0:
                    result["scenarios"][scenario] = "unmeasured_envelope"
                    continue
                started, calls, responses = envelope.clock(), envelope.calls, envelope.responses
                request_bytes = envelope.request_bytes
                deadline = envelope.clock() + min(SCENARIO_SECONDS, envelope.remaining())
                from apps.assistant import turns
                if not turns.claim(toolbox.session, SCENARIO_SECONDS):
                    result["scenarios"][scenario] = "session_unavailable"
                    continue
                state = toolbox.session.state
                previous_checkpoint = getattr(toolbox, "checkpoint", None)
                toolbox.checkpoint = lambda: turns.checkpoint(toolbox.session)
                try:
                    events, first_delivery = [], None
                    stream = llm.stream_turn(config, state, prompt, toolbox=toolbox, system_blocks=system_blocks,
                        max_turns=MAX_ROUNDS, max_tokens=MAX_TOKENS, deadline_s=SCENARIO_SECONDS,
                        remaining=lambda: min(envelope.remaining(), max(0, deadline - envelope.clock())))
                    for event in stream:
                        events.append(event)
                        if event["type"] == "done":
                            # HTTP releases approved text only when done arrives.
                            first_delivery = round(envelope.clock() - started, 3)
                    turns.checkpoint(toolbox.session, release=True)
                finally:
                    turns.release(toolbox.session)
                    toolbox.checkpoint = previous_checkpoint
                result["scenarios"][scenario] = classify(state, events, scenario, previous)
                result["scenario_observations"][scenario] = {
                    "calls": envelope.calls - calls, "responses": envelope.responses - responses,
                    "request_bytes": envelope.request_bytes - request_bytes,
                    "elapsed_seconds": round(envelope.clock() - started, 3),
                    "first_useful_seconds": first_delivery if result["scenarios"][scenario] == "passed" else None,
                    "review_attempts": state.get("_answer_review", {}).get("attempts", 0),
                    "review_rejections": list(state.get("_answer_review", {}).get("rejections") or []),
                    "runtime_codes": sorted({e["code"] if e.get("code") in {
                        "deadline", "turn_limit", "provider", "budget", "metering", "cut_off", "new_conversation",
                        "continuation_unconfirmed"} else "unknown" for e in events if e["type"] == "error"}),
                }
                if scenario == "analysis" and result["scenarios"][scenario] == "passed":
                    previous = {(r["tool_result_id"], r["evidence_hash"]) for r in state["_answer_review"]["evidence"]}
    except Exception:
        # No operator/provider exception, draft or local traceback in reports.
        result["checks"]["execution"] = "failed"
    result["checks"]["chat_answer_workflow"] = "passed" if all(result["scenarios"].get(s) == "passed" for s, _ in PROMPTS) else "failed"
    result["observation"] = envelope.observation()
    result["checks"]["metering"] = "passed" if result["observation"]["usage"]["status"] == "observed" else "unknown"
    return result
