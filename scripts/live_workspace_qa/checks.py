"""Oracles for governed source reads and independently weighted chart values."""
import asyncio
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
import json
import math
import os
import re
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import expect

from browser import Blocked, require, save

REQUIRED = {"event_date", "channel", "device", "country", "category", "discount_pct", "returned", "orders_n"}
REPORT_FRAME = "#privateReportPane:not(.is-opening) #privateReportFrame iframe:only-of-type"


def unpack(payload, dataset):
    data = payload["_ds_" + dataset]
    cols = data["_cols"]
    dictionary = data.get("_dict") or {}
    return [dict(zip(cols, [dictionary[col][value] if col in dictionary and value is not None else value
                            for col, value in zip(cols, row, strict=True)], strict=True))
            for row in data["_data"]]


def component_signature(component):
    signature = {k: v for k, v in component.items() if k not in {"id", "dataset_id", "_runtime"}}
    if component.get("type") == "table":
        # Native private tables disable export and may display integer cells as decimals.
        signature.pop("downloadable", None)
        numeric = set(component.get("numericColumns", []))

        def cell(column, value):
            if column in numeric and isinstance(value, str):
                try:
                    return Decimal(value.replace(",", ""))
                except ArithmeticError:
                    pass
            return value

        signature["rows"] = [[cell(column, value) for column, value in
                              zip(component["columns"], row, strict=True)] for row in component.get("rows", [])]
    return signature


def preservation(h, rendered, previous=None, *, edited=None):
    original = previous or h.fixture["data"]["components"]
    actual = [component_signature(c) for c in rendered["components"].values()]
    missing = [c.get("title") or c.get("label") or c["type"] for key, c in original.items()
               if key != edited and c["type"] not in {"data_source", "filter_bar"}
               and component_signature(c) not in actual]
    if missing:
        save(h.case_dir / "preservation.json", {"expected": original, "actual": rendered["components"]})
    require(not missing, f"Original report components missing or changed: {missing}")
    reference = h.fixture["rows"]
    source_filters = filters(h.fixture["data"])
    new_filters = filters(rendered)
    for name in ("event_date", "channel", "device", "category", "discount_pct"):
        require(name in new_filters, f"Missing original {name} filter")
        for key in ("type", "options", "min_date", "max_date", "default_min_date", "min", "max",
                    "default_min", "default_max", "default", "multi"):
            require(new_filters[name].get(key) == source_filters[name].get(key),
                    f"Changed original {name} filter setting {key}")
    datasets = [key.removeprefix("_ds_") for key in rendered if key.startswith("_ds_")]
    require(datasets, "No retained report dataset")
    columns = sorted(reference[0])
    original_rows = Counter(tuple(r[col] for col in columns) for r in reference)
    matching = []
    for dataset in datasets:
        rows = unpack(rendered, dataset)
        if rows and set(columns) <= rows[0].keys():
            if Counter(tuple(r[col] for col in columns) for r in rows) == original_rows:
                matching.append(dataset)
    require(matching, "Original dataset grain, columns, or 8,678 rows changed")
    return matching


def filters(data):
    return {f["column"]: f for c in data["components"].values()
            if c["type"] == "filter_bar" for f in c["filters"]}


def weighted(rows, rules, dimension=None):
    sums = defaultdict(lambda: [0, 0])
    for row in rows:
        day = rules["event_date"]
        discount = rules["discount_pct"]
        if not day[0] <= row["event_date"] <= day[1] or not discount[0] <= row["discount_pct"] <= discount[1]:
            continue
        if any(value and row[col] != value for col, value in rules.items()
               if col not in {"event_date", "discount_pct"}):
            continue
        key = (row[dimension] if dimension else "all", row["category"])
        sums[key][0] += row["returned"]
        sums[key][1] += row["orders_n"]
    return {key: (n, d) for key, (n, d) in sums.items() if d}


def defaults(h):
    fields = filters(h.fixture["data"])
    dates = fields["event_date"]
    slide = fields["discount_pct"]
    return {"event_date": [dates["default_min_date"], dates["max_date"]],
            "discount_pct": [slide["default_min"], slide["default_max"]]}


def report_frame(h):
    return h.page.frame_locator(REPORT_FRAME)


async def rendered(h):
    frame = report_frame(h)
    canvas = frame.locator("canvas").filter(visible=True)
    await expect(canvas.first).to_be_visible(timeout=45000)

    async def read_charts():
        rows = await canvas.evaluate_all("""els => els.flatMap(el => {
            const chart = el.ownerDocument.defaultView._chartInstances?.[el.id];
            if (!chart || !el.width || !el.height) return [];
            const pixels = el.getContext('2d').getImageData(0,0,el.width,el.height).data;
            let painted = 0;
            for (let i=3;i<pixels.length;i+=4) if (pixels[i]) painted++;
            return [{id:el.id,painted,type:chart.config.type,axis:chart.options.indexAxis,
                xType:chart.scales.x?.type,yType:chart.scales.y?.type,labels:chart.data.labels,
                sets:chart.data.datasets.map((d,i)=>({label:d.label,values:d.data,
                    bars:chart.getDatasetMeta(i).data.map(b=>({horizontal:b.horizontal,
                        width:b.width,height:b.height}))}))}];
        })""")
        return rows if any(r["painted"] for r in rows) else None

    charts = await h.wait(read_charts, "painted Chart.js canvas", timeout=30)
    data = await frame.locator("body").evaluate("""() => Object.fromEntries(
        Object.entries(window._reportData || {}).filter(([k]) => k === 'components' || k.startsWith('_ds_'))
            .map(([k,v]) => [k, k === 'components' ? v : {_cols:v._cols,_data:v._data,_dict:v._dict}]))""")
    require("components" in data, "Report component definitions unavailable in rendered artifact")
    return data, charts


def category_bar(data, charts):
    for key, spec in data["components"].items():
        if spec.get("chartType") != "bar":
            continue
        if not any(r.get("numerator") == "returned" and r.get("denominator") == "orders_n"
                   for r in spec.get("ratios", [])):
            continue
        chart = next((c for c in charts if c["id"] == key or c["id"].startswith(key + "_")), None)
        if chart and chart["painted"]:
            return key, spec, chart
    raise AssertionError("No painted category bar with explicit returned / orders_n source operands")


def compare_chart(h, data, charts, rules, country_split=False):
    key, spec, chart = category_bar(data, charts)
    expected = weighted(h.fixture["rows"], rules, "country" if country_split else None)
    require(expected, f"Reference intersection is empty: {rules}")
    pairs = None
    if country_split and spec.get("x") != "category":
        # A combined category/country axis is also a native country-grain view.
        source = unpack(data, spec["dataset_id"])
        axis = spec["x"]
        pairs = {}
        for label in chart["labels"]:
            matches = {(row["country"], row["category"]) for row in source if row[axis] == label}
            require(len(matches) == 1, f"Axis label does not identify one source country/category: {label}")
            pairs[label] = next(iter(matches))
        require(set(pairs.values()) == expected.keys(), "Wrong country/category axis pairs")
    else:
        require(set(chart["labels"]) == {category for _, category in expected},
                f"Wrong categories: {chart['labels']} vs {list(expected)}")
    actual = {}
    for series in chart["sets"]:
        group = series["label"] if country_split else "all"
        require(len(series["values"]) == len(chart["labels"]), f"Invalid chart series {series['label']}")
        for category, value in zip(chart["labels"], series["values"], strict=True):
            pair = pairs[category] if pairs is not None else (group, category)
            if pair not in expected and value in (None, 0):
                continue
            require(pair not in actual, f"Duplicate plotted pair {pair}")
            actual[pair] = value
    require(actual.keys() == expected.keys(), f"Wrong category/series pairs: {list(actual)}")
    for pair, (n, d) in expected.items():
        value = actual[pair]
        require(isinstance(value, (int, float)) and math.isclose(value, n / d, rel_tol=1e-6, abs_tol=1e-7),
                f"{pair}: Chart shows {value}; expected {n}/{d}")
    save(h.case_dir / "chart.json", {
        "spec": spec, "chart": chart, "filters": rules,
        "operands": [{"series": group, "category": category, "returned": n, "orders_n": d}
                     for (group, category), (n, d) in expected.items()],
    })
    return key, spec, chart


async def chart_matches(h, rules, *, split=False):
    until = time.monotonic() + 8
    while True:
        data, charts = await rendered(h)
        try:
            return compare_chart(h, data, charts, rules, split)
        except AssertionError:
            if time.monotonic() >= until:
                raise
            await asyncio.sleep(.2)


async def select_filter(h, column, value):
    data, _ = await rendered(h)
    spec = filters(data).get(column)
    require(spec, f"Missing actual {column} filter")
    frame = report_frame(h)
    if spec["type"] == "toggle":
        await frame.get_by_role("button", name=value, exact=True).click()
    elif spec["type"] == "dropdown":
        select = frame.locator(f'select[data-filter-id="{spec["id"]}"]')
        host = select.locator("xpath=..")
        box = host.get_by_role("combobox")
        if await box.is_visible():
            await box.click()
            await frame.get_by_role("option", name=value, exact=True).filter(visible=True).click()
            await frame.locator("body").press("Escape")
        else:
            await select.select_option(label=value)
    else:
        raise AssertionError(f"Unexpected filter control for {column}: {spec['type']}")


async def clear_dropdown(h, column):
    data, _ = await rendered(h)
    spec = filters(data)[column]
    clear = report_frame(h).locator(f'[data-action="clear-all"][data-filter-id="{spec["id"]}"]')
    await clear.click()


async def dates(h, start, end):
    frame = report_frame(h)
    await frame.locator(".fw-date-trigger").click()
    await frame.get_by_label("Start date", exact=True).fill(start)
    await frame.get_by_label("End date", exact=True).fill(end)
    await expect(frame.locator(".fw-date-trigger")).to_have_attribute("title", f"{start} – {end}")
    await frame.locator(".fw-date-trigger").click()


async def revision(h, alias, snapshot, *, old=None, title=None, open_card=True):
    sid = h.sid(alias)
    revisions = snapshot["revisions"]
    require(revisions, "Real turn produced no private source revision")
    current = revisions[-1]
    require(current["source_kind"] == "report" and current["source_hash"], f"Wrong source: {current}")
    ready = [p for p in snapshot["previews"] if p["state"] == "ready" and
             p["output__revision_id"] == current["id"] and p["output__content_digest"]]
    if not ready:
        async def prepared():
            observed = await h.inspect(sid)
            return [p for p in observed["previews"] if p["state"] == "ready" and
                    p["output__revision_id"] == current["id"] and p["output__content_digest"]] or None

        # Model completion and asynchronous preview preparation have separate lifetimes.
        ready = await h.wait(prepared, f"ready preview for exact revision {current['id']}", timeout=60)
    require(ready, f"No ready output for exact revision {current['id']}")
    preview = ready[-1]
    if old:
        require(current["work_id"] == old["work"] and current["parent_id"] == old["revision"],
                f"Expected a new revision of the same draft: {current}")
        require(current["source_hash"] != old["source_hash"], "Revision does not change source")
    if title:
        require(preview["output__title"] == title, f"Incorrect artifact title: {preview['output__title']}")
    checkpoint = dict(sid=sid, work=current["work_id"], revision=current["id"], preparation=preview["id"],
                      source_hash=current["source_hash"], title=preview["output__title"], number=current["number"])
    h.record(h.case, checkpoint)
    if open_card and not await h.locate("#privateReportPane").is_visible():
        button = h.locate(f'#assistantMessages [data-work="{current["work_id"]}"]').get_by_role(
            "button", name="Open report", exact=True).last
        await button.click(timeout=20000)
    await open_revision(h, checkpoint, current_page=open_card)
    return checkpoint


async def open_revision(h, checkpoint, *, current_page=False, kept=False):
    query = {"work": checkpoint["work"], "preparation": checkpoint["preparation"]}
    if kept:
        query["kept"] = "1"
    if not current_page:
        await h.navigate(h.link(checkpoint["sid"], **query))
    await expect(h.locate("#privateReportPane")).to_be_visible(timeout=45000)
    await expect(h.locate("#privateReportVersion")).to_contain_text(re.compile(rf"\bPreview v{checkpoint['number']}\b"))
    await expect(h.locate(REPORT_FRAME)).to_be_visible(timeout=45000)
    require(conversation_identity(h.page.url) == (checkpoint["sid"], checkpoint["work"]),
            "Wrong conversation or work rendered")
    src = await h.locate(REPORT_FRAME).get_attribute("src")
    # Preview is rendered from a blob or srcdoc in some versions. The work URL and version label bind it.
    if src and "/previews/" in src:
        require(checkpoint["preparation"] in src, "Wrong prepared output rendered")
    actual = await rendered(h)
    if parse_qs(urlsplit(h.page.url).query).get("preparation"):
        require(parse_qs(urlsplit(h.page.url).query)["preparation"] == [checkpoint["preparation"]],
                "Wrong exact preparation in deep link")
    return actual


def conversation_identity(url):
    query = parse_qs(urlsplit(url).query)
    return tuple(query.get(key, [None])[0] for key in ("conversation", "work"))


def money_visible(text, amount):
    amount = Decimal(amount)
    for value in re.findall(r"(?<!\w)[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?!\w)", text):
        if Decimal(value.replace(",", "").replace("−", "-")) == amount:
            return True
    return False


async def reference(h):
    data = h.fixture["data"]
    dataset = next(c["dataset_id"] for c in data["components"].values() if c["type"] == "filter_bar")
    rows = unpack(data, dataset)
    require(len(rows) == h.args.report_rows and REQUIRED <= rows[0].keys(), "Wrong Store Health fixture")
    require(all(r["orders_n"] == 1 and r["returned"] in (0, 1) for r in rows),
            "Fixture is not one row per order")
    h.fixture["rows"] = rows
    targets = h.fixture["targets"]
    periods = {(date.fromisoformat(r["period_start"]), date.fromisoformat(r["period_end"])) for r in targets}
    require(len(periods) == 1, "Use a one-week target CSV fixture")
    start, end = periods.pop()
    require((end - start).days == 6, "Targets must span seven inclusive dates")
    prior = start - timedelta(days=7)
    sql = f"""
    BEGIN READ ONLY;
    SET LOCAL statement_timeout = '8s';
    SELECT coalesce(json_agg(t), '[]'::json) FROM (
      SELECT CASE WHEN order_date >= DATE '{start}' THEN 'current' ELSE 'previous' END AS period,
             channel, sum(net_sales_usd)::text AS usd, count(*) AS orders
      FROM analytics.sales WHERE order_date BETWEEN DATE '{prior}' AND DATE '{end}'
      GROUP BY 1, 2 ORDER BY 1, 2
    ) t;
    ROLLBACK;
    """
    cmd = json.loads(os.environ["LIVE_QA_PSQL"])
    out = await asyncio.to_thread(subprocess.run, [*cmd, "-XqAt", "-v", "ON_ERROR_STOP=1", "-c", sql],
                                  capture_output=True, timeout=20, text=True, check=True)
    actuals = json.loads(out.stdout)
    h.week = (str(start), str(end))
    h.prior = (str(prior), str(start - timedelta(days=1)))
    h.actuals = {r["channel"]: Decimal(r["usd"]) for r in actuals if r["period"] == "current"}
    h.previous = sum(Decimal(r["usd"]) for r in actuals if r["period"] == "previous")
    h.targets = {r["channel"]: Decimal(r["net_sales_target_usd"]) for r in targets}
    require(h.actuals.keys() == h.targets.keys() and h.previous > 0, "Inconsistent source reference periods")
    save(h.root / "source-reference.json", {"warehouse": actuals, "csv": targets})


def reads(snapshot, before, names):
    new = snapshot["source"][len(before["source"]):]
    successes = {q["grant__datasource__name"] for q in new if q["state"] == "succeeded"
                 and q["kind"] in {"query", "tabular"} and q["result"]}
    require(successes == set(names), f"Expected source reads {names}, got {successes}")
    if not names:
        require(not new, f"Unexpected attempted reads: {new}")
