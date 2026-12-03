"""Bounded, inert configuration for the opt-in synthetic provider tests.

Importing or collecting tests never opens this file or initializes an SDK.
Error messages deliberately contain no operator-supplied values.
"""
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from apps.assistant.provider_registry import PROVIDERS, effective_base_url

MAX_CASES = 8
MAX_CONFIG_BYTES = 65536
PROVIDER_AUTH_CASES = [(p, a) for p, spec in PROVIDERS.items() for a in spec["auth_modes"]]
INVALID = "Invalid qualification configuration; check the documented bounded schema."
FIELDS = {"name", "provider", "auth_mode", "model", "base_url", "api_key", "org_id",
          "cloud_config", "cloud_credentials"}


class ConfigurationError(ValueError):
    def __init__(self):
        super().__init__(INVALID)


@dataclass(repr=False)
class Case:
    slot: int
    values: dict = field(repr=False)

    def __repr__(self):
        return f"QualificationCase(slot={self.slot})"


def _bounded(value, depth=0):
    if depth > 8:
        raise ConfigurationError()
    if isinstance(value, dict):
        if len(value) > 64 or any(not isinstance(k, str) or len(k) > 128 for k in value):
            raise ConfigurationError()
        for child in value.values():
            _bounded(child, depth + 1)
    elif isinstance(value, list):
        if len(value) > 64:
            raise ConfigurationError()
        for child in value:
            _bounded(child, depth + 1)
    elif not isinstance(value, str) or len(value) > 16384:
        raise ConfigurationError()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError()
        result[key] = value
    return result


def parse_payload(payload):
    """Validate the entire campaign before making any selected case active."""
    try:
        _bounded(payload)
        if set(payload) - {"connections", "workload_identity_orgs"}:
            raise ConfigurationError()
        rows = payload["connections"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CASES:
            raise ConfigurationError()
        workload = payload.get("workload_identity_orgs", {})
        if not isinstance(workload, dict) or any(
            p not in {"azure", "bedrock", "vertex"} or not isinstance(orgs, list)
            or len(orgs) > MAX_CASES or any(not o or len(o) > 128 for o in orgs)
            for p, orgs in workload.items()
        ):
            raise ConfigurationError()
        names, identities, cases = set(), set(), []
        for slot, row in enumerate(rows):
            if not isinstance(row, dict) or set(row) - FIELDS:
                raise ConfigurationError()
            values = dict(row)
            provider, auth = values["provider"], values.get("auth_mode", "api_key")
            if (provider, auth) not in PROVIDER_AUTH_CASES:
                raise ConfigurationError()
            # Single legacy rows can keep their preset default. Explicitly named
            # cases must supply the actual model/deployment to be tested.
            model = values.get("model") or (PROVIDERS[provider]["default_model"] if "name" not in values else "")
            name = values.pop("name", f"legacy-{slot + 1:02}")
            if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", name) or name in names
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,255}", model)):
                raise ConfigurationError()
            if any(not isinstance(values.get(k, ""), str) for k in ("api_key", "base_url", "org_id")):
                raise ConfigurationError()
            if len(values.get("org_id", "")) > 128:
                raise ConfigurationError()
            for key in ("cloud_config", "cloud_credentials"):
                if not isinstance(values.get(key, {}), dict):
                    raise ConfigurationError()
            endpoint = effective_base_url(provider, values.get("base_url", ""))
            if endpoint:
                url = urlsplit(endpoint)
                if (url.scheme not in {"https", "http"} or not url.hostname or url.username or url.password
                        or url.query or url.fragment or len(endpoint) > 2048):
                    raise ConfigurationError()
            if (auth == "none" and not values.get("base_url")) or (provider in {"custom", "litellm", "azure"} and not endpoint):
                raise ConfigurationError()
            if auth == "workload" and values.get("org_id") not in workload.get(provider, []):
                raise ConfigurationError()
            identity = json.dumps([provider, auth, model, endpoint, values.get("cloud_config", {})], sort_keys=True)
            if identity in identities:
                raise ConfigurationError()
            if any((r.get("provider"), r.get("auth_mode", "api_key")) == (provider, auth)
                   and r is not row for r in rows) and "name" not in row:
                raise ConfigurationError()
            names.add(name)
            identities.add(identity)
            values.update(provider=provider, auth_mode=auth, model=model)
            cases.append(Case(slot, values))
        return cases, workload
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise ConfigurationError() from None


def load_campaign(environ=None):
    """None means unverified: importantly, no path access before opt-in."""
    environ = os.environ if environ is None else environ
    if environ.get("ASSISTANT_RUN_LIVE_TESTS") != "1":
        return None
    path = environ.get("ASSISTANT_LIVE_TEST_CONFIG_FILE")
    if not path:
        raise ConfigurationError()
    try:
        # Reject pipes/devices and bound the read, including files that grow.
        if not stat.S_ISREG(Path(path).stat().st_mode):
            raise ConfigurationError()
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ConfigurationError()
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigurationError()
        return parse_payload(json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs))
    except (OSError, ValueError, TypeError, RecursionError):
        raise ConfigurationError() from None


def build_config(row):
    from apps.assistant.llm import GATEWAY_PLACEHOLDER_KEY, LLMConfig
    values = dict(row)
    values.pop("name", None)
    provider = values["provider"]
    values["base_url"] = effective_base_url(provider, values.get("base_url", ""))
    values["model"] = values.get("model") or PROVIDERS[provider]["default_model"]
    values["custom_endpoint"] = bool(row.get("base_url"))
    if values.get("auth_mode") == "none":
        if not row.get("base_url"):
            raise ConfigurationError()
        values["api_key"] = GATEWAY_PLACEHOLDER_KEY
    return LLMConfig(**values)
