"""Unit tests for framework-level inline chat chart compilation (zero Django imports)."""
import importlib
from datetime import date

import pytest

from trellum.preview import PreviewError, build_inline_chart


def test_inline_chart_module_never_imports_django():
    mod = importlib.import_module("trellum.preview.inline_chart")
    src = open(mod.__file__, encoding="utf-8").read()
    assert "django" not in src.lower()


def test_bar_chart_vertical_horizontal_sort_and_auto_top_n():
    cols = ["region", "orders", "returns"]
    rows = [["East", 10, 1], ["North", 40, 2], ["North", 10, 1], ["South", 20, 3]]
    spec = {
        "type": "bar",
        "title": "Orders by region",
        "x": "region",
        "y": ["orders", "returns"],
        "y_labels": ["Orders", "Returns"],
        "horizontal": True,
        "sort": "desc",
        "y_format": "number",
        "show_values": True,
    }
    chart = build_inline_chart(spec, cols, rows)
    assert chart["version"] == 1
    assert chart["kind"] == "bar"
    assert chart["chartType"] == "bar"
    assert chart["horizontal"] is True
    assert chart["showLegend"] is True
    assert chart["showValues"] is True
    assert chart["labels"] == ["North", "South", "East"]
    assert chart["datasets"][0]["label"] == "Orders"
    assert chart["datasets"][0]["data"] == [50, 20, 10]
    assert chart["datasets"][1]["data"] == [3, 3, 1]

    # Auto top_n kicks in above 20 categories and keeps explicit tail summary bounded.
    many_rows = [[f"Cat {i:02d}", i + 1, 1] for i in range(25)]
    capped = build_inline_chart({"type": "bar", "title": "Top categories", "x": "region", "y": ["orders"]}, cols, many_rows)
    assert len(capped["labels"]) == 13
    assert capped["labels"][-1].startswith("Other (")


def test_line_and_area_charts():
    cols = ["day", "rev", "cost"]
    rows = [[date(2026, 1, 1), 100, 40], [date(2026, 1, 2), 140.5, 50]]
    line = build_inline_chart(
        {"type": "line", "title": "Daily metrics", "x": "day", "y": ["rev", "cost"], "tension": 0.2, "y_format": "currency"},
        cols,
        rows,
        currency="EUR",
    )
    assert line["chartType"] == "line"
    assert line["currency"] == "EUR"
    assert line["labels"] == ["2026-01-01", "2026-01-02"]
    assert line["datasets"][0]["tension"] == pytest.approx(0.2)
    assert line["datasets"][0]["data"] == [100, 140.5]

    area = build_inline_chart(
        {"type": "area", "title": "Stacked volume", "x": "day", "y": ["rev", "cost"], "stacked": True},
        cols,
        rows,
    )
    assert area["kind"] == "area"
    assert area["chartType"] == "line"
    assert area["stacked"] is True
    assert area["datasets"][0]["fill"] == "origin"
    assert area["datasets"][1]["fill"] == "-1"


def test_stacked_bar_wide_and_long_with_other_bucketing():
    wide_cols = ["month", "direct", "organic"]
    wide_rows = [["Jan", 10, 20], ["Feb", 15, 25]]
    wide_chart = build_inline_chart(
        {"type": "stacked_bar", "title": "Channel mix", "x": "month", "y": ["direct", "organic"], "y_labels": ["Direct", "Organic"]},
        wide_cols,
        wide_rows,
    )
    assert wide_chart["kind"] == "stacked_bar"
    assert wide_chart["stacked"] is True
    assert wide_chart["normalizeToggle"] is True
    assert [ds["label"] for ds in wide_chart["datasets"]] == ["Direct", "Organic"]

    # Long format with >8 stacks collapses tail into "Other".
    long_cols = ["month", "channel", "orders"]
    long_rows = [["Jan", f"ch{i}", 100 - i] for i in range(10)] + [["Feb", "ch0", 50]]
    long_chart = build_inline_chart(
        {"type": "stacked_bar", "title": "Channels", "x": "month", "stack_by": "channel", "y": ["orders"], "normalize_toggle": False},
        long_cols,
        long_rows,
    )
    assert long_chart["labels"] == ["Jan", "Feb"]
    assert len(long_chart["datasets"]) == 8
    assert long_chart["datasets"][-1]["label"] == "Other"
    assert long_chart["datasets"][-1]["data"] == [100 - 7 + 100 - 8 + 100 - 9, 0]
    assert long_chart["normalizeToggle"] is False


def test_doughnut_bucketing_and_validation_bounds():
    cols = ["cat", "amt"]
    rows = [[f"Item {i}", 100 - i * 5] for i in range(10)]
    donut = build_inline_chart(
        {"type": "doughnut", "title": "Category share", "label": "cat", "value": "amt", "center_label": "Orders"},
        cols,
        rows,
    )
    assert donut["chartType"] == "doughnut"
    assert len(donut["labels"]) == 8
    assert donut["labels"][-1] == "Other"
    assert sum(donut["data"]) == sum(100 - i * 5 for i in range(10))
    assert donut["centerTotal"] is True
    assert donut["centerLabel"] == "Orders"

    with pytest.raises(PreviewError):
        build_inline_chart({"type": "doughnut", "title": "Neg", "label": "cat", "value": "amt"}, cols, [["A", -5]])

    with pytest.raises(PreviewError):
        build_inline_chart({"type": "bar", "title": "Bad", "x": "missing", "y": ["amt"]}, cols, rows)

    with pytest.raises(PreviewError):
        build_inline_chart({"type": "bar", "title": "Bool", "x": "cat", "y": ["amt"]}, cols, [["A", True]])

    with pytest.raises(PreviewError):
        build_inline_chart(
            {"type": "line", "title": "Too many points", "x": "cat", "y": ["amt"]},
            cols,
            [[f"P{i}", i] for i in range(61)],
        )

    with pytest.raises(PreviewError):
        build_inline_chart({"type": "bar", "title": "Bad key", "x": "cat", "y": ["amt"], "extra": 1}, cols, rows)


def test_bar_top_n_preserves_null_and_stacked_y_labels_collision_guarded():
    cols = ["cat", "amt"]
    rows = [["NegHigh", -5], ["Missing", None], ["NegLow", -20], ["Pos", 10]]
    chart = build_inline_chart(
        {"type": "bar", "title": "Top 2 with null", "x": "cat", "y": ["amt"], "top_n": 2},
        cols,
        rows,
    )
    assert chart["labels"] == ["Pos", "NegHigh", "Other (2 items)"]
    assert chart["datasets"][0]["data"] == [10, -5, -20]

    # All-null tail keeps Other as None rather than 0.
    many_nulls = [[f"N{i}", None] for i in range(22)] + [["Valid", 5]]
    capped = build_inline_chart(
        {"type": "bar", "title": "Null tail", "x": "cat", "y": ["amt"]},
        cols,
        many_nulls,
    )
    assert capped["labels"][0] == "Valid"
    assert capped["datasets"][0]["data"][0] == 5
    assert capped["datasets"][0]["data"][-1] is None

    # y_labels matching x is rejected cleanly; stack_by with y_labels rejected; stack_by value matching x works.
    wide_cols = ["month", "a", "b"]
    wide_rows = [["Jan", 10, 20]]
    with pytest.raises(PreviewError):
        build_inline_chart(
            {"type": "stacked_bar", "title": "Collision", "x": "month", "y": ["a", "b"], "y_labels": ["month", "B"]},
            wide_cols,
            wide_rows,
        )
    with pytest.raises(PreviewError):
        build_inline_chart(
            {"type": "stacked_bar", "title": "Stack labels", "x": "month", "stack_by": "a", "value": "b", "y_labels": ["X"]},
            wide_cols,
            wide_rows,
        )
    long_chart = build_inline_chart(
        {"type": "stacked_bar", "title": "Value matches x", "x": "month", "stack_by": "channel", "value": "orders"},
        ["month", "channel", "orders"],
        [["Jan", "month", 15], ["Jan", "organic", 25]],
    )
    assert long_chart["labels"] == ["Jan"]
    assert {ds["label"]: ds["data"] for ds in long_chart["datasets"]} == {"organic": [25], "month": [15]}
