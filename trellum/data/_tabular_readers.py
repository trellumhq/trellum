"""Local and buffered byte readers (CSV, Excel .xlsx, Parquet) for assistant tabular sources."""
from __future__ import annotations

import csv
import io
import os
import stat
import time
from datetime import datetime, timezone

from trellum.data._tabular_common import (
    MAX_COLUMNS,
    MAX_DESCRIBE_SHEETS,
    MAX_FILE_BYTES,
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
