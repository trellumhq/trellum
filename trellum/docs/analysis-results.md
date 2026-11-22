# Typed ad hoc analysis data (v1)

`trellum.analysis_results` exports observations without a report, ReportContext,
project, generator, HTML, plugins or live data access. This is independent of
the Git-authored analysis articles in `trellum.analysis`.

```python
from trellum.analysis_results import export_analysis_result, validate_analysis_result

payload = export_analysis_result(
    [{'label': 'Observed totals', 'columns': ['group', 'total'],
      'rows': [['A', 12], ['B', None]]}],
    notes=['Missing values are unknown, not zero.'],
)
data = validate_analysis_result(payload)
```

`export_analysis_result(tables, *, notes=None)` returns UTF-8 JSON bytes.
`validate_analysis_result(payload)` takes bytes and returns fresh builtin
containers. Both raise `AnalysisResultError` with fixed, content-free messages.
Nothing is silently truncated or rounded; limits fail the whole document.

The exact schema is `{version: 1, kind: "analysis_result", tables: [...]}` with
optional `notes: [string, ...]`. Each table has exactly `label`, `columns` (unique,
nonempty strings) and `rows` (lists matching the column count). Unknown and
duplicate keys, non-UTF-8 data, surrogates and nested cells are rejected.

Limits apply independently:

| Item | Maximum |
| --- | --- |
| Complete serialized input/export | 65,536 bytes |
| JSON container nesting | 5 levels |
| Tables | 4 (at least 1) |
| Rows per table | 200 (empty allowed) |
| Columns per table | 32 (at least 1) |
| Cells across all tables | 4,096 |
| Label/column text | 128 Unicode code points **and** UTF-8 bytes |
| Cell/note text | 2,048 Unicode code points **and** UTF-8 bytes |
| Notes | 4 |
| Integer magnitude | 9,007,199,254,740,991 |

Supported cells are exactly builtin `None`, `bool`, `int`, finite `float` and
`str`. Boolean and integer types remain distinct. Null means missing/unknown;
it never implies zero. Decimal, date, datetime, bytes, custom objects and
containers are rejected; callers can deliberately supply a text representation
when appropriate. JSON decimals/exponents must match the shortest decimal
round-trip representation of their finite binary64 float numerically; values
that would lose decimal precision, overflow or underflow are rejected. This
allows ordinary `0.1`, while rejecting `0.10000000000000001`. Python floats
already represent binary64 values; the exporter preserves their round trip.

`dataframe_table(frame, *, label="")` produces one table for export. It accepts
an ordinary pandas DataFrame with string columns, excludes the index, and checks
shape before iterating rows. Nullable `pd.NA`/`pd.NaT` become null; NumPy
boolean/integer/float scalars become their builtin equivalents (floats wider than
64 bits are rejected). NaN and infinity remain errors, including pandas NaN.
Dates and decimals are not implicitly stringified. The table must fit the whole
document byte budget; adding tables or notes may still exceed the final budget.
Select or aggregate deliberately before exporting oversized frames.

Labels and notes are plain text data, including strings resembling markup or
instructions. They carry no authority, source identity, certification, metric
units or validated business definitions. Computed observations do not establish
that the calculation follows a canonical business definition. Consumers must
render strings as text and keep trusted metadata separate.

The portal integration hook is the internal
`apps.assistant.analysis_results.read_result(candidate, *, studio, actor, session)`.
It accepts only completed, stopped, quarantined analysis candidates, authorizes
current owner/org/studio/originating chat and inherited source/report policies
before decryption, validates immutable receipt/input/quarantine/result bindings,
and freshly checks authority/binding after normalization. It returns `data` plus
server-assembled `identity` (candidate/run/work/revision, revision number,
org/studio/user/session, input/result hashes, binding and inherited provenance).
It retains historical revision access and uses existing encrypted immutable
candidate storage; it neither changes candidate state nor stores another copy.
All unavailable/invalid cases raise a fixed PermissionDenied message.

This hook adds no route, assistant tool, provider continuation or renderer.
Runtime execution remains disabled pending qualification. Attaching these data
to a Chat turn and rendering inline is subsequent integration work. Native
report preparation and Keep retain their existing lifecycle.
