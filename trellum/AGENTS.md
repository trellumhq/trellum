# Trellum -- Agent Workflow Guide

Trellum is a Python toolkit for exploring data, building interactive reports
and dashboards, and writing analysis articles or presentations with captured
evidence. Sources can be databases, spreadsheets, files or APIs; SQL is optional.
Reports use reusable charts, tables, KPIs, filters and themes and build to HTML
and JSON. They can run locally or be published to a static host. The optional
Trellum portal adds shared access, scheduled builds and team workflows; local
report authoring and browser review do not require it.

This guide helps coding agents choose the result the user needs, use the
project's data and metric definitions, and deliver a validated result they can
review. Read `context/README.md` and existing source/metric notes when present;
retain useful investigations in `analysis/` and reports in `reports/<slug>/`.

When acting for a portal user, follow that user's role. **Viewers ask questions
and read permitted reports and data; they cannot create, edit, build or publish
reports.** Report authoring is for developers and administrators with repository
access. A viewer's request for a new or changed report needs a developer;
continue helping with permitted data questions. Read `trellum guide portal`
for tool permissions. Standalone local work uses the repository's own access
rules and does not require a portal account.

`README.md` is written for people, and it is long. **Do not load it wholesale.**
Ask for the part you need instead:

```
trellum                    what the framework is, in ~30 lines
trellum guide <topic>      one section of depth, on demand
trellum checks             every validator check id and its level
trellum validate <dir>     the current validation state of a built report
```

`trellum guide` topics: `analyst`, `design`, `answer`, `data-sources`, `queries`, `format`, `generator`, `ai`,
`components`, `header`, `metrics`, `filters`, `live-queries`, `rawhtml`, `validation`,
`report-yaml`, `themes`, `review`, `portal`, `analysis`.

The installed commands expose the version's component APIs and guides. Fetch
the topics relevant to the task; one `guide` command accepts several topics.
At the start of a new chat in a Trellum project, run `python -m trellum` with
the project's interpreter. Its version line checks for updates at most once
per local calendar day and reuses that day's result. If a newer release is
available, tell the user and include the upgrade command; continue their task
without upgrading automatically. Offline, CI and opted-out checks stay quiet.

## Where to look, by question

| Question | Answer |
|---|---|
| How should I investigate data, verify ratios and isolate root causes? | `trellum guide analyst` (installed as `.agents/skills/trellum-analyst/SKILL.md`) |
| How should I structure and lay out a report for executives? | `trellum guide design` (installed as `.agents/skills/trellum-design/SKILL.md`) |
| The user wants a number, not a report | `trellum guide answer` — query the source by name, reply with the number |
| What components exist? | `trellum` — the bare command lists all of them |
| Which components and options suit this report? | `trellum guide components` and [the report authoring decisions](docs/report-authoring.md) — choose by question, grain and interaction |
| What does this validator check id mean? | `trellum checks`, then `trellum guide validation` |
| How do I filter a chart? | `trellum guide filters` |
| How do I show freshness or a last-event time in a report? | `trellum guide header` |
| Is this KPI already a defined business metric? | `trellum metrics` — claim it by id, don't re-derive it |
| Why is my chart empty / not reacting? | `trellum guide format` — it is almost always wide-vs-long |
| Where does aggregation belong? | `trellum guide queries` — pandas, not SQL |
| What goes in report.yaml? | `trellum guide report-yaml` |
| Upgraded the framework, or a build fails mentioning `Categorical` / `category`? | `trellum guide upgrade` — what changed for report code, how to find it, the fix |
| What did the portal publish, and did the build there pass? | `trellum guide portal` — the MCP loop, when `.mcp.json` names a `trellum` server |
| Everything else | `README.md`, read the relevant section only |

**Before writing a generator, read `trellum guide queries`,
`trellum guide format` and [the report authoring decisions](docs/report-authoring.md).**
The data rules are not guessable from the API, and
getting them wrong produces a report that builds cleanly and displays nothing
useful.

## Choose the result

| Goal | Where it goes |
|---|---|
| Recurring, interactive report — served standalone, on a schedule, or embedded in another application | `reports/{slug}/` (the framework) |
| Write an article or presentation with fixed evidence | `trellum analysis new <slug> [--format presentation]`; `content.md` or `slides.yaml` in `reports/{slug}/`, `kind: analysis` in `report.yaml`. Use `trellum analysis session` for local evidence capture and review, including unpublished source reports. See `trellum guide analysis` |
| A number or an answer — "what was X yesterday", a one-off check, quick exploration | `trellum query "SELECT ..."` or `from trellum import query` in Python, against the configured source by name. No report. See `trellum guide answer` |
| Unsure | Answer first. Promote to a report when it needs a schedule, more than one reader, a consequential number that should be reviewed, or the same question comes back a third time |

Scaffold a new report: `python3 -m trellum.new my-report --studio my-studio --category Revenue`. Build it: `python3 -m trellum.run reports/my-report --no-serve`.

**Build with `--no-serve`, then open the report for review.** Creating or
updating a report for a person includes the browser handoff automatically;
do not wait for a separate request to launch it. After building and checking
validation, run `python -m trellum review start reports/<slug>`, open its
printed URL in the user's browser, and share a clickable link. Follow
`trellum guide review` and keep the report-scoped feedback poll active.
A folder path alone is not a completed handoff. Only explicitly requested
build-only/source-only work, CI or unattended publication stops after the
build; honor a request for a plain preview or no browser.

`--no-serve` keeps the build process from blocking on a foreground server.
It is an iteration option, not a reason to omit the browser handoff.

When you do serve, two things are not guessable and both have cost real time:

- **A single report is served at `/`, not at `/<slug>`.** Only `--all --serve`
  puts an index at `/` with reports beneath it. `/<slug>` on a single-report
  server returns an error page.
- **Wait for the `Serving at ...` line before opening the URL.** `--serve`
  rebuilds the report and binds the port last, so until that line appears the
  URL may still be answered by a previous server — showing a different report
  rather than failing, which is far more confusing than a refused connection.

<!-- topic: answer -->
## Answering a question without a report

A user's ask has different shapes. **A number or
an answer** ("what was revenue yesterday?", "how many players churned in
June?") wants a reply, not a build: no `reports/<slug>/`, no generator, no
validator. **A report** wants a schedule, an audience beyond the asker, or
interactive filters — that is the framework proper. **An analysis article**
preserves a written explanation and fixed captured evidence; use
`trellum guide analysis` rather than scaffolding a Python generator.
**Unsure? Answer first.**
An answer is one call; a report is a session.

How to answer:

1. **Metric first.** `python -m trellum metrics` lists the business metrics
   this project defines; `python -m trellum metrics <name>` prints one in
   full, including its canonical `sql`. If the number the user wants is
   defined there, use that derivation — a second hand-written definition of
   "gross revenue" is how two answers come to disagree.
2. **Query the source by NAME**, never by file path — the path breaks the day
   the source is a remote warehouse; the name does not. From the shell:

   ```
   python -m trellum query "SELECT SUM(revenue) AS revenue FROM fact_daily WHERE event_date = :day" --param day=2026-06-15
   ```

   From Python — a script, a notebook, a one-off `python -c`:

   ```python
   from trellum import query
   df = query("warehouse", "SELECT SUM(revenue) AS revenue FROM fact_daily WHERE event_date = :day", {"day": "2026-06-15"})
   print(df)
   ```

   `sources()` lists what is configured; `connect(name)` returns a connection
   supporting the driver's methods. Use `query` or `query_df` for bounded
   fresh-connection retries; direct calls such as `pandas.read_sql` retain
   their own error handling. With `new_connection_per_query: true` on a remote
   datasource, use only `query`/`query_df`: every uncached query opens and closes
   its own connection, and direct driver access is rejected. Queries must not
   depend on shared temporary tables, session settings or transactions.
   All three work from any subdirectory of
   the project: the root is found by walking up to `data-sources/config.yaml`.
   `python -m trellum data` prints each table's columns and date span — query
   outside the span and you get zero rows, not an error.
3. **Read-only.** Local databases (sqlite, duckdb) are opened read-only from
   both entry points; an answer cannot mutate the warehouse. Remote
   warehouses rely on their own permissions.
4. **Reply with four things:** the number, the source name it came from, the
   as-of date (the latest date in the data, or the date you filtered on), and
   the SQL you ran — so the user can check it and the next person can repeat
   it.

Promote the answer to a report when any of these becomes true: it needs a
schedule; more than one person will read it; the number is going somewhere
consequential and should be reviewed; or the same question comes back a third
time. Then scaffold it — `python -m trellum.new <slug> --studio <studio>
--category <category>` — and read `python -m trellum guide report` for the
authoring contract.

<!-- topic: queries -->
## How to write queries (MANDATORY — read before touching `queries.py`)

Reports can load spreadsheets, files, APIs, or database data into pandas
DataFrames. Use the appropriate reader for the source, such as
`ctx.read_source("name")` for configured files. The SQL guidance below applies
when reading a database; SQL is not required for other sources.

**Exploring the data first?** `python -m trellum query "SELECT ..."` runs
ad-hoc SQL against a configured source by NAME — never hunt for the database
file or hardcode its path, both of which break the day the source is a
remote warehouse. `--param day=2026-06-15` binds `:day`; sqlite sources are
opened read-only.

**The rule for report queries:** SQL pulls raw rows with a date filter.
Python does the aggregation. Never both in the same query.

```sql
-- ✓ RIGHT — minimal SQL: date filter + column projection, no aggregation
SELECT event_date, dim_a, dim_b, metric_col
FROM <schema>.<fact_table>
WHERE event_date BETWEEN DATE :start_date AND DATE :end_date
```

```python
# ✓ RIGHT — aggregate in the generator with pandas
df_raw = query_df(conn, queries.MY_QUERY, params={...})
daily = df_raw.groupby("event_date")["metric_col"].sum().reset_index()
split = df_raw.groupby(["event_date", "dim_a"])["metric_col"].sum().reset_index()
```

```sql
-- ✗ WRONG — SQL-side GROUP BY on a fact table
SELECT event_date, dim_a, SUM(metric_col)
FROM <schema>.<fact_table>
WHERE event_date BETWEEN ... GROUP BY 1, 2
```

Two reasons this rule is non-negotiable:

1. **Memory footprint.** A `GROUP BY + SUM` on a wide fact table makes
   the database pre-allocate several GB for the hash aggregate, and
   local-dev user accounts frequently run under tight resource-pool
   caps. Raw-row retrieval with a date filter stays small — a typical
   30-day window of a fact table fits in tens of MB of pandas.
2. **Dynamic filtering is the framework's whole point.** The
   client-side `FilterBar` re-aggregates every time the user changes
   a filter. Pre-aggregating in SQL collapses dimensions and breaks
   that interactivity — the chart freezes at whatever grain the SQL
   produced. Raw-row `DataSource`s let the client slice any dimension
   you included.

Code smells — triggers to rewrite the query:

- `SUM()` / `AVG()` / `COUNT(DISTINCT)` in the SELECT that collapses a
  dimension the user might want to filter by.
- `GROUP BY` on only a subset of the filterable dimensions. Either
  drop the GROUP BY or group by every dim the client might filter on
  (denormalized grain).
- `HAVING` — do it in pandas.
- `JOIN` that explodes row count to attach a dim — better as a pandas
  `.merge()` after both sides load.

Acceptable exceptions (rare):

- Querying an already-aggregated table (one whose name signals a
  pre-rolled grain like `*_agg_*` / `*_daily_*`): pull columns
  directly, no further SQL aggregation.
- A `GROUP BY` on the union of every filterable dimension. Preserves
  filterability but compresses duplicates. Use only if raw-row
  retrieval genuinely returns too much data.

**Repeated text comes back as `category` columns.** `query_df` returns a
text column whose values repeat (titles, platforms, countries, dates stored
as text) as a pandas `category`: one small code per row instead of one
string, which is what keeps a large report under the build's memory cap.
`==`, `.isin()`, `.str.*`, `groupby`, filters, charts and `DataSource` work
as on plain text. `.map()` followed by arithmetic, `pd.to_datetime()`
followed by `<`/`>`, `.min()`/`.max()`, `fillna("new value")` and
`+ "text"` do not — the fixes are in `trellum guide upgrade`.
`query_df(..., compact_text=False)` returns plain text for one query.

Project-specific table names, memory caps, and schema particulars live
in `project_context/chat_rules/` — the chat feature loads them at
runtime; human readers can look there for the concrete tables to query.

<!-- topic: format -->
## Long format vs wide format (MANDATORY)

**Rule:** dimensions stay in **rows**, never in **column names**. One
row per (date × every breakdown dim), one column per metric.

```python
# ✓ RIGHT — long format
event_date  | platform | spender_tier | dau   | iap_revenue | ad_revenue
2026-04-01  | ios      | Whale        | 12000 | 9800        | 250
2026-04-01  | android  | Whale        | 8500  | 5400        | 180
```

```python
# ✗ WRONG — platform baked into column names ("wide format")
event_date  | spender_tier | dau_ios | dau_android | iap_revenue_ios | iap_revenue_android | ...
2026-04-01  | Whale        | 12000   | 8500        | 9800            | 5400                | ...
```

Why long format is the default:

1. **Filter coverage.** The client filter engine matches on column
   *values*, not column *names*. A filter on `platform = "ios"` only
   works when there's a `platform` column carrying `"ios"` as a value.
   Wide format makes the filter inert.
2. **Smaller payload.** Dictionary encoding via `_serialize_columnar`
   compresses high-repetition columns (e.g. `platform` with 8 unique
   values across 50 k rows) to integer indices — typically 60–70 %
   smaller than the wide equivalent with one column per platform.
3. **Auto-discovery.** Adding a new platform just adds rows to the
   data; charts using `stack_by="platform"` pick it up. Wide format
   forces editing every chart's `y=[col_a, col_b, ...]` list.
4. **Simpler SQL.** `GROUP BY event_date, platform, ...` instead of
   one `SUM(CASE WHEN platform='ios' THEN dau END) AS dau_ios` per
   metric per platform.

Render breakdowns with `stack_by`:

```python
# Long format → one line per platform via stack_by
LineChart(df=df, x="event_date", y="iap_revenue",
          stack_by="platform", dataset_id=ds, y_format="currency",
          title="IAP Revenue by Platform")

# Long format + ratio → one line per platform, computing iap/dau per (date, platform)
LineChart(df=df, x="event_date", dataset_id=ds,
          ratios=[{"numerator": "iap_revenue", "denominator": "dau",
                   "label": "IAP ARPDAU"}],
          stack_by="platform", y_format="currency",
          title="ARPDAU (IAP) by Platform")
```

The `chart-filter-coverage` validator catches accidental wide-pivots —
when a chart's DataSource cannot react to a FilterBar filter because
the dimension was collapsed into column names. Long format is the
fix; suppression is reserved for charts that are intentionally a
fixed rollup (e.g. period-over-period reference rollups).

<!-- topic: generator -->
## The 5-step process to write generator.py

First choose the report's shape using [report authoring decisions](docs/report-authoring.md).
State the question, each dataset's grain, additive inputs or ratio denominator,
and which selections must update each view. Choose native components for that
shape before copying an existing report. Use `trellum guide components` for
the component choices and generated constructor signatures.

The usual overview is a shared `FilterBar`, a few `KpiRow` metrics, and compact
`LineChart` trends in a responsive `Grid`; add detailed charts/tables below or
in a collapsible `Section`. This is a composition to author, not an automatic
report template. Select options only when they answer the question:

| Situation | Choice and default |
|---|---|
| Several comparable daily trends | Opt into `height="compact"`; default LineChart height is `"balanced"`. Grid keeps titles and local controls visible by default. |
| Units, denominator or fixed snapshot scope need explanation | Opt into `header_context`; it is authored text and never updates its dates after filtering. |
| One displayed statistic helps reading the plot | Opt into the chart family's `header_summary` contract. A mean of plotted ratios is unweighted; use a ratio of sums KPI for an overall rate. |
| The same categories appear in several charts | Opt into shared `category_colors` on supported LineChart, StackedBar and DoughnutChart paths. For distinct single-metric tiles, use optional `Grid(..., color_cycle="theme")`; explicit LineChart `colors` still wins. Existing grids do not cycle colors automatically. |
| Missing observations must stay unknown | Opt into LineChart `series_availability` and KPI `availability` declarations where supported. Legacy bound sums can otherwise turn missing inputs into zeros/subtotals. |
| Dates need calendar context | Opt into `month_context` only for daily dates; `monthly_average` separately requires an additive daily quantity and explicit coverage contract. Neither computes regression. |
| Describe a linear direction in observations | Opt into LineChart/ScatterChart `trend_line={"method": "linear", "series": "each"}`. Fits follow filters; daily ratios and bubble points are unweighted. Check daily-grid, snapshot and resource eligibility in [native trends](docs/report-chart-trends.md). No extrapolation. |

Ordinary LineChart defaults already include straight segments, adaptive dots,
adaptive in-plot event markers and result messages. Do not recreate those in custom
JavaScript. Curves (`tension`), supplied forecast styling (`forecast_series`),
comparison registrars, maturity and coverage declarations are separate opt-ins;
none infers a forecast. Regression requires explicit `trend_line`; see the
decision guide before adding context or a fit.

1. Subclass `BaseReport` and implement `generate(self, ctx)`.
2. Load a DataFrame using the reader for your source. For configured files, use `ctx.read_source("name")`; for databases, use `conn = ctx.get_connection("name")` and `query_df(conn, queries.X, params={...})`. Source names come from `data-sources/config.yaml`.
3. Wrap each DataFrame in a `DataSource` + a `FilterBar` placed together in an **untitled section**: `ctx.add_section("", [DataSource(...), FilterBar(...)])`. Untitled is required for sticky positioning.
4. Add content sections: `ctx.add_section(title, [...])`.
5. **Every chart, KPI row, and table intended to follow filters MUST carry `dataset_id="..."`** pointing to its DataSource. A deliberately fixed snapshot must be clearly labeled; for chart families supporting it, omit `dataset_id` and use `static=True` to prevent automatic binding. Ordinary chart paths give explicit `dataset_id` precedence; CohortTable rejects combining it with `static=True`. Standalone `KpiCard` values remain supplied snapshots; a `MiniKpi` needs an explicit supported binding to become reactive.

To copy from, list what this project actually has (`ls reports/`) and open one.
Report names are not named here on purpose: this file ships with the framework
and travels into every project, so any slug written down is a report somebody
else has. A measured run followed three such names and got three "file does not
exist" errors before it thought to look.

<!-- topic: report-yaml -->
## Write the report.yaml description for discoverability (MANDATORY)

A search or assistant layer routes user questions to reports using
the `description` and `tags` in `report.yaml`, plus the dataset columns it
indexes from the built output. A vague description ("Revenue report") makes
the report invisible to it. The description MUST state:

1. **Which business questions the report answers** ("how many payers churn
   per week and why"), not just its topic.
2. **The key metrics and dimensions** it carries (churn rate, revenue at
   risk; split by platform/tier/country).
3. **Grain and freshness** (weekly cohorts; daily; refreshes every 5 min).

The `report-description-weak` validator check WARNs on short descriptions.
Descriptive column names in DataSources matter for the same reason — the
assistant reads them from data.json to decide which dataset answers a
question.

<!-- topic: ai -->
## AI completions during a portal build

Use the organization's saved **Organization settings → AI settings** connection.
Never put provider keys, copied endpoints, vendor SDKs or key files in a report.

```python
from trellum.ai import ReportAIError

try:
    result = ctx.ai.complete(
        system="Return a short diagnosis using only the supplied evidence.",
        user=evidence,
        max_tokens=8000,
        response_format="json",  # optional; omit for text
        model=None,              # optional override; saved model by default
        timeout=90,
    )
    diagnosis = result.text
except ReportAIError as exc:
    diagnosis = f"Diagnosis unavailable ({exc.code})."
```

Always catch `ReportAIError` if the report should still publish. An uncaught
error fails the build like any other generator exception. Codes include
`unavailable`, `disabled`, `budget`, `provider`, `invalid_request`,
`invalid_response` and `timeout`. Local builds without a portal broker return
`unavailable`; there is no environment-key fallback.

This is one blocking completion, with no tools or streaming. Results expose
`text`, `finish_reason`, `model`, and optional `usage` / `cost_usd`. The worker
loads the saved connection on every call, so model and endpoint edits apply to
the next call. A successful **Test connection** is optional verification, not
a prerequisite for report completions. Chat and alert readiness is unchanged.
The sandbox receives no provider credentials or endpoint.

Every report completion shares the monthly organization AI cap. Report spend
never counts toward a user's personal cap, including manually requested builds.
There is no per-build call-count cap; the organization budget stops later calls.
Saved price overrides apply only to the saved model. A different `model=` uses
its own known direct-provider prices; a budgeted call fails before contacting
the provider if those prices are unknown. For a gateway or cloud model, save
the desired model and its prices in AI settings. Returned usage still counts
toward spend when the answer is rejected as invalid.
Requests that time out or end without usage may still incur provider charges
that Trellum cannot record. Use provider-side limits for a hard billing cap.
A build allows one in-flight request at a time; concurrent calls are rejected
with `invalid_request`, so call sequentially. Prompts together are limited to 256 KiB UTF-8; `max_tokens` defaults to 4096 and accepts 1–16384;
`timeout` defaults to 90 seconds and accepts up to 120 seconds.

`response_format="json"` uses native JSON response format for OpenAI-protocol
providers. Anthropic, Bedrock and Vertex receive a best-effort JSON instruction
in the prompt. All providers' JSON output is parsed; invalid JSON raises
`ReportAIError(code="invalid_response")`. Parse `result.text` and validate your
own schema before using it; syntactically valid JSON does not prove its facts.

<!-- topic: components -->
## Component Reuse Policy

**Before writing any custom HTML, CSS, or JS, name the framework component you ruled out and why.** Most needs are already solved.

Start with [report authoring decisions](docs/report-authoring.md) for the
question-to-component choices, defaults and safe opt-ins. Use this inventory
with the generated signatures below; related components do not necessarily
take the same argument names or summary declarations.

| Need | Required component |
|---|---|
| Filters / dropdowns / sticky filter bar | `DataSource` + `FilterBar` |
| Section-local filter on same data (no propagate_to wiring) | `ScopedDataSource(id, parent=...)` + section-scoped `FilterBar` |
| Cascading dropdowns (parent → child option narrowing) | Add `depends_on: "parent_col"` to a dropdown filter spec |
| KPI cards | `KpiRow(dataset_id=...)` (`agg`: `sum` / `ratio` / `count` / `abssum`) |
| Time series | `LineChart` |
| Bar / stacked bar | `BarChart` / `StackedBar` |
| Area / stacked area | `AreaChart` (`stacked=True`) |
| Doughnut / pie | `DoughnutChart` |
| Heatmap / day×hour / cohort grid | `HeatmapChart` |
| Funnel | `FunnelChart` |
| Treemap | `TreemapChart` |
| Relationship between supplied observations / bubble | `ScatterChart`; opt-in `trend_line` supplies an unweighted linear fit and descriptive R² |
| Supplied complete paths / adjacent transitions | `SankeyChart` (`docs/report-sankey-charts.md`); never infer complete journeys from adjacent edges |
| Dual-axis bar + line | `ComboChart` |
| Ratio metrics (ARPDAU, ARPPU, retention, conversion) | `LineChart(ratios=[{numerator, denominator, label}])` — never hand-roll the division in JS |
| Ratio by category (CPD per comfort_zone, ARPPU by country) | `BarChart(ratios=[...], horizontal=True, sort='desc')` — categorical ratio bars |
| Tables | `DataTable`, `ComparisonTable`, `PivotTable`, `HierarchyTable` (additive leaf facts; `docs/report-hierarchy-tables.md`), `CohortTable` (precomputed cohort cells; `docs/report-cohort-tables.md`) |
| Layout | `Grid`, `Panel`, `SplitPane`, `TabGroup` |
| Card-panel grid | `Grid(card=True)` |
| Compact secondary metrics sharing a filtered aggregate | `MetricView` + explicitly bound `MiniKpi`; ordinary unchunked snapshots only (`docs/report-metric-views.md`) |
| Filtered complete daily period comparisons | `PeriodComparison` + native Toggle + `ComparisonTable`; separate from supplied static comparison values (`docs/report-period-comparison.md`) |
| Authored calendar bucket coverage / cohort horizon context | `CalendarCoverage` + eligible `BarChart(bucket_context=...)`; reports calendar/input coverage and maturity from an explicit observed-through horizon, without calculating bucket values (`docs/report-kpi-buckets.md`) |
| Cross-grain filter sync | `FilterBar(propagate_to={target_ds: {src_col: tgt_col}})` |
| A/B test report | `ABCompare.from_users(df, variant_col=..., control=..., test=..., metrics=[Metric(...)])` — the front door: a per-user frame in YOUR column names, out comes the finished component with an SRM badge and raw / winsor / CUPED modes (a `Metric` that declares `pre_col` opts into CUPED). Groups fetched separately (one query per arm)? `ABCompare.from_groups({"Control": df_a, "Test": df_b}, metrics=[...])`. Self-contained — no DataSource/FilterBar needed. The raw constructor `ABCompare(rows=..., modes=...)` plus `trellum.stats.ab.{winsorize_user_df, cuped_user_df, bootstrap_ab_cis}` remains for custom row sets. See `trellum/README.md` "A/B Testing". |

`RawHTML` is the **exception, not the default**. It is permitted only when **both**:

1. The visualization is genuinely novel (for example a force-directed graph) and no combination of framework components can express it. Supplied path/transition diagrams already have `SankeyChart`.
2. You have explicitly named the components you considered and why each was insufficient.

For complex reports prefer the **hybrid pattern**: framework components for filters/standard charts/KPIs; `RawHTML` only for the genuinely novel section. The custom JS must subscribe to the framework filter engine — `window._fwFilterEngine.subscribe(dsId, id, fn)` — instead of managing its own filter state. See `trellum/README.md` "Custom Dashboards" for the full pattern and the `fw.*` API.

### Anti-patterns to avoid

- **Hardcoded hex colors anywhere in RawHTML JS/HTML** — the `rawhtml-hardcoded-hex` validator **FAILS** the report on any `#RGB`/`#RRGGBB` literal except `#fff` and `#000`. Use `fw.getThemeColors().chart_colors[i]` for chart palettes and CSS vars (`var(--accent-red)`, `var(--text-main)`, `var(--bg-card)`) for HTML/CSS.
- **Hardcoded `rgba?()`/`rgb()` literals in RawHTML JS** — `rawhtml-hardcoded-rgba` (WARN) flags numeric color literals that don't update on theme switch. Use `fw.getThemeColors().grid_color` for grid lines, `.tick_color` for axis ticks / legend labels, `.chart_colors[i]` for dataset colors. `rgba(0,0,0,0)` (transparent) is exempt. Suppress for intentional fixed-color semantic annotations.
- **CSS variable strings in Chart.js color properties** — `rawhtml-css-var-in-chartjs` (WARN) flags patterns like `color: 'var(--text-main)'`. Chart.js has no CSS resolver; the string is used as-is (invalid color). Use `fw.getThemeColors().tick_color` / `.grid_color`, or resolve with `getComputedStyle(document.documentElement).getPropertyValue('--name').trim()`.
- Re-implementing Slim Select dropdowns (use `FilterBar`; `ScopedDataSource` for section-local; `depends_on` for cascading)
- Writing custom `getFilteredRows()` / filter state management (use the public `fw.filterEngine.*` API)
- Polling with `setTimeout(init, 100)` to wait for `_fwFilterEngine` (use `fw.filterEngine.onReady(dsId, fn)`)
- Referencing `window._fwFilterEngine` directly in RawHTML (it's private; use `fw.filterEngine`)
- Duplicating a DataFrame to get a separate DataSource for section-local filtering (use `ScopedDataSource(id, parent=...)`)
- Duplicating KPI rendering when `KpiRow(dataset_id=...)` covers it
- Building custom layout grids when `Grid` / `Panel` / `SplitPane` suffice
- Going 100% `RawHTML` when only one or two sections need custom logic
- LEFT JOINing coarser-grain data (monthly MAU, install cohort) into a finer-grain DataFrame to avoid creating a second DataSource — duplicates rows and silently breaks ratio aggregations under filtering

### KpiRow aggregation semantics (exact, from the runtime)

Every `agg` recomputes over the **filtered rows**, so pass raw columns and let the runtime do the arithmetic — a pre-divided or pre-summed column cannot re-aggregate. The complete set:

| `agg` | Computes | Notes |
|---|---|---|
| `sum` | `sum(column)` — or summed across a `columns` list | the default |
| `count` | number of filtered rows | no `column` needed; add a literal `df["x_n"] = 1` column when you also need a ratio denominator |
| `abssum` | `sum(abs(column))` | for signed ledgers |
| `ratio` | `sum(numerator) / abs(sum(denominator))`, ×100 **only** when `format: "percent"` | the scaling follows the FORMAT, so a currency ratio (ARPDAU, AOV, revenue per order) and a plain one (sessions per user, `format: "ratio"` → "2.98x") are ordinary ratio KPIs. Charts do the same: `ratios=[{numerator, denominator, label}]` divides raw and the axis format scales |
| `avg_by_date` | `sum(column) / count(distinct date_col)` | per-day average; `date_col` defaults to `event_date` |
| `last_by_date` | aggregate `column` across rows on the latest retained `date_col` | `last_agg` is `sum` or `abssum`; ties on that date are aggregated together |
| `purchase_pct` | share of `source_col` volume where `type_col` is in `match_values`, ×100 | percent-format only — unlike `ratio`, its ×100 is still unconditional |

Where the ×100 lives in `ratio` is the most re-derived fact in measured
sessions — one agent spent 15 tool calls reading `kpis.py`, `validation.py`
and the JS runtime to establish it. It is display, not aggregation, and it is
stated here so the next one does not have to look.

<!-- topic: metrics -->
## Claimed metrics: metrics.yaml, the `{"metric": id}` claim, and `ctx.metrics()`

**Before inventing a KPI dict, run `python -m trellum metrics`.** If the
number you are about to compute is already defined there, **claim it by id**
instead of writing another `{"label", "agg", "column"}` dict — a second
hand-written definition of "gross revenue" is how two reports come to
disagree about what gross revenue is. If it is a business number and it is
NOT defined, propose adding it to the project-root `metrics.yaml` rather than
hard-coding a definition only this report knows about. Inline KPI dicts stay
fully supported — claims are for the numbers that must mean the same thing
everywhere.

A claim replaces the KPI dict with the metric's id:

```python
KpiRow([
    {"metric": "gross_revenue"},          # label, format, agg, column all
    {"metric": "transactions"},           #   expand from metrics.yaml
], dataset_id="rev")

KpiCard(metric="gross_revenue", value=total)   # static claim: identity only,
MiniKpi(metric="transactions", value=n)        #   the value must be supplied
```

The claim expands **at build time** into the exact aggregation config the
client engine already executes — there is no new computation engine, and a
claimed KPI filters and re-aggregates exactly like an inline one. Explicit
keys on the claim dict win over the definition, but the `metric-overridden`
check WARNs when they conflict: an override means the card no longer computes
the definition it names.

### Getting the rows: datasets and `ctx.metrics()`

A metric can **bind to a dataset** — the one place that says "these rows are
daily, over `event_date`, filterable by these dimensions". Bound metrics are
fetched with `ctx.metrics()` instead of a hand-written query:

```python
df = ctx.metrics(["gross_revenue", "dau"], by=["platform"], window=90)
ctx.add_section("", [DataSource("rev", df),
                     FilterBar("rev", df, filters=[
                         {"column": "event_date", "type": "date_range"},
                         {"column": "platform"}])])
ctx.add_section("Overview", [
    KpiRow([{"metric": "gross_revenue"}, {"metric": "dau"}], dataset_id="rev"),
    LineChart(df, x="event_date", y="total_revenue", stack_by="platform",
              dataset_id="rev", title="Gross Revenue"),
])
```

It returns a plain long-format DataFrame — the dataset's time column, the
`by` dimensions, one column per measure the metrics need — so a bare claim on
a `KpiRow` over it computes by construction and `metric-column-missing`
passes. **One call covers one dataset**; ids from two datasets raise with the
split spelled out (two datasets are two DataSources anyway). `by` must name
declared dimensions of the dataset; anything else raises before a query runs.
`window` is days back from `ctx.today` or an explicit `(start, end)`; the
default is the dataset's `lookback`, else 90 days. Identical requests in one
build cost one fetch, and the generated SQL has a stable column order so it
hits the query cache across reports.

The SQL shortcut selects time + dims + measures with the date filter, and
GROUPs BY time + dims with `SUM()` when every requested metric is additive
across dimensions — the one sanctioned exception to "aggregate in pandas",
because the grouping is over every dimension the FilterBar can use. A
`count` metric means rows, so its presence keeps native grain. Derived
per-row columns (`total_revenue: "iap_revenue + ad_revenue"`) live on the
dataset's `columns:` map and are derived once, there, instead of in every
report. Raw event tables that would not survive a GROUP BY get a Python
`provider: module:function` instead, called as `(ctx, req) -> DataFrame`;
the layer projects and rolls up its frame the same way.

`metrics.yaml` format (a LIST, so duplicate ids are lintable):

```yaml
version: 1
datasets:                          # optional; files without it stay valid
  daily:
    source: demo_db                # a source from data-sources/config.yaml
    table: fact_daily              #   + table, optional where: "day_number = 1"
    columns: {total_revenue: "iap_revenue + ad_revenue"}   # derived per row
    # provider: metrics_data:daily   # OR a Python (ctx, req) -> DataFrame
    time: {column: event_date, grain: day}   # hour|day|week|month, or time: none
    dimensions: [title, platform, region]    # what the dataset can be filtered by
    lookback: 90                             # default window, days
metrics:
  - name: gross_revenue            # ^[a-z0-9][a-z0-9_]*$
    label: "Gross Revenue"
    description: >
      IAP plus ad revenue, gross of platform fees, daily grain.
    owner: finance@example.com
    format: currency               # any KpiCard format
    agg: sum                       # sum | abssum | count over `column`,
    column: total_revenue          #   or agg: ratio with numerator/denominator
    dataset: daily                 # the binding; absent = listed, not monitored
    time_agg: avg                  # optional: avg (per period) | last (default: sum)
    sql: "iap_revenue + ad_revenue"   # canonical derivation — informational
    dimensions: [event_date, title]   # informational
    tags: [revenue]
```

A metric **without** an `agg` spec is *descriptive*: claimable only where a
`value` is supplied (static KpiCard/MiniKpi). A metric **with** a spec is
*executable* and can be claimed bare inside a live `KpiRow(dataset_id=...)`.
`time_agg: avg` makes a bare claim expand to the client's `avg_by_date` over
the dataset's time column (a DAU card reads "average DAU over the window");
`time_agg: last` (balances) expands to `last_by_date` on the declared time
column, aggregating only retained rows on the final date after filters.
`dataset` and `time_agg` are provenance, not meaning, so they do not
move `definition_hash`.

**`python -m trellum metrics --report`** scaffolds `reports/metrics/`: an
all-metrics-at-a-glance page for every bound metric — one DataSource per
dataset, then one block per metric (a KPI and a trend), grouped by tag, plus a
table of the metrics defined but not bound — from a one-line generator. Bind a
metric and rebuild; nothing else to edit.

Project setup (`python -m trellum.init`, or `python -m trellum setup reporting`
for an existing project) configures a timezone, reporting-day start and
separate daily Metrics build time in project `config.yaml`. New Metrics
manifests inherit that build time with `schedule: {project: metrics}`; an
explicit report cron wins. Existing report files are never rewritten by the
scaffold. The portal applies schedule changes on repository sync; alert
schedules remain separate.

Use `ctx.today` / `ctx.yesterday` for reporting-day labels and
`ctx.reporting_day_bounds(ctx.yesterday)` for half-open UTC timestamp bounds.
Daily source rows must already use those labels: these settings cannot
re-bucket preaggregated daily totals. Without project reporting settings,
date helpers retain UTC/midnight behavior and no build schedule is added.

The blocks form a continuous chart workspace, sorted by the metric's first tag
(category) and then label. Each chart retains its per-metric breakdown
controls. **Show / hide metrics** stores browser-local choices for the current
report; **Show all** restores them. Hover over a time observation to draw a
matching time guide on other visible charts that contain that exact date or
time. Missing dates and non-time charts receive no guide or invented values.
Metrics with `time_agg: last` show their trend and a live KPI that follows
the selected dates. The focused metric view uses the same live aggregation.
Empty windows and windows with no usable time values aggregate to zero;
null measures contribute zero. Without a declared time axis, the ordinary
aggregation remains in use.

Two controls, two scopes. The **date range** is shared: one FilterBar on the
first time dataset, propagated onto every other time dataset's own time
column, because "the last 30 days" means the same thing at every grain. A
dataset with no time axis is left out of it rather than filtered on a column
it does not have. The **breakdown is per metric**: each trend carries its own
`stack_by_options` toggle over its dataset's dimensions ("Total" first, so no
split is the default).
There is deliberately no report-wide dimension filter — datasets share a time
axis but not their dimensions.

Each block is a `Section` with `anchor="metric-<name>"`, which makes it
addressable: **`?only=<section id>`** on any report page renders that section
alone (its ancestors and the shared FilterBar with it, page chrome dropped),
which is what an `<iframe>` onto a single block loads and what `#<id>` scrolls
to. The focused block gets the whole frame at full size, breakdown toggle
included. An id the
build does not have leaves the page whole. Give any generated section an
`anchor` when its title is not a name you want in a URL.

What the build produces: `data.json` gains a top-level `_metrics` block
(claimed metrics only — label, format, agg spec, version, `definition_hash`,
claiming component ids) and `_meta.json` gains `metrics_used:
[{"id", "definition_hash", "version"}, ...]`, so anything reading built
artifacts can group KPIs by business meaning, and tell a claim's build-time
definition apart from the metric's current one without opening `data.json`
(read it via `trellum.meta.normalize_metrics_used`, which also accepts an
older build's bare-id-list shape).

Validation (`metrics` check group): `metrics-yaml-schema` (broken file —
duplicate ids, bad slugs, unknown format/agg, a `dataset` ref that does not
exist, a dataset with neither `provider` nor `source` + `table`, a dataset
without `time`), `metric-undefined` (claim of an id metrics.yaml does not
define — FAIL), `metric-column-missing` (the claim cannot compute: definition
columns absent from the DataSource, or a claim with no value where one is
required — FAIL), `metric-overridden` (WARN), `metric-description-weak`
(INFO).

CLI: `python -m trellum metrics` lists definitions, datasets and claim
coverage; `python -m trellum metrics <name>` prints one full definition;
`python -m trellum metrics --lint` reports duplicates and orphans;
`python -m trellum metrics --report` scaffolds the monitoring report.

<!-- topic: rawhtml -->
## RawHTML chart lifecycle (mandatory when the chart lives inside a `Visible`)

If your `RawHTML` creates a Chart.js instance and the `RawHTML` is anywhere inside a toggle-driven `Visible`, the JS **must** patch BOTH `_initToggleVis` and `renderAll`, AND defer the render with `requestAnimationFrame`:

```js
function _refresh() {
    if (fw.filterEngine.isReady(dsId)) _render(canvasId, dsId, fw.filterEngine.getFiltered(dsId));
}

fw.filterEngine.subscribe(dsId, 'mychart', _render);
window.addEventListener('fw-theme-change', _refresh);

// _initToggleVis runs on initial page load (renderAll does NOT — the framework
// calls _renderComps() directly on first load). Without this hook the chart is
// blank on first load and on URL-preloaded state.
window._initToggleVis = (function (prev) {
    return function () { if (prev) prev(); requestAnimationFrame(_refresh); };
})(window._initToggleVis);

// renderAll catches scope switches, theme changes, auto-refresh.
window.renderAll = (function (prev) {
    return function () { if (prev) prev(); requestAnimationFrame(_refresh); };
})(window.renderAll);
```

Why each piece:

| Hook | Catches | Without it |
|---|---|---|
| `fw.filterEngine.subscribe(dsId, ...)` | filter changes | chart never updates when user filters |
| `fw-theme-change` listener | theme switches | chart keeps old palette |
| `window._initToggleVis` patch | **initial page load + URL preload** | chart blank on first load — only renders after user clicks a toggle |
| `window.renderAll` patch | scope switches, auto-refresh, theme switches | chart stale after re-renders |
| `requestAnimationFrame` defer | layout reflow after `_updateToggleVis` flips `display` | Chart.js measures canvas at 0×0 → blank chart even though parent is visible |

For multi-canvas patterns (one canvas per per-feature DataSource), use a `_ensureSubs()` that finds canvases by attribute (e.g. `[data-split-ds]`) and lazily subscribes once each, then `requestAnimationFrame(_refreshAll)` from both lifecycle hooks.

<!-- topic: filters -->
## DataSource + FilterBar rules

- Every report has at least one `DataSource` + `FilterBar` pair (exceptions: `ABCompare`-only reports; single-day dashboards may omit the date_range filter but should still use `DataSource` for any filterable dimension).
- `date_range` filter first when there's a time-series dimension; one filter per useful categorical dimension.
- **One grain = one DataSource.** Different grain (monthly MAU vs daily revenue) gets its own `DataSource`. Use `propagate_to` to sync shared dimensions.
- `static=True` only when data is fundamentally incompatible with the report's filters (point-in-time snapshot, external system data with different date semantics) — rare.

### Two layout patterns: main vs section FilterBar

The framework supports two FilterBar placements, and they compose:

**Main FilterBar** (the default for most reports). Placed in an
**untitled section** at the top. Use it for filters that apply across
the whole report — typically `date_range`, `audience_segment`,
`platform`, etc. The main FilterBar reaches its primary DataSource
plus any DataSources listed in `propagate_to`. Sticks to the viewport
top.

```python
ctx.add_section("", [                # untitled section — sticky top
    DataSource("daily", df_daily, chunk_by="month"),
    DataSource("monthly", df_monthly),
    FilterBar("daily", df_daily, filters=[
        {"column": "event_date", "type": "date_range"},
        {"column": "platform"},
    ], propagate_to={
        "monthly": {"event_date": "event_date"},
    }),
])
```

**Section-scoped FilterBar** (drill-downs). Placed inside a titled
section right after that section's DataSource(s). Use it when a
section has a dimension that doesn't make sense for the rest of the
report — e.g. `chest_level` only applies to chest charts. Section
FilterBars compose with the main FilterBar: a chart inside a section
is filtered by the AND of both. Sticks below the main FilterBar while
its section is in view.

Canonical layout for a section-scoped pair (validator recognizes this
exact order):

```python
ctx.add_section("Chest Daily Trends", [
    DataSource("chest_daily", df_chest),
    FilterBar("chest_daily", df_chest, filters=[
        {"column": "chest_level"},
        {"column": "difficulty_tier"},
    ]),
    LineChart(..., dataset_id="chest_daily"),
    LineChart(..., dataset_id="chest_daily"),
])
```

### Section-local filters on the SAME data — use `ScopedDataSource`

When a section needs **another local filter** on data that's already
loaded via the main DataSource (e.g. "Price Tier" filter that only
affects one chart, not the whole report), use a `ScopedDataSource`
instead of a fresh DataSource. It:

- inherits all of the parent's filters automatically — no `propagate_to`
  wiring needed
- ships no extra data — rows are derived from the parent at runtime
- composes with the section's own FilterBar (parent filters AND child
  filters)

```python
# Untitled top section: ONE base DataSource + main FilterBar
ctx.add_section("", [
    DataSource("cpd", df),
    FilterBar("cpd", df, filters=[
        {"column": "event_date", "type": "date_range"},
        {"column": "package_group"},
    ]),
])

# Drill-down section with its OWN local filter
ctx.add_section("CPD by Price Point", [
    ScopedDataSource("cpd_pp", parent="cpd"),
    FilterBar("cpd_pp", df, filters=[
        {"column": "price_tier"},      # only affects this section
    ]),
    LineChart(df=df, x="event_date", dataset_id="cpd_pp",
              ratios=[{"numerator": "chips", "denominator": "revenue",
                       "label": "CPD"}],
              stack_by="price_point_display",
              title="CPD by Price Point"),
])
```

**Cascading dropdowns** (e.g. *Package Group* → *Package Name*): add
`depends_on` to the child filter spec. The child's option list narrows
automatically when the parent selection changes:

```python
FilterBar("cpd_pkg", df, filters=[
    {"column": "package_group"},
    {"column": "package_name", "depends_on": "package_group"},
])
```

### Picking a filter type

A slider fits a continuous numeric range (a discount %, a price, a
quantity) -- somewhere enumerating every value as `dropdown` options
would be absurd. A dropdown fits categorical values. A toggle fits a
handful of distinct values. A date column always stays on `date_range`
-- never model it as a `slider`, even though both are range-shaped.

```python
FilterBar("orders", df, filters=[
    {"column": "discount_pct", "label": "Discount %",
     "type": "slider", "format": "percent"},
])
```

`mode="range"` (the default) gives a two-handle min/max band; commits
land in the filter engine as its own `numrange` mode (numeric
comparison -- unlike the string-compared `range` mode `date_range`
uses, which would misorder plain numbers). `mode="single"` snaps to one
of the column's distinct values and commits through the existing
`equals` mode, same as a dropdown's single selection. The validator
flags a slider on a non-numeric column (`filter-slider-not-numeric`).

#### Ordinal sliders: sliders over ORDERED CATEGORIES

A slider also fits ORDERED categories that have no numeric value of
their own -- a spender tier, a severity level, a size class. Give it
`"values"` (the ordered list) instead of letting it derive bounds from
`df[col].min()/.max()`; the column doesn't need to be numeric:

```python
FilterBar("players", df, filters=[
    {"column": "spender_tier", "label": "Spender Tier", "type": "slider",
     "values": ["non_spender", "minnow", "dolphin", "whale"],
     "labels": {"non_spender": "Non-spender", "minnow": "Minnow",
                "dolphin": "Dolphin", "whale": "Whale"},
     "mode": "range", "default_min": "minnow", "default_max": "whale"},
])
```

Internally the values map to integer positions (0, 1, 2, ...) so
noUiSlider can drive them -- pips at each position show `labels`
(fallback: the raw value) if they fit the slider's width, otherwise
just the two endpoints. `mode="range"` commits the CONTIGUOUS SPAN of
selected categories as a list through the existing `'in'` mode --
exactly what a dropdown multi-select commits, so `propagate_to`,
`depends_on` cascades, and URL sync all keep working with no changes.
`mode="single"` commits the selected category through `equals`, same
as the numeric slider's single mode.

Reach for the ordinal slider only when the categories have a real
order the reader would drag through end to end; an unordered set (e.g.
`platform`, `country`) stays a `dropdown` -- a slider implies an order
that doesn't exist there.

The validator extends the same slider check for the ordinal case:
`values` must be a non-empty list of strings and any default must be
one of them (`filter-slider-not-numeric`, fail); a listed value that
never occurs in the DataFrame is flagged (`filter-slider-value-unused`,
warn, not fail) -- a tier legitimately going empty under a narrow date
filter is normal, not a broken config.

### Custom RawHTML lifecycle

When you do need custom JS (genuinely novel visualization), always use
the public `fw.*` API:

```js
fw.filterEngine.onReady('cpd', function() {
    // engine is ready — wire your chart now
    fw.filterEngine.subscribe('cpd', 'my-chart', _render);
    _render(fw.filterEngine.getFiltered('cpd'));
});
```

**Never** poll with `setTimeout(init, 100)`, **never** reference
`window._fwFilterEngine` directly, **never** instantiate `new SlimSelect(...)`
in RawHTML. Each of those is a validator WARN now. Use FilterBar +
ScopedDataSource for the dropdown UX; use `fw.filterEngine.onReady` for
ready-detection; use `fw.filterEngine.*` for everything filter-related.

Validator constraints:

- At most one main FilterBar per report (untitled top section).
- At most one section-scoped FilterBar per titled section.
- Section-scoped pair must be laid out as `[DataSource(s) or ScopedDataSource, FilterBar, ...content]` at the start of the section.
- A `ScopedDataSource`'s `parent` must reference a base `DataSource` (not another scoped child).
- A filter with `depends_on` must reference another filter on the same FilterBar with a real column in the underlying DataFrame.

Use `ScopedDataSource` when a section filters the *same* rows more narrowly. When the grain genuinely differs, give each section its own `DataSource` instead — different data is not a scope of the same data.

<!-- topic: live-queries -->
## Live queries: per-entity lookups a snapshot cannot carry

**Compiled is the default; live is the rare exception.** Every component
you have used so far — `DataSource`, `FilterBar`, every chart, every
table — computes at build time and ships its rows baked into the artifact.
That is the right trade almost always: it is fast, it works from a share
link or an emailed copy, and it needs nothing running to keep working.
Reach for a live query ONLY when the question is genuinely per-entity and
the entity count is too large to bake in full — "type a user id, see that
user's raw events" against a table with a million users, not "show revenue
by day" or anything a `FilterBar` over a compiled `DataSource` already
answers. If a compiled component can answer it, use the compiled
component; a live query is the opt-in exception, not a habit.

**The snapshot is ONE slice, never the whole table.** Declaring a live
query still bakes something in — the build runs the declared query once,
at build time, for a single parameter set you choose
(`snapshot_params`), and stores that one result as the ordinary snapshot
every other dataset already gets. A million-user table does not become a
million-row artifact; it becomes one example user's rows, plus a promise
that a serving host can fetch any other user's on demand. Give
`snapshot_params` so the un-hosted page still shows something real — the
`live-query-no-snapshot` WARN flags the alternative (an empty control,
standalone).

**A live query is a filter-engine DATASET, not a bespoke control.**
`ctx.declare_live_query` registers the query; a `LiveDataSource` puts its
snapshot into the filter engine under a `dataset_id` exactly like an
ordinary `DataSource`; an ordinary `FilterBar` drives it by naming, on
each filter, the declared param that filter's column feeds. Every
chart/table/KPI row built against that `dataset_id` reacts exactly as it
would to a compiled dataset — it does not know its rows came from a POST
instead of a local filter.

```python
# generator.py
events = ctx.declare_live_query(
    "user_events",                        # slug: ^[a-z0-9][a-z0-9_-]*$
    queries.USER_EVENTS,                  # SQL with :user_id, :since, :until
    datasource="demo_db",                 # must be a SQL source — see below
    params=[
        {"name": "user_id", "type": "int", "required": True},
        {"name": "since", "type": "date", "required": True},
        {"name": "until", "type": "date", "required": True},
    ],
    snapshot_params={"user_id": 1042, "since": "2026-01-01", "until": "2026-02-01"},
)

ctx.add_section("Events", [
    LiveDataSource("events", query="user_events", df=events),
    FilterBar("events", events, filters=[
        {"type": "text", "column": "user_id", "param": "user_id",
         "label": "User ID", "placeholder": "e.g. 1042"},
        {"type": "date_range", "column": "ts",
         "min_param": "since", "max_param": "until", "label": "Date"},
    ]),
    KpiRow(dataset_id="events", kpis=[{"label": "Events", "agg": "count"}]),
    DataTable(events, title="Raw events", dataset_id="events", sortable=True),
])
```

Param `type` is one of `int|float|str|date|enum`; `enum` carries
`values: [...]`; `str` may carry `max_length` (default 200). A filter's
`param` key (or `min_param`/`max_param` for a range-shaped filter —
`slider`, `date_range`) is what maps it to a declared query param;
`dropdown`/`toggle`/`flag` bind an `enum` param, `slider`/`date_range` bind
numeric/date scalars, `text` binds any scalar. Live-bound dropdowns are
single-select in v1 (`"multi": False`). A second `LiveDataSource` can share
the first `FilterBar`'s filters instead of rendering its own, via
`propagate_to` on the `FilterBar` — one filter change then drives two
queries; see `demo/reports/user-event-log` for a live grouped-aggregate
query fed this way.

The declaration writes `_live_queries.json` (SQL + param schema) beside
`_meta.json`, for a host to read. The SQL never enters `data.json` or
`index.html` — the page carries only the query id, the declared param
schema, and (for the FilterBar's own dataset) the snapshot rows. Commits
are auto-query for dropdown/toggle/date-preset/slider-release, explicit
(Enter/blur) for text — typing alone never fires a query.

**Combine freely with compiled components.** A live dataset and a compiled
one can sit in the same report, even the same section — nothing requires
an all-or-nothing choice. `demo/reports/user-event-log` puts a live
`FilterBar`-driven KPI row, two charts and a table above a plain compiled
`LineChart(..., static=True)` showing the same metric aggregated over the
*entire* history: the live components answer "show me this one thing in
detail, right now", the compiled chart answers "how does this look in
aggregate, over everything" — a live per-entity lookup is a poor way to
answer that, and a compiled aggregate answers it for free. Reach for
`static=True` on a chart/table sharing a section with live components
whenever what it shows is a compiled aggregate, not a per-entity slice.

**The standalone degradation.** Without a host advertising `live_query_url`
(standalone build, share link, email snapshot, an old host, or — the
common case while you are writing the report — an artifact just opened
from disk), every live `FilterBar` renders server-side disabled with the
label "Live lookup — available when served by a host; showing data from
the last build", and the baked snapshot stands. This is not a degraded
error state; it is correct behavior with nobody to ask. Two hosts
currently implement the fetch: the portal in production, and `trellum
serve` for local development — the dev server answers the same request
shape against the project's own data sources when the report you are
serving declared a live query, through the identical `coerce_params` /
`check_sql_safe` / `inject_limit` guard rails
(`trellum/data/live_query_guard.py`) the portal's production endpoint
enforces, so what works locally is a real preview of what the portal will
do. Use `trellum serve` (not a bare file open) while iterating on a live
query if you need to see it actually fetch.

**SQL sources only.** The host executes the manifest's SQL on demand, so
the datasource must have a connection driver (`sqlite`, `duckdb`,
`postgres`, `mysql`, `bigquery`, ...). File/API/sheet sources fail the
`live-query-source-not-sql` check. Referencing an undeclared query id is
the `live-query-unknown` FAIL; a bad param schema (including `required:
false`, which literal substitution cannot support) is
`live-query-param-schema`; the SQL's `:name` placeholders and the declared
params must agree in both directions (`live-query-sql-params` — an
undeclared placeholder FAILs, an unused param WARNs); a declared param no
filter binds is `live-query-param-uncovered` — it could never change from
its snapshot default. `trellum checks` lists every `live-query-*` id (and
every other check id) with its level; `trellum guide validation` explains
suppression.

<!-- topic: review -->
## The live review loop

Start this loop automatically when creating or updating a local report for
a person. The report request includes opening it for review; no separate
launch request is needed. Explicit build-only/source-only requests, CI and
unattended publication do not start a local session. Honor requests for a
plain preview or no browser.

Review mode turns a served report into a feedback surface: the user clicks
elements in the browser, types change requests, queues them with one optional
chat message, and hits **Send** — you receive the batch in the terminal with
each item's section title, component kind and title, DOM id, and selector,
which map straight to lines of `generator.py`.

The loop, from your seat:

1. `python -m trellum review start reports/<slug>` — builds if output is
   missing (`--rebuild` to force), starts or reuses the background server,
   enables review mode, and attempts to open the host browser. Build changed
   source first with `--no-serve`, or pass `--rebuild`, so existing output
   cannot hide your edits. On a remote/headless host, use `--no-browser` and
   open the printed report URL through the agent's browser integration.
   Verify the intended report loads in the browser available to the user,
   and share a clickable link before waiting for feedback. If browser access
   is unavailable, say so and provide a working link; do not claim it opened.
   If a server predating review mode holds the port, rerun with `--restart-server`.
2. `python -m trellum review poll --report <slug>` — **BLOCKS** until the user sends
   feedback. From an agent harness, run it with a generous timeout or as a
   tracked background task; if it gets killed, just rerun it — queued
   feedback is never lost. Exit codes: `0` feedback arrived, `2` your
   `--timeout` elapsed, `3` the user ended the session.
3. Edit `reports/<slug>/generator.py` and rebuild with
   `python -m trellum.run reports/<slug> --no-serve`. The browser notices
   the rebuild and reloads itself within ~2 seconds — never hand-edit
   `output/` HTML, and never restart the server to "refresh".
4. Use the session returned with the picked-up feedback when replying:
   `python -m trellum review poll --report <slug> --session <session>
   --reply "what you changed"`. The reply appears in the browser's chat and
   completes that feedback, then the command waits for the next round.
5. Repeat until poll exits `3` (the user pressed End, or Send & End — that
   final batch still arrives first). `python -m trellum review end` ends
   it from your side when the user asks you to wrap up in conversation. For
   an explicitly requested plain preview without feedback, use `trellum serve`.

**Several reports, several agents, one project:** one server serves the
whole `output/` tree and one review session spans it — every report page
gets the overlay, and batches are tagged with their report's slug. When more
than one agent works the same project, each MUST poll with
`--report <slug>` (and reply with `--report <slug>`): a slug-scoped poll
drains only that report's batches, so agents never steal each other's
feedback. A slug-less poll drains everything — fine only when you are the
only agent. Different projects are automatically separate: each output
directory gets its own server on its own port (discovered via
`/_fw/server.json` identity on ports 8050–8069), with fully independent
review state.

**Small styling requests:** use the captured report slug, section and component
title to find the affected source first. Generated component IDs identify rendered
elements, not source lines. A KPI selection identifies the whole card; use the
user's wording to distinguish its number from its label, and clarify only when
the requested target is ambiguous. For a color-only change, edit the affected
source style or theme token, build only that report with
`python -m trellum.run reports/<slug> --no-serve`, check build validation, and
verify the requested appearance while preserving the value and sibling elements.
Keep investigation proportional to the request: a styling edit does not require
unrelated data analysis or rebuilding every report. Reply with the original
feedback identity after verification and continue polling the same report scope.

**Activity during a round:** polling returns a `feedback_id` and `session` for
each batch. Pickup appears beside that feedback in the conversation. Report
concise, factual public updates when useful:

```
python -m trellum review activity "Checking the selected chart's date filter" --report <slug> --session <session> --feedback <feedback_id>
python -m trellum review activity "Building the updated report" --state rebuilding --report <slug> --session <session> --feedback <feedback_id>
```

This sends `POST /_fw/review/activity` with `session`, `slug`, `feedback_id`,
`state` and `summary`. States are `working`, `rebuilding`, `waiting` (input
needed) and `failed`. The summary is 1–500 characters. It must describe actual
observed work, never private reasoning, invented steps, percentages or ETAs.
Activity does not reply, dequeue follow-ups or complete a round. Use `review
reply --report <slug> --session <session> --feedback <feedback_id> "what changed"`
after rebuilding to complete one request. Omit `--feedback` and retain the
original `--session` to complete all picked-up feedback in that scope. Use the
identity returned with the work; never look up the current session to acknowledge
an older batch. A stale session or feedback ID is rejected. Replies without
either identity remain compatible as chat text and do not complete feedback.
The HTTP reply endpoint accepts the same optional `session` and `feedback_id`
fields, with identical completion rules. Queued follow-ups stay queued until polled.

The local protocol retains at most 120 activity records, pruning completed or
failed records first and refusing additional feedback if all records are still
unfinished. Request IDs retain duplicate protection for up to 10,000 sends per
session. Activity is a latest observation per request, so repeated polling or
reconnect does not append duplicate events. Repeating the same summary renews
presence but does not change the meaningful-update time. After 90 seconds with
no scoped poll or activity, presence becomes unknown; a heartbeat proves contact,
not progress. Elapsed and last-update times remain visible without fabricated
detail. Restarted servers retain activity and treat presence as unknown until
the agent contacts them again.

The user can also send element-free chat messages; they arrive as a batch
whose `items` list is empty and whose message is the `note`. And on Chart.js
charts they can point at the data itself — Alt-click picks the nearest data
point, dragging marks an x-range — which arrives as a `data` field on the
item (`chart-point`: series/x/value; `chart-range`: x_from/x_to plus
per-series n/min/max and the points). That is a data investigation, not a
styling request: answer it with `trellum query` against the exact dates
before touching any code. Everything is served from the normal `trellum
serve` server — review endpoints live under `/_fw/review/`, loopback-only,
and the on-disk HTML is never modified (the overlay is injected into the
served copy only).

### Building an analysis from local report evidence

Analysis is local-first. Eligible report manifests under this project's
`reports/` directory are available as sources whether or not they have been
published. A report may query a remote configured data source; that does not
publish the report or analysis. Raw files need an explicit reader or report
before they can serve as report evidence. Creating and reviewing an analysis
does not publish or push anything.

When asked to make an analysis from a source report, keep the source report
slug, destination analysis slug, requested format, and reporting period and
filters explicit throughout the session. If the source is missing or
ambiguous, offer the visible report titles and ask which one to open. Default
to an article unless a presentation is requested. Build the chosen source with
`python -m trellum.run reports/<source-slug> --no-serve` before handing over
the workspace. In the workspace, missing or stale sources need an explicit
**Build report** or **Rebuild report** action; selection alone does not run them.
Start the workspace with the source preselected when known:

```
python -m trellum analysis session reports/<analysis-slug> --source <source-slug>
```

The first `--source` chooses the initial report. The workspace's source
picker lists all visible project reports. **Analysis** and **Reports** each fill
the workspace. Use **Select element** in the workspace toolbar; embedded pages
reuse the ordinary annotation popup. The Reports page selects whole charts or
sections as evidence for the active analysis; the Analysis page targets
individual headings and text blocks for edits. Use **Queue** or
**Queue & send** in the popup; the queue belongs to the analysis session.
The workspace **Queue** button opens the shared queue and chat as an overlay
without resizing the report. **Report only** / **Analysis only** hides workspace
controls for screenshots; Escape or **Back to workspace** returns to the session.
All workspace requests default to the active analysis. Source selections
carry an evidence-addition action, original report identity, frozen filters,
and capture; analysis selections carry an editing action. Read the context
note and update `content.md` or `slides.yaml`. Keep the note and captured
context together. Ordinary standalone report review retains its source-edit
behavior; open that review when the user asks to edit the source report itself.

Selection context is captured when the item is queued, including the source
page, active filters and built version, plus a chart snapshot when available.
Treat that queued context as the user's evidence even if they later switch
pages or filters. If the source is rebuilding or its view changed, wait for
the asynchronous build to finish and ask the user to select it again before
relying on a new snapshot. For presentations, use the stable `section.id` as
slide context because a selection may point to an enclosing section. Ask for
the intended wording when an annotation is unclear or garbled.

Run one destination-scoped listener for the whole workspace:
`python -m trellum review poll --report <analysis-slug>`. Source and analysis
requests arrive there together, with the clicked source and default
destination shown per item. Treat a destination in the user's note as the
explicit request. The command returns a batch; handle it, reply in
the same analysis-scoped session, and poll again until the user ends review.
Keep the agent turn active while waiting. A background listener followed by a
final answer does not consume feedback. Never start separate source listeners
for this workspace or drain unrelated report queues. Replies appear in the
workspace chat; explain which source or analysis you updated.

For chart comparisons, inspect the captured reporting dates and query the
source before claiming a change. Compute weighted ratios as
`sum(numerator) / sum(denominator)`; label dates and distinguish percent
changes from percentage-point changes.

The workspace uses the loopback-only review API. A `localhost` URL on a phone
points back to the phone, and a bare LAN URL does not make the review API
available. Remote phone review requires a protected, authenticated proxy that
keeps review requests on the local server; do not expose the development
server or review endpoints directly to the LAN.

<!-- topic: portal -->
## The portal loop (when `.mcp.json` names a `trellum` server)

A repository wired with `trellum setup portal` publishes to one studio on the
portal, and that studio is reachable as MCP server `trellum`: the same tools
the portal's own assistant has, under the key owner's role. The key is
`TRELLUM_API_KEY` in `.env`; the config files only reference it. Never paste
it anywhere else, and never put a password, key or token into a tool call.

**Viewers have read-only access**, including permitted report data and any
source reads their grants and available tools allow. They cannot create, edit,
build or publish reports, even with a write-scoped API key. For a viewer's
report request, explain that a developer must author it and continue helping
with the permitted data question.

For studio Chat reads against Vertica, use `describe_source` with a term such as
`gross revenue` or a known qualified relation name. If the preview is empty,
try a single relevant word. If it is partial or lists only a matching column,
search the qualified relation to find additional fields. Use the returned names
and Vertica SQL for the permitted analytical query.

The authoring and publishing loop below is for **developers and administrators
with repository access**. The portal tools do not author report source.
Local work comes first:

1. **Edit** `reports/<slug>/` and build it:
   `python -m trellum.run reports/<slug> --no-serve`.
2. **Validate**: `python -m trellum validate reports/<slug>` — no FAILs.
3. **Commit and push.** The portal fetches the branch it is configured for;
   it never reads your working tree.
4. **`check_repo_changes`** — what the portal would publish: the remote head
   it last saw and when (`remote_checked_at`), the reports added, modified and
   removed since the last publish, data-source declarations that changed, and
   the last error. In `auto` publish mode every fetch publishes itself and
   nothing stays pending; in `manual` mode this is the review step. Say what
   is pending in one line before asking to publish.
5. **`publish_repo_changes`** (manual mode) — publishes at the reviewed head.
6. **`run_report`** queues a build; **`get_report_details`** reads the result:
   last run, status, and the validator summary (fail / warn / suppressed) as
   the portal saw it. A FAIL here is the same FAIL `trellum validate` shows
   locally — fix it in the repository, not on the portal.
7. **Data-source failure** (a build that fails in the driver, or a source the
   portal marks blocked): **`test_data_source`** re-runs the connection test
   and reports the detail line. If credentials are missing or wrong,
   **`configure_data_source`** does not take them — it returns the portal's
   Configure link, and a person types the secret there. Tell the user which
   source, hand them the link, then re-run the test.
8. **`create_alert`** when the user wants to be told about something: a
   report, plain-language instructions ("tell me if APAC DAU drops sharply"),
   a trigger (after each build, or a schedule) and recipients. `update_alert`
   changes one. The portal's own agent decides at each run whether to alert.

Scope: `check_repo_changes`, `list_reports`, `get_report_details`,
`query_report_data` and `read_doc` work on a `read` key;
`check_repo_changes` also requires developer access.
`publish_repo_changes`, `run_report`, `test_data_source`,
`configure_data_source`, `create_alert` and `update_alert` need `write` scope
*and* the organization's actions switch on; the harness asks before each
call, and every call is audited under the key. These actions require developer
access or higher; `configure_data_source` requires a studio administrator.
`run_report` starts a build of an existing report; it does not author one.

The portal never edits the repository, and neither should you through it:
a fix that belongs in `report.yaml`, a suppression or `metrics.yaml` is a
commit. A missing secret is never worked around by asking for it in chat.

<!-- topic: validation -->
## Validator response protocol (mandatory)

Every report run executes `trellum/validation/` post-generation. Output goes to console + `output/<slug>/_validation.json`.

A report task is **not done** until you have:

1. Read the validator output.
2. Surfaced every **FAIL** and **WARN** to the user with check ID, affected component/section, and a concrete fix.
3. **Fixed every FAIL.** WARNs should be fixed unless intentionally accepted (then suppress in `report.yaml` under `validation.suppress` with a one-line reason for why).
4. If the report has zero FAILs and zero WARNs, said so explicitly.
5. **Automatic review handoff.** Creating or updating a local report for a
   person includes launching it: run
   `python -m trellum review start reports/<slug>`, open the printed URL in the user's browser, verify the
   intended report loads, and share a clickable link. Follow `trellum guide
   review` for remote/headless hosts. A folder path alone is not a completed
   handoff. Keep `python -m trellum review poll --report <slug>` active;
   after changes, rebuild with `python -m trellum.run reports/<slug>
   --no-serve`, then reply through the scoped poll and continue until the user
   ends review. End the session with `python -m trellum review end` when the
   user asks you to wrap up. Explicit build-only/source-only requests, CI and
   unattended publication stop after the build. Honor a no-browser request;
   use `python -m trellum serve --background` only for an explicitly requested
   plain preview without review feedback. For an analysis, use the combined
   local workspace and destination-scoped poll described in `guide analysis`.
   Keep its feedback poll active.

Severity:

| Level | Action |
|---|---|
| **FAIL** | Must fix. Structural bug → broken rendering, missing interactivity, wrong data. Common: missing `dataset_id`, orphan FilterBar, missing DataFrame columns. |
| **WARN** | Fix unless accepted + suppressed. Common: non-date x-axis with annotations enabled (silently skipped), hardcoded colors (breaks on theme switch), missing `renderAll` in custom JS. |
| **INFO** | No action required. Just confirm intent. |

Full check list, suppression syntax, and how to add new checks: `trellum/README.md` "Validation".

### Filter coverage check

The validator emits **`chart-filter-coverage`** (WARN) for every chart whose `dataset_id` is not reached by one or more FilterBar filters — the most common silent bug, where users see filter dropdowns that change nothing on certain charts. The fix is almost always to extend `FilterBar.propagate_to` with the missing `{src_col: tgt_col}` entry.

A sibling check, **`chart-value-grain-mismatch`** (WARN), catches a subtler failure mode: the chart's value column is constant within each x-axis value (e.g. a daily total merged on `event_date` only into a date × audience × spender DataSource). Filters reach the DataSource structurally, but the chart's plotted value never changes — ratios stay constant, absolutes inflate by the count of replicated rows. Fix by extracting the column to its own DataSource at native grain (date-only) and filtering by `event_date` only there.

When a filter genuinely cannot apply to a DataSource (its SQL doesn't carry that dimension and adding it would require fictional attribution — e.g. attaching a `template_type` to a purchase event), accept the gap **per (DataSource, filter_column)** in `report.yaml`:

```yaml
validation:
  accept_inactive_filters:
    tc_rev_gop3:
      - template_type   # purchases don't carry a template_type — see queries.py:156
    tc_boost_gop3:
      - template_type   # boosters live in economy_balance, no template dim
      - chest_tier
```

This is the **preferred** form because future dead filters on the same DataSource still fire — only the explicitly-listed columns are silenced. The broader `validation.suppress_per_dataset: {ds: [chart-filter-coverage]}` swallows ALL future inactive filters on that DS and should be reserved for DataSources that are fundamentally non-reactive (tiny static rollups feeding one chart).

Full per-chart, per-filter matrix lives at `output/<slug>/_details.json` (also embedded in `_meta.json` under `details.filter_matrix`) and can be rendered as a coverage table. `details.totals` carries dataset count, chart count, total row count, total serialized data size — so you can see at a glance how heavy a report is. There is also a `data_source: "real" | "mock"` flag and an amber banner when the run was a mock/test build, so synthetic row counts don't get read as production reality.

With the health view enabled (`?health=1` in the URL, or an embedding application that reports the viewer as an admin), the rendered report itself shows a small **filter-health badge** above each chart whose dimensions are not all reactive — a red `⚠ N/M filters dead` chip that pops a styled per-filter detail panel on hover. Hidden by default for non-admins so end-users see a clean report.


### Suppression hierarchy

Three layers, narrowest → broadest:

```yaml
validation:
  # Granular, PREFERRED — accept specific (DataSource, filter_column) pairs
  # as inactive. Any OTHER inactive filter on the same DS still fires.
  accept_inactive_filters:
    pf_country_gop3: [platform]
    pf_cz_gop3: [platform, spender_tier]

  # Per-DataSource — silences the named check ID for ALL filters on that DS.
  # Use only when the DataSource is fundamentally non-reactive across every
  # dimension (tiny static rollup feeding one chart).
  suppress_per_dataset:
    economy_test_net: [ds-no-filterbar]

  # Global — silences every instance of the named check ID across the report.
  # Last resort; use for systemic exemptions (e.g. annotations-non-date-x-axis
  # on a report that is intentionally month-bucketed).
  suppress:
    - some-systemic-check
```

Suppressed checks are NOT removed from the result — they're flagged with `suppressed: true` and grouped under **Suppressed** with rationale text. The matrix renders suppressed inactive cells as `✗ⓢ` so a reviewer can audit later. Always pair a suppression with a `# rationale:` YAML comment naming the specific reason.

## After framework changes (only if explicitly asked)

If the task explicitly requires modifying `trellum/*`:

1. **Add or update validation checks in `trellum/validation/`** for the new behavior — non-negotiable. Skipping silently breaks future reports.
2. Run unit tests:
   - `python3 -m pytest trellum/testing/test_components.py -v` — component changes
   - `python3 -m pytest trellum/testing/test_js_runtime.py -v` — JS runtime changes
   - `python3 -m pytest trellum/testing/test_interactions.py -v` — theme / rendering changes
3. Rebuild a couple of this project's existing reports to verify nothing broke —
   pick ones that between them cover charts, KPIs, filters and any RawHTML:
   ```bash
   python3 -m trellum.run reports/<slug> --no-serve
   ```
4. For broader coverage, `python3 -m trellum.run --all --no-serve`.

## This framework ships from the monorepo

The framework lives at `trellum/` in the Trellum product monorepo and is also
published as a standalone wheel. It is not a separate repository or submodule,
so framework changes use an ordinary monorepo branch and commit.

The control plane and framework share one version:
`trellum_portal/__init__.py` and `trellum/__init__.py` must agree. After changes
merge to `main`, an annotated `vX.Y.Z` tag starts the release workflow, which
checks both versions, publishes the product images, and creates the GitHub
Release. Do not create releases manually or maintain a moving release branch.
The framework workflow builds and tests the standalone wheel; publishing that
wheel to PyPI is a separate protected dispatch at the immutable release tag.

The complete versioning rules, checks, and release procedure are in
[`RELEASING.md`](RELEASING.md). Read it before tagging a release or changing
either `__version__`.

## What NOT to do

- **Do not edit `trellum/*` while building a report.** Reports only touch `reports/{slug}/`. If a task seems to require framework changes, stop and discuss scope with the user — framework changes affect every report.
- **Do not run `--all` to verify a single change.** Build only the affected report (`python3 -m trellum.run reports/<slug> --no-serve`).
- **Do not start the preview server to check whether a build worked.** The build prints its own result and the validator writes `output/<slug>/_validation.json`. A bare `trellum.run` blocks until killed; `--no-serve` exits.
- **Do not write custom Chart.js code for any chart type listed above.** Use the framework component.
- **Do not hardcode colors.** CSS variables for HTML/CSS, `getThemeColors()` for Chart.js.
- **Do not import Chart.js or other JS libraries.** Bundled in `trellum/static/vendor/`.
- **Do not write connection / credential code.** Use `ctx.get_connection()`.
- **Do not use Chart.js native `legend: { display: true }` on non-doughnut charts.** The `fwLegend` plugin handles it.
- **Do not open `output/<slug>/index.html` as `file://`.** `data.json` is fetched via XHR and requires HTTP — the runner serves automatically on :8050.

## Licensing (applies to every change)

Owned Trellum code is AGPL-3.0-only. Third-party and pre-existing contributor
notices retain their own terms.

- **Preserve copyright, modification, and licence notices.** `LICENSE` governs
  owned code; generated reports carry the runtime notice and exact source link.
- **Adding a dependency means updating `THIRD-PARTY.md` in the same commit.**
  `docs/LICENSING.md` has the audit command. A new licence still needs review
  because it can change what a downstream user may do with a build.
- **Bundling is the stricter case than depending.** Code added under
  `static/vendor/` ships inside every copy of this repository, so its notice
  travels with it — record it in `static/vendor/MANIFEST.json`.

<!-- topic: upgrade -->
## Upgrading reports to a new framework version

Run through this after the framework is upgraded in a reports project, before
the next scheduled build. Each entry says what changed, how to find the code
it affects, the fix, and how to check the result. Newest first.

### 0.9.0: pandas 3, and repeated text from `query_df` as `category` columns

**What changed.**

- pandas 3.0 is required. Text built from Python strings is pandas' `str`
  dtype instead of `object`, and copy-on-write is always on.
- `query_df` returns a text column whose values repeat (at most half of
  them distinct: titles, platforms, countries, dates stored as text) as a
  pandas `category` column, categories sorted. Values, row order and every
  other column are exactly as before. Mostly-distinct text (ids, emails, free
  text) stays plain text. The local query cache is keyed on this, so old
  cached results are not reused.

**What breaks on a `category` column, and the fix.** Each of these raises
the error shown, so a build that still has one fails loudly, with a `[HINT]`
line pointing here. None of them changes output silently.

| Code in `generate()` | What happens | Fix |
|---|---|---|
| `s.map({...})` then arithmetic | `.map` returns a category when the mapping is one-to-one; `* x` raises *"Object with dtype category cannot perform the numpy op multiply"* or *"unsupported operand type(s) for \*: 'Categorical'"* | `np.where(s == "source", 1, -1)`, or `s.map({...}).astype(float)` |
| `pd.to_datetime(s)` then `<`, `>`, `between` | on a large column it returns a category of dates; comparing raises *"Unordered Categoricals can only compare equality or not"* | `pd.to_datetime(s.astype(str))` |
| `s.min()`, `s.max()` | raises *"Categorical is not ordered for operation min"* | `s.astype(str).min()` |
| `s.fillna("Unknown")`, `df.loc[mask, "col"] = "new value"` | raises *"Cannot setitem on a Categorical with a new category"* | `s.cat.add_categories("Unknown").fillna("Unknown")`, or `s.astype(str).fillna("Unknown")` |
| `s + "_suffix"`, `a + " " + b` | raises *"unsupported operand type(s) for +: 'Categorical' and 'str'"* | `s.astype(str) + "_suffix"` |

**Different, but not an error.**

- `s.unique()` returns a `Categorical`, not a numpy array. `sorted(...)`,
  `list(...)`, `.tolist()` and `len(...)` work on it unchanged.
- `s.value_counts()` lists every category, including ones with no rows left
  after filtering (count 0). `groupby`, `pivot_table` and charts only show
  values that occur. If a zero row matters: `s.value_counts()[lambda c: c > 0]`.
- `s.str.slice(0, 7)` and other `.str` methods return plain text.
- `pd.concat` or `merge` of frames whose category columns hold different
  values works; that column comes out as plain text.

**pandas 3 changes that reach report code** (with or without categories):

- Chained assignment never writes: `df["a"][df["b"] > 0] = 0` leaves `df`
  unchanged (pandas warns `ChainedAssignmentError`). Use
  `df.loc[df["b"] > 0, "a"] = 0`.
- `df[col].dtype == object` no longer finds text columns. Use
  `pd.api.types.is_string_dtype(df[col])`, or check for
  `isinstance(df[col].dtype, pd.CategoricalDtype)` as well.
- Parsed datetimes are `datetime64[us]`, not `[ns]`.

**Find the code.** Only lines that work on a text column that came from
`query_df` matter:

```
grep -nE '\.map\(|to_datetime\(|\.min\(\)|\.max\(\)|fillna\(|\+ *["'"'"']|\.unique\(\)|value_counts\(|== *object|\]\[' reports/*/generator.py
```

**Opting out.** Prefer fixing the expression. Where that is not worth it,
`df["col"] = df["col"].astype(str)` makes one column plain text again, and
`query_df(conn, sql, compact_text=False)` returns plain text for a whole query
(at the old memory cost).

**Check the result.** Build every report before and after the fixes and
compare the data the browser gets; it should be identical apart from
timestamps:

```
python -m trellum.run --all --no-serve            # before: then copy output/ to output.before/
python -m trellum.run --all --no-serve            # after the fixes
python - <<'PY'
import json, pathlib
for new in sorted(pathlib.Path("output").glob("*/data*.json")):
    old = pathlib.Path("output.before") / new.relative_to("output")
    a, b = json.loads(old.read_text()), json.loads(new.read_text())
    for d in (a, b):  # what differs between any two builds
        d.pop("_freshness", None)
        d.pop("_framework_version", None)
    print("same   " if a == b else "CHANGED", new)
PY
```

If the framework was already upgraded before a copy was made, build the
reports once with `compact_text=False` passed to every `query_df` call, copy
`output/` then, and remove the argument again.
