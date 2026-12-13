"""Offline advisory hints only. Access, budget rates and tool checks remain live."""
import json
from functools import lru_cache
from pathlib import Path

from .provider_registry import effective_base_url

EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
PROVIDER_EFFORTS = {"anthropic": EFFORTS[2:], "bedrock": EFFORTS[2:], "vertex": EFFORTS[1:5]}


@lru_cache(maxsize=1)
def catalog():
    return json.loads(Path(__file__).with_name("opencode_catalog.json").read_bytes())


def efforts(provider, model, base_url=""):
    choices = PROVIDER_EFFORTS.get(provider, EFFORTS)
    if effective_base_url(provider, base_url) != effective_base_url(provider):
        return choices
    hint = catalog().get(provider, {}).get(model)
    if hint is None:
        return choices
    return tuple(value for value in hint["effort"] if value in choices)
