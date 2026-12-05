# Restricted native private preview, version 1

The standalone wheel exposes the same preview interface to local report agents
and embedding applications:

```python
from trellum.preview import export_preview, validate_preview, render_preview, PreviewError

payload = export_preview(ctx)         # populated native ReportContext -> UTF-8 JSON bytes
accepted = validate_preview(payload)  # hostile bytes -> detached validated JSON object
html = render_preview(payload)        # revalidates, reconstructs native components -> HTML str
```

Call `export_preview(ctx)` at the end of an ordinary report's `generate(ctx)`,
after adding its sections with explicit DataSource bindings. The returned bytes
can be handed to a local caller or written to a caller-selected preview output
file. This is an optional API; ordinary builds keep their existing HTML/data
output and behavior. The preview APIs themselves perform no output-file writes.
For example, an opt-in local generator can write the bytes alongside its ordinary
build using `Path(ctx.output_dir, "native-preview.json").write_bytes(payload)`
after ensuring the output directory exists.

The exporter traverses the actual native context and component tree. It retains
each component's supplied DataFrame, including when that frame differs from its
bound DataSource. Explicit `dataset_id` retains the ordinary native behavior:
reactive consumers calculate from the bound source; unbound consumers display
their supplied frame. Export does not automatically bind unbound components.
There is no second report authoring language: author the ordinary native report
objects and export that tree. Hosts consume the exported representation rather
than importing generated Python or loading generated HTML.

Treat every byte as hostile. An exporter can be replaced or its output forged.
`render_preview` repeats the full validation even for a dictionary returned by
`validate_preview`. Such a dictionary is mutable data, not a verification token.
`PreviewError` is a `ValueError` with `path` and `code` attributes; codes include
`invalid-preview`, `unsupported-content`, `unsupported-version` and
`resource-limit`. The message identifies the rejected field or native option.
Unsupported content fails the entire operation; source retention and repair are
caller responsibilities.

## Supported native objects and options

All unlisted options are rejected in an incoming document. Export also rejects
nondefault unsupported native options rather than silently discarding them.
Default options outside the profile retain their ordinary default semantics.

| Native object | Version 1 options |
|---|---|
| `DataSource` | Unique source `id` and actual `df`; inline snapshots only |
| `FilterBar` | `dataset_id`, actual `df`, 1–8 filter dictionaries, and optional `propagate_to` (list of target `dataset_id`s). Dropdown: `column`, optional `type="dropdown"`, `label`, `multi`, `default_empty`. Toggle: `column`, `type="toggle"`, optional `label`, `default`. Date range: `column`, `type="date_range"`, optional `label`, `default_days` (1–36600). Numeric range slider: `column`, `type="slider"`, optional `label`, `format` (number, currency, percent), and `default_min`/`default_max` within the measured range. Dropdown/toggle columns must be string/date; date ranges require date columns. Choices and bounds come from the actual filter frame. |
| `Section` | `title`, native `children`, `collapsible`, `default_collapsed`; authored anchors are unsupported |
| `Panel` | Optional `title` and native `children` |
| `Grid` | Native `children`, `columns` (1–4), `card`, `min_width` (0–1200 px), `show_titles`, `show_controls`, `color_cycle=None\|"theme"` |
| `KpiCard` | Numeric/null `value`, `label`, optional `format`, `sub`, `delta`, `delta_direction="up"\|"down"`, `alignment`, `full_number`, and `precision` (0–6) |
| `KpiRow` | 1–12 dictionary specs; optional `dataset_id`, `static`, `mobile_collapse` (0–12), `live_context`. Specs: `label`, optional `format`, `alignment="left"\|"center"`, `full_number`, `precision` (0–6), `sub`; either numeric/null `value`, or bound `agg="sum"\|"abssum"\|"count"\|"ratio"` with `column` for sums or `numerator`/`denominator` for ratios. Default aggregation is sum. |
| `LineChart` | Actual `df`, `x`, 1–8 numeric `y` columns; optional `title`, `dataset_id`, `static`, `y_labels`, `colors`, `show_legend`, `show_labels`, `y_format`, finite `y_min`/`y_max`, `tension` (0–1), `height="compact"\|"balanced"\|"roomy"`, `header_context`, `result_presentation`. A bound line can use the typed ratio list with an empty `y` and no separate labels. |
| `AreaChart` | Actual `df`, `x`, 1–8 numeric `y` columns; optional `title`, `dataset_id`, `static`, `y_labels`, `colors`, `stacked`, `show_legend`, `show_labels`, `y_format`, finite `y_min`/`y_max`, `tension` (0–1), `height`, `header_context`, `result_presentation` |
| `BarChart` | Actual `df`, `x`, numeric `y`, `title`; optional `y_cols`, `y_labels`, `dataset_id`, `static`, `horizontal`, `stacked`, `net_color`, `sort`, `show_labels`, `show_values`, `top_n`, `top_n_show_other`, `y_format`, finite `y_min`/`y_max`, and `header_context`. There is no `height` option. A bound, unstacked bar chart can omit `y` when it specifies 1–8 `ratios` with numeric `numerator` and `denominator` columns and a unique `label`. The chart divides the filtered sums. |
| `StackedBar` | Actual `df`, `x`, `series` or 1–8 `y` columns (plus `value` when long-format); optional `title`, `dataset_id`, `static`, `colors`, `normalize_toggle`, `show_legend`, `show_labels`, `y_format`, `height`, `header_context`, `result_presentation` |
| `ComboChart` | Actual `df`, `x`, `bar_y`, `line_y`; optional `title`, `dataset_id`, `static`, `bar_label`, `line_label`, `bar_color`, `line_color`, `bar_format`, `line_format`, `show_legend`, `height`, `header_context`, `result_presentation` |
| `DoughnutChart` | Actual `df`, `labels`, `values`; optional `title`, `dataset_id`, `static`, `colors`, `show_legend`, `value_format`, `cutout`, `height`, `header_context`, `result_presentation`. Native `cross_filter` uses a matching bound dropdown. |
| `TreemapChart` | Bound `df`, one or two string/date `group_cols`, numeric `value`, optional `title`, `value_format`, `static`, `header_context`. Up to 500 hierarchy paths. |
| `ScatterChart` | Unbound `df`, numeric `x` and `y`, optional nonnegative numeric `size`, `title`, `x_format`, `y_format`, `static`, and `header_context`. Up to 1000 points. |
| `DataTable` | Actual `df`, `title`, optional `dataset_id`, `static`, `columns`, `max_rows` (1–1000, display only), `sortable`, `searchable`, `live_context` |
| `ComparisonTable` | Actual `df`, `label_col`, `current_col`, `prior_col`; optional `title`, `dataset_id`, `static`, `current_label`, `prior_label`, `value_format`, `higher_is_better`, `max_rows` (1–1000) |

Report-level sections retain their title, component order and native collapse
settings. A DataSource must precede its consumers in tree order. Referenced
columns must exist with the required type in the actual component frame and
bound source. The profile supports the built-in `trellum dark` and `ocean`
palettes with default container width and system font fallback. Other themes
and nondefault report layouts are unsupported. Bounded native event annotations
and materialized metric definitions can come from the same authorized,
version-pinned report snapshot as its dataset. Native metric identifiers are
metadata; rendering does not resolve them against the host metric catalog.

Formats are `number`, `currency`, `chips`, `percent`, `ratio`, `plain`.
Explicit colors use six-digit hex `#RRGGBB`. Native filtering, aggregation,
Chart.js interactions, tooltips, responsive grids, table sorting and table
search are used directly. Display row limits do not truncate exported datasets.
Preview omits navigation, share-link copying and download/export controls.

Unsupported examples include RawHTML, arbitrary string children, custom
components or headers, KpiCard objects inside a KpiRow, unresolved metric claims, custom
output, custom themes, nondefault report layout, scopes, chunks, LiveDataSource/live queries,
cascading or custom filter plugins, numeric/boolean dropdowns, supplied filter
options/placeholders/presets,
ratio options on other chart types, chart splits and trends, table drill-down, table format/style
maps and authored CSS or callbacks. This profile does not support every Trellum
component or every ordinary component option.

## Transport and limits

The JSON envelope requires `version: 1`, `title`, `subtitle`, `datasets` and
`sections`. Optional `theme` selects a built-in palette. Optional `events`
contains up to 100 typed calendar events with plain labels and visibility flags.
Event types are `campaign`, `ab_test`, `release`, `incident`, `event` and `power_bet`. Datasets have exactly `id`, `columns` and `rows`. Column descriptors
have `name` and `type` (`string`, `number`, `boolean`, `date`), with nullable
homogeneous cells. References are explicit: component `df` refers to a dataset,
while `dataset_id` refers to an earlier native DataSource. Component nodes carry
only a registered `type`, `options`, and `children` for layout containers.
There are no Python import paths, filenames, HTML or script slots.

Limits apply before reconstruction:

- 8 MiB UTF-8 JSON; at most 8 actual DataFrames, 250000 dataset cells, 100 native
  components and 8 component nesting levels. Repeated source/static consumers
  also share a 250000-cell and conservative 8 MiB expanded-data budget; generated
  filter choices count toward that byte budget. The final escaped embedded data
  also has an 8 MiB ceiling, excluding the fixed package assets. No sampling or
  truncation.
- At most 128 unique nonempty column names, each 128 characters; reserved
  JavaScript object property names are unsupported as column names. Cell text
  is at most 4096 characters. General titles/labels are bounded to 512 characters;
  component headings/header context and the subtitle permit up to 2048.
- Numeric cells and numeric options must be finite and within ±1000000000,
  with tighter bounds for layout options. Unsafe JSON integers are rejected
  before schema validation; boolean values never pass as numbers. Numeric
  reconstruction preserves numeric meaning within these limits.
- Dates are canonical ISO calendar dates `YYYY-MM-DD`, with nullable cells;
  timestamps with non-midnight times or time zones are unsupported. The exporter
  converts native missing values/NaN to null, as ordinary reporting does;
  nonfinite numbers are never accepted in the transport.
- At most 500 choices per dropdown. Unknown fields/types, duplicate JSON keys,
  invalid UTF-8, nonfinite JSON constants, excessive JSON nesting (40 containers,
  checked before decoding), invalid references and malformed cell rows fail.

## Rendering boundary

Use a pristine installed package process to validate and render. Do not import
report Python, call the ordinary project preparation/discovery pipeline, or
install generated plugins in this process. A process already modified by hostile
Python is outside this contract.

Trusted rendering constructs only the fixed native factories and the exact
native dropdown/date-range plugins. Its opt-in plain-text policy escapes report,
section, panel and chart titles at HTML sinks. Native filter labels/attributes,
table cells, KPI labels and tooltip text retain native context-specific escaping
or DOM text assignment. Date-input attributes derive only from typed calendar
dates. Color values and layout fields are validated before reaching style sinks.
Dataset strings retain their values; they are not HTML-escaped as data.
Native aggregation and filter indexes use null-prototype maps to retain values
such as `__proto__` as ordinary category data.

DOM IDs are regenerated; there are no manifest-selected output filenames.
Embedded JSON escapes HTML delimiters, including `</script>`, and line separators.
All executable code and CSS come from the installed package. Chart.js and Slim
Select assets are embedded from the wheel's vendored files; there are no external
fonts, CDN links or data URLs. The fixed bootstrap dispatches the native renderers
and never accepts generated code. It does not include the ordinary data loader,
URL state sync, refresh polling, live-query/chunk loader, project extensions,
review callbacks, PWA/service-worker support or host integration.

The footer carries the installed runtime version, exact source link and embedded
AGPL licence text. The source link uses a separate context and no referrer; it
cannot navigate the preview frame. Restricted hosts should omit the iframe's
`allow-popups` permission and provide a usable source link in their trusted
surrounding UI. The destination is package/operator metadata, not document input.
Document checks live in `trellum/validation/private_preview.py` and run again on
every render, including documents already validated by a caller.

Provenance, source-policy evidence, work/revision/run identity, hashes and
package/runtime identity must be supplied and bound independently by a trusted
controller. None are accepted from this document. This package API adds no
execution service, portal route, storage model, publication flow or containment
guarantee. Separate-origin framing, sandbox/CSP policy, resource control for the
renderer process and authorization remain integration responsibilities; a frame
sandbox alone does not establish navigation/exfiltration safety.

## Explicit ordinary-generator build

`python -m trellum.preview.build reports/example --output result.json` discovers
an ordinary `BaseReport`, calls `generate(ctx)` and exports the populated native
context. Relative Python helpers work as in ordinary discovery. The destination
must be new. Failures produce no successful artifact; unsupported content raises
the existing exporter error. Ordinary HTML builds are unchanged. This command
never serves or publishes. `trellum.preview.build.build_preview(path)` returns
the same bounded bytes without writing an artifact.

This loader executes arbitrary Python and is **not an isolation boundary**.
Untrusted generators require a qualified disposable analysis sandbox. Never
import this module into web/admission or trusted rendering processes. A separate
pristine renderer must independently validate exported bytes after trusted
termination; an exporter success is not an admission decision.

Portal report requests derive one generator root from the immutable source
manifest and stage that subtree at `reports/report`, preserving relative paths
and source bytes. Files outside that root and multiple/missing generators are
rejected. Analysis requests retain `analysis.py`; repair is unsupported. File
hashes and layout, revision identity, operation and output allowlist remain bound
to the request and receipt. No execution authority is enabled by this contract.
For a private snapshot of a published dataset, the controller can stage
`snapshot_presentation.json` beside the generator. It carries the events and KPI
definitions from the same authorized build as the data rows, up to 64 KiB.
The build materializes claimed KPIs into typed native specs. Chart annotation
visibility can be set with `annotations.default_visible` in the report manifest.
The renderer consumes these as validated data and never loads metric or event
files from a project.

The controller bounds `report.yaml` to 64 KiB, 5000 parser events and depth 12,
and rejects YAML anchors and aliases before constructing configuration objects.


## Native interaction adapter

The fixed executable assets include a passive host adapter using the same
component identification function as the local review widget. It makes no HTTP
requests and includes no localhost review-session transport. A top-level native
preview remains an ordinary standalone report without a connected host.

An embedding host may transfer one `MessagePort` to the exact native iframe with
`postMessage({type: "fw-native-connect", version: 1}, "*", [port])`. The wildcard
is necessary for an opaque sandbox origin; it is not a host-origin permission.
The document accepts one connection from `window.parent`. Subsequent messages
travel on that port, rather than a globally accepted window-message listener.

The child sends `{type: "ready", value: {version: 1}}`. Host commands are
`{type: "select", value: boolean}` and `{type: "restore", value: state}`.
Child events are `selecting` (boolean), `selection` (bounded component
`id`, `kind`, `title`, `selector`, and optional bounded plain filter snapshot),
and `state` (bounded control values and vertical scroll). Selection contains no
HTML, code, credentials or authority. It describes rendered content; the host
must bind it to its independently verified work/report/revision and reauthorize
any later use. The host owns conversation purpose, queue, submission and tools.

State restoration applies only to existing native dropdowns and date/search/text
inputs with valid bounded values. It does not restore arbitrary DOM, tables,
JavaScript, model messages or permissions. A host should key state by actor,
work/report identity and exact revision and discard it after access changes.
Close the port when disposing the frame; reject late events after navigation.
The adapter preserves the existing script-only sandbox and hash-only CSP;
`allow-same-origin`, network access and arbitrary scripts are not required.
