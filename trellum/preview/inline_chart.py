"""Bounded, host-consumable inline chart compilation backed by Trellum chart components.

Validates untrusted chart specifications and verified result tables using the same
bounds mindset as native private preview, instantiates the real Trellum chart
components cleanly with ``static=True``, and emits compact JSON-only chart specs.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import numpy as np
import pandas as pd

from trellum.components.base import RenderContext
from trellum.components.charts.bar import BarChart, StackedBar
from trellum.components.charts.doughnut import DoughnutChart
from trellum.components.charts.line_area import AreaChart, LineChart
from trellum.themes.dark import DarkTheme
from trellum.themes.default import DefaultTheme
from trellum.validation.private_preview import (
    _RESERVED,
    MAX_NUMBER,
    PreviewError,
    boolean,
    enum,
    fail,
    number,
    text,
)

INLINE_CHART_VERSION = 1
INLINE_CHART_KINDS = ("bar", "line", "area", "stacked_bar", "doughnut")
VALUE_FORMATS = ("number", "currency", "percent", "ratio", "plain")
MAX_INPUT_ROWS = 200
MAX_PLOT_POINTS = 60
MAX_CHART_BYTES = 32_768
MAX_BAR_SERIES = 4
MAX_LINE_SERIES = 6
MAX_STACK_SERIES = 8
MAX_DOUGHNUT_SLICES = 8
_DEFAULT_BAR_AUTO_TOP_N = 12
_NUMERIC_STR = re.compile(r"^-?\d+(?:\.\d+)?$")

_ALLOWED_KEYS = {
    "common": {"type", "title", "subtitle", "currency", "y_format", "value_format"},
    "bar": {"x", "y", "y_labels", "horizontal", "stacked", "sort", "top_n", "show_values"},
    "line": {"x", "y", "y_labels", "tension"},
    "area": {"x", "y", "y_labels", "stacked"},
    "stacked_bar": {"x", "y", "y_labels", "stack_by", "value", "normalize_toggle"},
    "doughnut": {"label", "value", "center_total", "center_label"},
}


def _coerce_number(value, path):
    """Convert a verified result cell to int/float or None; reject invalid types."""
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, bool):
        fail(path, "numeric column cannot contain boolean values")
    if isinstance(value, (int, np.integer)):
        num = int(value)
    elif isinstance(value, (float, np.floating)):
        fval = float(value)
        if not math.isfinite(fval):
            return None
        num = fval
    elif isinstance(value, Decimal):
        if not value.is_finite():
            return None
        num = int(value) if value == value.to_integral_value() else float(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not _NUMERIC_STR.fullmatch(raw):
            fail(path, "column requires numeric values")
        try:
            d = Decimal(raw)
        except InvalidOperation:
            fail(path, "column requires numeric values")
        num = int(d) if "." not in raw else float(d)
    else:
        fail(path, f"column contains non-numeric cell type {type(value).__name__}")
    if abs(num) > MAX_NUMBER or abs(num) > 2**53 - 1:
        fail(path, f"numeric value exceeds bound {MAX_NUMBER}", "resource-limit")
    return num


def _format_label(value, path):
    """Convert an x-axis or category value into a bounded display label."""
    if value is None or value is pd.NA or value is pd.NaT:
        return "(missing)"
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else value.isoformat(timespec="minutes")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (np.generic,)):
        value = value.item()
    s = str(value).strip() or "(blank)"
    return text(s, path, 200)


def _check_col(col, col_index, path):
    if type(col) is not str or not col:
        fail(path, "column name must be non-empty text")
    text(col, path, 128)
    if col in _RESERVED:
        fail(path, "reserved column name is unsupported")
    if col not in col_index:
        fail(path, f"column {col!r} does not exist in the referenced result")
    return col_index[col]


def _y_columns(spec, col_index, *, minimum=1, maximum=6):
    raw_y = spec.get("y")
    cols = [raw_y] if isinstance(raw_y, str) else raw_y
    if type(cols) is not list or not minimum <= len(cols) <= maximum:
        fail("$.y", f"expected {minimum}..{maximum} numeric y columns")
    seen = set()
    indices = []
    for idx, col in enumerate(cols):
        ci = _check_col(col, col_index, f"$.y[{idx}]")
        if col in seen:
            fail(f"$.y[{idx}]", f"duplicate column {col!r}")
        seen.add(col)
        indices.append(ci)
    y_labels = spec.get("y_labels")
    labels_out = None
    if y_labels is not None:
        if type(y_labels) is not list or len(y_labels) != len(cols):
            fail("$.y_labels", "y_labels must match the length of y")
        labels_out = []
        for idx, lbl in enumerate(y_labels):
            val = text(lbl, f"$.y_labels[{idx}]", 80).strip()
            if not val:
                fail(f"$.y_labels[{idx}]", "series label must be non-empty text")
            labels_out.append(val)
    return list(cols), indices, labels_out


def _clean_series_values(series):
    out = []
    for v in series:
        if v is None or pd.isna(v):
            out.append(None)
        elif isinstance(v, (int, np.integer)) and not isinstance(v, bool):
            out.append(int(v))
        else:
            fv = float(v)
            if not math.isfinite(fv):
                out.append(None)
            elif abs(fv) <= 2**53 - 1 and fv.is_integer():
                out.append(int(fv))
            else:
                out.append(fv)
    return out


def _build_grouped_frame(rows, x_idx, y_cols, y_indices, *, fill_zero=False):
    """Build a DataFrame preserving first-seen x order and summing duplicate x keys."""
    records = []
    has_numeric = False
    for ri, row in enumerate(rows):
        x_val = _format_label(row[x_idx], f"$.rows[{ri}].x")
        rec = {"__x": x_val}
        for col, ci in zip(y_cols, y_indices):
            num = _coerce_number(row[ci], f"$.rows[{ri}].{col}")
            if num is not None:
                has_numeric = True
            rec[col] = 0 if (num is None and fill_zero) else num
        records.append(rec)
    if not has_numeric:
        fail("$.y", "referenced data contains no numeric values to plot")
    df = pd.DataFrame.from_records(records)
    agg = df.groupby("__x", sort=False, as_index=False)[y_cols].sum(min_count=1 if not fill_zero else 0)
    for col in y_cols:
        agg[col] = pd.Series(_clean_series_values(agg[col].tolist()), dtype=object)
    return agg


def _other_bucket_name(existing, base="Other"):
    if base not in existing:
        return base
    for n in range(2, 100):
        candidate = f"{base} ({n})"
        if candidate not in existing:
            return candidate
    return f"{base} tail"


def _prepare_xy_agg(spec, col_index, rows, *, minimum=1, max_series=MAX_LINE_SERIES, fill_zero=False):
    x_col = spec.get("x")
    x_idx = _check_col(x_col, col_index, "$.x")
    y_cols, y_indices, y_labels = _y_columns(spec, col_index, minimum=minimum, maximum=max_series)
    if x_col in y_cols:
        fail("$.x", "x column cannot duplicate a y series column")
    if y_labels and x_col in y_labels:
        fail("$.y_labels", "y_labels cannot duplicate the x column")
    agg = _build_grouped_frame(rows, x_idx, y_cols, y_indices, fill_zero=fill_zero)
    return x_col, y_cols, y_labels, agg


def _parse_inline_inputs(spec: dict, columns: list[str], rows: list[list], currency: str | None):
    if type(spec) is not dict:
        fail("$", "expected a chart specification object")
    if type(columns) is not list or not 1 <= len(columns) <= 200 or len(set(columns)) != len(columns):
        fail("$.columns", "expected 1..200 unique result columns")
    col_index = {}
    for idx, col in enumerate(columns):
        if type(col) is not str or not col:
            fail(f"$.columns[{idx}]", "column name must be non-empty text")
        col_index[col] = idx
    if type(rows) is not list or not 1 <= len(rows) <= MAX_INPUT_ROWS:
        fail("$.rows", f"inline charts require 1..{MAX_INPUT_ROWS} rows")
    for ri, row in enumerate(rows):
        if type(row) is not list or len(row) != len(columns):
            fail(f"$.rows[{ri}]", "row length must match columns")

    kind = spec.get("type")
    enum(kind, INLINE_CHART_KINDS, "$.type")
    unknown = set(spec) - (_ALLOWED_KEYS["common"] | _ALLOWED_KEYS[kind])
    if unknown:
        fail("$", f"unsupported fields for {kind}: {', '.join(sorted(unknown))}", "unsupported-content")

    title_raw = spec.get("title")
    title = text(title_raw, "$.title", 140).strip() if type(title_raw) is str else fail("$.title", "title is required")
    if not title:
        fail("$.title", "title must be non-empty text")
    subtitle_raw = spec.get("subtitle", "")
    subtitle = text("" if subtitle_raw is None else subtitle_raw, "$.subtitle", 200).strip()

    raw_cur = spec.get("currency") if spec.get("currency") is not None else currency
    out_currency = None
    if raw_cur is not None:
        cur_val = text(raw_cur, "$.currency", 16).strip()
        if cur_val:
            out_currency = cur_val

    y_fmt, v_fmt = spec.get("y_format"), spec.get("value_format")
    if y_fmt is not None and v_fmt is not None and y_fmt != v_fmt:
        fail("$.value_format", "y_format and value_format must agree when both are set")
    value_format = y_fmt if y_fmt is not None else (v_fmt if v_fmt is not None else "number")
    enum(value_format, VALUE_FORMATS, "$.value_format")
    return kind, col_index, title, subtitle, out_currency, value_format


def _build_bar_chart(spec, col_index, rows, title, value_format, ctx):
    x_col, y_cols, y_labels, agg = _prepare_xy_agg(spec, col_index, rows, max_series=MAX_BAR_SERIES)
    horizontal = spec.get("horizontal", False)
    boolean(horizontal, "$.horizontal")
    stacked = spec.get("stacked", False)
    boolean(stacked, "$.stacked")
    sort = spec.get("sort")
    if sort is not None:
        enum(sort, ("asc", "desc"), "$.sort")
    top_n = spec.get("top_n")
    if top_n is not None:
        number(top_n, "$.top_n", 1, 25, integer=True)
    show_values = spec.get("show_values")
    if show_values is not None:
        boolean(show_values, "$.show_values")

    if top_n is None and len(agg) > 20:
        top_n = _DEFAULT_BAR_AUTO_TOP_N
    effective_sort = sort or ("desc" if top_n is not None else None)
    if effective_sort in ("asc", "desc"):
        agg = agg.sort_values(by=y_cols[0], ascending=(effective_sort == "asc"), kind="mergesort", na_position="last")
    if top_n is not None and len(agg) > top_n:
        head, tail = agg.iloc[:top_n].copy(), agg.iloc[top_n:]
        other = {"__x": _other_bucket_name(set(head["__x"].tolist()), f"Other ({len(tail)} items)")}
        for c in y_cols:
            vals = [v for v in tail[c].tolist() if v is not None and not pd.isna(v)]
            other[c] = sum(vals) if vals else None
        agg = pd.concat([head, pd.DataFrame([other])], ignore_index=True)
    agg = agg.rename(columns={"__x": x_col})
    component = BarChart(
        df=agg, x=x_col, y=y_cols[0], y_cols=y_cols if len(y_cols) > 1 else None,
        y_labels=y_labels, title=title, horizontal=horizontal, stacked=stacked,
        sort=effective_sort, top_n=None, show_values=show_values, y_format=value_format, static=True,
    )
    component.render_html(ctx)
    cfg = next(iter(ctx.component_data.values()))
    if len(cfg.get("labels") or []) > MAX_PLOT_POINTS:
        fail("$.x", f"inline bar chart supports at most {MAX_PLOT_POINTS} plotted categories")
    return cfg, (cfg.get("bar_values") or {}).get("show")


def _build_line_area_chart(kind, spec, col_index, rows, title, value_format, ctx):
    x_col, y_cols, y_labels, agg = _prepare_xy_agg(spec, col_index, rows, max_series=MAX_LINE_SERIES)
    if len(agg) > MAX_PLOT_POINTS:
        fail("$.x", f"inline {kind} chart supports at most {MAX_PLOT_POINTS} points; aggregate by period or use a Private Report")
    agg = agg.rename(columns={"__x": x_col})
    if kind == "line":
        tension = spec.get("tension", 0.0)
        number(tension, "$.tension", 0.0, 0.4)
        component = LineChart(
            df=agg, x=x_col, y=y_cols, y_labels=y_labels, title=title,
            y_format=value_format, tension=float(tension), show_legend=len(y_cols) > 1, static=True,
        )
    else:
        stacked = spec.get("stacked", False)
        boolean(stacked, "$.stacked")
        component = AreaChart(
            df=agg, x=x_col, y=y_cols, y_labels=y_labels, title=title,
            stacked=stacked, y_format=value_format, static=True,
        )
    component.render_html(ctx)
    return next(iter(ctx.component_data.values()))


def _build_stacked_long_frame(spec, col_index, rows, stack_by):
    if spec.get("y_labels") is not None:
        fail("$.y_labels", "y_labels cannot be combined with stack_by")
    x_col = spec.get("x")
    x_idx, sb_idx = _check_col(x_col, col_index, "$.x"), _check_col(stack_by, col_index, "$.stack_by")
    if stack_by == x_col:
        fail("$.stack_by", "stack_by column must differ from x")
    val_col = spec.get("value")
    if val_col is not None:
        v_idx = _check_col(val_col, col_index, "$.value")
        if spec.get("y") is not None:
            fail("$.y", "specify either value or y with stack_by, not both")
    else:
        y_cols, y_indices, _ = _y_columns(spec, col_index, minimum=1, maximum=1)
        val_col, v_idx = y_cols[0], y_indices[0]
    if val_col in (x_col, stack_by):
        fail("$.value", "numeric value column must differ from x and stack_by")

    x_order, stack_totals, cell_sums, seen_x, has_numeric = [], {}, {}, set(), False
    for ri, row in enumerate(rows):
        xv = _format_label(row[x_idx], f"$.rows[{ri}].x")
        sv = _format_label(row[sb_idx], f"$.rows[{ri}].stack_by")
        num = _coerce_number(row[v_idx], f"$.rows[{ri}].{val_col}")
        if xv not in seen_x:
            seen_x.add(xv)
            x_order.append(xv)
        if num is not None:
            has_numeric = True
        add = 0 if num is None else num
        stack_totals[sv] = stack_totals.get(sv, 0) + abs(add)
        cell_sums[(xv, sv)] = cell_sums.get((xv, sv), 0) + add
    if not has_numeric:
        fail("$.value", "referenced data contains no numeric values to plot")
    if len(x_order) > MAX_PLOT_POINTS:
        fail("$.x", f"inline stacked_bar supports at most {MAX_PLOT_POINTS} categories")
    ordered_stacks = sorted(stack_totals, key=lambda k: (-stack_totals[k], k))
    if len(ordered_stacks) > MAX_STACK_SERIES:
        keep, tail = ordered_stacks[: MAX_STACK_SERIES - 1], set(ordered_stacks[MAX_STACK_SERIES - 1 :])
        other_name = _other_bucket_name(set(keep))
        stack_cols = keep + [other_name]
        for xv in x_order:
            cell_sums[(xv, other_name)] = sum(cell_sums.get((xv, sv), 0) for sv in tail)
    else:
        stack_cols = ordered_stacks
    x_key = _other_bucket_name(set(stack_cols), "__x")
    data_dict = {x_key: x_order}
    for sc in stack_cols:
        data_dict[sc] = _clean_series_values([cell_sums.get((xv, sc), 0) for xv in x_order])
    return pd.DataFrame(data_dict), x_key, stack_cols


def _build_stacked_bar_chart(spec, col_index, rows, title, value_format, ctx):
    normalize_toggle = spec.get("normalize_toggle", True)
    boolean(normalize_toggle, "$.normalize_toggle")
    stack_by = spec.get("stack_by")
    if stack_by is not None:
        wide, x_key, stack_cols = _build_stacked_long_frame(spec, col_index, rows, stack_by)
    else:
        x_col, y_cols, y_labels, agg = _prepare_xy_agg(
            spec, col_index, rows, minimum=2, max_series=MAX_STACK_SERIES, fill_zero=True
        )
        if len(agg) > MAX_PLOT_POINTS:
            fail("$.x", f"inline stacked_bar supports at most {MAX_PLOT_POINTS} categories")
        if y_labels:
            if len(set(y_labels)) != len(y_labels):
                fail("$.y_labels", "stacked series labels must be unique")
            agg = agg.rename(columns=dict(zip(y_cols, y_labels)))
            stack_cols = list(y_labels)
        else:
            stack_cols = list(y_cols)
        x_key = _other_bucket_name(set(stack_cols), "__x")
        if x_key != "__x":
            agg = agg.rename(columns={"__x": x_key})
        wide = agg
    component = StackedBar(
        df=wide, x=x_key, y_cols=stack_cols, title=title,
        value_format=value_format, stack_tooltip_breakdown=True, static=True,
    )
    component.render_html(ctx)
    return next(iter(ctx.component_data.values())), normalize_toggle


def _build_doughnut_chart(spec, col_index, rows, title, value_format, ctx):
    lbl_col, val_col = spec.get("label"), spec.get("value")
    lbl_idx, val_idx = _check_col(lbl_col, col_index, "$.label"), _check_col(val_col, col_index, "$.value")
    if lbl_col == val_col:
        fail("$.value", "label and value must reference distinct columns")
    center_total = spec.get("center_total", True)
    boolean(center_total, "$.center_total")
    center_label = text(spec.get("center_label", "Total"), "$.center_label", 40).strip() or "Total"
    agg = _build_grouped_frame(rows, lbl_idx, [val_col], [val_idx])
    agg = agg[agg[val_col].notna()].copy()
    if agg.empty:
        fail("$.value", "doughnut chart requires at least one numeric slice")
    for val in agg[val_col].tolist():
        if val < 0:
            fail("$.value", "doughnut chart requires nonnegative slice values")
    agg = agg.sort_values(by=val_col, ascending=False, kind="mergesort")
    if len(agg) > MAX_DOUGHNUT_SLICES:
        head = agg.iloc[: MAX_DOUGHNUT_SLICES - 1].copy()
        tail_sum = sum(agg.iloc[MAX_DOUGHNUT_SLICES - 1 :][val_col].tolist())
        other_name = _other_bucket_name(set(head["__x"].tolist()))
        agg = pd.concat([head, pd.DataFrame([{"__x": other_name, val_col: tail_sum}])], ignore_index=True)
    agg = agg.rename(columns={"__x": lbl_col})
    agg[val_col] = pd.Series(_clean_series_values(agg[val_col].tolist()), dtype=object)
    component = DoughnutChart(
        df=agg, label=lbl_col, value=val_col, title=title,
        center_total=center_total, center_label=center_label, value_format=value_format, static=True,
    )
    component.render_html(ctx)
    return next(iter(ctx.component_data.values()))


def _assemble_chart_spec(kind, title, subtitle, value_format, out_currency, normalize_toggle, show_values, cfg):
    out = {
        "version": INLINE_CHART_VERSION,
        "kind": kind,
        "title": title,
        "subtitle": subtitle,
        "labels": [_format_label(v, "$.labels") for v in (cfg.get("labels") or [])],
        "horizontal": bool(cfg.get("horizontal")) if kind != "doughnut" else False,
        "stacked": bool(cfg.get("stacked")) if kind != "doughnut" else False,
        "normalizeToggle": bool(normalize_toggle) if kind == "stacked_bar" else False,
        "showValues": show_values if kind != "doughnut" else None,
        "valueFormat": value_format,
        "currency": out_currency,
        "paletteDark": list(DarkTheme.chart_colors),
        "paletteLight": list(DefaultTheme.chart_colors),
    }
    if kind == "doughnut":
        out.update({
            "chartType": "doughnut",
            "data": _clean_series_values(cfg.get("data") or []),
            "centerTotal": bool(cfg.get("center_total")),
            "centerLabel": str(cfg.get("center_label") or "Total"),
            "showLegend": True,
        })
    else:
        raw_datasets = cfg.get("datasets") or []
        datasets_out = [
            {
                "label": str(ds.get("label") or f"Series {idx + 1}"),
                "data": _clean_series_values(ds.get("data") or []),
                "fill": ds.get("fill", False) if kind == "area" else False,
                "tension": float(ds.get("tension", 0) or 0) if kind == "line" else 0,
                "paletteIndex": idx,
            }
            for idx, ds in enumerate(raw_datasets)
        ]
        out.update({
            "chartType": "line" if kind in ("line", "area") else "bar",
            "datasets": datasets_out,
            "showLegend": bool(cfg.get("showLegend", len(datasets_out) > 1)),
        })
    encoded = json.dumps(out, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_CHART_BYTES:
        fail("$", f"inline chart exceeds {MAX_CHART_BYTES} byte limit", "resource-limit")
    return out


def build_inline_chart(spec: dict, columns: list[str], rows: list[list], *, currency: str | None = None) -> dict:
    """Validate and compile one chart spec against verified result columns/rows.

    Uses Trellum's native ``BarChart``, ``LineChart``, ``AreaChart``, ``StackedBar``
    and ``DoughnutChart`` classes directly with ``static=True``.
    """
    kind, col_index, title, subtitle, out_currency, value_format = _parse_inline_inputs(
        spec, columns, rows, currency
    )
    ctx = RenderContext(DarkTheme, plain_text=True)
    normalize_toggle, show_values = False, None
    if kind == "bar":
        cfg, show_values = _build_bar_chart(spec, col_index, rows, title, value_format, ctx)
    elif kind in ("line", "area"):
        cfg = _build_line_area_chart(kind, spec, col_index, rows, title, value_format, ctx)
    elif kind == "stacked_bar":
        cfg, normalize_toggle = _build_stacked_bar_chart(spec, col_index, rows, title, value_format, ctx)
    else:
        cfg = _build_doughnut_chart(spec, col_index, rows, title, value_format, ctx)
    return _assemble_chart_spec(
        kind, title, subtitle, value_format, out_currency, normalize_toggle, show_values, cfg
    )


__all__ = [
    "INLINE_CHART_KINDS",
    "INLINE_CHART_VERSION",
    "MAX_CHART_BYTES",
    "MAX_INPUT_ROWS",
    "MAX_PLOT_POINTS",
    "VALUE_FORMATS",
    "PreviewError",
    "build_inline_chart",
]
