"""AI assistant LLM orchestration — provider-pluggable, org-scoped.

Ported from the legacy single-tenant portal's chat module. The only structural change: provider,
key, model and base URL come from the org's :class:`OrgAssistantConfig` row via
:class:`LLMConfig` instead of the process environment — every org brings its
own API key. The tool-use loop, retry/backoff behaviour, transcript block
shapes and emitted event shapes are unchanged, so the widget and stored
transcripts stay compatible with the legacy portal.

The decrypted API key lives only on the :class:`LLMConfig` instance and in
the SDK client. It is excluded from ``repr()`` and never enters the session
transcript, an event payload or a log line.
"""
from __future__ import annotations

import concurrent.futures
from contextlib import ExitStack
import json
import hashlib
import logging
import math
import time
import uuid
from dataclasses import dataclass, field, replace
from decimal import Decimal
from itertools import islice
from typing import Any, Callable, Generator
from urllib.parse import urlsplit

from .opencode_qualification import check_workspace_runtime, opencode_ready

logger = logging.getLogger(__name__)

DEFAULT_MAX_TOKENS = 4096
MAX_TURNS_PER_MESSAGE = 30
_REPLY_CHART_BYTES = 8192

# Older models reject requests whose max_tokens exceeds their hard API ceiling.
_LEGACY_MAX_OUTPUT_TOKENS = (
    ("gpt-4o", 16384),
    ("gpt-4-turbo", 4096),
    ("gpt-4-", 4096),
    ("gpt-3.5", 4096),
    ("claude-3-5-", 8192),
    ("claude-3-7-", 64000),
    ("claude-3-", 4096),
)


def _effective_max_tokens(model: str, requested: int) -> int:
    name = (model or "").strip().lower()
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    for prefix, ceiling in _LEGACY_MAX_OUTPUT_TOKENS:
        if name == prefix.rstrip("-") or name.startswith(prefix):
            return min(requested, ceiling)
    return requested

#: How long to block on a running tool before emitting a keepalive so the
#: browser (and any proxy in between) sees the connection is alive.
TOOL_WAIT_SLICE_S = 10.0
#: Do not start another tool iteration with less than this left on the turn
#: deadline -- it could not finish anyway.
MIN_REMAINING_S = 5.0

#: First backoff after a 429/5xx. Both SDKs already retry transient failures
#: internally with their own jittered backoff, so by the time an error reaches
#: this loop the quick recovery has been tried and lost. A 10s opening bid
#: (the previous value) charged every user a flat ten seconds for a rate limit
#: that usually clears in about one, and the doubling gets to patience quickly
#: enough on its own.
RETRY_BASE_DELAY = 1.0
RETRY_MAX_DELAY = 90.0
RETRY_MAX_ATTEMPTS = 5

SUPPORTED_PROVIDERS = ("anthropic", "openai", "litellm", "openrouter", "deepseek",
                       "azure", "bedrock", "vertex", "custom")

DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-4-6",
    "openai": "gpt-4o",
}

#: A gateway on the internal network (LiteLLM, vLLM, Ollama) legitimately
#: has no key, but both SDKs refuse to construct without one.
GATEWAY_PLACEHOLDER_KEY = "gateway-no-key"

# $ per MTok. List prices at time of writing; actual billing may be lower.
ANTHROPIC_PRICING = {
    "claude-opus-4-7":           {"in": 15.0, "out": 75.0, "cache_write": 18.75, "cache_read": 1.50},
    "claude-sonnet-4-6":         {"in": 3.0,  "out": 15.0, "cache_write": 3.75,  "cache_read": 0.30},
    "claude-haiku-4-5-20251001": {"in": 1.0,  "out": 5.0,  "cache_write": 1.25,  "cache_read": 0.10},
}

OPENAI_PRICING = {
    "gpt-4o":        {"in": 2.50, "out": 10.00, "cached_in": 1.25},
    "gpt-4o-mini":   {"in": 0.15, "out": 0.60,  "cached_in": 0.075},
    "gpt-4.1":       {"in": 2.00, "out": 8.00,  "cached_in": 0.50},
    "gpt-4.1-mini":  {"in": 0.40, "out": 1.60,  "cached_in": 0.10},
}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LLMConfig:
    """Everything needed to talk to one org's model provider.

    ``api_key`` is deliberately excluded from ``repr()``: these objects end up
    in tracebacks and debug logs, and the key is the org's own secret.
    """

    provider: str
    api_key: str = field(default="", repr=False)
    model: str = ""
    base_url: str = ""
    #: Admin-set USD per MTok; both or neither. Overrides the price tables.
    price_in: Decimal | None = None
    price_out: Decimal | None = None
    #: May read_doc send report source files to the provider?
    share_report_source: bool = True
    #: May the model propose portal actions (OrgAssistantConfig.actions_enabled)?
    actions_enabled: bool = False
    auth_mode: str = "api_key"
    cloud_config: dict = field(default_factory=dict)
    cloud_credentials: dict = field(default_factory=dict, repr=False)
    org_id: str | None = None
    config_id: int | None = None
    config_revision: int = 1
    connection_check: dict = field(default_factory=dict)
    budgeted: bool = False
    custom_endpoint: bool = False
    openai_api: str = "chat_completions"
    workspace_runtime: str = "trellum"
    reasoning_effort: str = ""

    def __post_init__(self):
        from .provider_registry import effective_base_url
        endpoint = effective_base_url(self.provider, self.base_url)
        if self.base_url and endpoint != effective_base_url(self.provider):
            object.__setattr__(self, "custom_endpoint", True)
        object.__setattr__(self, "base_url", endpoint)
        if not self.model:
            object.__setattr__(self, "model", DEFAULT_MODELS.get(self.provider, ""))

    @classmethod
    def for_org(cls, org) -> "LLMConfig | None":
        """Resolve an org's LLM settings, or None when the assistant is off/unset."""
        from apps.orgs.models import OrgAssistantConfig

        if org is None:
            return None
        cfg = OrgAssistantConfig.objects.filter(org=org).first()
        if cfg is None or not cfg.enabled:
            return None
        return cls.from_config(cfg)

    @classmethod
    def from_config(cls, cfg) -> "LLMConfig":
        from .provider_registry import effective_base_url

        provider = (cfg.provider or "anthropic").strip().lower()
        base_url = effective_base_url(provider, cfg.base_url)
        key = (cfg.api_key or "").strip()
        auth_mode = getattr(cfg, "auth_mode", None) or ("none" if cfg.base_url and not key else "api_key")
        if not key and base_url and auth_mode == "none" and provider in ("custom", "litellm", "anthropic", "openai"):
            key = GATEWAY_PLACEHOLDER_KEY
        return cls(
            provider=provider,
            api_key=key,
            model=(cfg.model or "").strip() or DEFAULT_MODELS.get(provider, ""),
            base_url=base_url,
            price_in=cfg.price_in_per_mtok,
            price_out=cfg.price_out_per_mtok,
            share_report_source=cfg.share_report_source,
            actions_enabled=cfg.actions_enabled,
            auth_mode=auth_mode,
            openai_api=getattr(cfg, "openai_api", None) or "chat_completions",
            workspace_runtime=getattr(cfg, "workspace_runtime", None) or "trellum",
            reasoning_effort=getattr(cfg, "opencode_effort", None) or "",
            cloud_config=getattr(cfg, "cloud_config", {}) or {},
            cloud_credentials=getattr(cfg, "cloud_credentials", {}) or {},
            org_id=str(cfg.org_id), config_id=cfg.pk,
            config_revision=getattr(cfg, "config_revision", 1),
            connection_check=getattr(cfg, "connection_check", {}) or {},
            budgeted=cfg.monthly_budget_usd is not None or cfg.per_user_budget_usd is not None,
            custom_endpoint=bool((cfg.base_url or "").strip()),
        )

    def price(self) -> dict | None:
        """$/MTok rates for this model: the admin override, else the table, else None.

        None means spend cannot be booked. Budgets require a known price;
        uncapped organizations can still use unpriced models.
        """
        if self.price_in is not None and self.price_out is not None:
            i, o = float(self.price_in), float(self.price_out)
            # ponytail: an override bills cached tokens at the input price; the
            # tables carry provider-specific cache rates an admin cannot enter.
            return {"in": i, "out": o, "cache_write": i, "cache_read": i, "cached_in": i}
        return None if self.custom_endpoint else _list_price(self.provider, self.model)

    def with_model(self, model: str | None) -> "LLMConfig":
        """Select a model without carrying another model's saved prices."""
        if model is None or model == self.model:
            return self
        return replace(self, model=model, price_in=None, price_out=None, reasoning_effort="")


def _list_price(provider: str, model: str) -> dict | None:
    if provider == "openai":
        for known in sorted(OPENAI_PRICING, key=len, reverse=True):
            p = OPENAI_PRICING[known]
            if model == known or model.startswith(known + "-"):
                return p
        return None
    return ANTHROPIC_PRICING.get(_pricing_model(model)) if provider == "anthropic" else None


def is_available(org, purpose="chat", *, model=None) -> tuple[bool, str]:
    """Return ``(ok, reason)`` for one org. Reason is user-visible."""
    from apps.orgs.models import OrgAssistantConfig

    if org is None:
        return False, "The AI assistant needs an organization context."
    cfg = OrgAssistantConfig.objects.filter(org=org).first()
    return availability_for_config(cfg, purpose, model=model)


def availability_for_config(cfg, purpose, *, model=None):
    """Evaluate the same saved configuration used for the Chat runtime label."""
    if cfg is None:
        return False, "The AI assistant is not configured for this organization."
    if not cfg.enabled:
        return False, "The AI assistant is disabled for this organization."

    config = LLMConfig.from_config(cfg).with_model(model)
    if config.provider not in SUPPORTED_PROVIDERS:
        return False, "Unsupported LLM provider."
    if not config.model:
        return False, "Enter a model or deployment in AI settings."
    try:
        _validate_credentials(config)
    except Exception as error:
        from .transport import normalize_error
        return False, str(normalize_error(error))
    from .provider_registry import workload_allowed
    if config.auth_mode == "workload" and not workload_allowed(config.provider, config.org_id):
        return False, "Workload identity is not authorized for this organization."
    if config.auth_mode == "api_key" and not config.api_key:
        return False, (
            "No LLM API key configured for this organization. An org admin "
            "can add one under AI settings."
        )
    if config.auth_mode in ("access_key", "client_secret", "service_account") and not config.cloud_credentials:
        return False, "Add cloud credentials in AI settings."
    if config.price() is None and (
        cfg.monthly_budget_usd is not None or cfg.per_user_budget_usd is not None
    ):
        return False, (
            f"Set input and output prices for model '{config.model}' in AI settings "
            "to enforce budgets, or leave both budgets blank."
        )
    if purpose == "workspace" and config.workspace_runtime != "trellum":
        if config.workspace_runtime != "opencode":
            return False, "Choose a supported workspace Chat runtime in AI settings."
        return opencode_ready(config)
    try:
        if config.provider in ("openai", "litellm", "openrouter", "deepseek", "azure", "custom"):
            import openai  # noqa: F401
        elif config.provider == "anthropic":
            import anthropic  # noqa: F401
        elif config.provider == "bedrock":
            import boto3  # noqa: F401
        else:
            from google import genai  # noqa: F401
    except ImportError:
        return False, f"The {config.provider} SDK is not installed on this server."
    checks = config.connection_check.get("checks", {}) if config.connection_check.get("revision") == config.config_revision else {}
    required = [] if purpose == "report" else ["chat"] + (["alerts"] if purpose == "alert" else []) + (["usage"] if config.budgeted else [])
    for name in required:
        check = checks.get(name)
        if check is not None and not check.get("ok"):
            return False, check.get("message") or f"The connection failed its {name} check."
        if check is None and (config.provider not in ("anthropic", "openai") or config.openai_api == "responses"):
            return False, f"Test the connection in AI settings to verify {name} support."
    return True, ""


_AVAILABLE_TTL_S = 30.0
_available_cache: dict = {}


def is_available_cached(org, purpose="chat") -> tuple[bool, str]:
    """Per-page readiness probe: ``is_available`` memoized per process for a
    few seconds. It never calls the provider (stored connection-check results
    only); this just skips the config query on every page. Saving or deleting
    the org's config drops the entry here; other workers catch up within the
    TTL. Settings pages and chat turns call ``is_available`` directly."""
    key = (getattr(org, "pk", None), purpose)
    hit = _available_cache.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[0] < _AVAILABLE_TTL_S:
        return hit[1]
    result = is_available(org, purpose)
    if key[0] is not None:
        _available_cache[key] = (now, result)
    return result


def _drop_available(sender, instance, **kwargs):  # noqa: ARG001
    for key in [k for k in _available_cache if k[0] == instance.org_id]:
        _available_cache.pop(key, None)


def _connect_invalidation():
    from django.db.models.signals import post_delete, post_save

    for sig in (post_save, post_delete):
        sig.connect(_drop_available, sender="orgs.OrgAssistantConfig",
                    dispatch_uid=f"assistant-available-{sig.__class__.__name__}-{id(sig)}")


_connect_invalidation()


# ---------------------------------------------------------------------------
# Clients (module-level so tests can monkeypatch them)
# ---------------------------------------------------------------------------


def _anthropic_client(config: LLMConfig):
    _validate_credentials(config)
    from anthropic import Anthropic

    # The turn loops retry rate limits and 5xx themselves; SDK retries on top
    # would multiply the per-attempt timeout and overrun the turn deadline.
    kwargs: dict[str, Any] = {"api_key": config.api_key or GATEWAY_PLACEHOLDER_KEY, "max_retries": 0}
    if config.base_url:
        kwargs["base_url"] = config.base_url
    return Anthropic(**kwargs)


def _openai_client(config: LLMConfig, timeout=None):
    _validate_credentials(config)
    if getattr(config, "provider", None) == "azure":
        from .cloud import azure_openai_client
        return azure_openai_client(config, timeout=timeout)
    import openai

    kwargs: dict[str, Any] = {"api_key": config.api_key or GATEWAY_PLACEHOLDER_KEY, "max_retries": 0}
    if config.base_url:
        kwargs["base_url"] = config.base_url
    return openai.OpenAI(**kwargs)


def _validate_credentials(config):
    from .provider_registry import PROVIDERS
    from .transport import TransportError
    from .openai_protocol import validate_selection
    validate_selection(config)
    provider = getattr(config, "provider", "openai")
    mode = getattr(config, "auth_mode", "api_key")
    if provider in ("litellm", "custom") and not config.base_url:
        raise TransportError("connection", "Add an explicit endpoint URL in AI settings.")
    if mode not in PROVIDERS.get(provider, {}).get("auth_modes", ()):
        raise TransportError("authentication", "Select a supported authentication mode.")
    if mode == "api_key" and not config.api_key:
        raise TransportError("authentication", "Add an API key in AI settings.")
    if mode == "none" and (not config.base_url or (provider in ("openai", "anthropic") and not getattr(config, "custom_endpoint", False))):
        raise TransportError("authentication", "Unauthenticated connections require an explicit gateway endpoint.")


# ---------------------------------------------------------------------------
# Session-state helpers (state is AssistantSession.state — a plain dict)
# ---------------------------------------------------------------------------


def transcript_of(state: dict) -> list:
    return state.setdefault("transcript", [])


def add_usage(state: dict, usage_obj: Any, cost_delta: float | None) -> None:
    usage = state.setdefault("usage", {})
    for name in (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ):
        value = usage_obj.get(name, 0) if isinstance(usage_obj, dict) else getattr(usage_obj, name, 0)
        usage[name] = (usage.get(name) or 0) + (value or 0)
    previous = usage.get("cost_usd", 0.0)
    usage["cost_usd"] = (
        None if previous is None or cost_delta is None
        else round(previous + cost_delta, 6)
    )


# ---------------------------------------------------------------------------
# Main generator
# ---------------------------------------------------------------------------


def stream_turn(config, state, user_message, **options):
    """Run a turn and close its live agent process on every exit, including disconnects."""
    with ExitStack() as lifetime:
        yield from _stream_turn(config, state, user_message, lifetime=lifetime, **options)


def _stream_turn(
    config: LLMConfig,
    state: dict,
    user_message: str | None,
    *,
    lifetime,
    toolbox,
    system_blocks: list,
    page_context: str | None = None,
    reply_to: dict | None = None,
    max_turns: int = MAX_TURNS_PER_MESSAGE,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    remaining: Callable[[], float] | None = None,
    deadline_s: float | None = None,
    force_tool: str | None = None,
    purpose: str = "chat",
    recorder=None,
    authorize_dispatch: Callable[[], None] | None = None,
) -> Generator[dict, None, None]:
    """Run one user turn including internal tool-use iterations.

    ``force_tool`` names a tool the model must call on every step of this
    turn (the provider's ``tool_choice``); the alert evaluator uses it to end
    with a structured ``decide`` call instead of prose.

    ``page_context`` is where the user currently is in the portal (page title
    + path). It is appended to the model-visible copy of the user message —
    NOT to the stored transcript text — so the assistant can resolve "this
    report" / "this chart" references.

    ``remaining`` returns the seconds left on the turn's wall-clock deadline
    (``deadline_s`` is its total, for the error message). Every provider call
    gets it as its timeout, tools run off-thread with ``keepalive`` events
    yielded while they work, and no new tool iteration starts with less than
    :data:`MIN_REMAINING_S` left. Without it the turn is unbounded.

    ``authorize_dispatch`` refreshes the toolbox actor and checks current
    access and connection before history authorization and each adapter call.

    Mutates ``state`` (transcript + usage). Persisting it, recording spend and
    writing SSE frames are the view's job, same contract as the legacy portal.
    """
    from .turns import boundary
    from . import storage
    def checkpoint():
        boundary(toolbox)
        callback = getattr(toolbox, "checkpoint", None)
        if callback:
            callback()

    boundary(toolbox)
    if state.get('_private_run_continuing') and not getattr(toolbox, 'private_resume', False):
        yield {'type': 'error', 'code': 'continuation_unconfirmed',
               'message': 'The provider continuation cannot be safely repeated.'}
        return
    if state.get("_continuation_error"):
        yield {"type": "error", "code": "new_conversation",
               "message": "This conversation has unfinished provider tool calls. Start a new conversation."}
        return
    private = state.get("_provider") or {}
    session = getattr(toolbox, "session", None)
    runtime = config.workspace_runtime if purpose == "chat" and getattr(session, "purpose", None) == "workspace" else "trellum"
    identity = _connection_identity(config, runtime=runtime)
    if private and private.get("identity") != identity:
        # A new question on the same connection can carry forward the words
        # the user saw. Tool receipts and signed model state stay in their
        # originating run; they cannot authorize work in the other runtime.
        other = "trellum" if runtime == "opencode" else "opencode"
        settled = (state.get("_answer_review") or {}).get("status") in {"accepted", "limited"}
        pending = any(state.get(key) for key in ("_source_pending", "_source_continuing",
                                                  "_private_run_pending", "_private_run_continuing"))
        if (purpose == "chat" and getattr(session, "purpose", None) == "workspace" and user_message and settled
                and not pending and private.get("identity") == _connection_identity(config, runtime=other)):
            state["_workspace_visible_history_end"] = len(transcript_of(state))
            state.pop("_provider")
        else:
            yield {"type": "error", "code": "new_conversation",
                   "message": "This model cannot continue the private provider state. Start a new conversation."}
            return
    from django.conf import settings
    from . import answer_review, grounded_chat, source_reconciliation
    from .tools import AssistantToolbox
    review_required = purpose == "chat" and force_tool is None and isinstance(toolbox, AssistantToolbox)
    if user_message is not None:
        entry = {"role": "user", "content": user_message, "ts": time.time()}
        if page_context:
            entry["page"] = page_context
        if reply_to:
            entry["reply_to"] = reply_to
        transcript_of(state).append(entry)
        if review_required:
            answer_review.start(state)
            if config.org_id and str(config.org_id) in settings.TRELLUM_GROUNDED_CHAT_ORGS:
                state["_answer_review"]["grounded_chat"] = True
    if review_required and "_answer_review" not in state:
        # Old pending reads have no approval to carry forward.
        answer_review.start(state)
    from . import clarification
    clarify_first = review_required and clarification.requested(state)
    grounded = review_required and state["_answer_review"].get("grounded_chat") is True
    if review_required:
        toolbox.grounded_chat_enabled = grounded
        from .source_tools import route_attached_source, routed_schemas
        route_attached_source(toolbox, state["_answer_review"])
    source_workspace = grounded and getattr(toolbox, "workspace_source_first", False)
    narrative, mixed, interpret = grounded_chat.response_requirements(
        state, getattr(toolbox, "discovered_source_names", ())
    ) if grounded and hasattr(toolbox, "workspace_source_first") else (False, False, False)
    source_table = not (narrative or mixed)
    available_tools = toolbox.schemas
    schemas = available_tools
    if review_required:
        schemas = [*routed_schemas(available_tools, state["_answer_review"]), answer_review.SCHEMA]
    checkpoint()
    clock = _Clock(remaining, deadline_s)
    from .transport import TransportError, normalize_error, event_size
    from .source_tools import DEFERRED_RESULT, check_history
    try:
        if runtime == "opencode":
            from .opencode_runtime import OpenCodeTurn
            ready, reason = opencode_ready(config)
            if not ready:
                raise TransportError("unsupported", reason)
            adapter = lifetime.enter_context(OpenCodeTurn())
        elif runtime == "trellum":
            adapter = _adapter(config.provider)
        else:
            raise TransportError("unsupported", "The selected workspace Chat runtime is unavailable.")
        if grounded and recorder is not None:
            adapter = recorder.trace_provider(adapter)
    except TransportError as error:
        yield _provider_error(error)
        return
    transcript = transcript_of(state)
    for turn in range(max_turns):
        boundary(toolbox)
        if session is not None:
            check_history(session, actor=toolbox.actor, studio=toolbox.studio)
        from .private_results import build_confirmation
        if review_required and not clarify_first and turn == 0:
            confirmation = build_confirmation(toolbox)
            if confirmation:
                answer_review.recheck(toolbox)
                yield answer_review.deliver(state, confirmation)
                yield answer_review.done_event(state)
                return
        if config.budgeted and config.org_id and getattr(toolbox, "actor", None) is not None:
            from . import budget
            allowed, reason = budget.precheck(config.org_id, toolbox.actor, runtime=runtime)
            if not allowed:
                yield {"type": "error", "code": "budget", "message": reason}
                return
        if clock.remaining() <= 0 or (turn and clock.remaining() < MIN_REMAINING_S):
            yield clock.expired_event()
            return
        if review_required and state["_answer_review"].get("status") in {"accepted", "limited"}:
            start_idx = state["_answer_review"].get("start", 0) or 0
            has_reply = any(
                entry.get("role") == "assistant" and not entry.get("_internal") and any(
                    isinstance(block, dict) and block.get("type") == "text" and (block.get("text") or "").strip()
                    for block in (entry.get("content") if isinstance(entry.get("content"), list)
                                  else [{"type": "text", "text": str(entry.get("content") or "")}])
                )
                for entry in transcript[start_idx:]
            )
            if has_reply:
                yield {"type": "done", "stop_reason": "stop"}
                return
            state["_answer_review"].pop("status", None)
        resumed_source = state.pop("_present_resumed_source", None)
        resumed_lookup = state.pop("_observed_resumed_source", None)
        from . import source_observation, source_presentation
        if clarify_first and state["_answer_review"].get("attempts", 0) >= 2:
            question = clarification.fallback_question(state)
            text, _ = answer_review.submit(question, state, toolbox)
            if text is not None and state["_answer_review"]["status"] == "accepted":
                yield answer_review.deliver(state, text)
                yield answer_review.done_event(state)
                return
        if review_required and not clarify_first and resumed_lookup:
            observed = source_observation.resumed_candidate(toolbox, state, resumed_lookup)
            if observed:
                text, feedback = answer_review.submit({"mode": source_observation.MODE}, state, toolbox)
                if text is not None:
                    boundary(toolbox)
                    answer_review.recheck(toolbox, [observed[0]])
                    if clock.remaining() <= 0:
                        yield clock.expired_event()
                        return
                    yield answer_review.deliver(state, text)
                    yield answer_review.done_event(state)
                    return
                transcript.append({"role": "user", "content": feedback, "_internal": True})
        source_turn = source_workspace or (grounded and bool(state["_answer_review"].get("routed_source_id")))
        direct_answer = not source_turn or source_table
        # A requested final read can be part of a larger investigation. Only
        # submit a direct table when the complete turn is eligible for one.
        if grounded and not clarify_first and source_table and resumed_source and source_presentation.available(state):
            selection = {"mode": "table", "tool_result_id": resumed_source}
            direct_text, feedback = answer_review.submit(selection, state, toolbox)
            if direct_text is not None:
                boundary(toolbox)
                if state["_answer_review"]["status"] == "accepted":
                    answer_review.recheck(toolbox, [answer_review.reference(source_presentation.current_entry(state))])
                yield answer_review.deliver(state, direct_text)
                yield answer_review.done_event(state)
                return
            transcript.append({"role": "user", "content": feedback, "_internal": True})
        from .private_results import evidence as private_evidence
        turn_system = system_blocks
        can_present = grounded and not clarify_first and (
            (direct_answer and answer_review.current_report_table(state) is not None)
            or (source_table and source_presentation.available(state))
        )
        reads = answer_review.question_reads(state) if grounded else []
        can_bind_compact = direct_answer and bool(reads and reads[-1]["name"] in grounded_chat.QUERIES)
        repairing_table = grounded and bool(state["_answer_review"].get("table_rejections"))
        if repairing_table:
            can_analyze = not reads and any(answer_review.reference(entry) for entry in transcript[-200:])
            repair = grounded_chat.repair_schema(can_present=can_present, can_bind_compact=can_bind_compact,
                                                 can_analyze=can_analyze)
            schemas = [repair]
            if can_analyze:
                turn_system = [*system_blocks, answer_review.prompt(state)]
        elif review_required:
            extra_evidence = private_evidence(toolbox)
            has_evidence = grounded and (bool(extra_evidence) or any(
                e.get("role") == "tool" and isinstance(e.get("provenance"), dict)
                and e["provenance"].get("status") == "answered"
                for e in transcript[-200:]
            ))
            if grounded:
                schemas = grounded_chat.schemas(routed_schemas(available_tools, state["_answer_review"]),
                                                has_evidence=has_evidence, can_present=can_present,
                                                can_bind_compact=can_bind_compact,
                                                reconcile=source_workspace and not narrative and source_reconciliation.pair(state) is not None,
                                                direct_answer=direct_answer, source_table=source_table,
                                                explicit_report=getattr(toolbox, "workspace_source_first", None) is False,
                                                source_first=source_turn)
            if grounded and not has_evidence:
                turn_system = [*system_blocks, {"type": "text", "text": grounded_chat.INSTRUCTION}]
            else:
                turn_system = [*system_blocks, answer_review.prompt(state, extra_evidence)]
                if grounded:
                    turn_system.append({"type": "text", "text": grounded_chat.EXISTING_RESULT if can_present else grounded_chat.INSTRUCTION})
        if source_turn and not repairing_table:
            if source_workspace:
                turn_system = [*turn_system, {"type": "text", "text": source_reconciliation.INSTRUCTION}]
            if narrative:
                turn_system = [*turn_system, {"type": "text", "text": grounded_chat.NARRATIVE}]
            if mixed:
                turn_system.append({"type": "text", "text": grounded_chat.BOTH_SOURCES})
            if interpret:
                turn_system.append({"type": "text", "text": grounded_chat.INTERPRETATION})
        can_observe = (review_required and not clarify_first and not repairing_table
                       and source_observation.candidate(toolbox, state) is not None)
        if can_observe:
            schemas = [source_observation.offer(tool) if tool["name"] == answer_review.NAME else tool
                       for tool in schemas]
            turn_system = [*turn_system, {"type": "text", "text": source_observation.INSTRUCTION}]
        messages = _with_page_context(transcript)
        for index, metadata in (state.get("_provider", {}).get("messages", {})).items():
            if int(index) < len(messages):
                messages[int(index)]["_provider"] = metadata
        if clarify_first:
            schemas = [clarification.schema()]
            turn_system = [*system_blocks, {"type": "text", "text": clarification.INSTRUCTION}]
            start = state["_answer_review"]["start"]
            # The clarification needs the user's prompt, not prior cells,
            # reply-to data, or model-private historical response frames.
            messages = [{"role": "user", "content": transcript[start]["content"]}, *messages[start + 1:]]
        elif split := state.get("_workspace_visible_history_end"):
            messages = _visible_model_history(transcript[:split]) + messages[split:]
        storage.serialized({'messages': messages, 'system': turn_system, 'tools': schemas}, maximum=storage.INPUT_BYTES)
        if getattr(session, 'pk', None):
            storage.reserve(session, key='provider:' + str(session._turn_token) + ':' + str(turn),
                binding=[identity, turn], ordinary=storage.FRAME_BYTES + 131072)
        response, delay = None, RETRY_BASE_DELAY
        for attempt in range(RETRY_MAX_ATTEMPTS):
            boundary(toolbox)
            if authorize_dispatch is not None:
                authorize_dispatch()
            if session is not None:
                check_history(session, actor=toolbox.actor, studio=toolbox.studio)
            if session is not None or authorize_dispatch is not None:
                boundary(toolbox)
            if clock.remaining() <= 0:
                yield clock.expired_event()
                return
            emitted = False
            received_progress = False
            heartbeat = time.monotonic()
            streamed_bytes = 0
            try:
                timeout = None if math.isinf(clock.remaining()) else max(clock.remaining(), 0.001)
                for event in adapter(config, messages, turn_system, schemas,
                                     max_tokens=_effective_max_tokens(config.model, max_tokens),
                                     force_tool=force_tool,
                                     timeout=timeout, purpose=purpose):
                    if event.get("type") == "response":
                        boundary(toolbox)
                    if clock.remaining() <= 0:
                        add_usage(state, None, None)
                        _invalidate_metering(config, runtime=runtime)
                        yield clock.expired_event()
                        return
                    if event.get("type") in ("text_delta", "keepalive", "response"):
                        received_progress = True
                    if event.get("type") == "text_delta":
                        if not isinstance(event.get("text"), str):
                            raise TransportError("protocol", "The provider returned invalid text.")
                        streamed_bytes += event_size(event['text'], storage.FRAME_BYTES - streamed_bytes)
                        if streamed_bytes > storage.FRAME_BYTES:
                            raise TransportError("protocol", "The provider response exceeds its byte limit.")
                        if event["text"]:
                            heartbeat = time.monotonic()
                            if not review_required:
                                emitted = True
                                yield event
                    elif event.get("type") == "response":
                        if response is not None:
                            raise TransportError("protocol", "The provider returned multiple final responses.")
                        try:
                            storage.serialized(event, maximum=storage.FRAME_BYTES)
                            response = event
                        except storage.StorageError:
                            # Preserve metering from a completed rejected response;
                            # none of its untrusted arguments or native data persist.
                            response = {'type': 'response', 'blocks': [], 'stop_reason': 'error',
                                'usage': event.get('usage'),
                                'failure': 'The provider response exceeds its byte or structural limit.'}
                    elif event.get("type") == "keepalive":
                        if time.monotonic() - heartbeat >= TOOL_WAIT_SLICE_S:
                            heartbeat = time.monotonic()
                            yield {"type": "keepalive"}
                        continue
                if response is None:
                    raise TransportError("protocol", "The stream ended before a final response.")
                break
            except Exception as error:
                from django.core.exceptions import PermissionDenied
                if isinstance(error, PermissionDenied):
                    raise
                safe = normalize_error(error)
                if (runtime == "opencode" or received_progress or safe.kind in ("connection", "protocol")
                        or (safe.kind == "server" and getattr(toolbox, "durable_source_resume", False))):
                    add_usage(state, None, None)
                    _invalidate_metering(config, runtime=runtime)
                    yield (clock.expired_event() if clock.remaining() <= 0 else
                           _cut_off() if emitted else _provider_error(safe, config.base_url, exc_name=type(error).__name__))
                    return
                if safe.kind not in ("rate_limit", "server") or attempt == RETRY_MAX_ATTEMPTS - 1:
                    yield _call_failed(clock, safe, config.base_url, exc_name=type(error).__name__)
                    return
                if clock.remaining() <= delay:
                    yield clock.expired_event()
                    return
                yield {"type": "rate_limit", "attempt": attempt + 1, "delay_s": delay}
                time.sleep(delay)
                delay = min(delay * 2, RETRY_MAX_DELAY)
                response = None
        boundary(toolbox)
        # A provider call ID is only unique inside its response. Persist a
        # server response nonce as well, including for gateways lacking IDs.
        native_response = response.get("response_id")
        if native_response is not None and (type(native_response) is not str or len(native_response) > 512):
            yield _provider_error(TransportError("protocol", "The provider response identity exceeds its bounds."))
            return
        response_identity = hashlib.sha256(json.dumps([
            identity, str(uuid.uuid4()), native_response
        ], sort_keys=True).encode()).hexdigest()
        usage = _valid_usage(response.get("usage"))
        cost = _normalized_cost(config, usage)
        if usage is None:
            _invalidate_metering(config, runtime=runtime)
        add_usage(state, usage, cost)
        validation_error = None
        try:
            validation_schemas = [dict(schema, input_schema={"type": "object"})
                                  if review_required and schema["name"] == answer_review.NAME else schema
                                  for schema in schemas]
            validation_response = response
            if grounded:
                validation_response = grounded_chat.validation_response(response, schemas)
                validation_schemas = [grounded_chat.validation_schema(s) for s in validation_schemas]
            _validate_response(validation_response, validation_schemas, force_tool)
        except TransportError as error:
            validation_error = error
        if validation_error is None:
            state.pop('_private_run_continuing', None)
            blocks = [_block_to_dict(b) for b in response["blocks"]]
            if review_required:
                # Draft prose and unapproved submission arguments never enter
                # outward history. Native signed blocks stay provider-private.
                blocks = [dict(b, input={}) if b.get("name") == answer_review.NAME else b
                          for b in blocks if b["type"] == "tool_use"]
            if response.get('provider_data') and (config.openai_api == 'responses' or runtime == "opencode"):
                import copy
                projected = copy.deepcopy(state.get('_provider') or {'identity': identity, 'messages': {}})
                projected['messages'][str(len(transcript))] = response['provider_data']
                if len(json.dumps(projected, ensure_ascii=True).encode()) > 524288:
                    state['_continuation_error'] = True
                    yield {'type': 'error', 'code': 'new_conversation',
                           'message': 'Private provider context reached its limit. Start a new conversation.'}
                    return
            retain_native = bool((response.get("provider_data") or {}).get("responses_items"))
            if blocks or retain_native:
                transcript.append({"role": "assistant", "content": blocks,
                                   **({"_internal": True} if not blocks or review_required and all(b.get("name") == answer_review.NAME for b in blocks) else {}),
                                   "ts": time.time(), "stop_reason": response["stop_reason"],
                                   "_response_identity": response_identity,
                                   "_generation": str(getattr(getattr(toolbox, "session", None), "_turn_token", ""))})
            if any(block["type"] == "tool_use" for block in response["blocks"]):
                state["_continuation_error"] = True
            if blocks and any(b.get('name') == 'run_private_source' for b in blocks):
                state.setdefault('_provider', {'identity': identity, 'messages': {}})
            if response.get("provider_data") and (blocks or retain_native):
                private = state.setdefault("_provider", {"identity": identity, "messages": {}})
                private["messages"][str(len(transcript) - 1)] = response["provider_data"]
        checkpoint()
        yield {"type": "usage", "model": config.model,
               "input_tokens": (usage or {}).get("input_tokens", 0),
               "output_tokens": (usage or {}).get("output_tokens", 0),
               "cache_read": (usage or {}).get("cache_read_input_tokens", 0),
               "cache_write": (usage or {}).get("cache_creation_input_tokens", 0),
               "cost_delta_usd": cost, "session_cost_usd": state["usage"]["cost_usd"]}
        if validation_error is not None:
            if repairing_table and (usage is not None or not config.budgeted):
                text, _ = answer_review.reject(state, "The table repair did not use an available answer tool.",
                                               session_id=getattr(session, "pk", None), mode="table")
                answer_review.recheck(toolbox)
                if clock.remaining() <= 0:
                    yield clock.expired_event()
                    return
                yield answer_review.deliver(state, text)
                yield answer_review.done_event(state)
                return
            if (review_required and getattr(toolbox, "workspace_source_first", False)
                    and validation_error.kind == "tool_arguments"
                    and (usage is not None or not config.budgeted) and _one_incomplete_read(response)):
                review = state["_answer_review"]
                repairs = review.get("read_argument_repairs", 0)
                if repairs < 2:
                    # The whole response failed validation before dispatch. Only
                    # declared schema fields enter this feedback, never supplied arguments.
                    detail = str(validation_error)[:512]
                    review["read_argument_repairs"] = repairs + 1
                    logger.warning("Incomplete read arguments session=%s correction=%s: %s",
                                   getattr(session, "pk", None), repairs + 1, detail)
                    transcript.append({"role": "user", "_internal": True, "content":
                        f"The read did not run. {detail} Call one tool with all required fields. "
                        "If you need a source ID, use list_data_sources."})
                    checkpoint()
                    continue
            yield _provider_error(validation_error, config.base_url)
            return
        tools = [block for block in response["blocks"] if block["type"] == "tool_use"]
        if not tools and not review_required:
            yield {"type": "done", "stop_reason": response["stop_reason"]}
            return
        if usage is None and config.budgeted:
            yield {"type": "error", "code": "metering",
                   "message": "The provider omitted usage. Test the connection before another budgeted request."}
            return
        if review_required and not tools:
            draft_blocks = response["blocks"]
            draft_question = any(
                block["type"] == "text" and any(mark in block["text"] for mark in ("?", "？"))
                for block in draft_blocks
            )
            terminal_prose = (
                response["stop_reason"] in {"stop", "end_turn"} and not draft_question and bool(draft_blocks)
                and all(block["type"] == "text" and block["text"].strip() for block in draft_blocks)
            )
            scalar = answer_review.current_report_table(state, scalar_only=True) if can_present and not repairing_table else None
            previous = state["_answer_review"].pop("prose_result", None)
            confirmation = None if clarify_first else build_confirmation(toolbox, terminal=True)
            if confirmation:
                text, feedback = confirmation, None
            elif clarify_first and (draft := clarification.question_draft(response["blocks"])):
                text, feedback = answer_review.submit(draft, state, toolbox)
            elif can_observe and terminal_prose:
                text, feedback = answer_review.submit({"mode": source_observation.MODE}, state, toolbox)
            elif scalar and previous == scalar["tool_result_id"]:
                # Prose cannot be replayed as a grounded answer. For one observed
                # aggregate render the cell, with its executed scope, instead.
                text, feedback = answer_review.submit({"mode": "table"}, state, toolbox)
            else:
                if scalar:
                    state["_answer_review"]["prose_result"] = scalar["tool_result_id"]
                text, feedback = answer_review.reject(
                    state, clarification.INSTRUCTION if clarify_first else
                    source_observation.INSTRUCTION if can_observe and not draft_question else
                    grounded_chat.EXISTING_RESULT if can_present else
                    "The prose draft needs review. Call submit_answer. Use clarification to ask for a missing detail or limitation "
                    "to explain why the available access or evidence is insufficient. Use analysis for data claims.",
                    session_id=getattr(session, "pk", None), mode="prose_draft",
                )
            if text:
                answer_review.recheck(toolbox)
                if clock.remaining() <= 0:
                    yield clock.expired_event()
                    return
                yield answer_review.deliver(state, text)
                yield answer_review.done_event(state)
                return
            transcript.append({"role": "user", "content": feedback, "_internal": True})
            continue
        if review_required:
            state["_answer_review"].pop("prose_result", None)
        for tool_index, block in enumerate(tools):
            name, args = block["name"], block["input"]
            if review_required and name == answer_review.NAME:
                if len(tools) != 1:
                    text, feedback = answer_review.reject(
                        state, "Submit the assessment alone, after tool results are available.",
                        session_id=getattr(session, "pk", None), mode="batched",
                    )
                elif clarify_first:
                    question = clarification.arguments(args)
                    if question is None:
                        text, feedback = answer_review.reject(state, clarification.INSTRUCTION, mode="clarification")
                    else:
                        text, feedback = answer_review.submit(question, state, toolbox)
                elif args.get("mode") == source_observation.MODE and not can_observe:
                    text, feedback = answer_review.reject(
                        state, "Observed mode requires one eligible current dated Vertica result.",
                        mode="unavailable",
                    )
                elif (source_turn or (not source_table and source_presentation.current_entry(state))) and (
                    issue := grounded_chat.submission_issue(state, args.get("mode"), narrative, mixed, interpret)
                ):
                    text, feedback = answer_review.reject(state, issue, mode="source_scope")
                elif args.get("mode") == "table" and not grounded:
                    text, feedback = answer_review.reject(state, "Use an available answer mode.", mode="unavailable")
                elif repairing_table and args.get("mode") not in repair["input_schema"]["properties"]["mode"]["enum"]:
                    text, feedback = answer_review.reject(state, "Use a mode offered in the answer repair schema.",
                                                          session_id=getattr(session, "pk", None), mode="table")
                else:
                    text, feedback = answer_review.submit(args, state, toolbox)
                    if state["_answer_review"].get("status") != "accepted" and args.get("mode") in (None, "action", "table"):
                        confirmation = build_confirmation(toolbox, terminal=True)
                        if confirmation:
                            text, feedback = confirmation, None
                if (can_observe and len(tools) == 1
                        and response["stop_reason"] in {"stop", "end_turn", "tool_use", "tool_calls"}
                        and args.get("mode") not in ("clarification", "limitation", "action", "reconcile", "help", "greeting")
                        and state["_answer_review"].get("status") in {"correction_required", "limited"}):
                    # The model can also misspell or omit mode on a final answer.
                    # The independently eligible receipt supplies every fact.
                    observed_text, _ = answer_review.submit({"mode": source_observation.MODE}, state, toolbox)
                    if state["_answer_review"].get("status") == "accepted":
                        text, feedback = observed_text, None
                if feedback and can_observe and args.get("mode") != source_observation.MODE:
                    feedback += " " + source_observation.INSTRUCTION
                transcript.append({"role": "tool", "tool_use_id": block["id"], "name": name,
                                   "input": {}, "result": feedback or "Submission handled by server.", "_internal": True})
                if tool_index == len(tools) - 1:
                    state.pop("_continuation_error", None)
                if text:
                    # Complete any other calls in this batch without executing
                    # writes or leaving unmatched provider tool-use blocks.
                    for deferred in tools[tool_index + 1:]:
                        transcript.append({"role": "tool", "tool_use_id": deferred["id"],
                                           "name": deferred["name"], "input": {},
                                           "result": "Not executed: answer review limit reached.", "is_error": True})
                    state.pop("_continuation_error", None)
                    answer_review.recheck(toolbox)
                    if clock.remaining() <= 0:
                        yield clock.expired_event()
                        return
                    yield answer_review.deliver(state, text)
                    yield answer_review.done_event(state)
                    return
                continue
            boundary(toolbox)
            toolbox.response_identity, toolbox.call_identity = response_identity, block["id"]
            toolbox.source_call_id = hashlib.sha256(json.dumps([
                str(getattr(getattr(toolbox, "session", None), "_turn_token", "")),
                response_identity, block["id"]
            ]).encode()).hexdigest()
            presentation = {} if grounded and source_table and name == "compare_source_periods" else None
            if grounded and (name in grounded_chat.QUERIES or name == "query_source") and "present" in args:
                args = dict(args)
                presentation = args.pop("present")
                if name == "query_source":
                    presentation = {} if source_table and (presentation is True or presentation == {}) else None
                elif presentation is False:
                    presentation = None
            yield {"type": "tool_use", "id": block["id"], "name": name, "input": args}
            storage.tool_admission(toolbox, name, args)
            result = yield from _run_tool(toolbox, name, args, clock)
            boundary(toolbox)
            if result is None:
                yield clock.expired_event()
                return
            if state.get('_private_run_pending'):
                # Admission already saved the acknowledgement and every deferred
                # batch result atomically. Do not append a duplicate tool result.
                yield {'type': 'private_run_wait', **state['_private_run_pending']}
                return
            is_error = result.startswith("Error")
            framed = toolbox.frame(name, args, result)
            provenance = getattr(toolbox, "provenance", None)
            proposal = getattr(toolbox, "proposal", None)
            source_access_card = getattr(toolbox, "source_access_card", None)
            private_draft = getattr(toolbox, "private_draft", None)
            entry = {"role": "tool", "tool_use_id": block["id"], "name": name,
                     "input": args, "result": framed, "is_error": is_error,
                     "provenance": provenance, "ts": time.time()}
            if proposal:
                entry["proposal"] = proposal
            if source_access_card:
                entry["source_access_card"] = source_access_card
            if private_draft:
                entry["private_draft"] = private_draft
            try:
                storage.serialized(entry, maximum=storage.FRAME_BYTES)
            except storage.StorageError:
                # Only read-only producers may use this typed size error. Every
                # mutating producer has a bounded durable outcome contract.
                result = 'Error: Tool result exceeds the chat frame limit.'
                is_error, provenance, proposal, source_access_card = True, None, None, None
                entry.update(result=result, is_error=True, provenance=None)
                entry.pop('proposal', None)
                entry.pop('source_access_card', None)
                entry.pop('private_draft', None)
                storage.serialized(entry, maximum=storage.FRAME_BYTES)
            transcript.append(entry)
            if tool_index == len(tools) - 1:
                state.pop("_continuation_error", None)
            if getattr(toolbox, "source_pending", None):
                # The database worker owns execution. Finish the provider's
                # batch explicitly before pausing, so replay has no dangling
                # tool calls, even when the model requested parallel tools.
                for deferred in tools[tool_index + 1:]:
                    transcript.append({
                        "role": "tool", "tool_use_id": deferred["id"],
                        "name": deferred["name"],
                        "input": {},
                        **({"_internal": True} if review_required and deferred["name"] == answer_review.NAME else {}),
                        "result": DEFERRED_RESULT,
                        "is_error": False, "ts": time.time(),
                    })
                state.pop("_continuation_error", None)
                from apps.assistant.source_tools import status_url
                state["_source_pending"] = {
                    "id": toolbox.source_pending, "tool_use_id": block["id"],
                    **({"present": True} if direct_answer and name in {"query_source", "compare_source_periods"} and presentation == {} and len(tools) == 1 else {}),
                    "status_url": status_url(toolbox.studio, toolbox.session, toolbox.source_pending),
                }
                if getattr(session, "purpose", None) == "workspace":
                    state["_source_provider_identity"] = identity
            direct_text = None
            if direct_answer and presentation is not None and len(tools) == 1 and not is_error and provenance:
                # The intent comes from the query request, independently of executor metadata.
                selection = dict(presentation) if isinstance(presentation, dict) else {}
                selection.update(mode="table", tool_result_id=block["id"])
                if name in {"query_source", "compare_source_periods"} and presentation == {}:
                    state["_answer_review"]["present_source"] = {"call": block["id"], "job": provenance.get("query_id")}
                if name in grounded_chat.QUERIES:
                    if presentation is True:
                        selection["columns"] = provenance.get("columns")
                    selection["context"] = answer_review.query_context(name, args)
                if name in grounded_chat.QUERIES or source_presentation.available(state):
                    direct_text, feedback = answer_review.submit(selection, state, toolbox)
                    if feedback:
                        transcript.append({"role": "user", "content": feedback, "_internal": True})
            checkpoint()
            yield {"type": "tool_result", "id": block["id"], "name": name,
                   "excerpt": _excerpt(result, 400), "is_error": is_error, "provenance": provenance}
            if direct_text is not None:
                boundary(toolbox)
                refs = [answer_review.reference(entry)] if state["_answer_review"]["status"] == "accepted" else ()
                answer_review.recheck(toolbox, refs)
                if clock.remaining() <= 0:
                    yield clock.expired_event()
                    return
                yield answer_review.deliver(state, direct_text)
                yield answer_review.done_event(state)
                return
            if proposal:
                yield {"type": "proposal", **proposal}
            if source_access_card:
                yield {"type": "source_access_card", **source_access_card}
                if review_required and tool_index == len(tools) - 1:
                    from .source_tools import restricted_lookup_reply

                    limitation = restricted_lookup_reply(state, entry, result)
                    if limitation:
                        boundary(toolbox)
                        if clock.remaining() <= 0:
                            yield clock.expired_event()
                            return
                        reviewed, _ = answer_review.submit({"mode": "limitation", "text": limitation}, state, toolbox)
                        if reviewed:
                            answer_review.recheck(toolbox)
                            yield answer_review.deliver(state, reviewed)
                            yield answer_review.done_event(state)
                            return
            if getattr(toolbox, "source_pending", None):
                yield {"type": "source_wait", **state["_source_pending"]}
                return
    yield _turn_limit(max_turns)


def complete_once(config, *, system, user, max_tokens=DEFAULT_MAX_TOKENS,
                  response_format=None, model=None, timeout=90, purpose="report"):
    """One completion, using saved credentials, with no tools or session state.

    SDK timeouts and the retry deadline bound requests; the broker additionally
    owns process isolation to terminate providers that ignore network timeouts.
    """
    from trellum.ai import CompletionResult, ReportAIError, validate_request
    from .transport import TransportError, complete_request, normalize_error

    validate_request(system=system, user=user, max_tokens=max_tokens,
                     response_format=response_format, model=model, timeout=timeout)
    if config is None:
        raise ReportAIError("disabled", "AI is disabled for this organization.")
    config = config.with_model(model)
    deadline = time.monotonic() + timeout
    try:
        _validate_credentials(config)
        if config.provider not in SUPPORTED_PROVIDERS or not config.model:
            raise ReportAIError("invalid_request", "Select a supported provider and model in AI settings.")
        if config.budgeted and config.price() is None:
            raise ReportAIError("budget", "Set model input and output prices in AI settings to enforce budgets.")
        from .provider_registry import workload_allowed
        if config.auth_mode == "workload" and not workload_allowed(config.provider, config.org_id):
            raise ReportAIError("provider", "Workload identity is not authorized for this organization.")
        for attempt in range(RETRY_MAX_ATTEMPTS):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ReportAIError("timeout", "The AI request timed out.")
            try:
                response = complete_request(config, system=system, user=user,
                    max_tokens=max_tokens, response_format=response_format,
                    timeout=remaining, purpose=purpose)
                break
            except Exception as error:
                safe = normalize_error(error)
                if isinstance(error, TransportError) and safe.kind == "protocol":
                    # The provider completed a request whose content is invalid.
                    # Keep any returned usage and book it before rejecting the answer.
                    response = {"usage": safe.usage}
                    break
                if safe.kind not in ("rate_limit", "server") or attempt == RETRY_MAX_ATTEMPTS - 1:
                    raise
                delay = min(RETRY_BASE_DELAY * 2 ** attempt, RETRY_MAX_DELAY)
                if deadline - time.monotonic() <= delay:
                    raise ReportAIError("timeout", "The AI request timed out.") from None
                time.sleep(delay)
        usage = _valid_usage(response.get("usage"))
        cost = _normalized_cost(config, usage)
        if config.budgeted and (usage is None or cost is None):
            raise ReportAIError("provider", "The provider omitted usage required to enforce the organization budget.")
        text, finish = response.get("text"), response.get("finish_reason")
        invalid = not isinstance(text, str) or not isinstance(finish, str)
        if not invalid and response_format == "json":
            try:
                json.loads(text, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
            except (ValueError, TypeError, RecursionError):
                invalid = True
        if invalid:
            error = ReportAIError("invalid_response", "The provider returned an invalid completion.")
            error.usage, error.cost_usd = usage, cost
            raise error
        return CompletionResult(text=text, finish_reason=finish, model=config.model,
                                usage=usage, cost_usd=cost)
    except ReportAIError:
        raise
    except Exception as error:
        safe = normalize_error(error)
        logger.warning("assistant: report completion failed (%s)", safe.kind)
        code = "timeout" if isinstance(error, TimeoutError) or "Timeout" in type(error).__name__ else "provider"
        raise ReportAIError(code, error_detail(safe, config.base_url)) from None


def _adapter(provider):
    from .transport import stream_openai, stream_anthropic, TransportError
    if provider == "anthropic":
        return stream_anthropic
    if provider in ("openai", "litellm", "openrouter", "deepseek", "azure", "custom"):
        return stream_openai
    if provider in ("bedrock", "vertex"):
        from .cloud import stream_bedrock, stream_vertex
        return stream_bedrock if provider == "bedrock" else stream_vertex
    raise TransportError("unsupported", "Unsupported LLM provider.")


def _one_incomplete_read(response):
    from .tools import TOOL_SCHEMAS

    if response.get("stop_reason") not in ("stop", "end_turn", "tool_use", "tool_calls"):
        return False
    blocks = response.get("blocks", [])
    if any(not isinstance(block, dict) or block.get("type") not in ("text", "tool_use") for block in blocks):
        return False
    names = [block.get("name") for block in blocks if block["type"] == "tool_use"]
    return len(names) == 1 and any(tool["name"] == names[0] and not tool["mutates"] for tool in TOOL_SCHEMAS)


def _validate_response(response, schemas, force_tool=None):
    from .transport import TransportError
    if response.get("failure"):
        raise TransportError("protocol", response["failure"])
    from .storage import serialized, FRAME_BYTES
    serialized(response, maximum=FRAME_BYTES)
    blocks = response.get("blocks")
    if not isinstance(blocks, list) or not isinstance(response.get("stop_reason"), str):
        raise TransportError("protocol", "The provider returned an invalid final response.")
    known = {schema["name"]: schema["input_schema"] for schema in schemas}
    ids, names = set(), []
    if len(blocks) > 128:
        raise TransportError("protocol", "The provider returned too many blocks.")
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") not in ("text", "tool_use"):
            raise TransportError("protocol", "The provider returned an unsupported response block.")
        if block["type"] == "text":
            if not isinstance(block.get("text"), str):
                raise TransportError("protocol", "The provider returned invalid text.")
            continue
        tool_id, name, args = block.get("id"), block.get("name"), block.get("input")
        if not isinstance(tool_id, str) or not tool_id or tool_id in ids or len(tool_id) > 200 or not isinstance(name, str) or len(name) > 64 or name not in known or not isinstance(args, dict):
            raise TransportError("protocol", "The model returned an invalid tool call.")
        _validate_arguments(args, known[name], path=name)
        # A query has two mutually exclusive input shapes. Checking required
        # properties alone permits a source ID with no read to perform.
        if name == "query_source" and (
                ("sql" in args) == ("day_lookup" in args)
                or "sql" in args and not args["sql"].strip()):
            raise TransportError(
                "tool_arguments",
                "query_source needs source_id and exactly one of nonempty sql or day_lookup. "
                "For a suggested_query_source, copy its complete day_lookup object alongside source_id.",
            )
        ids.add(tool_id)
        names.append(name)
    if "compare_source_periods" in names and len(names) != 1:
        raise TransportError("protocol", "Call compare_source_periods alone to deliver the comparison.")
    if force_tool and force_tool not in names:
        raise TransportError("unsupported", "The model did not call the required tool.")


def _valid_usage(usage):
    if usage is None or not isinstance(usage, dict) or any(
        not isinstance(usage.get(key), int) or isinstance(usage.get(key), bool) or usage[key] < 0
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    ):
        return None
    return usage


def _validate_arguments(value, schema, *, path=""):
    """Validate the JSON-schema subset used by our static tool definitions."""
    from .transport import TransportError
    kind = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "boolean": bool,
             "integer": int, "number": (int, float), "null": type(None)}
    valid = kind is None or isinstance(value, types[kind])
    if kind in ("integer", "number") and isinstance(value, bool):
        valid = False
    if "enum" in schema and value not in schema["enum"]:
        valid = False
    if kind == "number" and isinstance(value, float) and not math.isfinite(value):
        valid = False
    if not valid:
        raise TransportError("protocol", "The model returned tool arguments that do not match the tool schema.")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        missing = [key for key in schema.get("required", []) if key not in value]
        if missing:
            prefix = path + "." if path else ""
            fields = ", ".join(prefix + key for key in missing)
            raise TransportError("tool_arguments", "The model omitted required fields: " + fields + ".")
        for key, item in value.items():
            if key in properties:
                _validate_arguments(item, properties[key], path=f"{path}.{key}" if path else key)
            elif schema.get("additionalProperties") is False:
                raise TransportError("protocol", "The model returned unexpected tool arguments.")
            elif isinstance(schema.get("additionalProperties"), dict):
                _validate_arguments(item, schema["additionalProperties"], path=f"{path}.*")
    elif isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            _validate_arguments(item, schema["items"], path=f"{path}[{index}]")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if ("minimum" in schema and value < schema["minimum"]) or ("maximum" in schema and value > schema["maximum"]):
            raise TransportError("protocol", "The model returned out-of-range tool arguments.")


def _normalized_cost(config, usage):
    rates = config.price()
    if usage is None or rates is None:
        return None
    cache_rate = rates.get("cached_in", rates.get("cache_read", rates["in"])) if config.provider != "anthropic" else rates["cache_read"]
    return round((usage["input_tokens"] * rates["in"] + usage["output_tokens"] * rates["out"]
                  + usage["cache_read_input_tokens"] * cache_rate
                  + usage["cache_creation_input_tokens"] * rates.get("cache_write", rates["in"])) / 1_000_000, 6)


def _invalidate_metering(config, *, runtime="trellum"):
    if config.config_id is None:
        return
    from apps.orgs.models import OrgAssistantConfig
    from django.db import transaction
    with transaction.atomic():
        cfg = OrgAssistantConfig.objects.select_for_update().filter(
            pk=config.config_id, org_id=config.org_id, config_revision=config.config_revision).first()
        if cfg is None:
            return
        checked = cfg.connection_check or {}
        checks = dict(checked.get("checks", {})) if checked.get("revision") == config.config_revision else {}
        if runtime == "opencode":
            saved = checks.get("opencode_chat") or {}
            if saved.get("qualification") != _connection_identity(config, runtime=runtime):
                return
            checks["opencode_chat"] = dict(saved, metered=False)
        else:
            checks["usage"] = {"ok": False, "message": "The provider omitted usage. Test the connection to verify metering."}
        cfg.connection_check = {**checked, "revision": config.config_revision, "checks": checks}
        cfg.save(update_fields=["connection_check"])


class _Clock:
    """The turn deadline as the provider loops see it."""

    def __init__(self, remaining, deadline_s):
        self.remaining = remaining or (lambda: math.inf)
        self.deadline_s = deadline_s

    def timeout_kwargs(self) -> dict:
        r = self.remaining()
        return {} if math.isinf(r) else {"timeout": max(r, 1.0)}

    def expired_event(self) -> dict:
        n = int(self.deadline_s or 0)
        return {
            "type": "error", "code": "deadline",
            "message": f"Stopped after {n} seconds. Ask a narrower question.",
        }


def _run_tool(toolbox, name: str, args: dict, clock: _Clock):
    """Execute one tool off-thread, yielding ``keepalive`` while it runs.

    Returns the tool's result string, or ``None`` when the deadline passed
    first. The worker closes its own DB connections on the way out; the
    request thread's are untouched.
    """
    from django.db import connections

    from .turns import boundary
    boundary(toolbox)
    error = toolbox.authorize(args)
    if error:
        return f"Error: {error}"

    def work():
        try:
            boundary(toolbox)
            return toolbox.execute(name, args)
        finally:
            connections.close_all()

    # ponytail: not a context manager -- __exit__ would wait for the tool,
    # which is exactly what the deadline must not do. A tool that overruns
    # keeps running to completion in its thread; nothing waits on it.
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(work)
    try:
        while True:
            try:
                return future.result(timeout=max(min(TOOL_WAIT_SLICE_S, clock.remaining()), 0.0))
            except concurrent.futures.TimeoutError:
                if clock.remaining() <= 0:
                    return None
                yield {"type": "keepalive"}
    finally:
        pool.shutdown(wait=False)


def assistant_reply_target(visible_transcript, index: int) -> tuple[str, list] | None:
    """Resolve a validated nonnegative index in the chat's assistant text blocks."""
    for entry in visible_transcript:
        if entry.get("role") != "assistant":
            continue
        content = entry.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
        texts = [str(b["text"]) for b in blocks if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
        if index < len(texts):
            charts = entry.get("charts") if index == len(texts) - 1 else None
            return texts[index], charts if isinstance(charts, list) else []
        index -= len(texts)
    return None


def _reply_data(reply: dict, chart: dict | None) -> str:
    def encode(data):
        return (json.dumps(data, ensure_ascii=True, separators=(",", ":"))
                .replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e"))

    excerpt_limit = 400 if "chart_index" in reply else 1200
    data = {"excerpt": reply["excerpt"][:excerpt_limit]}
    if chart is not None:
        for key in ("point_index", "series_index"):
            if type(reply.get(key)) is int:
                data[key] = reply[key]
        data["chart"] = {key: value for key, value in chart.items() if key not in {"paletteDark", "paletteLight"}}
        encoded = encode(data)
        if len(encoded) <= _REPLY_CHART_BYTES:
            return encoded
        # shortcut: large plots omit plotted values, which the model can find in the evidence.
        data["plot_data_omitted"] = True
        data["chart"] = {key: chart[key] for key in (
            "kind", "title", "subtitle", "valueFormat", "currency", "horizontal", "stacked",
            "normalizeToggle", "showValues", "showLegend", "centerTotal", "centerLabel",
        ) if key in chart}
        encoded = encode(data)
        if len(encoded) <= _REPLY_CHART_BYTES:
            return encoded
        data.pop("chart")
    return encode(data)


def _visible_model_history(entries):
    history = []
    for entry in entries:
        if entry.get("_internal") or entry.get("role") not in {"user", "assistant"}:
            continue
        content = entry.get("content")
        if isinstance(content, list):
            content = "\n".join(b["text"] for b in content if b.get("type") == "text")
        if isinstance(content, str) and content:
            history.append({"role": entry["role"], "content": content})
    return history


def _with_page_context(transcript: list) -> list:
    """Decorate the private copy of each stored user message consistently."""
    from .answer_review import visible_transcript

    current = next((i for i in range(len(transcript) - 1, -1, -1)
                    if transcript[i].get("role") == "user" and not transcript[i].get("_internal")), None)
    out = []
    for i, message in enumerate(transcript):
        copy = dict(message)
        if copy.get("role") == "user" and isinstance(copy.get("content"), str):
            reply = copy.get("reply_to")
            if isinstance(reply, dict) and isinstance(reply.get("excerpt"), str) and reply["excerpt"].strip():
                index = reply.get("index")
                valid_index = type(index) is int and index >= 0
                label = f"earlier assistant message #{index + 1}" if valid_index else "an earlier assistant message"
                chart = None
                chart_index = reply.get("chart_index")
                if i == current and valid_index and type(chart_index) is int and chart_index >= 0:
                    target = assistant_reply_target(visible_transcript(islice(transcript, i)), index)
                    charts = target[1] if target else []
                    if chart_index < len(charts) and isinstance(charts[chart_index], dict):
                        chart = charts[chart_index]
                data = _reply_data(reply, chart)
                copy["content"] += f'\n\n[Replying directly to {label}]\n<data source="reply-target">{data}</data>'
            page = copy.get("page")
            if page:
                copy["content"] += (f"\n\n[Context: the user is currently viewing {page}. "
                                    "If the question refers to 'this report' or 'this chart', it means that page.]")
        out.append(copy)
    return out


def _connection_identity(config, *, runtime="trellum"):
    # A fingerprint binds signed continuation without storing credentials.
    data = {"provider": config.provider, "model": config.model, "endpoint": config.base_url,
            "org": config.org_id, "config": config.config_id, "revision": config.config_revision,
            "auth": config.auth_mode, "cloud": config.cloud_config,
            "key": config.api_key, "credentials": config.cloud_credentials}
    if config.openai_api != "chat_completions":
        data["openai_api"] = config.openai_api
    if runtime == "opencode":
        from .opencode_runtime import RUNTIME_ID
        data["workspace_runtime"] = RUNTIME_ID
        data["reasoning_effort"] = config.reasoning_effort
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Anthropic
# ---------------------------------------------------------------------------


def _pricing_model(model: str) -> str:
    if "anthropic." in model:
        model = model.split("anthropic.", 1)[1]
    return model


def compute_cost_anthropic(usage: Any, model: str, config: LLMConfig | None = None) -> float | None:
    if usage is None:
        return None
    p = config.price() if config is not None else _list_price("anthropic", model)
    if not p:
        return None
    return round(
        (getattr(usage, "input_tokens", 0) or 0) * p["in"] / 1_000_000
        + (getattr(usage, "output_tokens", 0) or 0) * p["out"] / 1_000_000
        + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * p["cache_write"] / 1_000_000
        + (getattr(usage, "cache_read_input_tokens", 0) or 0) * p["cache_read"] / 1_000_000,
        6,
    )


# ---------------------------------------------------------------------------
# Error events (one shape, one place)
# ---------------------------------------------------------------------------


def _cut_off() -> dict:
    return {
        "type": "error", "code": "cut_off",
        "message": "The response was cut off. Ask again.",
    }


def _call_failed(clock: "_Clock", e: Exception, base_url: str = "", *, exc_name: str = "") -> dict:
    """A request that dies once the deadline has passed *is* the deadline --
    the provider timed out because we told it to -- so say that, without a
    traceback. Anything earlier is the provider's."""
    if clock.remaining() <= 0:
        return clock.expired_event()
    return _provider_error(e, base_url, exc_name=exc_name)


def _provider_error(e: Exception, base_url: str = "", *, exc_name: str = "") -> dict:
    from .transport import normalize_error
    safe = normalize_error(e)
    logger.warning("assistant: provider call failed (%s, exc=%s)", safe.kind, exc_name or type(e).__name__)
    return {
        "type": "error", "code": "provider", "_provider_kind": safe.kind,
        "message": {
            "quota": "Chat stopped because the model provider account reached a credit, spend, or usage limit. Contact your administrator to check the provider account and limits.",
            "authentication": "Chat could not access the model provider. Contact your administrator to check the provider credentials and access.",
            "unsupported": "The model provider could not accept this request. Contact your administrator to check the configured endpoint and model.",
            "connection": "Chat could not confirm a response from the model provider because the connection failed. Try again later; contact your administrator if this continues.",
            "protocol": "Chat stopped because the model provider returned an incomplete or invalid response. Contact your administrator if this continues.",
            "tool_arguments": "Chat stopped before running the tools in this response because the model left out required information.",
            "rate_limit": "The model provider is temporarily limiting requests. Try again in a moment.",
            "server": "The model provider is temporarily unavailable. Try again in a moment.",
        }.get(safe.kind, "Chat stopped because the model provider could not complete the request. Contact your administrator if this continues."),
        "detail": error_detail(safe, base_url),
    }


def error_detail(e: Exception, base_url: str = "") -> str:
    """Only safe transport messages may leave the runtime, even for admins."""
    from .transport import normalize_error
    safe = normalize_error(e)
    text = f"{safe.kind}: {safe}"
    host = urlsplit(base_url).hostname if base_url else None
    return f"{text} ({host})" if host else text


def _retries_exhausted() -> dict:
    return {
        "type": "error", "code": "provider",
        "message": "The model provider is rate limiting. Try again in a minute.",
    }


def _turn_limit(max_turns: int) -> dict:
    return {
        "type": "error", "code": "turn_limit",
        "message": f"Stopped after {max_turns} tool steps. Ask a narrower question.",
    }


# ---------------------------------------------------------------------------
# OpenAI
# ---------------------------------------------------------------------------


class _UsageShim:
    """Adapt OpenAI usage to the attribute names add_usage() expects.

    Missing usage is unknown cost even when the display counters remain zero.
    """

    def __init__(self, usage):
        self.available = usage is not None
        cached = 0
        details = getattr(usage, "prompt_tokens_details", None)
        if details is not None:
            cached = getattr(details, "cached_tokens", 0) or 0
        self.input_tokens = max((getattr(usage, "prompt_tokens", 0) or 0) - cached, 0)
        self.output_tokens = getattr(usage, "completion_tokens", 0) or 0
        self.cache_read_input_tokens = cached
        self.cache_creation_input_tokens = 0


def compute_cost_openai(shim: _UsageShim, model: str, config: LLMConfig | None = None) -> float | None:
    if not shim.available:
        return None
    p = config.price() if config is not None else _list_price("openai", model)
    if not p:
        return None
    return round(
        shim.input_tokens * p["in"] / 1_000_000
        + shim.cache_read_input_tokens * p["cached_in"] / 1_000_000
        + shim.output_tokens * p["out"] / 1_000_000,
        6,
    )


def _openai_tools(schemas: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in schemas
    ]


def _transcript_to_openai_messages(transcript: list[dict], system_text: str) -> list[dict]:
    """Our (Anthropic-shaped) transcript → OpenAI chat messages."""
    out: list[dict] = [{"role": "system", "content": system_text}]
    for entry in transcript:
        role = entry.get("role")
        if role == "user":
            out.append({"role": "user", "content": entry["content"]})
        elif role == "assistant":
            content = entry.get("content")
            if isinstance(content, str):
                out.append({"role": "assistant", "content": content})
                continue
            texts, tool_calls = [], []
            for block in content or []:
                btype = block.get("type") if isinstance(block, dict) else None
                if btype == "text":
                    texts.append(block.get("text") or "")
                elif btype == "tool_use":
                    tool_calls.append({
                        "id": block.get("id"),
                        "type": "function",
                        "function": {
                            "name": block.get("name"),
                            "arguments": json.dumps(block.get("input") or {}),
                        },
                    })
            msg: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(t for t in texts if t) or None,
            }
            if tool_calls:
                msg["tool_calls"] = tool_calls
            out.append(msg)
        elif role == "tool" and entry.get("tool_use_id"):
            # A decision entry (approve/reject, no tool_use_id) is the
            # panel's record; the model hears of it in the follow-up turn.
            out.append({
                "role": "tool",
                "tool_call_id": entry.get("tool_use_id"),
                "content": entry.get("result") or "",
            })
    return out


# ---------------------------------------------------------------------------
# Connection test (the settings page's button)
# ---------------------------------------------------------------------------

_PROVIDER_NAMES = {"anthropic": "Anthropic", "openai": "OpenAI"}


def mismatch_hints(config: LLMConfig) -> list[str]:
    """Cheap plausibility checks on provider vs key vs model, as hints only:
    a gateway may legitimately serve one vendor's model in the other's dialect,
    so none of this blocks a save. The key never leaves this function."""
    if config.provider not in ("anthropic", "openai"):
        return []
    hints = []
    key, model = config.api_key, config.model.lower()
    provider = _PROVIDER_NAMES.get(config.provider, config.provider)
    key_vendor = "anthropic" if key.startswith("sk-ant-") else "openai" if key.startswith("sk-") else ""
    if key_vendor and key_vendor != config.provider:
        hints.append(f"This key looks like an {_PROVIDER_NAMES[key_vendor]} key, but the provider is {provider}.")
    model_vendor = (
        "anthropic" if model.startswith("claude-")
        else "openai" if model.startswith(("gpt-", "o1", "o3", "o4")) else ""
    )
    if model_vendor and model_vendor != config.provider:
        hints.append(f"This model looks like an {_PROVIDER_NAMES[model_vendor]} model, but the provider is {provider}.")
    return hints

def list_models(config: LLMConfig, timeout: float = 10.0) -> list[dict]:
    """Discover saved-connection models; Azure catalogs are not deployments."""
    from .transport import TransportError, normalize_error, closing_client
    if config.provider == "azure":
        raise TransportError("unsupported", "Enter your Azure deployment name manually; model catalogs do not discover deployments.")
    try:
        _validate_credentials(config)
        if config.provider in ("bedrock", "vertex"):
            from .cloud import list_cloud_models
            return list_cloud_models(config, timeout=timeout)
        client = _anthropic_client(config) if config.provider == "anthropic" else _openai_client(config)
        with closing_client(client):
            from .openai_protocol import catalog_entry
            result, seen_cursors, count = [], set(), 0
            deadline, remaining = time.monotonic() + timeout, timeout
            options = {"limit": 500} if config.provider == "anthropic" else {}
            while True:
                if remaining <= 0:
                    raise TransportError("connection", "Model discovery timed out.")
                page = client.models.list(timeout=remaining, **options)
                previous_count = count
                for model in islice(getattr(page, "data", page), 500 - count):
                    count += 1
                    if isinstance(model.id, str) and len(model.id.encode()) <= 2048:
                        entry = catalog_entry(config, model.id)
                        if entry is not None:
                            result.append(entry)
                # OpenAI's model catalog is a single SyncPage. Anthropic uses
                # cursor pages; use its public list API so each next request
                # receives the remaining time, not a fresh full timeout.
                if (config.provider != "anthropic" or count >= 500
                        or not page.has_next_page()):
                    return result
                cursor = getattr(page, "last_id", None)
                if (count == previous_count or not isinstance(cursor, str) or not cursor
                        or len(cursor.encode()) > 2048 or cursor in seen_cursors):
                    raise TransportError("protocol", "The provider returned an invalid model catalog page.")
                seen_cursors.add(cursor)
                options["after_id"] = cursor
                remaining = deadline - time.monotonic()
    except Exception as error:
        raise normalize_error(error) from None


def check_connection(config: LLMConfig, timeout: float = 45.0, *, before_step=None, on_usage=None) -> dict:
    """Synthetic streamed chat/tool roundtrip, required alert tool and metering."""
    from .transport import TransportError, normalize_error
    started = time.monotonic()
    deadline = started + timeout
    checks, metered = {}, []
    schema = {"name": "connection_probe", "description": "Echo a synthetic connection-test value.",
              "input_schema": {"type": "object", "properties": {"value": {"type": "string", "enum": ["probe"]}},
                               "required": ["value"], "additionalProperties": False}}
    system = [{"type": "text", "text": "This is a synthetic connection test. Follow its tool instructions exactly."}]
    def probe(messages, purpose="chat", forced=None):
        response, streamed, counted = None, False, False
        try:
            if before_step is not None:
                before_step()
            left = deadline - time.monotonic()
            if left <= 0:
                raise TransportError("connection", "The connection test deadline expired.")
            for event in _adapter(config.provider)(config, messages, system, [schema],
                    max_tokens=DEFAULT_MAX_TOKENS, force_tool=forced, timeout=left, purpose=purpose):
                if time.monotonic() >= deadline:
                    raise TransportError("connection", "The connection test deadline expired.")
                if event.get("type") == "text_delta" and event.get("text"):
                    streamed = True
                elif event.get("type") == "response":
                    if response is not None:
                        raise TransportError("protocol", "The provider returned multiple final responses.")
                    response = event
            if response is None:
                raise TransportError("protocol", "The stream ended before a final response.")
            usage = _valid_usage(response.get("usage"))
            metered.append(usage is not None)
            counted = True
            if on_usage is not None:
                on_usage(usage)
            _validate_response(response, [schema], forced)
            return response, streamed
        except Exception as error:
            safe = normalize_error(error)
            if not counted and safe.kind != "unsupported":
                metered.append(False)
            raise safe from None
    original_prompt = "Call connection_probe with value probe, then say OK after the tool result."
    try:
        first, _ = probe([{"role": "user", "content": original_prompt}])
        calls = [b for b in first["blocks"] if b["type"] == "tool_use"]
        if not calls:
            raise TransportError("unsupported", "The model did not call the synthetic chat tool.")
        assistant = {"role": "assistant", "content": first["blocks"]}
        if first.get("provider_data"):
            assistant["_provider"] = first["provider_data"]
        history = [{"role": "user", "content": original_prompt}, assistant]
        history.extend({"role": "tool", "tool_use_id": call["id"], "name": call["name"], "input": call["input"],
                        "result": "Synthetic probe succeeded. Now say OK without any more tools."} for call in calls)
        final, streamed = probe(history)
        if not streamed or not any(b["type"] == "text" and b["text"] for b in final["blocks"]):
            raise TransportError("unsupported", "The model did not stream a chat answer after the tool result.")
        if any(b["type"] == "tool_use" for b in final["blocks"]):
            raise TransportError("unsupported", "The model did not complete the synthetic tool roundtrip.")
        checks["chat"] = {"ok": True, "message": "Streaming and the synthetic tool roundtrip succeeded."}
    except Exception as error:
        safe = normalize_error(error)
        checks["chat"] = {"ok": False, "message": str(safe)}
    try:
        probe([{"role": "user", "content": "Call connection_probe with value probe."}], "alert", "connection_probe")
        checks["alerts"] = {"ok": True, "message": "The required synthetic alert tool succeeded."}
    except Exception as error:
        safe = normalize_error(error)
        checks["alerts"] = {"ok": False, "message": str(safe)}
    if not checks["chat"]["ok"] and checks["alerts"]["ok"]:
        checks["alerts"] = {"ok": False, "message": "The required tool succeeded, but alerts also require streaming and the chat tool roundtrip."}
    usage_ok = bool(metered) and all(metered)
    checks["usage"] = {"ok": usage_ok, "message": "Every probe returned usage." if usage_ok else "One or more probes omitted usage or did not complete. Budgeted inference requires metering."}
    from .provider_registry import PROVIDERS
    return {"ok": checks["chat"]["ok"], "message": f"{config.model} answered." if checks["chat"]["ok"] else checks["chat"]["message"],
            "latency_ms": int((time.monotonic() - started) * 1000), "checks": checks,
            "hints": mismatch_hints(config),
            "protocol": "responses" if config.provider == "openai" and config.openai_api == "responses" else
                        PROVIDERS.get(config.provider, {}).get("protocol"),
            "tested_model": config.model}


# ---------------------------------------------------------------------------
# Transcript / message helpers (ported from portal/chat/llm.py)
# ---------------------------------------------------------------------------


#: What the Messages API accepts back per content-block type. The SDK's
#: streaming snapshot decorates blocks with extras (``parsed_output`` on text,
#: ``caller`` on tool_use, ``citations: None``) that the API rejects with
#: "Extra inputs are not permitted" when a transcript is replayed, so blocks
#: are reduced to these keys before they are stored or re-sent.
_BLOCK_KEYS = {
    "text": ("type", "text", "citations"),
    "tool_use": ("type", "id", "name", "input"),
}


def _block_to_dict(block: Any) -> dict:
    raw = block.model_dump() if hasattr(block, "model_dump") else dict(block)
    keys = _BLOCK_KEYS.get(raw.get("type"))
    if keys is None:
        return {}
    return {k: raw[k] for k in keys if raw.get(k) is not None}


def _transcript_to_api_messages(transcript: list[dict]) -> list[dict]:
    """Our transcript shape → Anthropic messages format.

    Consecutive tool_results must be consolidated into a single user message
    with multiple tool_result blocks.
    """
    out: list[dict] = []
    pending_tool_results: list[dict] = []

    def flush_tools():
        if pending_tool_results:
            out.append({"role": "user", "content": list(pending_tool_results)})
            pending_tool_results.clear()

    for entry in transcript:
        role = entry.get("role")
        if role == "user":
            flush_tools()
            out.append({"role": "user", "content": entry["content"]})
        elif role == "assistant":
            flush_tools()
            # Sanitise on replay too: sessions stored before the whitelist
            # existed still carry the SDK extras.
            out.append({"role": "assistant", "content": [_block_to_dict(b) for b in entry["content"]]})
        elif role == "tool" and entry.get("tool_use_id"):  # see the OpenAI twin
            pending_tool_results.append({
                "type": "tool_result",
                "tool_use_id": entry["tool_use_id"],
                "content": entry["result"],
            })
    flush_tools()
    return out


def _excerpt(s: str, n: int) -> str:
    if len(s) <= n:
        return s
    return s[:n] + f"… [+{len(s) - n} chars]"


def _with_cache_breakpoint(messages: list) -> list:
    """Shallow-clone ``messages`` with a cache_control breakpoint on the LAST
    message so prior history is cached across turns."""
    if not messages:
        return messages
    out = list(messages)
    last = dict(out[-1])
    content = last.get("content")
    if isinstance(content, str):
        last["content"] = [
            {"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}
        ]
    elif isinstance(content, list) and content:
        new_content = [dict(b) if isinstance(b, dict) else b for b in content]
        for block in reversed(new_content):
            if isinstance(block, dict) and block.get("type") in ("text", "tool_use", "tool_result"):
                block["cache_control"] = {"type": "ephemeral"}
                break
        last["content"] = new_content
    out[-1] = last
    return out
