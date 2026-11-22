---
name: trellum-design
description: Report design and layout principles for building executive-ready, scannable Trellum reports with native components.
---

# Trellum Report Design

Apply these design standards whenever you compose a Trellum report (`generator.py` and `report.yaml`) so it reads like a focused executive product rather than a raw query dump.

## 1. Inverted pyramid: executive answer first, context tucked away

- **Top:** Place a shared `FilterBar` and 4–6 scannable headline `KpiRow` cards at the top so the reader grasps overall performance in five seconds.
- **Middle:** Follow with core time trends and primary driver breakdowns (`Grid` of 2–3 comparable `LineChart` or `BarChart` panels) that directly show *what moved* and *why*.
- **Never put a methodology, scope, or disclaimer table at the top of the report** above headline KPIs and charts. If brief scope or caveat notes are genuinely needed, keep them concise and tucked at the bottom inside a collapsed `Section(..., collapsible=True, default_collapsed=True)`.
- **Do not add a supporting or raw `DataTable` at the bottom by default.** Only include a `DataTable` when the reader explicitly needs record-level inspection, lookup, or ranked comparison rows that a chart cannot communicate cleanly.

## 2. Crisp titles, subtitles, and human labels

- **Report title:** Keep it short and domain-focused (3–6 words, e.g. `Executive revenue & operational health`).
- **Subtitle:** One compact line with reporting window, currency/unit, and scope (e.g. `30-day window · EUR · Orders, payments, refunds & support`). Never cram SQL caveats, grain explanations, or multi-sentence warnings into titles or subtitles.
- **`header_context`:** Use a brief 4–8 word unit or scope tag (e.g. `EUR · by order date`), not a paragraph.
- **Human-readable labels everywhere:** Format KPI labels, chart series, axis labels, and table headers in plain business language — never expose raw `snake_case` SQL column names. Keep KPI labels ultra-short (2–4 words, e.g. `Ad spend · EUR`, `Net revenue · EUR`, `Gross margin · EUR`) so they never truncate with ellipses on desktop or mobile; put qualifiers and nuance in `sub`.

## 3. Match native Trellum components to the question

- Choose deliberately: `KpiRow` for headline totals and weighted ratios; `LineChart` for trends over time; horizontal sorted `BarChart` for category rankings; `StackedBar` or `AreaChart` only for additive non-overlapping parts; `DoughnutChart` for simple composition; `DataTable` only when row-level detail is needed.
- Arrange comparable sibling trends in 2- or 3-column `Grid` layouts (`height="compact"` or `"balanced"`), and declare consistent `category_colors` whenever the same dimension repeats across charts.

## 4. Curate for signal over clutter

- Aim for 3–5 purposeful sections where each section answers one distinct question. Do not turn every exploratory query into its own chart or table.
- Keep units (`EUR`, `%`, counts, minutes) consistent across related views, and avoid repeating the same caveat sentence on every sibling card or chart.
- Note that `format="currency"` / `y_format="currency"` prefixes `$` (USD); for EUR, GBP, or other non-USD amounts, use `format="number"` / `y_format="number"` and state the currency code in the KPI label, subtitle, or chart `header_context` so the currency symbol never contradicts the data.

## 5. Visual and validation check before finishing

- Run `python -m trellum validate reports/<slug>` until there are 0 `FAIL`s, and resolve `WARN`s rather than suppressing them blindly.
- Inspect the rendered report on desktop and mobile: confirm filters drive their bound views, KPI labels do not awkwardly truncate, charts stay legible on narrow screens, and the page flows cleanly from headline answer to supporting drivers.
