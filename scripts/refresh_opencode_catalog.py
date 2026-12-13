"""Extract non-executable model hints from local models.dev v2 provider shards.

Maintainer operation only. No provider URLs, auth, code, request settings,
access decisions or billable rates are imported into the runtime.
"""
import argparse
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCES = {"openai": "openai", "anthropic": "anthropic", "deepseek": "deepseek",
           "openrouter": "openrouter", "bedrock": "amazon-bedrock", "vertex": "google-vertex"}
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def project(provider, row):
    if row.get("type") != "chat":
        return None
    caps = row.get("capabilities", {})
    if caps.get("tools", {}).get("supported") is not True:
        return None
    if provider == "vertex" and not row["id"].startswith("gemini-"):
        return None
    if provider == "bedrock" and "converse" not in row["api"]:
        return None
    reason = caps.get("reasoning", {})
    effort = [e for e in EFFORTS if e in (reason.get("effort") or [])]
    if provider == "bedrock" and "amazon.nova-2" in row["id"]:
        # Nova 2 high requires omitting the mandatory output token bound.
        effort = [e for e in effort if e != "high"]
    context = row.get("limit", {}).get("context")
    if type(context) is not int or not 1 <= context <= 100_000_000:
        context = None
    text = row.get("cost", {}).get("text", {})
    rates = [text.get(side, {}).get("price") for side in ("input", "output")]
    if not all(type(v) in (float, int) and 0 <= v < 1_000_000 for v in rates):
        rates = None
    return {"context": context, "effort": effort, "rates": rates,
            "responses": provider == "openai" and row.get("recommended_api") == "responses"}


def main(source):
    output = {}
    for provider, file_id in SOURCES.items():
        path = source / f"{file_id}.json"
        if path.stat().st_size > 8_000_000:
            raise ValueError(f"Oversized provider {file_id}")
        data = json.loads(path.read_bytes())
        if data.get("id") != file_id:
            raise ValueError(f"Unexpected provider {file_id}")
        records = {}
        for key, row in sorted(data["models"].items()):
            if row["id"] != key or not re.fullmatch(r"[a-zA-Z0-9._~:/@+-]{1,180}", key):
                continue
            hints = project(provider, row)
            if hints:
                records[key] = hints
        if not records:
            raise ValueError(f"No tool models for {provider}")
        output[provider] = records
    # One row per ID to make provider updates easy to inspect.
    rendered = "{\n" + ",\n".join(
        f'  "{provider}": {{\n' + ",\n".join(f'    "{k}": {json.dumps(v)}' for k, v in entries.items()) + "\n  }"
        for provider, entries in output.items()) + "\n}\n"
    if len(rendered.encode()) > 128 * 1024:
        raise ValueError("Review model hint payload size before refreshing")
    (ROOT / "apps/assistant/opencode_catalog.json").write_text(rendered, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    main(parser.parse_args().source)
