"""Bounded, read-only external HTTP API execution for assistant data sources.

Standalone framework module: never imports Django or portal code.
All credentials are injected strictly on outbound requests inside the worker
and scrubbed from responses, column names, metadata, and error text. Redirects
and private, loopback, link-local, or cloud-metadata IP targets are refused.
"""
from __future__ import annotations

import base64
import csv
import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote, quote_plus, unquote, urlencode, urlsplit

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


_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")


def _has_unsafe_path_segments(path: str) -> bool:
    if _AMBIGUOUS_PCT.search(path):
        return True
    if any(ord(c) < 33 or ord(c) > 126 for c in path):
        return True
    decoded = unquote(path)
    if "\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        return True
    for raw_variant in (path, decoded):
        segments = raw_variant.split("/")
        if any(seg in (".", "..") for seg in segments):
            return True
    return False


def _path_matches_prefix(path: str, prefix: str) -> bool:
    """Segment-aware endpoint prefix check (/v1/ios never matches /v1/ios_admin)."""
    if prefix == "/":
        return True
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def validate_base_url(url: str) -> str:
    """Require an HTTPS base URL without credentials, query string, or fragment."""
    if not isinstance(url, str):
        raise ApiRequestRejected("Base URL must be an HTTPS URL.")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 512 or any(ord(c) < 32 or c.isspace() for c in cleaned):
        raise ApiRequestRejected("Base URL must be a valid HTTPS URL (max 512 characters).")
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https":
        raise ApiRequestRejected("HTTP API sources require https:// URLs.")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ApiRequestRejected("Base URL must specify a hostname without embedded credentials.")
    if parsed.query or parsed.fragment:
        raise ApiRequestRejected("Base URL must not contain query parameters or fragments.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ApiRequestRejected("Base URL port is invalid.") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ApiRequestRejected("Base URL port is invalid.")
    path = parsed.path or ""
    if _has_unsafe_path_segments(path):
        raise ApiRequestRejected("Base URL path must not contain relative or encoded traversal segments.")
    return cleaned.rstrip("/")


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
            raise ApiRequestRejected(f"Invalid API path prefix: {raw!r}. Each prefix must start with '/' without query strings or traversal segments.")
        if p in seen:
            raise ApiRequestRejected("Allowed API path prefixes must be distinct.")
        seen.add(p)
        cleaned.append(p)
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


_validate_auth = validate_auth  # backwards-compatible alias


def validate_request_spec(
    spec_or_json,
    allowed_prefixes: list[str],
    *,
    allow_post: bool = False,
    auth_mode: str = "none",
    auth_param: str = "",
) -> str:
    """Validate and canonicalize an API request spec into compact JSON."""
    prefixes = validate_endpoint_prefixes(allowed_prefixes)
    if isinstance(spec_or_json, str):
        if len(spec_or_json.encode("utf-8")) > MAX_BODY_BYTES + 2048:
            raise ApiRequestRejected("API request specification is too large.")
        try:
            spec = json.loads(spec_or_json)
        except ValueError as exc:
            raise ApiRequestRejected("API request specification must be valid JSON.") from exc
    elif isinstance(spec_or_json, dict):
        spec = spec_or_json
    else:
        raise ApiRequestRejected("API request specification must be an object.")

    if not isinstance(spec, dict) or not set(spec) <= {"method", "path", "query", "body", "json_path"}:
        raise ApiRequestRejected("API request accepts only method, path, query, body, and json_path.")

    method = str(spec.get("method") or "GET").strip().upper()
    if method == "POST":
        if not parse_bool(allow_post, default=False):
            raise ApiRequestRejected("POST requests are not enabled for this HTTP API source.")
    elif method != "GET":
        raise ApiRequestRejected("Only read-only GET (or enabled POST) requests are supported.")

    path = spec.get("path")
    if (not isinstance(path, str) or not path.startswith("/") or len(path) > MAX_PATH_LEN
            or "://" in path or "?" in path or "#" in path or "\\" in path
            or "//" in path or any(ord(c) < 32 or c.isspace() for c in path)
            or _has_unsafe_path_segments(path)):
        raise ApiRequestRejected("API path must start with '/' and contain no query string, host, or traversal segments.")

    if not any(_path_matches_prefix(path, p) for p in prefixes):
        raise ApiRequestRejected("Requested API path is outside the granted endpoint prefixes.")

    raw_query = spec.get("query") or {}
    if not isinstance(raw_query, dict) or len(raw_query) > MAX_QUERY_PARAMS:
        raise ApiRequestRejected("API query parameters must be an object with at most 32 keys.")
    clean_query = {}
    for k, v in raw_query.items():
        if not isinstance(k, str) or not k or len(k) > 100 or any(ord(c) < 32 for c in k):
            raise ApiRequestRejected("Invalid query parameter name.")
        if auth_mode == "query_param" and auth_param and k.lower() == auth_param.lower():
            raise ApiRequestRejected("Cannot override the source's configured auth query parameter.")
        if isinstance(v, bool):
            clean_query[k] = "true" if v else "false"
        elif isinstance(v, (int, float)):
            clean_query[k] = str(v)
        elif isinstance(v, str) and len(v) <= 1024 and not any(ord(c) < 32 for c in v):
            clean_query[k] = v
        elif v is None:
            continue
        else:
            raise ApiRequestRejected(f"Query parameter {k!r} must be a scalar value.")

    body = spec.get("body")
    if body is not None:
        if method != "POST":
            raise ApiRequestRejected("Request body is only allowed for POST requests.")
        if not isinstance(body, dict):
            raise ApiRequestRejected("POST body must be a JSON object.")
        if len(json.dumps(body, allow_nan=False).encode("utf-8")) > MAX_BODY_BYTES:
            raise ApiRequestRejected("POST body exceeds the 16 KiB limit.")

    json_path = spec.get("json_path")
    if json_path is not None:
        if not isinstance(json_path, str):
            raise ApiRequestRejected("json_path must be a string.")
        json_path = json_path.strip()
        if len(json_path) > 128 or any(ord(c) < 32 or c.isspace() for c in json_path):
            raise ApiRequestRejected("json_path must be a dot-separated path up to 128 characters.")
        if not json_path:
            json_path = None

    canonical = {"method": method, "path": path, "query": clean_query}
    if body is not None:
        canonical["body"] = body
    if json_path is not None:
        canonical["json_path"] = json_path
    return json.dumps(canonical, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _resolve_public_ips(
    host: str,
    port: int,
    *,
    allow_private: bool = False,
    timeout_seconds: float = 5.0,
) -> list[str]:
    """Bounded DNS resolution returning verified global IPs (IPv4 preferred first)."""
    holder: dict = {}

    def _lookup():
        try:
            holder["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except Exception as exc:
            holder["error"] = exc

    t = threading.Thread(target=_lookup, daemon=True)
    t.start()
    t.join(timeout=max(0.5, min(timeout_seconds, 5.0)))
    if t.is_alive():
        raise ApiExecutionError("API host DNS resolution timed out.", confirmed=True)
    if "error" in holder:
        raise ApiExecutionError("Could not resolve API host.", confirmed=True) from holder["error"]
    infos = holder.get("infos") or []
    if not infos:
        raise ApiExecutionError("Could not resolve API host.", confirmed=True)

    v4: list[str] = []
    v6: list[str] = []
    seen: set[str] = set()
    for _, _, _, _, sockaddr in infos:
        addr = sockaddr[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        check_ip = ip.ipv4_mapped if (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped) else ip
        is_nat64 = isinstance(check_ip, ipaddress.IPv6Address) and (
            check_ip in _NAT64_WELL_KNOWN or check_ip in _NAT64_LOCAL
        )
        if not allow_private and (
            not check_ip.is_global
            or check_ip.is_multicast
            or check_ip.is_reserved
            or check_ip.is_private
            or check_ip.is_loopback
            or check_ip.is_link_local
            or check_ip.is_unspecified
            or is_nat64
        ):
            raise ApiRequestRejected("API host resolved to a non-public IP address.")
        if addr not in seen:
            seen.add(addr)
            if isinstance(check_ip, ipaddress.IPv4Address):
                v4.append(addr)
            else:
                v6.append(addr)
    ips = v4 + v6
    if not ips:
        raise ApiRequestRejected("API host resolved to no permitted IP address.")
    return ips


def _resolve_public_ip(host: str, port: int, *, allow_private: bool = False) -> str:
    return _resolve_public_ips(host, port, allow_private=allow_private)[0]


def _secrets_to_scrub(info: dict) -> list[str]:
    vals: list[str] = []
    seen: set[str] = set()

    def _add(s: str):
        if s and len(s) >= 4 and s not in seen:
            seen.add(s)
            vals.append(s)

    for key in ("access_token", "password"):
        v = str(info.get(key) or "")
        if len(v) >= 4:
            _add(v)
            _add(quote(v, safe=""))
            _add(quote_plus(v))
    user = str(info.get("user") or "")
    pwd = str(info.get("password") or "")
    if user or pwd:
        b64 = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        _add(b64)
    return vals


def _scrub_text(text: str, secrets: list[str]) -> str:
    out = text
    for s in secrets:
        if s and s in out:
            out = out.replace(s, "[REDACTED]")
    return out


def _scalar(value, secrets: list[str]):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if (value == value and abs(value) != float("inf")) else None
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
    if not isinstance(obj, dict) or len(obj) < 2:
        return False
    return all(isinstance(v, dict) and v for v in obj.values())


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
    columns: list[str] = []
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
        if len(records) > max_rows:
            truncated = True
        col_order = []
        seen_cols = set()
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


def _connect_verified_socket(ips: list[str], port: int, *, deadline: float):
    last_err: OSError | None = None
    for ip_addr in ips:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            raise ApiExecutionError("API request timed out.", confirmed=True)
        try:
            return socket.create_connection((ip_addr, port), timeout=min(remaining, 8.0))
        except OSError as exc:
            last_err = exc
    assert last_err is not None
    raise last_err


def _send_https(
    *,
    host: str,
    port: int,
    ip_addrs: list[str],
    method: str,
    target: str,
    headers: dict[str, str],
    body_bytes: bytes | None,
    deadline: float,
    max_raw_bytes: int,
    cancelled=None,
    use_https: bool = True,
) -> tuple[int, str, bytes]:
    """Connect directly to validated IPs with SNI/Host header, zero redirects, and end-to-end deadline."""
    sock = _connect_verified_socket(ip_addrs, port, deadline=deadline)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            raise ApiExecutionError("API request timed out.", confirmed=True)
        sock.settimeout(remaining)
        if use_https:
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            raise ApiExecutionError("API request timed out.", confirmed=True)
        sock.settimeout(remaining)
        conn = (
            http.client.HTTPSConnection(host, port=port, timeout=remaining)
            if use_https
            else http.client.HTTPConnection(host, port=port, timeout=remaining)
        )
        conn.sock = sock
        try:
            if cancelled and cancelled():
                raise ApiExecutionError("API request cancelled.", confirmed=True, cancelled=True)
            conn.request(method, target, body=body_bytes, headers=headers)
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise ApiExecutionError("API request timed out.", confirmed=True)
            sock.settimeout(remaining)
            resp = conn.getresponse()
            status = resp.status
            if 300 <= status < 400:
                raise ApiExecutionError("HTTP redirects are not allowed for API data sources.", confirmed=True)
            ctype = resp.getheader("Content-Type", "")
            chunks = []
            total = 0
            while True:
                if cancelled and cancelled():
                    raise ApiExecutionError("API request cancelled.", confirmed=True, cancelled=True)
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    raise ApiExecutionError("API request timed out.", confirmed=True)
                sock.settimeout(remaining)
                chunk = resp.read(32768)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_raw_bytes:
                    raise ApiExecutionError("API response exceeds the maximum allowed byte size.", confirmed=True)
                chunks.append(chunk)
            return status, ctype, b"".join(chunks)
        finally:
            conn.close()
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _inject_credentials(info: dict, auth_mode: str, auth_param: str, headers: dict[str, str], query_dict: dict[str, str]) -> None:
    token = str(info.get("access_token") or "")
    if auth_mode == "bearer":
        if not token:
            raise ApiRequestRejected("Missing access token for bearer authentication.")
        headers["Authorization"] = f"Bearer {token}"
    elif auth_mode == "header":
        if not token:
            raise ApiRequestRejected("Missing access token for header authentication.")
        headers[auth_param] = token
    elif auth_mode == "query_param":
        if not token:
            raise ApiRequestRejected("Missing access token for query_param authentication.")
        query_dict[auth_param] = token
    elif auth_mode == "basic":
        user = str(info.get("user") or "")
        pwd = str(info.get("password") or "")
        if not user and not pwd:
            raise ApiRequestRejected("Missing username/password for basic authentication.")
        b64 = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {b64}"


def execute_api_request(
    info: dict,
    spec_json: str,
    allowed_prefixes: list[str],
    *,
    timeout_seconds: float = 15.0,
    max_rows: int = 5000,
    max_bytes: int = 2 * 1024 * 1024,
    cancelled=None,
    _allow_private: bool = False,
    _allow_http: bool = False,
) -> dict:
    """Execute one validated, credential-injected read-only HTTP API request."""
    started = time.monotonic()
    deadline = started + max(1.0, float(timeout_seconds))
    raw_base = str(info.get("base_url") or "").strip()
    if _allow_http and raw_base.startswith("http://"):
        base_url = raw_base.rstrip("/")
        use_https = False
    else:
        base_url = validate_base_url(raw_base)
        use_https = True
    auth_mode, auth_param = validate_auth(info)
    allow_post = parse_bool(info.get("allow_post"), default=False)
    canonical = validate_request_spec(
        spec_json, allowed_prefixes,
        allow_post=allow_post, auth_mode=auth_mode, auth_param=auth_param,
    )
    spec = json.loads(canonical)
    parsed = urlsplit(base_url)
    host = parsed.hostname
    port = parsed.port or (443 if use_https else 80)
    ip_addrs = _resolve_public_ips(
        host, port, allow_private=_allow_private,
        timeout_seconds=min(5.0, max(0.5, deadline - time.monotonic())),
    )

    base_path = (parsed.path or "").rstrip("/")
    req_path = base_path + spec["path"]
    query_dict = dict(spec.get("query") or {})
    sanitized_qs = ("?" + urlencode(sorted(query_dict.items()))) if query_dict else ""
    query_label = f"{spec['method']} {spec['path']}{sanitized_qs}"

    headers = {
        "Accept": "application/json, text/csv;q=0.8, */*;q=0.1",
        "User-Agent": "Trellum-Assistant-API/1.0",
    }
    _inject_credentials(info, auth_mode, auth_param, headers, query_dict)

    body_bytes = None
    if spec.get("body") is not None:
        body_bytes = json.dumps(spec["body"], allow_nan=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    outbound_qs = ("?" + urlencode(sorted(query_dict.items()))) if query_dict else ""
    target = f"{req_path}{outbound_qs}"
    secrets = _secrets_to_scrub(info)

    try:
        status, ctype, raw_bytes = _send_https(
            host=host, port=port, ip_addrs=ip_addrs, method=spec["method"], target=target,
            headers=headers, body_bytes=body_bytes, deadline=deadline,
            max_raw_bytes=max_bytes * 2, cancelled=cancelled, use_https=use_https,
        )
    except (ApiRequestRejected, ApiExecutionError):
        raise
    except (TimeoutError, socket.timeout) as exc:
        raise ApiExecutionError("API request timed out.", confirmed=True) from exc
    except OSError as exc:
        raise ApiExecutionError(_scrub_text(f"API connection failed: {type(exc).__name__}", secrets), confirmed=True) from exc

    if status < 200 or status >= 300:
        raise ApiExecutionError(f"API returned HTTP {status}.", confirmed=True)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    return _normalize_tabular(
        raw_bytes, ctype, query_label=query_label,
        max_rows=max_rows, max_bytes=max_bytes, secrets=secrets, elapsed_ms=elapsed_ms,
        json_path=spec.get("json_path"),
    )


def probe_api_source(info: dict, *, timeout_seconds: float = 10.0, _allow_private: bool = False, _allow_http: bool = False) -> tuple[bool, str]:
    """Bounded connection check for Data Sources settings page."""
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    raw_base = str(info.get("base_url") or "").strip()
    if _allow_http and raw_base.startswith("http://"):
        base_url = raw_base.rstrip("/")
        use_https = False
    else:
        base_url = validate_base_url(raw_base)
        use_https = True
    auth_mode, auth_param = validate_auth(info)

    headers = {"Accept": "application/json, */*;q=0.1", "User-Agent": "Trellum-Probe/1.0"}
    query_dict: dict[str, str] = {}
    _inject_credentials(info, auth_mode, auth_param, headers, query_dict)

    parsed = urlsplit(base_url)
    host = parsed.hostname
    port = parsed.port or (443 if use_https else 80)
    ip_addrs = _resolve_public_ips(
        host, port, allow_private=_allow_private,
        timeout_seconds=min(5.0, max(0.5, deadline - time.monotonic())),
    )

    req_path = parsed.path or "/"
    target = req_path + (("?" + urlencode(sorted(query_dict.items()))) if query_dict else "")
    status, _, _ = _send_https(
        host=host, port=port, ip_addrs=ip_addrs, method="GET", target=target,
        headers=headers, body_bytes=None, deadline=deadline,
        max_raw_bytes=65536, use_https=use_https,
    )
    if 200 <= status < 300:
        return True, f"Connected (HTTP {status})."
    if status in (401, 403):
        return False, f"Authentication rejected (HTTP {status})."
    if status == 404:
        if auth_mode == "none":
            return True, "Host reachable and TLS verified (base URL returned HTTP 404 — normal for versioned API roots)."
        return False, "Host reachable (HTTP 404 on base URL), so credentials could not be verified. Check your base URL or credentials."
    return False, f"API returned HTTP {status}."
