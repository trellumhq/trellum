"""Bounded, read-only tabular file, Google Sheets, and OneDrive/SharePoint execution.

Standalone framework module: never imports Django or portal code.
Credentials (Google service account JSON, Microsoft Entra client secret, and
Graph bearer tokens) stay strictly inside the worker and are scrubbed from all
output, column names, and error text. Files and cloud downloads are size-bounded,
deadline-enforced, and streamed without trusting proxy environment variables.
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import stat
import time
from datetime import date, datetime, time as dt_time, timezone
from decimal import Decimal
from urllib.parse import quote, quote_plus, unquote, urlsplit

MAX_SHEETS = 100
MAX_COLUMNS = 200
MAX_SHEET_NAME_LEN = 128
MAX_OFFSET = 100_000
MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MiB hard ceiling for file/cloud downloads
MAX_DESCRIBE_SHEETS = 25
SUPPORTED_FILE_EXTS = frozenset({".csv", ".xlsx", ".parquet"})
TABULAR_SOURCE_TYPES = frozenset({"file", "google_sheets", "onedrive"})

_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,127}\Z")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
_AMBIGUOUS_PCT = re.compile(r"%(?:2e|2f|5c|25|0[0-9a-f]|1[0-9a-f]|7f)", re.IGNORECASE)


class TabularRequestRejected(ValueError):
    """Input, sheet grant, or file policy rejected before execution."""


class TabularExecutionError(RuntimeError):
    """Confirmed or unconfirmed tabular read failure."""

    def __init__(self, message: str, *, confirmed: bool = False, cancelled: bool = False):
        super().__init__(message)
        self.confirmed = confirmed
        self.cancelled = cancelled


def _check_deadline(deadline: float, cancelled=None, label: str = "Tabular read") -> None:
    if cancelled and cancelled():
        raise TabularExecutionError(f"{label} cancelled.", confirmed=True, cancelled=True)
    if time.monotonic() > deadline:
        raise TabularExecutionError(f"{label} timed out.", confirmed=True)


def validate_sheet_targets(targets) -> list[str]:
    """Validate 1-100 distinct sheet names or '*' wildcard for a tabular source."""
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_SHEETS:
        raise TabularRequestRejected("Provide 1-100 allowed sheet names (or '*' for all sheets / single-file CSV/Parquet).")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in targets:
        if not isinstance(raw, str):
            raise TabularRequestRejected("Each allowed sheet name must be a string.")
        name = raw.strip()
        if not name or len(name) > MAX_SHEET_NAME_LEN or any(ord(c) < 32 for c in name):
            raise TabularRequestRejected("Allowed sheet names must be 1-128 printable characters without control characters.")
        if name in seen:
            raise TabularRequestRejected(f"Duplicate allowed sheet name: {name!r}.")
        seen.add(name)
        cleaned.append(name)
    return cleaned


def sheet_permitted(sheet: str, allowed_sheets: list[str]) -> bool:
    return "*" in allowed_sheets or sheet in allowed_sheets


def validate_tabular_request(spec_or_json, allowed_sheets: list[str], *, max_rows: int = 5000) -> str:
    """Validate and canonicalize a tabular read request into compact JSON."""
    allowed = validate_sheet_targets(allowed_sheets)
    if isinstance(spec_or_json, str):
        if len(spec_or_json.encode("utf-8")) > 16384:
            raise TabularRequestRejected("Tabular request specification is too large.")
        try:
            spec = json.loads(spec_or_json)
        except ValueError as exc:
            raise TabularRequestRejected("Tabular request specification must be valid JSON.") from exc
    elif isinstance(spec_or_json, dict):
        spec = spec_or_json
    else:
        raise TabularRequestRejected("Tabular request specification must be an object.")

    if not isinstance(spec, dict) or not set(spec) <= {"sheet", "columns", "limit", "offset"}:
        raise TabularRequestRejected("Tabular read accepts only sheet, columns, limit, and offset.")

    sheet = spec.get("sheet")
    if sheet is not None:
        if not isinstance(sheet, str):
            raise TabularRequestRejected("sheet must be a string.")
        sheet = sheet.strip()
        if not sheet:
            sheet = None
        else:
            if len(sheet) > MAX_SHEET_NAME_LEN or any(ord(c) < 32 for c in sheet):
                raise TabularRequestRejected("Invalid sheet name.")
            if sheet != "*" and not sheet_permitted(sheet, allowed):
                raise TabularRequestRejected("Requested sheet is outside the granted sheet allowlist.")

    columns = spec.get("columns")
    clean_cols: list[str] | None = None
    if columns is not None:
        if not isinstance(columns, list) or not 1 <= len(columns) <= MAX_COLUMNS:
            raise TabularRequestRejected("columns must be a list of 1-200 column names.")
        clean_cols = []
        seen_cols: set[str] = set()
        for col in columns:
            if not isinstance(col, str) or not col.strip() or len(col) > 128 or any(ord(c) < 32 for c in col):
                raise TabularRequestRejected("Each column name must be a non-empty string up to 128 characters.")
            c = col.strip()
            if c not in seen_cols:
                seen_cols.add(c)
                clean_cols.append(c)

    raw_limit = spec.get("limit")
    if raw_limit is None:
        limit = max_rows
    elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not 1 <= raw_limit <= max_rows:
        raise TabularRequestRejected(f"limit must be an integer between 1 and {max_rows}.")
    else:
        limit = raw_limit

    raw_offset = spec.get("offset")
    if raw_offset is None:
        offset = 0
    elif isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or not 0 <= raw_offset <= MAX_OFFSET:
        raise TabularRequestRejected(f"offset must be an integer between 0 and {MAX_OFFSET}.")
    else:
        offset = raw_offset

    canonical: dict = {"limit": limit, "offset": offset}
    if sheet is not None:
        canonical["sheet"] = sheet
    if clean_cols is not None:
        canonical["columns"] = clean_cols
    return json.dumps(canonical, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _secrets_to_scrub(info: dict, extra: list[str] | None = None) -> list[str]:
    vals: list[str] = []
    seen: set[str] = set()

    def _add(s: str):
        if s and len(s) >= 4 and s not in seen:
            seen.add(s)
            vals.append(s)

    for key in ("client_secret", "credentials_json", "access_token", "password"):
        raw = info.get(key)
        if not raw:
            continue
        if isinstance(raw, dict):
            for k in ("private_key", "private_key_id", "client_secret"):
                v = str(raw.get(k) or "")
                _add(v)
        else:
            s = str(raw)
            _add(s)
            _add(quote(s, safe=""))
            _add(quote_plus(s))
            if key == "credentials_json":
                try:
                    parsed = json.loads(s)
                    if isinstance(parsed, dict):
                        for k in ("private_key", "private_key_id", "client_secret"):
                            _add(str(parsed.get(k) or ""))
                except ValueError:
                    pass
    for item in extra or ():
        _add(item)
    return vals


def _scrub(text: str, secrets: list[str]) -> str:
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
        return value if (not math.isnan(value) and not math.isinf(value)) else None
    if isinstance(value, Decimal):
        f = float(value)
        return f if (not math.isnan(f) and not math.isinf(f)) else None
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return _scrub(value.decode("utf-8", errors="replace")[:4096], secrets)
    if isinstance(value, str):
        return _scrub(value[:4096], secrets)
    if hasattr(value, "item") and callable(value.item):
        try:
            return _scalar(value.item(), secrets)
        except Exception:
            pass
    if str(value) in ("NaT", "<NA>", "nan", "NaN"):
        return None
    raw = json.dumps(value, default=str, ensure_ascii=True)
    return _scrub(raw[:4096], secrets)


def _infer_type(values: list) -> str:
    non_null = [v for v in values if v is not None and v != ""]
    if not non_null:
        return "empty"
    if all(isinstance(v, bool) for v in non_null):
        return "boolean"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
        return "integer"
    if all(isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) for v in non_null):
        return "number"
    if all(isinstance(v, (date, datetime)) for v in non_null):
        return "date"
    nums = 0
    for v in non_null:
        if isinstance(v, str):
            try:
                float(v.replace(",", ""))
                nums += 1
            except ValueError:
                pass
    if nums == len(non_null):
        return "number"
    return "text"


def _dedupe_headers(raw_headers: list, secrets: list[str] | None = None) -> list[str]:
    """Produce guaranteed-unique, secret-scrubbed column names."""
    out: list[str] = []
    used: set[str] = set()
    sec = secrets or []
    for idx, h in enumerate(raw_headers[:MAX_COLUMNS]):
        base = _scrub(str(h), sec).strip()[:120] if h is not None else ""
        if not base:
            base = f"col_{idx + 1}"
        name = base
        suffix = 2
        while name in used:
            name = f"{base[:112]}_{suffix}"
            suffix += 1
        used.add(name)
        out.append(name)
    return out


def _coerce_csv_cell(val: str, secrets: list[str]):
    s = val.strip()
    if s == "":
        return None
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if not (len(s) > 1 and s[0] == "0" and s[1].isdigit()):
        try:
            if s.isdigit() or (s[0] == "-" and s[1:].isdigit()):
                return int(s)
        except Exception:
            pass
        try:
            f = float(s)
            if not math.isnan(f) and not math.isinf(f) and "." in s:
                return f
        except ValueError:
            pass
    return _scrub(val[:4096], secrets)


def _pack_rows(
    headers: list[str],
    row_iter,
    *,
    selected_cols: list[str] | None,
    offset: int,
    limit: int,
    max_bytes: int,
    query_label: str,
    secrets: list[str],
    started: float,
    deadline: float,
    cancelled=None,
    coerce_strings: bool = False,
) -> dict:
    if selected_cols is not None:
        missing = [c for c in selected_cols if c not in headers]
        if missing:
            raise TabularRequestRejected(f"Unknown column(s): {', '.join(missing[:10])}.")
        indices = [headers.index(c) for c in selected_cols]
        columns = list(selected_cols)
    else:
        indices = list(range(len(headers)))
        columns = list(headers)

    rows_out: list[list] = []
    truncated = False
    result = {
        "columns": columns,
        "rows": rows_out,
        "truncated": False,
        "elapsed_ms": 999999,
        "query": _scrub(query_label, secrets),
        "executed_at": datetime.now(timezone.utc).isoformat(),
    }
    used = len(json.dumps(result, allow_nan=False).encode("utf-8"))
    seen_data = 0

    for raw_row in row_iter:
        if seen_data % 256 == 0:
            _check_deadline(deadline, cancelled)
        if seen_data < offset:
            seen_data += 1
            continue
        if len(rows_out) >= limit:
            truncated = True
            break
        row = []
        row_len = len(raw_row)
        for idx in indices:
            cell = raw_row[idx] if idx < row_len else None
            if coerce_strings and isinstance(cell, str):
                row.append(_coerce_csv_cell(cell, secrets))
            else:
                row.append(_scalar(cell, secrets))
        row_size = len(json.dumps(row, allow_nan=False).encode("utf-8")) + (2 if rows_out else 0)
        if used + row_size > max_bytes:
            truncated = True
            break
        used += row_size
        rows_out.append(row)
        seen_data += 1

    result["truncated"] = truncated
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


# ── Local / downloaded bytes readers (CSV, Excel .xlsx, Parquet) ────────────


def _read_local_file_safe(resolved: str) -> bytes:
    """Open regular local file with O_NOFOLLOW|O_NONBLOCK to prevent symlink/FIFO races."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError as exc:
        raise TabularExecutionError("Configured file data source could not be opened.", confirmed=True) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TabularRequestRejected("File data source must be a regular file.")
        if st.st_size > MAX_FILE_BYTES:
            raise TabularExecutionError("File data source exceeds the 50 MiB assistant read limit.", confirmed=True)
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise TabularExecutionError("File data source exceeds the 50 MiB assistant read limit.", confirmed=True)
    return raw


def _describe_csv_bytes(raw: bytes, *, query_label: str, secrets: list[str], started: float, deadline: float, max_bytes: int, cancelled=None) -> dict:
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return {
            "columns": ["sheet", "column_name", "data_type", "row_count"],
            "rows": [], "truncated": False,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "query": _scrub(query_label, secrets), "executed_at": datetime.now(timezone.utc).isoformat(),
        }
    headers = _dedupe_headers(header, secrets)
    samples: list[list] = []
    total_rows = 0
    for row in reader:
        if total_rows % 1024 == 0:
            _check_deadline(deadline, cancelled, "CSV describe")
        total_rows += 1
        if len(samples) < 50:
            samples.append(row)
    meta_rows = []
    for idx, col in enumerate(headers):
        col_vals = [_coerce_csv_cell(r[idx], secrets) if idx < len(r) else None for r in samples]
        meta_rows.append(["default", col, _infer_type(col_vals), total_rows])
    return _pack_rows(
        ["sheet", "column_name", "data_type", "row_count"],
        iter(meta_rows),
        selected_cols=None, offset=0, limit=2000, max_bytes=max_bytes,
        query_label=query_label, secrets=secrets, started=started, deadline=deadline, cancelled=cancelled,
    )


def _read_csv_bytes(raw: bytes, *, spec: dict, query_label: str, secrets: list[str], started: float, deadline: float, max_bytes: int, cancelled=None) -> dict:
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return {
            "columns": ["value"], "rows": [], "truncated": False,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "query": _scrub(query_label, secrets), "executed_at": datetime.now(timezone.utc).isoformat(),
        }
    headers = _dedupe_headers(header, secrets)
    return _pack_rows(
        headers, reader,
        selected_cols=spec.get("columns"), offset=spec["offset"], limit=spec["limit"],
        max_bytes=max_bytes, query_label=query_label, secrets=secrets, started=started,
        deadline=deadline, cancelled=cancelled, coerce_strings=True,
    )


def _describe_excel_bytes(raw: bytes, allowed_sheets: list[str], *, query_label: str, secrets: list[str], started: float, deadline: float, max_bytes: int, cancelled=None) -> dict:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        permitted = [name for name in wb.sheetnames if sheet_permitted(name, allowed_sheets)][:MAX_DESCRIBE_SHEETS]
        meta_rows: list[list] = []
        for name in permitted:
            _check_deadline(deadline, cancelled, "Workbook describe")
            ws = wb[name]
            it = ws.iter_rows(values_only=True)
            header = next(it, None)
            if not header:
                meta_rows.append([name, "(empty sheet)", "empty", 0])
                continue
            headers = _dedupe_headers(list(header), secrets)
            samples = []
            for _ in range(50):
                r = next(it, None)
                if r is None:
                    break
                samples.append(list(r))
            est_rows = max(len(samples), (ws.max_row - 1) if isinstance(ws.max_row, int) and ws.max_row > 0 else len(samples))
            for idx, col in enumerate(headers):
                col_vals = [r[idx] if idx < len(r) else None for r in samples]
                meta_rows.append([name, col, _infer_type(col_vals), est_rows])
        return _pack_rows(
            ["sheet", "column_name", "data_type", "row_count"],
            iter(meta_rows),
            selected_cols=None, offset=0, limit=2000, max_bytes=max_bytes,
            query_label=query_label, secrets=secrets, started=started, deadline=deadline, cancelled=cancelled,
        )
    finally:
        wb.close()


def _read_excel_bytes(raw: bytes, allowed_sheets: list[str], *, spec: dict, query_label: str, secrets: list[str], started: float, deadline: float, max_bytes: int, cancelled=None) -> dict:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        permitted = [name for name in wb.sheetnames if sheet_permitted(name, allowed_sheets)]
        if not permitted:
            raise TabularRequestRejected("No permitted sheets were found in this workbook.")
        requested = spec.get("sheet")
        if requested and requested != "*":
            if requested not in wb.sheetnames:
                raise TabularRequestRejected(f"Sheet {requested!r} was not found. Permitted sheets: {', '.join(permitted[:10])}.")
            if not sheet_permitted(requested, allowed_sheets):
                raise TabularRequestRejected("Requested sheet is outside the granted sheet allowlist.")
            target_sheet = requested
        else:
            target_sheet = permitted[0]
        ws = wb[target_sheet]
        it = ws.iter_rows(values_only=True)
        header = next(it, None)
        label = query_label if f"sheet={target_sheet}" in query_label else f"{query_label} [sheet={target_sheet}]"
        if not header:
            return {
                "columns": ["value"], "rows": [], "truncated": False,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "query": _scrub(label, secrets),
                "executed_at": datetime.now(timezone.utc).isoformat(),
            }
        headers = _dedupe_headers(list(header), secrets)
        return _pack_rows(
            headers, (list(r) for r in it),
            selected_cols=spec.get("columns"), offset=spec["offset"], limit=spec["limit"],
            max_bytes=max_bytes, query_label=label,
            secrets=secrets, started=started, deadline=deadline, cancelled=cancelled,
        )
    finally:
        wb.close()


def _describe_parquet_bytes(raw: bytes, *, query_label: str, secrets: list[str], started: float, deadline: float, max_bytes: int, cancelled=None) -> dict:
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(io.BytesIO(raw))
    schema = pf.schema_arrow
    total_rows = int(pf.metadata.num_rows) if pf.metadata else 0
    raw_names = [field.name for field in list(schema)[:MAX_COLUMNS]]
    safe_names = _dedupe_headers(raw_names, secrets)
    meta_rows = [
        ["default", safe_names[i], str(field.type), total_rows]
        for i, field in enumerate(list(schema)[:MAX_COLUMNS])
    ]
    return _pack_rows(
        ["sheet", "column_name", "data_type", "row_count"],
        iter(meta_rows),
        selected_cols=None, offset=0, limit=2000, max_bytes=max_bytes,
        query_label=query_label, secrets=secrets, started=started, deadline=deadline, cancelled=cancelled,
    )


def _read_parquet_bytes(raw: bytes, *, spec: dict, query_label: str, secrets: list[str], started: float, deadline: float, max_bytes: int, cancelled=None) -> dict:
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(io.BytesIO(raw))
    all_cols = [field.name for field in list(pf.schema_arrow)[:MAX_COLUMNS]]
    selected = spec.get("columns")
    if selected is not None:
        missing = [c for c in selected if c not in all_cols]
        if missing:
            raise TabularRequestRejected(f"Unknown column(s): {', '.join(missing[:10])}.")
        read_cols = list(selected)
    else:
        read_cols = all_cols
    safe_cols = _dedupe_headers(read_cols, secrets)

    def row_gen():
        for batch in pf.iter_batches(batch_size=1024, columns=read_cols):
            _check_deadline(deadline, cancelled, "Parquet read")
            cols_py = [batch.column(i).to_pylist() for i in range(len(read_cols))]
            for row_idx in range(batch.num_rows):
                yield [cols_py[c][row_idx] for c in range(len(read_cols))]

    return _pack_rows(
        safe_cols, row_gen(),
        selected_cols=None, offset=spec["offset"], limit=spec["limit"],
        max_bytes=max_bytes, query_label=query_label, secrets=secrets,
        started=started, deadline=deadline, cancelled=cancelled,
    )


def _dispatch_bytes(
    ext: str,
    raw: bytes,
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
    if ext in (".csv", ".parquet"):
        # Single-table formats require an explicit whole-file grant ('*').
        if "*" not in allowed_sheets:
            raise TabularRequestRejected("CSV and Parquet sources require '*' in the allowed sheets grant.")
        if ext == ".csv":
            if action == "describe":
                return _describe_csv_bytes(raw, query_label=query_label, secrets=secrets, started=started, deadline=deadline, max_bytes=max_bytes, cancelled=cancelled)
            return _read_csv_bytes(raw, spec=spec, query_label=query_label, secrets=secrets, started=started, deadline=deadline, max_bytes=max_bytes, cancelled=cancelled)
        if action == "describe":
            return _describe_parquet_bytes(raw, query_label=query_label, secrets=secrets, started=started, deadline=deadline, max_bytes=max_bytes, cancelled=cancelled)
        return _read_parquet_bytes(raw, spec=spec, query_label=query_label, secrets=secrets, started=started, deadline=deadline, max_bytes=max_bytes, cancelled=cancelled)
    if ext == ".xlsx":
        if action == "describe":
            return _describe_excel_bytes(raw, allowed_sheets, query_label=query_label, secrets=secrets, started=started, deadline=deadline, max_bytes=max_bytes, cancelled=cancelled)
        return _read_excel_bytes(raw, allowed_sheets, spec=spec, query_label=query_label, secrets=secrets, started=started, deadline=deadline, max_bytes=max_bytes, cancelled=cancelled)
    raise TabularRequestRejected(f"Unsupported tabular file extension {ext!r}. Supported: .csv, .xlsx, .parquet.")


# ── Cloud sheet readers (Google Sheets & OneDrive / SharePoint) ─────────────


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


def _execute_google_sheets(
    info: dict,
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
    allow_credentials_path: bool = False,
    allow_adc: bool = False,
) -> dict:
    remaining = max(1.0, deadline - time.monotonic())
    ss = _open_google_spreadsheet(
        info,
        timeout_seconds=min(remaining, 15.0),
        allow_credentials_path=allow_credentials_path,
        allow_adc=allow_adc,
    )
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
    # Fetch header row separately and ONLY the requested row window (never rows 1..offset!).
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


def _download_onedrive_bytes(info: dict, *, deadline: float, cancelled=None) -> tuple[bytes, str, list[str]]:
    import msal
    import requests
    from trellum.data.assistant_http_api import _resolve_public_ips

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
    sess = requests.Session()
    sess.trust_env = False
    try:
        app = msal.ConfidentialClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            client_credential=client_secret,
            http_client=sess,
            timeout=min(max(1.0, deadline - time.monotonic()), 15.0),
        )
        token_res = app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
        token = (token_res or {}).get("access_token")
        if not token:
            raise TabularExecutionError("OneDrive/SharePoint authentication failed.", confirmed=True)

        extra_secrets = [token]
        headers = {"Authorization": f"Bearer {token}"}

        _check_deadline(deadline, cancelled, "SharePoint site lookup")
        site_resp = sess.get(
            f"https://graph.microsoft.com/v1.0/sites/{site_ref}",
            headers=headers,
            timeout=min(max(1.0, deadline - time.monotonic()), 15.0),
            allow_redirects=False,
        )
        if site_resp.status_code != 200:
            raise TabularExecutionError(f"SharePoint site lookup returned HTTP {site_resp.status_code}.", confirmed=True)
        site_id = str((site_resp.json() or {}).get("id") or "").strip()
        if not site_id or "/" in site_id or "\\" in site_id or ".." in site_id:
            raise TabularExecutionError("SharePoint site response did not include a valid site id.", confirmed=True)

        content_url = f"https://graph.microsoft.com/v1.0/sites/{quote(site_id, safe='')}/drive/root:{encoded_path}:/content"
        _check_deadline(deadline, cancelled, "OneDrive download")
        init_resp = sess.get(
            content_url,
            headers=headers,
            timeout=min(max(1.0, deadline - time.monotonic()), 15.0),
            allow_redirects=False,
            stream=True,
        )
        try:
            if init_resp.status_code in (301, 302, 303, 307, 308):
                loc = str(init_resp.headers.get("Location") or "").strip()
                parsed_loc = urlsplit(loc)
                if parsed_loc.scheme != "https" or not parsed_loc.hostname or parsed_loc.username or parsed_loc.password:
                    raise TabularExecutionError("OneDrive download redirect target was rejected.", confirmed=True)
                _resolve_public_ips(
                    parsed_loc.hostname,
                    parsed_loc.port or 443,
                    allow_private=False,
                    timeout_seconds=min(5.0, max(0.5, deadline - time.monotonic())),
                )
                init_resp.close()
                dl_resp = sess.get(
                    loc,
                    timeout=min(max(1.0, deadline - time.monotonic()), 30.0),
                    allow_redirects=False,
                    stream=True,
                )
            else:
                dl_resp = init_resp

            with dl_resp as resp:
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
                return b"".join(chunks), ext, extra_secrets
        finally:
            try:
                init_resp.close()
            except Exception:
                pass
    finally:
        sess.close()


# ── Public entry points ─────────────────────────────────────────────────────


def describe_tabular_source(
    source_type: str,
    info: dict,
    allowed_sheets: list[str],
    *,
    source_label: str = "",
    timeout_seconds: float = 30.0,
    max_bytes: int = 2 * 1024 * 1024,
    cancelled=None,
    allow_credentials_path: bool = False,
    allow_adc: bool = False,
) -> dict:
    """List permitted sheets/tabs, column names, inferred types, and row counts."""
    started = time.monotonic()
    deadline = started + max(1.0, float(timeout_seconds))
    allowed = validate_sheet_targets(allowed_sheets)
    secrets = _secrets_to_scrub(info)
    label = f"DESCRIBE {source_label or source_type}"

    try:
        if source_type == "file":
            resolved = str(info.get("resolved_path") or "")
            if not resolved:
                raise TabularExecutionError("Configured file data source was not found on disk.", confirmed=True)
            ext = os.path.splitext(resolved)[1].lower()
            if ext not in SUPPORTED_FILE_EXTS:
                raise TabularRequestRejected(f"Unsupported file extension {ext!r}. Supported: .csv, .xlsx, .parquet.")
            raw = _read_local_file_safe(resolved)
            return _dispatch_bytes(
                ext, raw, action="describe", allowed_sheets=allowed, spec={},
                query_label=label, secrets=secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
            )

        if source_type == "google_sheets":
            return _execute_google_sheets(
                info, action="describe", allowed_sheets=allowed, spec={},
                query_label=label, secrets=secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
                allow_credentials_path=allow_credentials_path, allow_adc=allow_adc,
            )

        if source_type == "onedrive":
            raw, ext, extra_secrets = _download_onedrive_bytes(info, deadline=deadline, cancelled=cancelled)
            return _dispatch_bytes(
                ext, raw, action="describe", allowed_sheets=allowed, spec={},
                query_label=label, secrets=secrets + extra_secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
            )

        raise TabularRequestRejected(f"Unsupported tabular source type: {source_type!r}.")
    except (TabularRequestRejected, TabularExecutionError):
        raise
    except ImportError as exc:
        pkg = getattr(exc, "name", "") or "optional reader"
        raise TabularExecutionError(f"Required package ({pkg}) is not installed for {source_type} reads.", confirmed=True) from exc
    except Exception as exc:
        raise TabularExecutionError(_scrub(f"Could not describe {source_type} source ({type(exc).__name__}).", secrets), confirmed=True) from exc


def execute_tabular_request(
    source_type: str,
    info: dict,
    spec_json: str,
    allowed_sheets: list[str],
    *,
    source_label: str = "",
    timeout_seconds: float = 30.0,
    max_rows: int = 5000,
    max_bytes: int = 2 * 1024 * 1024,
    cancelled=None,
    allow_credentials_path: bool = False,
    allow_adc: bool = False,
) -> dict:
    """Read bounded scalar rows from a permitted file, Google Sheet, or OneDrive/SharePoint file."""
    started = time.monotonic()
    deadline = started + max(1.0, float(timeout_seconds))
    allowed = validate_sheet_targets(allowed_sheets)
    canonical = validate_tabular_request(spec_json, allowed, max_rows=max_rows)
    spec = json.loads(canonical)
    secrets = _secrets_to_scrub(info)
    parts = [f"READ {source_label or source_type}"]
    if spec.get("sheet"):
        parts.append(f"sheet={spec['sheet']}")
    if spec.get("offset"):
        parts.append(f"offset={spec['offset']}")
    if spec.get("limit") != max_rows:
        parts.append(f"limit={spec['limit']}")
    label = " ".join(parts)

    try:
        if source_type == "file":
            resolved = str(info.get("resolved_path") or "")
            if not resolved:
                raise TabularExecutionError("Configured file data source was not found on disk.", confirmed=True)
            ext = os.path.splitext(resolved)[1].lower()
            if ext not in SUPPORTED_FILE_EXTS:
                raise TabularRequestRejected(f"Unsupported file extension {ext!r}. Supported: .csv, .xlsx, .parquet.")
            raw = _read_local_file_safe(resolved)
            return _dispatch_bytes(
                ext, raw, action="read", allowed_sheets=allowed, spec=spec,
                query_label=label, secrets=secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
            )

        if source_type == "google_sheets":
            return _execute_google_sheets(
                info, action="read", allowed_sheets=allowed, spec=spec,
                query_label=label, secrets=secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
                allow_credentials_path=allow_credentials_path, allow_adc=allow_adc,
            )

        if source_type == "onedrive":
            raw, ext, extra_secrets = _download_onedrive_bytes(info, deadline=deadline, cancelled=cancelled)
            return _dispatch_bytes(
                ext, raw, action="read", allowed_sheets=allowed, spec=spec,
                query_label=label, secrets=secrets + extra_secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
            )

        raise TabularRequestRejected(f"Unsupported tabular source type: {source_type!r}.")
    except (TabularRequestRejected, TabularExecutionError):
        raise
    except ImportError as exc:
        pkg = getattr(exc, "name", "") or "optional reader"
        raise TabularExecutionError(f"Required package ({pkg}) is not installed for {source_type} reads.", confirmed=True) from exc
    except Exception as exc:
        raise TabularExecutionError(_scrub(f"Could not read {source_type} source ({type(exc).__name__}).", secrets), confirmed=True) from exc
