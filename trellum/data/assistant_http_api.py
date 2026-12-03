"""Bounded, read-only external HTTP API execution for assistant data sources.

Standalone framework module: never imports Django or portal code.
All credentials are injected strictly on outbound requests inside the worker
and scrubbed from responses, column names, metadata, and error text. Redirects
and private, loopback, link-local, or cloud-metadata IP targets are refused.
"""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import math
import socket
import ssl
import threading
import time
from urllib.parse import urlencode, urlsplit

from trellum.data._http_api_helpers import (  # noqa: F401 -- re-exported public/internal helpers
    _AMBIGUOUS_PCT,
    _FORBIDDEN_HEADERS,
    _HEADER_OR_PARAM,
    AUTH_MODES,
    MAX_BODY_BYTES,
    MAX_COLUMNS,
    MAX_PATH_LEN,
    MAX_PREFIXES,
    MAX_QUERY_PARAMS,
    ApiExecutionError,
    ApiRequestRejected,
    _dedupe_columns,
    _extract_records,
    _flatten_record,
    _has_unsafe_path_segments,
    _is_columnar_dict,
    _is_keyed_record_map,
    _normalize_tabular,
    _path_matches_prefix,
    _reject_json_constant,
    _scalar,
    _scrub_text,
    _secrets_to_scrub,
    _select_json_path,
    _transpose_columnar,
    expand_secret_variants,
    parse_bool,
    parse_post_paths,
    scrub_with_variants,
    validate_auth,
    validate_endpoint_prefixes,
    validate_post_paths,
)

_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")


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
    if _has_unsafe_path_segments(parsed.path or ""):
        raise ApiRequestRejected("Base URL path must not contain relative or encoded traversal segments.")
    return cleaned.rstrip("/")


def validate_request_spec(
    spec_or_json,
    allowed_prefixes: list[str],
    *,
    allow_post: bool = False,
    allowed_post_paths=None,
    auth_mode: str = "none",
    auth_param: str = "",
) -> str:
    """Validate and canonicalize an API request spec into compact JSON."""
    prefixes = validate_endpoint_prefixes(allowed_prefixes)
    if isinstance(spec_or_json, str):
        if len(spec_or_json.encode("utf-8")) > MAX_BODY_BYTES + 2048:
            raise ApiRequestRejected("API request specification is too large.")
        try:
            spec = json.loads(spec_or_json, parse_constant=_reject_json_constant)
        except ValueError as exc:
            raise ApiRequestRejected("API request specification must be valid JSON.") from exc
    elif isinstance(spec_or_json, dict):
        spec = spec_or_json
    else:
        raise ApiRequestRejected("API request specification must be an object.")

    if not isinstance(spec, dict) or not set(spec) <= {"method", "path", "query", "body", "json_path"}:
        raise ApiRequestRejected("API request accepts only method, path, query, body, and json_path.")

    post_prefixes: list[str] = validate_post_paths(allowed_post_paths) if parse_bool(allow_post, default=False) else []
    method = str(spec.get("method") or "GET").strip().upper()
    if method == "POST":
        if not post_prefixes:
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
    if method == "POST" and not any(_path_matches_prefix(path, p) for p in post_prefixes):
        raise ApiRequestRejected("Requested POST path is outside the configured allowed_post_paths allowlist.")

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
        elif isinstance(v, int):
            clean_query[k] = str(v)
        elif isinstance(v, float):
            if not math.isfinite(v):
                raise ApiRequestRejected(f"Query parameter {k!r} must be a finite number.")
            clean_query[k] = str(v)
        elif isinstance(v, str) and len(v) <= 1024 and not any(ord(c) < 32 for c in v):
            clean_query[k] = v
        elif v is not None:
            raise ApiRequestRejected(f"Query parameter {k!r} must be a scalar value.")

    body = spec.get("body")
    if body is not None:
        if method != "POST":
            raise ApiRequestRejected("Request body is only allowed for POST requests.")
        if not isinstance(body, dict):
            raise ApiRequestRejected("POST body must be a JSON object.")
        try:
            body_bytes = json.dumps(body, allow_nan=False).encode("utf-8")
        except ValueError as exc:
            raise ApiRequestRejected("POST body must contain only finite JSON values.") from exc
        if len(body_bytes) > MAX_BODY_BYTES:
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
    try:
        return json.dumps(canonical, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise ApiRequestRejected("API request specification must contain only finite JSON values.") from exc


def _resolve_public_ips(host: str, port: int, *, allow_private: bool = False, timeout_seconds: float = 5.0) -> list[str]:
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
            not check_ip.is_global or check_ip.is_multicast or check_ip.is_reserved
            or check_ip.is_private or check_ip.is_loopback or check_ip.is_link_local
            or check_ip.is_unspecified or is_nat64
        ):
            raise ApiRequestRejected("API host resolved to a non-public IP address.")
        if addr not in seen:
            seen.add(addr)
            (v4 if isinstance(check_ip, ipaddress.IPv4Address) else v6).append(addr)
    ips = v4 + v6
    if not ips:
        raise ApiRequestRejected("API host resolved to no permitted IP address.")
    return ips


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
    read_body: bool = True,
    allow_redirects: bool = False,
) -> tuple[int, str, bytes]:
    """Connect directly to validated IPs with SNI/Host header, zero redirects, and end-to-end deadline."""
    sock = _connect_verified_socket(ip_addrs, port, deadline=deadline)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            raise ApiExecutionError("API request timed out.", confirmed=True)
        sock.settimeout(remaining)
        if use_https:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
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
            if not allow_redirects and 300 <= status < 400:
                raise ApiExecutionError("HTTP redirects are not allowed for API data sources.", confirmed=True)
            ctype = resp.getheader("Content-Type", "")
            if not read_body:
                return status, ctype, b""
            chunks, total = [], 0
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


def _prepare_base_url(info: dict, allow_http: bool) -> tuple[str, bool]:
    raw_base = str(info.get("base_url") or "").strip()
    if allow_http and raw_base.startswith("http://"):
        return raw_base.rstrip("/"), False
    return validate_base_url(raw_base), True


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
        headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")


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
    base_url, use_https = _prepare_base_url(info, _allow_http)
    auth_mode, auth_param = validate_auth(info)
    canonical = validate_request_spec(
        spec_json, allowed_prefixes,
        allow_post=parse_bool(info.get("allow_post"), default=False),
        allowed_post_paths=info.get("allowed_post_paths"),
        auth_mode=auth_mode, auth_param=auth_param,
    )
    spec = json.loads(canonical)
    parsed = urlsplit(base_url)
    host = parsed.hostname
    port = parsed.port or (443 if use_https else 80)
    ip_addrs = _resolve_public_ips(host, port, allow_private=_allow_private, timeout_seconds=min(5.0, max(0.5, deadline - time.monotonic())))

    req_path = (parsed.path or "").rstrip("/") + spec["path"]
    query_dict = dict(spec.get("query") or {})
    sanitized_qs = ("?" + urlencode(sorted(query_dict.items()))) if query_dict else ""
    query_label = f"{spec['method']} {spec['path']}{sanitized_qs}"

    headers = {"Accept": "application/json, text/csv;q=0.8, */*;q=0.1", "User-Agent": "Trellum-Assistant-API/1.0"}
    _inject_credentials(info, auth_mode, auth_param, headers, query_dict)
    body_bytes = None
    if spec.get("body") is not None:
        body_bytes = json.dumps(spec["body"], allow_nan=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    outbound_qs = ("?" + urlencode(sorted(query_dict.items()))) if query_dict else ""
    target = f"{req_path}{outbound_qs}"
    secrets = _secrets_to_scrub(info, min_len=4)
    error_secrets = _secrets_to_scrub(info, min_len=1)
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
        raise ApiExecutionError(_scrub_text(f"API connection failed: {type(exc).__name__}", error_secrets), confirmed=True) from exc

    if status < 200 or status >= 300:
        raise ApiExecutionError(f"API returned HTTP {status}.", confirmed=True)

    return _normalize_tabular(
        raw_bytes, ctype, query_label=_scrub_text(query_label, error_secrets),
        max_rows=max_rows, max_bytes=max_bytes, secrets=secrets,
        elapsed_ms=int((time.monotonic() - started) * 1000), json_path=spec.get("json_path"),
    )


def probe_api_source(info: dict, *, timeout_seconds: float = 10.0, _allow_private: bool = False, _allow_http: bool = False) -> tuple[bool, str]:
    """Bounded connection check for Data Sources settings page."""
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    base_url, use_https = _prepare_base_url(info, _allow_http)
    auth_mode, auth_param = validate_auth(info)

    headers = {"Accept": "application/json, */*;q=0.1", "User-Agent": "Trellum-Probe/1.0"}
    query_dict: dict[str, str] = {}
    _inject_credentials(info, auth_mode, auth_param, headers, query_dict)

    parsed = urlsplit(base_url)
    host = parsed.hostname
    port = parsed.port or (443 if use_https else 80)
    ip_addrs = _resolve_public_ips(host, port, allow_private=_allow_private, timeout_seconds=min(5.0, max(0.5, deadline - time.monotonic())))

    target = (parsed.path or "/") + (("?" + urlencode(sorted(query_dict.items()))) if query_dict else "")
    status, _, _ = _send_https(
        host=host, port=port, ip_addrs=ip_addrs, method="GET", target=target,
        headers=headers, body_bytes=None, deadline=deadline, max_raw_bytes=65536,
        use_https=use_https, read_body=False,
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
