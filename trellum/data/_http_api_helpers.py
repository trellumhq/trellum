"""Validation, secret scrubbing, and bounded tabular normalization for assistant HTTP APIs."""
from __future__ import annotations

import base64
import csv
import io
import json
import math
import re
from datetime import datetime, timezone
from urllib.parse import quote, quote_plus, unquote

MAX_PREFIXES = 100
MAX_QUERY_PARAMS = 32
MAX_BODY_BYTES = 16384
MAX_PATH_LEN = 512
MAX_COLUMNS = 200
AUTH_MODES = ("none", "bearer", "header", "query_param", "basic")
_HEADER_OR_PARAM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_AMBIGUOUS_PCT = re.compile(r"%(?:2e|2f|5c|25|0[0-9a-f]|1[0-9a-f]|7f)", re.IGNORECASE)
_FORBIDDEN_HEADERS = frozenset({
    "host", "content-length", "transfer-encoding", "connection", "upgrade",
    "cookie", "proxy-authorization", "x-forwarded-for", "x-forwarded-host",
})


class ApiRequestRejected(ValueError):
    """Input, URL, path, or SSRF policy rejected before outbound execution."""


class ApiExecutionError(RuntimeError):
    """Confirmed or unconfirmed HTTP execution failure."""

    def __init__(self, message: str, *, confirmed: bool = False, cancelled: bool = False):
        super().__init__(message)
        self.confirmed = confirmed
        self.cancelled = cancelled


def parse_bool(value: object, *, default: bool = False) -> bool:
    """Strict boolean parser: never treats 'false' or '0' as True."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes", "on"):
            return True
        if norm in ("false", "0", "no", "off", ""):
            return False
    raise ApiRequestRejected(f"Invalid boolean setting value: {value!r}.")


def _has_unsafe_path_segments(path: str) -> bool:
    if _AMBIGUOUS_PCT.search(path):
        return True
    if any(ord(c) < 33 or ord(c) > 126 for c in path):
        return True
    decoded = unquote(path)
    if "\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        return True
    for raw_variant in (path, decoded):
        if any(seg in (".", "..") for seg in raw_variant.split("/")):
            return True
    return False


def _path_matches_prefix(path: str, prefix: str) -> bool:
    """Segment-aware endpoint prefix check (/v1/ios never matches /v1/ios_admin)."""
    if prefix == "/":
        return True
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def validate_endpoint_prefixes(prefixes) -> list[str]:
    """Validate 1..100 distinct allowed URL path prefixes (e.g. '/v1/ios/' or '/')."""
    if (not isinstance(prefixes, list) or not 1 <= len(prefixes) <= MAX_PREFIXES
            or any(not isinstance(p, str) for p in prefixes)):
        raise ApiRequestRejected("Provide 1-100 allowed endpoint path prefixes starting with '/'.")
    cleaned = []
    seen = set()
    for raw in prefixes:
        p = raw.strip()
        if (not p or not p.startswith("/") or len(p) > 200
                or "://" in p or "?" in p or "#" in p or "\\" in p or "//" in p
                or any(ord(c) < 32 or c.isspace() for c in p)
                or _has_unsafe_path_segments(p)):
            raise ApiRequestRejected(
                f"Invalid API path prefix: {raw!r}. Each prefix must start with '/' without query strings or traversal segments."
            )
        if p in seen:
            raise ApiRequestRejected("Allowed API path prefixes must be distinct.")
        seen.add(p)
        cleaned.append(p)
    return cleaned


def parse_post_paths(value) -> list[str]:
    """Parse allowed POST path prefixes from a list or newline/comma/JSON string."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise ApiRequestRejected("Allowed POST path prefixes must be a valid list.") from exc
            if not isinstance(parsed, list):
                raise ApiRequestRejected("Allowed POST path prefixes must be a list.")
            return [str(item).strip() for item in parsed if str(item).strip()]
        return [part.strip() for line in raw.splitlines() for part in line.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if isinstance(item, str) and item.strip()]
    raise ApiRequestRejected("Allowed POST path prefixes must be a list of path prefixes.")


def validate_post_paths(prefixes) -> list[str]:
    """Validate explicit, non-empty POST path prefixes (disallowing '/' catch-all)."""
    parsed = parse_post_paths(prefixes) if isinstance(prefixes, (str, tuple)) else prefixes
    if not parsed:
        raise ApiRequestRejected("Enabling POST requires at least one explicit allowed POST path prefix (for example, /v1/query).")
    cleaned = validate_endpoint_prefixes(parsed)
    if "/" in cleaned:
        raise ApiRequestRejected("Allowed POST paths cannot use '/' catch-all; specify explicit endpoint path prefixes.")
    return cleaned


def validate_auth(info: dict) -> tuple[str, str]:
    """Validate auth_mode and auth_param configuration."""
    mode = str(info.get("auth_mode") or "none").strip().lower()
    if mode not in AUTH_MODES:
        raise ApiRequestRejected(f"Unsupported auth_mode {mode!r}.")
    param = str(info.get("auth_param") or "").strip()
    if mode in ("header", "query_param"):
        if not param or not _HEADER_OR_PARAM.fullmatch(param):
            raise ApiRequestRejected("header/query_param auth requires a valid auth_param name.")
        if mode == "header" and param.lower() in _FORBIDDEN_HEADERS:
            raise ApiRequestRejected("That header name cannot be used for auth_param.")
    return mode, param


def _reject_json_constant(_):
    raise ValueError("Non-finite JSON constant is not allowed.")


def expand_secret_variants(raw_values, *, min_len: int = 4) -> list[str]:
    """Expand raw/encoded/JSON-escaped secret variants, sorted longest-first."""
    variants: set[str] = set()
    for raw in raw_values:
        if raw is None or raw == "" or isinstance(raw, bool):
            continue
        s = str(raw)
        if not s or len(s) < min_len:
            continue
        variants.add(s)
        variants.add(quote(s, safe=""))
        variants.add(quote_plus(s))
        try:
            variants.add(json.dumps(s)[1:-1])
            variants.add(json.dumps(s, ensure_ascii=False)[1:-1])
        except (TypeError, ValueError):
            pass
    return sorted((v for v in variants if len(v) >= min_len), key=len, reverse=True)


def scrub_with_variants(text: str, secrets: list[str], replacement: str = "[REDACTED]") -> str:
    """Single-pass longest-first replacement so short secrets never corrupt replacements."""
    if not text or not secrets:
        return text
    ordered = sorted({s for s in secrets if s}, key=len, reverse=True)
    if not ordered:
        return text
    pattern = "|".join(re.escape(s) for s in [replacement, *ordered])
    return re.sub(pattern, replacement, text)


def _secrets_to_scrub(info: dict, *, min_len: int = 4) -> list[str]:
    raw_vals: list[object] = []
    for key in ("access_token", "password"):
        v = info.get(key)
        if v is not None and v != "":
            raw_vals.append(v)
    user = str(info.get("user") or "")
    pwd = str(info.get("password") or "")
    if user or pwd:
        raw_vals.append(base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii"))
    return expand_secret_variants(raw_vals, min_len=min_len)


def _scrub_text(text: str, secrets: list[str]) -> str:
    return scrub_with_variants(text, secrets, "[REDACTED]")


def _scalar(value, secrets: list[str]):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _scrub_text(value, secrets)
    raw = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return _scrub_text(raw[:4096], secrets)


def _flatten_record(item: dict, secrets: list[str]) -> dict:
    flat = {}
    for k, v in item.items():
        ks = _scrub_text(str(k), secrets)[:128]
        if isinstance(v, dict) and len(v) <= 12:
            for nk, nv in v.items():
                nks = _scrub_text(str(nk), secrets)[:64]
                flat[f"{ks}.{nks}"] = _scalar(nv, secrets)
        else:
            flat[ks] = _scalar(v, secrets)
    return flat


def _select_json_path(data, json_path: str | None):
    if not json_path:
        return data
    cur = data
    for part in json_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            raise ApiExecutionError(f"JSON path segment {part!r} was not found in the API response.", confirmed=True)
    return cur


def _is_columnar_dict(obj) -> bool:
    if not isinstance(obj, dict) or len(obj) < 2:
        return False
    lengths = set()
    for v in obj.values():
        if not isinstance(v, list):
            return False
        lengths.add(len(v))
    return len(lengths) == 1 and next(iter(lengths)) > 0


def _transpose_columnar(obj: dict) -> list[dict]:
    keys = list(obj.keys())
    n = len(obj[keys[0]])
    return [{k: obj[k][i] for k in keys} for i in range(n)]


def _is_keyed_record_map(obj) -> bool:
    return isinstance(obj, dict) and len(obj) >= 2 and all(isinstance(v, dict) and v for v in obj.values())


def _extract_records(data) -> list[dict] | None:
    if isinstance(data, list):
        if not data:
            return []
        if all(isinstance(x, dict) for x in data):
            return data
        if (len(data) == 2 and isinstance(data[0], dict)
                and isinstance(data[1], list)
                and (not data[1] or all(isinstance(x, dict) for x in data[1]))):
            return data[1]
        return [{"value": x} for x in data]
    if isinstance(data, dict):
        if _is_columnar_dict(data):
            return _transpose_columnar(data)
        if _is_keyed_record_map(data):
            return [{"key": k, **v} for k, v in data.items()]
        for key in ("data", "items", "results", "records", "rows", "entities", "apps", "metrics", "series"):
            val = data.get(key)
            if isinstance(val, list) and (not val or any(isinstance(x, dict) for x in val)):
                return [x if isinstance(x, dict) else {"value": x} for x in val]
        list_keys = [k for k, v in data.items() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
        if len(list_keys) == 1:
            return data[list_keys[0]]
        mixed_keys = [k for k, v in data.items() if isinstance(v, list) and v and any(isinstance(x, dict) for x in v)]
        if len(mixed_keys) == 1:
            return [x if isinstance(x, dict) else {"value": x} for x in data[mixed_keys[0]]]
        col_keys = [k for k, v in data.items() if _is_columnar_dict(v)]
        if len(col_keys) == 1:
            return _transpose_columnar(data[col_keys[0]])
        map_keys = [k for k, v in data.items() if _is_keyed_record_map(v)]
        if len(map_keys) == 1:
            return [{"key": k, **v} for k, v in data[map_keys[0]].items()]
        return [data]
    return [{"value": data}]


def _dedupe_columns(raw_cols: list[str], secrets: list[str]) -> list[str]:
    out: list[str] = []
    used: set[str] = set()
    for idx, raw in enumerate(raw_cols[:MAX_COLUMNS]):
        base = _scrub_text(str(raw), secrets).strip()[:120] or f"col_{idx + 1}"
        name = base
        suffix = 2
        while name in used:
            name = f"{base[:112]}_{suffix}"
            suffix += 1
        used.add(name)
        out.append(name)
    return out


def _normalize_tabular(
    raw_bytes: bytes,
    content_type: str,
    *,
    query_label: str,
    max_rows: int,
    max_bytes: int,
    secrets: list[str],
    elapsed_ms: int,
    json_path: str | None = None,
) -> dict:
    ct = (content_type or "").lower()
    safe_ct = _scrub_text(content_type[:120], secrets) or "text/plain"
    safe_label = _scrub_text(query_label, secrets)
    text = raw_bytes.decode("utf-8", errors="replace")
    rows_out: list[list] = []
    truncated = False

    parsed_json = None
    if "json" in ct or text.lstrip().startswith(("{", "[")):
        try:
            parsed_json = json.loads(text)
        except ValueError:
            parsed_json = None

    if parsed_json is not None:
        selected = _select_json_path(parsed_json, json_path)
        records = _extract_records(selected) or []
        flattened = [_flatten_record(r, secrets) for r in records[: max_rows + 1]]
        truncated = len(records) > max_rows
        col_order, seen_cols = [], set()
        for rec in flattened[:max_rows]:
            for k in rec:
                if k not in seen_cols and len(col_order) < MAX_COLUMNS:
                    seen_cols.add(k)
                    col_order.append(k)
        columns = col_order or ["value"]
        result = {
            "columns": columns, "rows": rows_out, "truncated": False,
            "elapsed_ms": 999999, "query": safe_label,
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }
        used = len(json.dumps(result, allow_nan=False).encode("utf-8"))
        for rec in flattened[:max_rows]:
            row = [rec.get(c) for c in columns]
            row_size = len(json.dumps(row, allow_nan=False).encode("utf-8")) + (2 if rows_out else 0)
            if used + row_size > max_bytes:
                truncated = True
                break
            used += row_size
            rows_out.append(row)
        result["truncated"] = truncated
        result["elapsed_ms"] = elapsed_ms
        return result

    if "csv" in ct:
        reader = csv.reader(io.StringIO(text))
        header = next(reader, None)
        if header:
            columns = _dedupe_columns(header, secrets)
            result = {
                "columns": columns, "rows": rows_out, "truncated": False,
                "elapsed_ms": 999999, "query": safe_label,
                "executed_at": datetime.now(timezone.utc).isoformat(),
            }
            used = len(json.dumps(result, allow_nan=False).encode("utf-8"))
            for idx, raw_row in enumerate(reader):
                if idx >= max_rows:
                    truncated = True
                    break
                row = [_scrub_text(raw_row[i], secrets) if i < len(raw_row) else None for i in range(len(columns))]
                row_size = len(json.dumps(row, allow_nan=False).encode("utf-8")) + (2 if rows_out else 0)
                if used + row_size > max_bytes:
                    truncated = True
                    break
                used += row_size
                rows_out.append(row)
            result["truncated"] = truncated
            result["elapsed_ms"] = elapsed_ms
            return result

    scrubbed = _scrub_text(text[: min(65536, max_bytes // 2)], secrets)
    return {
        "columns": ["content_type", "body"],
        "rows": [[safe_ct, scrubbed]],
        "truncated": len(text) > len(scrubbed),
        "elapsed_ms": elapsed_ms,
        "query": safe_label,
        "executed_at": datetime.now(timezone.utc).isoformat(),
    }
