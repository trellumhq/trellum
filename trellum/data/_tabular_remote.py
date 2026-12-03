"""Cloud sheet/file connectors (Google Sheets and OneDrive/SharePoint) for assistant tabular sources."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

from trellum.data._tabular_common import (
    _AMBIGUOUS_PCT,
    _HOST_RE,
    _TENANT_RE,
    MAX_COLUMNS,
    MAX_DESCRIBE_SHEETS,
    MAX_FILE_BYTES,
    SUPPORTED_FILE_EXTS,
    TabularExecutionError,
    TabularRequestRejected,
    _check_deadline,
    _coerce_csv_cell,
    _dedupe_headers,
    _infer_type,
    _pack_rows,
    _scrub,
    sheet_permitted,
)


def _col_letter(n: int) -> str:
    """1-based column index to A1 notation (200 -> GR)."""
    chars = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(65 + rem))
    return "".join(reversed(chars))


_MAX_A1_COL = _col_letter(MAX_COLUMNS)  # "GR"


def _open_google_spreadsheet(
    info: dict,
    *,
    timeout_seconds: float = 15.0,
    allow_credentials_path: bool = False,
    allow_adc: bool = False,
):
    creds_json = info.get("credentials_json")
    creds_path = info.get("credentials_path")
    if not creds_json and not (creds_path and allow_credentials_path) and not allow_adc:
        raise TabularRequestRejected(
            "Google Sheets assistant reads require inline service-account credentials_json on the data source."
        )
    sheet_ref = str(info.get("path") or "").strip()
    if not sheet_ref:
        raise TabularRequestRejected("Google Sheets source has no spreadsheet URL or ID configured.")

    import gspread

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets.readonly",
        "https://www.googleapis.com/auth/drive.readonly",
    ]
    if creds_json:
        from google.oauth2.service_account import Credentials
        parsed = json.loads(creds_json) if isinstance(creds_json, str) else creds_json
        creds = Credentials.from_service_account_info(parsed, scopes=scopes)
    elif creds_path and allow_credentials_path:
        from google.oauth2.service_account import Credentials
        creds = Credentials.from_service_account_file(str(creds_path), scopes=scopes)
    else:
        import google.auth
        creds, _ = google.auth.default(scopes=scopes)
    gc = gspread.authorize(creds)
    if hasattr(gc, "set_timeout"):
        gc.set_timeout(max(1.0, min(float(timeout_seconds), 15.0)))
    return gc.open_by_url(sheet_ref) if sheet_ref.startswith("http") else gc.open_by_key(sheet_ref)


def _run_google_sheets(
    ss,
    *,
    action: str,
    allowed_sheets: list[str],
    spec: dict,
    query_label: str,
    secrets: list[str],
    started: float,
    deadline: float,
    max_bytes: int,
    cancelled=None,
) -> dict:
    _check_deadline(deadline, cancelled, "Google Sheets read")
    worksheets = ss.worksheets()
    permitted = [ws for ws in worksheets if sheet_permitted(ws.title, allowed_sheets)]
    if not permitted:
        raise TabularRequestRejected("No permitted worksheets were found in this Google Sheet.")

    if action == "describe":
        meta_rows: list[list] = []
        for ws in permitted[:MAX_DESCRIBE_SHEETS]:
            _check_deadline(deadline, cancelled, "Google Sheets describe")
            sample = ws.get_values(f"A1:{_MAX_A1_COL}101")
            if not sample or not sample[0]:
                meta_rows.append([ws.title, "(empty sheet)", "empty", 0])
                continue
            headers = _dedupe_headers(sample[0], secrets)
            data_sample = [r for r in sample[1:] if any(str(c).strip() for c in r)]
            row_info = len(data_sample) if len(sample) < 101 else f"100+ (grid {max(0, (ws.row_count or 1) - 1)})"
            for idx, col in enumerate(headers):
                vals = [_coerce_csv_cell(r[idx], secrets) if idx < len(r) else None for r in data_sample[:50]]
                meta_rows.append([ws.title, col, _infer_type(vals), row_info])
        return _pack_rows(
            ["sheet", "column_name", "data_type", "sampled_rows"],
            iter(meta_rows), selected_cols=None, offset=0, limit=2000,
            max_bytes=max_bytes, query_label=query_label, secrets=secrets,
            started=started, deadline=deadline, cancelled=cancelled,
        )

    requested = spec.get("sheet")
    if requested and requested != "*":
        matches = [ws for ws in permitted if ws.title == requested]
        if not matches:
            raise TabularRequestRejected(
                f"Worksheet {requested!r} was not found or is not permitted. "
                f"Permitted worksheets: {', '.join(ws.title for ws in permitted[:10])}."
            )
        ws = matches[0]
    else:
        ws = permitted[0]

    _check_deadline(deadline, cancelled, "Google Sheets read")
    header_rows = ws.get_values(f"A1:{_MAX_A1_COL}1")
    label = query_label if f"sheet={ws.title}" in query_label else f"{query_label} [sheet={ws.title}]"
    if not header_rows or not header_rows[0]:
        return {
            "columns": ["value"], "rows": [], "truncated": False,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "query": _scrub(label, secrets),
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }
    headers = _dedupe_headers(header_rows[0], secrets)
    _check_deadline(deadline, cancelled, "Google Sheets read")
    start_row = 2 + spec["offset"]
    end_row = start_row + spec["limit"]  # +1 sentinel row for truncation detection
    window = ws.get_values(f"A{start_row}:{_MAX_A1_COL}{end_row}")
    return _pack_rows(
        headers, iter(window),
        selected_cols=spec.get("columns"), offset=0, limit=spec["limit"],
        max_bytes=max_bytes, query_label=label,
        secrets=secrets, started=started, deadline=deadline, cancelled=cancelled, coerce_strings=True,
    )


def normalize_sharepoint_site_ref(raw_site_url: str) -> str:
    """Normalize either 'https://host/sites/foo' or 'host:/sites/foo' into validated Graph site ref."""
    cleaned = str(raw_site_url or "").strip().rstrip("/")
    if not cleaned or len(cleaned) > 512 or any(ord(c) < 32 or c.isspace() for c in cleaned):
        raise TabularRequestRejected("SharePoint site_url is invalid.")
    if "?" in cleaned or "#" in cleaned or "\\" in cleaned or _AMBIGUOUS_PCT.search(cleaned):
        raise TabularRequestRejected("SharePoint site_url must not contain query strings, fragments, or traversal encodings.")

    if cleaned.startswith("https://"):
        parsed = urlsplit(cleaned)
        if not parsed.hostname or parsed.username or parsed.password or parsed.port:
            raise TabularRequestRejected("SharePoint site_url must be a valid https:// host without credentials or custom port.")
        host = parsed.hostname.lower()
        site_path = (parsed.path or "").rstrip("/")
    elif cleaned.startswith("http://"):
        raise TabularRequestRejected("SharePoint site_url must use https://.")
    else:
        if "://" in cleaned:
            raise TabularRequestRejected("SharePoint site_url must use https:// or host:/sites/<name>.")
        if ":" in cleaned:
            host, _, site_path = cleaned.partition(":")
            host = host.strip().lower()
            site_path = site_path.strip().rstrip("/")
        else:
            host, site_path = cleaned.lower(), ""

    if not _HOST_RE.fullmatch(host) or "." not in host:
        raise TabularRequestRejected("SharePoint site_url hostname is invalid.")
    if site_path:
        if not site_path.startswith("/") or "//" in site_path:
            raise TabularRequestRejected("SharePoint site_url path is invalid.")
        decoded = unquote(site_path)
        if any(seg in (".", "..") for seg in site_path.split("/")) or any(seg in (".", "..") for seg in decoded.split("/")):
            raise TabularRequestRejected("SharePoint site_url must not contain relative path segments.")
        return f"{host}:{quote(site_path, safe='/')}"
    return host


def _validate_onedrive_file_path(file_path: str) -> tuple[str, str]:
    cleaned = str(file_path or "").strip()
    if (not cleaned or len(cleaned) > 512 or "?" in cleaned or "#" in cleaned or "\\" in cleaned
            or any(ord(c) < 32 for c in cleaned) or _AMBIGUOUS_PCT.search(cleaned)):
        raise TabularRequestRejected("OneDrive file path is invalid.")
    norm = cleaned if cleaned.startswith("/") else "/" + cleaned
    if "//" in norm:
        raise TabularRequestRejected("OneDrive file path must not contain empty segments.")
    decoded = unquote(norm)
    if any(seg in (".", "..") for seg in norm.split("/")) or any(seg in (".", "..") for seg in decoded.split("/")):
        raise TabularRequestRejected("OneDrive file path must not contain relative segments.")
    ext = os.path.splitext(norm)[1].lower()
    if ext not in SUPPORTED_FILE_EXTS:
        raise TabularRequestRejected(f"Unsupported OneDrive file extension {ext!r}. Supported: .xlsx, .csv, .parquet.")
    return quote(norm, safe="/"), ext


def _acquire_onedrive_site_token(sess, info: dict, deadline: float, cancelled) -> tuple[str, str, str, str]:
    import msal

    tenant_id = str(info.get("tenant_id") or "").strip()
    client_id = str(info.get("client_id") or "").strip()
    client_secret = str(info.get("client_secret") or "").strip()
    raw_site_url = str(info.get("site_url") or "").strip()
    raw_path = str(info.get("path") or "").strip()
    if not (tenant_id and client_id and client_secret and raw_site_url and raw_path):
        raise TabularRequestRejected(
            "OneDrive/SharePoint assistant reads require tenant_id, client_id, client_secret, site_url, and file path."
        )
    if not _TENANT_RE.fullmatch(tenant_id):
        raise TabularRequestRejected("OneDrive tenant_id is invalid.")
    site_ref = normalize_sharepoint_site_ref(raw_site_url)
    encoded_path, ext = _validate_onedrive_file_path(raw_path)

    _check_deadline(deadline, cancelled, "OneDrive auth")
    app = msal.ConfidentialClientApplication(
        client_id,
        authority=f"https://login.microsoftonline.com/{tenant_id}",
        client_credential=client_secret,
        http_client=sess,
        timeout=min(max(1.0, deadline - time.monotonic()), 15.0),
    )
    token = ((app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"]) or {}).get("access_token"))
    if not token:
        raise TabularExecutionError("OneDrive/SharePoint authentication failed.", confirmed=True)

    _check_deadline(deadline, cancelled, "SharePoint site lookup")
    site_resp = sess.get(
        f"https://graph.microsoft.com/v1.0/sites/{site_ref}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=min(max(1.0, deadline - time.monotonic()), 15.0),
        allow_redirects=False,
    )
    if site_resp.status_code != 200:
        raise TabularExecutionError(f"SharePoint site lookup returned HTTP {site_resp.status_code}.", confirmed=True)
    site_id = str((site_resp.json() or {}).get("id") or "").strip()
    if not site_id or "/" in site_id or "\\" in site_id or ".." in site_id:
        raise TabularExecutionError("SharePoint site response did not include a valid site id.", confirmed=True)
    return token, site_id, encoded_path, ext


def _download_onedrive_redirect(loc: str, *, deadline: float, cancelled) -> bytes:
    from trellum.data.assistant_http_api import (
        ApiExecutionError,
        ApiRequestRejected,
        _resolve_public_ips,
        _send_https,
    )

    parsed_loc = urlsplit(loc)
    if parsed_loc.scheme != "https" or not parsed_loc.hostname or parsed_loc.username or parsed_loc.password:
        raise TabularExecutionError("OneDrive download redirect target was rejected.", confirmed=True)
    try:
        port = parsed_loc.port or 443
    except ValueError as exc:
        raise TabularExecutionError("OneDrive download redirect target was rejected.", confirmed=True) from exc
    try:
        ip_addrs = _resolve_public_ips(
            parsed_loc.hostname,
            port,
            allow_private=False,
            timeout_seconds=min(5.0, max(0.5, deadline - time.monotonic())),
        )
        target = (parsed_loc.path or "/") + (("?" + parsed_loc.query) if parsed_loc.query else "")
        status, _, raw_bytes = _send_https(
            host=parsed_loc.hostname, port=port, ip_addrs=ip_addrs, method="GET", target=target,
            headers={"User-Agent": "Trellum-Assistant-Tabular/1.0"}, body_bytes=None,
            deadline=deadline, max_raw_bytes=MAX_FILE_BYTES, cancelled=cancelled,
            use_https=True, read_body=True, allow_redirects=False,
        )
    except ApiRequestRejected as exc:
        raise TabularExecutionError("OneDrive download redirect target was rejected.", confirmed=True) from exc
    except ApiExecutionError as exc:
        raise TabularExecutionError(str(exc), confirmed=exc.confirmed, cancelled=exc.cancelled) from exc
    if status != 200:
        raise TabularExecutionError(f"OneDrive file download returned HTTP {status}.", confirmed=True)
    return raw_bytes


def _stream_onedrive_response(resp, *, deadline: float, cancelled) -> bytes:
    if resp.status_code != 200:
        raise TabularExecutionError(f"OneDrive file download returned HTTP {resp.status_code}.", confirmed=True)
    cl = resp.headers.get("Content-Length")
    if cl and cl.isdigit() and int(cl) > MAX_FILE_BYTES:
        raise TabularExecutionError("OneDrive file exceeds the 50 MiB assistant read limit.", confirmed=True)
    chunks = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        _check_deadline(deadline, cancelled, "OneDrive download")
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_FILE_BYTES:
            raise TabularExecutionError("OneDrive file exceeds the 50 MiB assistant read limit.", confirmed=True)
        chunks.append(chunk)
    return b"".join(chunks)


def _download_onedrive_content(info: dict, *, deadline: float, cancelled=None) -> tuple[bytes, str, list[str]]:
    import requests

    sess = requests.Session()
    sess.trust_env = False
    try:
        token, site_id, encoded_path, ext = _acquire_onedrive_site_token(sess, info, deadline, cancelled)
        content_url = f"https://graph.microsoft.com/v1.0/sites/{quote(site_id, safe='')}/drive/root:{encoded_path}:/content"
        _check_deadline(deadline, cancelled, "OneDrive download")
        init_resp = sess.get(
            content_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=min(max(1.0, deadline - time.monotonic()), 15.0),
            allow_redirects=False,
            stream=True,
        )
        try:
            if init_resp.status_code in (301, 302, 303, 307, 308):
                loc = str(init_resp.headers.get("Location") or "").strip()
                init_resp.close()
                return _download_onedrive_redirect(loc, deadline=deadline, cancelled=cancelled), ext, [token]
            with init_resp as resp:
                return _stream_onedrive_response(resp, deadline=deadline, cancelled=cancelled), ext, [token]
        finally:
            try:
                init_resp.close()
            except Exception:
                pass
    finally:
        sess.close()
