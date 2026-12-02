"""Bounded, read-only tabular file, Google Sheets, and OneDrive/SharePoint execution.

Standalone framework module: never imports Django or portal code.
Credentials (Google service account JSON, Microsoft Entra client secret, and
Graph bearer tokens) stay strictly inside the worker and are scrubbed from all
output, column names, and error text. Files and cloud downloads are size-bounded,
deadline-enforced, and streamed without trusting proxy environment variables.
"""
from __future__ import annotations

import json
import os
import time

from trellum.data._tabular_common import (  # noqa: F401 -- re-exported symbols
    _AMBIGUOUS_PCT,
    _HOST_RE,
    _TENANT_RE,
    MAX_COLUMNS,
    MAX_DESCRIBE_SHEETS,
    MAX_FILE_BYTES,
    MAX_OFFSET,
    MAX_SHEET_NAME_LEN,
    MAX_SHEETS,
    SUPPORTED_FILE_EXTS,
    TABULAR_SOURCE_TYPES,
    TabularExecutionError,
    TabularRequestRejected,
    _check_deadline,
    _coerce_csv_cell,
    _dedupe_headers,
    _infer_type,
    _pack_rows,
    _reject_json_constant,
    _scalar,
    _scrub,
    _secrets_to_scrub,
    sheet_permitted,
    validate_sheet_targets,
    validate_tabular_request,
)
from trellum.data._tabular_readers import (  # noqa: F401 -- re-exported helpers
    _describe_csv_bytes,
    _describe_excel_bytes,
    _describe_parquet_bytes,
    _dispatch_bytes,
    _read_csv_bytes,
    _read_excel_bytes,
    _read_local_file_safe,
    _read_parquet_bytes,
)
from trellum.data import _tabular_remote as _remote
from trellum.data._tabular_remote import (  # noqa: F401 -- re-exported helpers
    _MAX_A1_COL,
    _col_letter,
    _validate_onedrive_file_path,
    normalize_sharepoint_site_ref,
)


def _open_google_spreadsheet(
    info: dict,
    *,
    timeout_seconds: float = 15.0,
    allow_credentials_path: bool = False,
    allow_adc: bool = False,
):
    return _remote._open_google_spreadsheet(
        info,
        timeout_seconds=timeout_seconds,
        allow_credentials_path=allow_credentials_path,
        allow_adc=allow_adc,
    )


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
    return _remote._run_google_sheets(
        ss,
        action=action,
        allowed_sheets=allowed_sheets,
        spec=spec,
        query_label=query_label,
        secrets=secrets,
        started=started,
        deadline=deadline,
        max_bytes=max_bytes,
        cancelled=cancelled,
    )


def _download_onedrive_bytes(info: dict, *, deadline: float, cancelled=None) -> tuple[bytes, str, list[str]]:
    return _remote._download_onedrive_content(info, deadline=deadline, cancelled=cancelled)


def _run_tabular_action(
    action: str,
    source_type: str,
    info: dict,
    allowed_sheets: list[str],
    *,
    spec: dict,
    query_label: str,
    timeout_seconds: float,
    max_bytes: int,
    cancelled,
    allow_credentials_path: bool,
    allow_adc: bool,
) -> dict:
    started = time.monotonic()
    deadline = started + max(1.0, float(timeout_seconds))
    allowed = validate_sheet_targets(allowed_sheets)
    secrets = _secrets_to_scrub(info, min_len=4)
    error_secrets = _secrets_to_scrub(info, min_len=1)
    verb = "describe" if action == "describe" else "read"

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
                ext, raw, action=action, allowed_sheets=allowed, spec=spec,
                query_label=query_label, secrets=secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
            )

        if source_type == "google_sheets":
            return _execute_google_sheets(
                info, action=action, allowed_sheets=allowed, spec=spec,
                query_label=query_label, secrets=secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
                allow_credentials_path=allow_credentials_path, allow_adc=allow_adc,
            )

        if source_type == "onedrive":
            raw, ext, extra_secrets = _download_onedrive_bytes(info, deadline=deadline, cancelled=cancelled)
            return _dispatch_bytes(
                ext, raw, action=action, allowed_sheets=allowed, spec=spec,
                query_label=query_label, secrets=secrets + extra_secrets, started=started, deadline=deadline,
                max_bytes=max_bytes, cancelled=cancelled,
            )

        raise TabularRequestRejected(f"Unsupported tabular source type: {source_type!r}.")
    except (TabularRequestRejected, TabularExecutionError):
        raise
    except ImportError as exc:
        pkg = getattr(exc, "name", "") or "optional reader"
        raise TabularExecutionError(f"Required package ({pkg}) is not installed for {source_type} reads.", confirmed=True) from exc
    except Exception as exc:
        raise TabularExecutionError(_scrub(f"Could not {verb} {source_type} source ({type(exc).__name__}).", error_secrets), confirmed=True) from exc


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
    return _run_tabular_action(
        "describe", source_type, info, allowed_sheets, spec={},
        query_label=f"DESCRIBE {source_label or source_type}",
        timeout_seconds=timeout_seconds, max_bytes=max_bytes, cancelled=cancelled,
        allow_credentials_path=allow_credentials_path, allow_adc=allow_adc,
    )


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
    allowed = validate_sheet_targets(allowed_sheets)
    canonical = validate_tabular_request(spec_json, allowed, max_rows=max_rows)
    spec = json.loads(canonical)
    parts = [f"READ {source_label or source_type}"]
    if spec.get("sheet"):
        parts.append(f"sheet={spec['sheet']}")
    if spec.get("offset"):
        parts.append(f"offset={spec['offset']}")
    if spec.get("limit") != max_rows:
        parts.append(f"limit={spec['limit']}")
    return _run_tabular_action(
        "read", source_type, info, allowed, spec=spec, query_label=" ".join(parts),
        timeout_seconds=timeout_seconds, max_bytes=max_bytes, cancelled=cancelled,
        allow_credentials_path=allow_credentials_path, allow_adc=allow_adc,
    )
