"""Shared validation, scrubbing, scalar coercion, and row packing for assistant tabular reads."""
from __future__ import annotations

import json
import math
import re
import time
from datetime import date, datetime, timezone
from datetime import time as dt_time
from decimal import Decimal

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


def _reject_json_constant(_):
    raise ValueError("Non-finite JSON constant is not allowed.")


def validate_tabular_request(spec_or_json, allowed_sheets: list[str], *, max_rows: int = 5000) -> str:
    """Validate and canonicalize a tabular read request into compact JSON."""
    allowed = validate_sheet_targets(allowed_sheets)
    if isinstance(spec_or_json, str):
        if len(spec_or_json.encode("utf-8")) > 16384:
            raise TabularRequestRejected("Tabular request specification is too large.")
        try:
            spec = json.loads(spec_or_json, parse_constant=_reject_json_constant)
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


def _secrets_to_scrub(info: dict, extra: list[str] | None = None, *, min_len: int = 4) -> list[str]:
    from trellum.data.assistant_http_api import expand_secret_variants

    raw_vals: list[object] = []
    for key in ("client_secret", "credentials_json", "access_token", "password"):
        raw = info.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, dict):
            for k in ("private_key", "private_key_id", "client_secret"):
                v = raw.get(k)
                if v is not None and v != "":
                    raw_vals.append(v)
        else:
            raw_vals.append(raw)
            if key == "credentials_json":
                try:
                    parsed = json.loads(str(raw))
                    if isinstance(parsed, dict):
                        for k in ("private_key", "private_key_id", "client_secret"):
                            v = parsed.get(k)
                            if v is not None and v != "":
                                raw_vals.append(v)
                except ValueError:
                    pass
    raw_vals.extend(extra or ())
    return expand_secret_variants(raw_vals, min_len=min_len)


def _scrub(text: str, secrets: list[str]) -> str:
    from trellum.data.assistant_http_api import scrub_with_variants

    return scrub_with_variants(text, secrets, "[REDACTED]")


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
    return "number" if nums == len(non_null) else "text"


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
    if low in ("true", "false"):
        return low == "true"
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
        "columns": columns, "rows": rows_out, "truncated": False,
        "elapsed_ms": 999999, "query": _scrub(query_label, secrets),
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
            row.append(_coerce_csv_cell(cell, secrets) if coerce_strings and isinstance(cell, str) else _scalar(cell, secrets))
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
