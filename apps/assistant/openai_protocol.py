"""Explicit direct-OpenAI protocol selection; catalog visibility is not qualification."""
from .provider_registry import effective_base_url

# Exact documented identities only. Unknown IDs/aliases remain untested; never
# infer function-calling or protocol support from a model-name prefix.
# https://developers.openai.com/api/docs/models/gpt-4o-search-preview
# https://developers.openai.com/api/docs/models/text-embedding-3-small
# https://developers.openai.com/api/docs/models/o3-pro (no streaming support)
# Other exact identities use their official /api/docs/models/<id> pages.
INCOMPATIBLE = {
    "gpt-4o-search-preview": {"chat_completions", "responses"},
    "gpt-4o-search-preview-2025-03-11": {"chat_completions", "responses"},
    "gpt-4o-mini-search-preview": {"chat_completions", "responses"},
    "gpt-4o-mini-search-preview-2025-03-11": {"chat_completions", "responses"},
    "text-embedding-3-small": {"chat_completions", "responses"},
    "text-embedding-3-large": {"chat_completions", "responses"},
    "text-embedding-ada-002": {"chat_completions", "responses"},
    "gpt-image-1": {"chat_completions", "responses"},
    "whisper-1": {"chat_completions", "responses"},
    "tts-1": {"chat_completions", "responses"},
    "o1-pro": {"chat_completions", "responses"},
    "o1-pro-2025-03-19": {"chat_completions", "responses"},
    "o3-pro": {"chat_completions", "responses"},
    "o3-pro-2025-06-10": {"chat_completions", "responses"},
}


def unsupported_model(model, api):
    return api in INCOMPATIBLE.get(model, ())


def direct(config):
    return config.provider == "openai" and config.base_url == effective_base_url("openai")


def validate_selection(config):
    from .transport import TransportError
    api = getattr(config, "openai_api", "chat_completions")
    if api not in {"chat_completions", "responses"}:
        raise TransportError("unsupported", "Choose a supported OpenAI API in AI settings.")
    if api == "responses" and not direct(config):
        raise TransportError("unsupported", "Responses requires the direct OpenAI endpoint. Gateways use Chat Completions.")
    if direct(config) and unsupported_model(config.model, api):
        raise TransportError("unsupported", "This model does not support the selected API with streaming function tools.")


def catalog_entry(config, model):
    if direct(config):
        api = config.openai_api
        if unsupported_model(model, api):
            return None
        checks = config.connection_check or {}
        if config.workspace_runtime == "opencode":
            from .opencode_qualification import opencode_ready
            tested = model == config.model and opencode_ready(config)[0]
            verified = "OpenCode tested on saved connection"
        else:
            tested = (model == config.model and checks.get("revision") == config.config_revision
                      and bool(checks.get("checks", {}).get("chat", {}).get("ok")))
            verified = "chat tested on saved connection"
        return {"id": model, "label": f"{model} · {api} · {verified if tested else 'not tested'}",
                "protocol": api, "tested": tested}
    return {"id": model, "label": model}
