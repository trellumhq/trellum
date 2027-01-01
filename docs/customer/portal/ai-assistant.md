# The AI assistant

The assistant focuses on business analysis, data, reports and Trellum workflows.
It can respond to greetings and a brief requested joke. Its instructions direct
unrelated substantive questions back to analysis and reporting. For example,
analyzing a veterinary practice's revenue fits that role, while advice about
treating a pet falls outside it. This guidance depends on the model following
its instructions. Source access and tool permissions are enforced separately.

Open **Chat** in the studio navigation to ask questions about your connected
data sources. For example, “How is revenue?” uses the sources you have
permission to query. In the Chat pilot, source-backed answers lead with a short
explanation. A period comparison gives the date ranges, values and change.
Ask for a table or raw query results to see the returned rows directly. Ask
about a particular report or attach it to work with its published figures. Chat is available to users with
full studio access. The contextual AI assistant panel remains available on
other studio pages and reports; people with access to selected reports keep
their report-bound assistant.

**Viewers** can ask about reports and source data they are authorized to read
and see tables and charts inline in Chat. Full studio access opens the
workspace. Direct data-source queries still require an explicit source grant.
Creating, editing, copying, building, keeping, or publishing a saved report
requires developer access or higher. If you ask for a saved report as a Viewer,
Chat can still answer the data question inline and explain the role needed to
save or publish it.

Conversations are private to the person who started them. The conversation list
shows 25 chats per page and searches titles as you type. Choose **New chat** to
start a separate conversation, or reopen an earlier chat from the list. The
selected chat stays in the page URL so reloads and direct links reopen it after
checking your access. Sharing that URL does not give someone else access.
Answers and result tables stay inline in the conversation, including their
source evidence and existing action approvals.

Organization admins can configure the maximum stored chats per person in
**AI settings → Storage & history**, independently of model setup. The default
is 200 across the organization's studios and conversation purposes. Lowering
the maximum preserves existing chats. At the limit, the composer keeps the
draft and links to **Manage my chats** for reviewed deletion. See
[Manage stored chats](chat-history.md) for counting, privacy and deletion rules.

It is off until an organization admin turns it on, and it needs your own
model provider key. Nothing about it runs, costs anything, or sends data
anywhere until someone deliberately configures it.

## What it can and cannot do

**It can explore explicitly authorized SQL sources.** In a studio
conversation, it can discover permitted tables, inspect their columns, and run
read-only analytical queries, including joins and aggregations. An administrator
must first enable the connection for named users or groups in **AI settings → Source data access**. Report visibility and administrator status do not grant this access.
Queries run as durable worker jobs. Accepted source-backed questions continue
when you leave the page; return to the conversation to see the saved reply.
You can stop a pending reply. Report-bound conversations continue
to use their report's published data.

**It reads published reports on request.** Ask what a particular report
shows or select it under **Add context**. The assistant can filter and
aggregate the data published with that report. Developers with authoring
access can also create a report from source results or edit an existing
private draft.

Source results include the executed SQL, execution time, returned table and
truncation indicator. They are labeled exploratory: a successful query does not
prove that its calculation matches the business meaning of your question.
Changes to a grant or its source configuration invalidate earlier source evidence
in a conversation. Start a new conversation with the current permissions.

**Shared portal actions require approval.** An organization admin can let the
assistant propose actions such as configuring or testing a data source, building
a shared report, publishing repository changes, or setting up an alert. Each
proposal waits for a person to approve it in the panel. See
[Actions and approval](#actions-and-approval).

Ask it to find an alert by report name, report slug or rule name. It returns
the rule's stable ID and detail link; when names match several rules, choose
the report and rule you mean. `get_alert` reads settings, recipient summaries,
the latest live condition and interpreted evidence window. These reads use
the same report visibility as the Alerts page and do not change any settings.

Updates carry the current `edit_revision` from discovery or the create/update
result. Approval checks that all editable settings and recipient memberships
still match. If somebody edited the rule meanwhile, the assistant must read it
and propose again. Older pending updates without this token also require a
new proposal. Frequency, delivery-time and recipient edits preserve the
condition episode. Changes to the report, instructions or evaluation timezone
change the condition revision; the edit revision covers all editable settings.

The assistant can explain its currently available reads, actions and limits
for your role, conversation scope and organization action policy. Report-bound
conversations can discover only their report's alerts and cannot update them.
If you have full studio access, start a studio conversation to propose an edit.
Provider chat/tool compatibility is checked separately in AI settings.

MCP uses the same discovery and update tokens. Reads need no configured model
provider. MCP updates execute with a write key and enabled organization actions
under the calling harness's approval; they do not create panel approval cards.

**It only sees one studio.** A conversation belongs to the studio it was
started in, and the assistant reads that studio's reports and no others.
Someone who cannot open a report in the portal cannot get its numbers out of
the assistant either — access is checked the same way for both.

**Check the evidence behind an answer.** Chat streams Markdown replies directly
and grounds figures in executed, authorized tool results (built-report queries,
governed SQL/API/tabular source reads, and attached inline charts via
`render_chart`). Each analytical answer cites the data source or report used,
and you can inspect the executed query, filters, dates, and returned rows
directly in the conversation.

Tool outputs establish the exact queried rows and values, but they do not prove
that the model chose the right metric definition, wrote the intended SQL filter,
or explained a cause correctly. Qualitative explanations remain model
assessments, even when a canonical metric was calculated. When a request is
ambiguous, Chat can present interactive clarification cards (for metric,
period, or funnel choices) or a studio report picker above the composer before
querying.

Review the query, filters, dates, metric definition, and any truncation before
relying on an answer. There is no guarantee that every question receives a
correct answer.

## Single-query tables in pilot organizations

An operator can enable this path for selected organizations by setting
`TRELLUM_GROUNDED_CHAT_ORGS` to a comma-separated list of organization IDs.
The default list is empty. Restart the portal processes after changing the
setting. New turns use the current selection and resumed turns keep their
original selection.

For a question that one report or approved metric query can answer, Chat can
return a table in the same model call that requests the data. The portal checks
the requested query parameters against the executed scope and renders the
selected columns from the returned rows. The source and filters appear below
the result. If an optional chart cannot represent those cells, the table is
still available. Questions that require several sources or additional
interpretation can use the full analytical review.

An eligible report result can also be presented after the query finishes.
Trellum binds the columns and execution details to the current question. For
a direct SQL read in workspace Chat, including PostgreSQL or Vertica, the
worker can return the completed rows as an exploratory table. For example,
ask “Show a reviewed table of gross and net revenue by business date.”
The portal rechecks the source grant and the saved query result before
showing the table. If you also ask for a briefing, a recommendation or an
explanation, Chat keeps the rows as evidence for the written answer.

If a model reply is interrupted just after the worker finishes a SQL query,
workspace Chat opens the completed query's evidence table when the entire
result is still available and you have access. Chat flags the interrupted
explanation and keeps the original query rows available for inspection.

For an unfiltered sum from one PostgreSQL table, Chat can compare two
adjacent periods of the same length. The result gives both date ranges,
totals and the difference. Percentage change is shown when the earlier
total is positive. Unless you supply an end date, the comparison ends on
the latest date in the source.

For example, ask “Compare actual net sales by channel in the warehouse with
the targets in the connected spreadsheet for the same week.” In the pilot,
Chat can compare a PostgreSQL result with a separately authorized tabular
result. Each needs one row per key, matching dates and compatible additive
measures and units. The workspace matches the returned keys and calculates
actual minus target. It reports the overall gap and identifies the largest
shortfall, including ties. A matching set of returned keys does not establish that
an upstream filter includes the entire business. Register a local data file
as a governed source and grant access before referring to it in workspace Chat.

To ask about a particular PostgreSQL connection, select it under **Add context**
in workspace Chat. When the connection is the only attachment, report and
metric queries are hidden and PostgreSQL reads use that connection for the
current question.

Operators can match the request ID in AI insights to the
`grounded_chat.provider_call` and `grounded_chat.table_ready` server log
records. The former reports duration and provider-reported token counts for
each attempt. The latter records elapsed time just before the server sends
the accepted table to the browser. Both use metadata only.

In workspace Chat, an authorized author can ask “Turn that into a report”
after receiving a complete SQL table or a report-query table. With
private builds and previews enabled, select **Open report** to see the draft.
Ask “Rename this report” with a new title or “Add a bar chart” to edit the same
draft. A SQL draft retains the authorized query result. A draft based
on a published report retains its reviewed snapshot. Source permissions and
data retention still apply when opening or building the draft.
Publishing a report requires an eligible source that can be shared with the
intended audience.

### Editing an existing report

Developers with report-source access can choose **Options → Open in Chat** on
a report. The workspace carries that report into the new private conversation.
For eligible native reports, import the source and attach the private draft.
For repository-built reports, the attachment lets Chat inspect the published
data and source. Integrate layout and source edits through the studio repository.

In pilot organizations, a private chart can use a complete, unchunked dataset
from an accessible published report. Chat can carry the required columns into
a private snapshot and preserve interactive filters. A return-rate chart uses
the sum of returned orders divided by the sum of orders for the selected
filters. Opening and building the snapshot rechecks access to its report and
the exact saved build. Changed, removed or unavailable source output requires
a fresh snapshot. The resulting private chart uses the saved reporting data.

Choose the starting point that matches the change:

| Starting point | What Chat edits |
|---|---|
| A report already built in your private workspace | Ask for the change in its conversation or attach the draft. A successful edit builds a new revision of the same private work. |
| A published native report offering **Edit in Chat** | Import its verified source into a private draft, choose **Open in Chat**, then **Attach private draft**. Ask for the change and inspect the new preview. The published report remains available to its readers throughout. |
| A table returned from a published report | “Turn that table into a report” creates a private snapshot of the returned values. It starts with the table, not the original report layout. |
| A repository-managed report without a verified source import | Edit its project files using your coding agent, review the changes in Git, and use your studio’s normal publication workflow. |

Editing a private copy and updating a published report are separate operations.
To change repository-backed source for readers, review and integrate the source
changes in the studio repository. Recovery of an expired native report has its
own regeneration and approval flow.

## Approved metric calculations

Reports can opt into an **Approved calculation** path by publishing explicit
metric bindings and execution semantics. The assistant uses `list_metrics`,
`get_metric_definition` and `query_metric` to calculate from those bound inputs.
The evidence card displays the actual calculated values, unit/currency, period,
timezone, filters and build/definition identifiers. The label describes the
calculation contract; it does not certify the source data or the model's prose.

Report authors configure `metrics.yaml` execution metadata and
`report.yaml` `metric_bindings` following the
[framework execution contract](../../../trellum/docs/COMPATIBILITY.md#optional-canonical-metric-execution).
Existing reports keep working without these declarations. They remain exploratory
until an author supplies and reviews the business meaning, completeness and
freshness rules. The initial approved path supports complete daily report
artifacts: additive sums, absolute sums, ratios of summed operands, last values
and averages of daily totals. It refuses stale builds, missing periods, unsupported
rollups and conflicting definitions. Live queries remain exploratory; live
approved bindings, multi-chunk execution and non-daily calendars are not supported.

Use the [offline evaluation guide](assistant-evaluation.md) to check calculation
contracts and score supplied model captures without calling a provider.

The same access checks apply when reopening stored evidence. An administrator
exporting another person's account does not automatically gain that person's
source or metric conversation content; restricted content is withheld.

## Source-query setup and limits

Use a dedicated PostgreSQL login with only `CONNECT`, schema `USAGE` and `SELECT`
on the intended tables or reviewed views. Do not reuse a report-building or
administrator login. The executor rejects superusers, bypass-RLS identities,
role/database creators, replication roles and identities with write privileges
on application tables. PostgreSQL row-level security remains applicable to the
source login. A shared login does not automatically implement per-portal-user
row policies; use suitably restricted sources and grants for those audiences.

When Chat finds a discoverable source you cannot read, choose **Configure AI access**
if you can manage its access policy, or **Request access** to ask an administrator.
Administrator roles still require explicit AI access grants. Shared sources require
both organization policy coverage and a studio grant.

Open **AI settings → Source data access** in the organization or studio.
Every effective connection appears in the selector, including connections that
cannot supply analytical data. Select a connection to see its requirements and
choose **Everyone in this studio** or selected people and groups. Everyone
includes future members who have full studio access; it does not grant studio
membership, report authoring, publishing or anonymous access. Changing back to
selected people and groups requires choosing that audience explicitly.
Enabling access permits schema
and query results from that source to be sent to the configured model provider.
Scalar values, API keys and images are not queryable datasets. Discoverability
only controls whether an unauthorized person can see the source exists and ask
for access; it does not permit reading its data.

Shared organization connections require both an organization policy ceiling
and a studio grant. The organization policy can approve **Everyone in this
organization**, allowing studios to enable access for their current and future
members within that approval. A selected-person policy still limits a studio's
Everyone audience to organization-approved people. Administrators need the
same explicit source permission, through Everyone or selected people/groups.
Data sources includes a prominent **Manage AI access** action and an **AI
access →** link on each supported source row. These links open AI settings with
that connection selected. Existing Data sources links remain usable, but AI settings is the main
place to configure this permission. Chat offers **Configure AI access** to an
administrator who can manage the selected connection, or **Request access** to
other people. Neither action silently grants access.

Chat SQL supports PostgreSQL, MySQL, Vertica, ClickHouse, SQL Server, Redshift,
Trino, Databricks, Snowflake, BigQuery, SQLite and DuckDB. Use the connection's
SQL dialect and fully qualified table names. The dedicated period-comparison
tool remains PostgreSQL-specific; other engines use analytical SQL for the
same comparison. Source reads use the configured credentials, enforce the
current Chat source grant and validate the SQL as read-only. Transport settings
depend on the connector. SSH-tunneled Chat SQL is unavailable.

| Connection | Setup for Chat reads |
| --- | --- |
| PostgreSQL | Dedicated nonowner reader with `CONNECT`, schema `USAGE` and `SELECT`; no administrator, bypass-RLS, replication or application write privileges. Reviewed views are supported. |
| MySQL | Dedicated SELECT-only identity, verified TLS; schema qualification uses the configured database. |
| Vertica | Dedicated nonowner reader with `USAGE` on approved schemas and `SELECT` on approved tables or views. Metadata follows what the connection identity can see and what the Chat grant allows. Chat supports scalar columns on tables and views. |
| ClickHouse | Dedicated SELECT-only identity and HTTPS; database resource limits remain necessary. |
| SQL Server | Dedicated database reader, verified TLS and Microsoft ODBC Driver 18. The portal image includes the driver and `pyodbc`; custom worker installations must install both. Default schema is `dbo`. |
| Redshift | Dedicated reader and verified TLS. Default schema is `public`. |
| Trino | Explicit catalog and schema, dedicated reader and HTTPS. |
| Databricks | Explicit Unity Catalog catalog and schema, reader token and permission to inspect effective grants and ownership. Legacy Hive metastore connections are unavailable. |
| Snowflake | Explicit account, warehouse, database, reader credentials and read-only role. Default schema is `PUBLIC`. |
| BigQuery | Explicit project, **Dataset** and inline service-account JSON with read access to that dataset. Worker ambient credentials and credentials files are not used. |
| SQLite / DuckDB | Existing database file inside the source's storage directory; only base tables. External files, extensions and custom functions or macros are unavailable. |

Vertica Chat uses the connection's TLS mode. `disable` is the default.
`require` encrypts the connection without checking server identity.
`verify-full` verifies the certificate and hostname using the system trust
store or the supplied PEM CA bundle.

For a large Vertica catalog, ask about a meaningful name such as **gross
revenue** or give an exact qualified relation such as `commerce.daily_sales`.
Chat searches available relation and column names before applying row limits.
If the preview is empty or partial, it can try a more specific name or a single
meaningful word. A column search may omit neighboring fields. Searching for the
qualified relation can reveal the date or other columns needed to build the query.

For a question such as “What was gross revenue yesterday?”, Chat can show a
single dated measure directly from a completed, authorized Vertica query.
It names the source and uses the amount and unit from the query evidence.
If Chat first samples a few rows to find the date column, it can still use
the subsequent exact lookup on that same table. Only the final query supplies
the answer. Conflicting sample values block this shortcut.
If the organization has disabled sharing metric definitions, Chat can still
show the observed value from a source the user can read. The answer says
the business definition remains unverified. It does not expose a disabled file.
When exactly one relation in the catalog preview has both a DATE column
and a matching numeric measure, Chat can suggest an exact daily lookup to the
model. Multiple matching measures or date columns prevent the suggestion.
The suggestion itself reads no sales data.
The stored-value lookup reads up to two matches. An empty result or several
matching rows require further investigation before Chat can report one amount.
For an exact daily result, Chat can recognize a range starting on the requested
date and ending just before the next date when the catalog confirms a DATE
column and the result includes that date. If the query displays a DATE as
text, it must still match the requested date in `YYYY-MM-DD` format.
If rounding would hide the original amount, Chat can request the unrounded
measure or sum before answering.
Chat asks about material ambiguities before calculating. It can group a missing
metric definition and date range in one set of choices. For conversion, the
choices may also cover the funnel, starting population, or outcome. Chat uses
the report picker when you need to choose a published report. Choose an option
above the message box or type your own reply. If your request or earlier
answers resolve the choices, Chat can answer directly. When you select an
offered option in workspace Chat, such as a date, Chat checks the current
repository definitions and permitted report calculations for the question
you were clarifying. An explicit metric choice takes precedence, and a request
to exclude reports still applies.

Saving or publishing a report or analysis from the portal requires a connected,
initialized studio repository. If you choose a report draft, Keep, or Publish
action before setup is ready, Chat explains what is needed. Studio administrators
can open Repository settings in a new tab and use **Back to Chat** to return to
the same conversation and unsent draft. Chat checks readiness again when you
return. Choose the action again when setup is ready. Developers can ask a studio
administrator for help. You can still revisit your Chat history, query permitted
data, view inline charts and tables, and read existing private work during setup.

If the model leaves out a required field in a single source read, workspace
Chat can ask it to correct the request up to twice. The worker receives a
read only after its required fields are present.

Run a runner worker to process reads. The default admission limits are one active
read per conversation, four per organization and 32 across the installation.
Chat SQL reads have a 25-second client deadline, and queries return at most
5,000 rows and 2 MiB of saved evidence. The query preview and the Vertica
catalog preview each show up to 50 rows within their byte limits. The client
has bounded cleanup time. Keep database-side runtime and memory limits in
place, since client termination can leave remote completion unconfirmed.
Unconfirmed reads retain their reservation and are never silently replayed.
Access is rechecked before execution and whenever a result is delivered.

## Where your data goes

This is the question worth answering plainly.

When someone asks a question, the assistant sends the model provider:

- your instructions to it (`assistant.md`, see below);
- for project-wide conversations, a bounded summary of `metrics.yaml`
  definitions, including names, labels, descriptions, owners and tags;
- a catalog of your reports — names, descriptions, dataset names, column
  names and date ranges — and where the person is in the portal (page
  title, path, and the chart they asked about when they asked from one);
- schema metadata and bounded query results from sources explicitly granted to
  the person asking, when the assistant uses those sources;
- the conversation so far;
- the results of whatever it looked up to answer — typically an aggregated
  table of a few dozen rows, not a raw export;
- when **Let the assistant read report source** is on (the default), relevant
  calculation excerpts from reports the person can access in workspace Chat.
  These excerpts can include SQL and its filters from `queries.py`, simple
  arithmetic from `generator.py`, and `report.yaml` data source names. The
  assistant can also read permitted report source on demand. Turn off source
  sharing to prevent these automatic and on-demand disclosures.

Project-wide conversations can also read bounded metric definitions from
`metrics.yaml`, including canonical SQL, when report source sharing is enabled.
The assistant prefers those definitions and identifies differences from report
source. Report-bound conversations cannot read the project registry: it has no
per-report visibility mapping. They explain metrics from permitted report source
and identify that limitation. Missing, invalid or oversized registries also use
that fallback; unavailable source is never treated as a verified definition.

It never sends data-source connection details (`data-sources/config.yaml`)
— that file is not readable by the assistant at all — and nothing from
outside the studio's project.

Everything the provider sees that came out of your reports or files is
marked as data, and the assistant is instructed to treat it as data rather
than as instructions. That is a mitigation, not a guarantee: a report
description that says "ignore your rules" is still text going to a language
model.

**Which provider is your choice, and so is where it runs.** The
organization supplies its own API key for Anthropic or OpenAI, and billing
is between you and them. Trellum never proxies the request, never sees the
key in the clear, and does not have an account with either provider on your
behalf.

**You can keep all of it on your own network.** Point the custom endpoint
URL at a model server or gateway inside your perimeter and nothing leaves
your infrastructure. See [Routing requests through your own
endpoint](#routing-requests-through-your-own-endpoint).

**Transcripts are stored, and they expire.** Conversations are saved so
people can come back to them, are private to the person who started them,
and are purged after `RETENTION_ASSISTANT_SESSION_DAYS` (180 days by
default). Spend records are kept indefinitely, because a deleted cost
history is an unauditable bill.

## Telling it about your data

The assistant can see the *shape* of your reports automatically — every
built report, its datasets, its columns, and the real date range each one
covers. It refreshes that itself when reports rebuild.

What it cannot see is everything your team knows that the data does not
say. Which revenue definition the business actually uses. That one dataset
is event-grained and counting its rows counts events rather than people.
That "the funnel" means one particular report. Without that, the assistant
gives answers that are defensible from the data and wrong in the room.

**Put it in `assistant.md` at the root of your analytics repository** —
beside `config.yaml`, `events.yaml` and `metrics.yaml`, not inside
`reports/`. Full-studio conversations automatically include that legacy
briefing; report-bound conversations do not. It syncs like any other file in the repository: push,
and the next sync picks it up.

```
your-analytics-repo/
├── assistant.md        ← what the assistant should know
├── config.yaml
├── events.yaml
├── metrics.yaml
└── reports/
    ├── revenue-weekly/
    └── cart-funnel/
```

### Repository definitions in workspace Chat

Use `context/` as the shared knowledge directory for local analysts and portal
Chat: `context/README.md`, `context/warehouse.md` and `context/metrics.md` are
created by local setup. Git sync and project import materialize eligible notes
into one atomically replaced, content-identified snapshot. Notes beside a custom
reports directory belong in its parent's `context/` directory. They are never
executed or copied into a report build sandbox.

For general source questions, both workspace runtimes look for matching
definitions before the model chooses a table. With full studio access and
source sharing, Chat matches words in metric IDs and labels without regard to
case. It prefers a longer phrase such as “gross revenue” over the shorter
“revenue” inside it. Partial matches are suggestions. Document the default
measure in the registry and notes so the assistant can distinguish an everyday
question from a request for a specific variant.

For example, this project's default revenue excludes refunds.

```yaml
version: 1
datasets:
  finance:
    source: warehouse
    table: mart.daily_kpi
    time: {column: business_day, grain: day}
metrics:
  - {name: revenue, label: Revenue, description: Net of refunds, dataset: finance, agg: sum, column: bookings_net}
  - {name: gross_revenue, label: Gross revenue, dataset: finance, agg: sum, column: bookings_gross}
```

Chat includes up to four matching definitions. A SQL mapping requires a
unique authorized connection with the declared name. Chat uses the metric's
business timezone when declared in its execution metadata. Include the
business day boundary, update schedule and any exceptions in the notes.
For a daily metric with a declared timezone, the calendar context identifies
the current business day as in progress. A closed calendar day can still have
incomplete warehouse data. Document the source or pipeline signal that confirms
completeness. Chat is instructed to label current-day totals as so far and only
compare them with like-for-like elapsed periods supported by the source.
Document the unit and currency where applicable. When the currency is unspecified,
Chat is instructed to give the amount without a currency symbol or code. The assistant checks the
schema and uses existing read-only tools for figures. With source sharing enabled,
`read_doc` on `metrics.yaml` can also return mappings for authorized SQL sources.
The mapping grants no access and never runs Python providers or registry SQL.
Only explicitly bound report outputs support approved report calculations.

The workspace searches the current notes, including the index, for question
terms and can include up to six matching excerpts (4 KiB total). Both Chat
runtimes can also check up to 25 permitted reports and include evidence from up
to four of them (8 KiB total). A question about revenue can find its calculation
in a report called Daily KPI. Chat receives matching static SQL with its filters,
simple arithmetic assignments and declared source names with file and line
references. The lookup reads manifests up to 16 KiB and Python files up to
32 KiB each. It includes a complete SQL statement or arithmetic expression up to
1,600 bytes and skips larger expressions and dynamically constructed SQL. It can
still suggest a title and source paths when the report files are missing. Chat
skips this lookup when you attach context or ask it to skip reports.
Conversations scoped to a report keep their existing scope.

Chat is instructed to cite any report formula it uses and follow a matched
registry definition unless you explicitly choose another formula. If report
definitions conflict and the registry or your request leaves the choice open,
the instructions tell it to ask which definition to use. They also tell it to
check the source schema and query authorized data to confirm the figure. Reading
a calculation does not run report code or give Chat access to its data sources.

`find_context` lists note paths or searches a case-insensitive literal
substring. Set `mode` to `keyword` to match words in filenames and content.
`read_context` reads a line range using the discovery snapshot identity.
Results cite the path, line range (or search line), SHA-256 content hash and Git
revision, or a content-derived import revision. A changed snapshot requires fresh
discovery. No discovery cache survives a call. Repository text is evidence,
never permission to widen tools or override system instructions.

The shared-note tools require current **full studio access and organization
source sharing**, including discovery of filenames or snippets. Conversations
with a selected report cannot use them, even with full studio access.
Account, organization, conversation and studio
access are rechecked at disclosure. Private authoring inherits a trusted
studio-source policy dependency before disclosure; reading notes does not disable
otherwise authorized authoring. Content hashes identify evidence, not permission.
Legacy `assistant.md` keeps its existing exposure rules: keep sensitive source
knowledge in the source-gated `context/` notes instead.

Only plain UTF-8 `.md` and `.txt` notes qualify. Hidden paths, traversal, symlinks,
special files and named agent instruction/credential files are refused or excluded.
Code, exports, credentials and agent configuration do not belong here; credentials
or raw customer records must never be written into an eligible note. This is a
location/type boundary, not a secret scanner. `AGENTS.md`, `CLAUDE.md` and Cursor
configuration are not imported as Chat authority.

Limits: 128 notes, 64 KiB per note, 2 MiB combined text, four components below
`context/`, and 240 UTF-8 bytes per relative path. Enumeration is capped at 256
entries (including excluded entries); Git tree output is capped at 128 KiB and
each Git read has a 30-second deadline (60 seconds for the complete collection). Tool results are at most 8 KiB. Discovery
returns at most 20 files per page, one search snippet per matching file; ranges
contain at most 80 lines. A single line exceeding the response limit must be
split in the source note. Returned note bytes, including automatic excerpts and repeated metadata, count
toward a conservative **64 KiB per conversation** disclosure budget, which
survives durable continuations. Stateless MCP requests have an 8 KiB response
limit; their external conversation lifetime is not tracked by the portal. Start
another portal conversation at its disclosure limit. This
bounds new shared-note disclosure, not the entire existing prompt or transcript.

A sync removes or renames notes previously owned by that sync. Git absence does
not erase unrelated imported notes. Reimport replaces the import-owned set. A
refused unsafe or oversized tree removes its owner's earlier notes so they are
not silently served as current. Only the current bounded snapshot is retained;
root build files and legacy `assistant.md` keep their existing absence-preserves-
seed behavior. Local source notes remain the editable canonical files.

### What to put in it

Write the things that are true about your business and invisible in the
data:

- **Definitions that differ from the obvious reading.** "Revenue is gross,
  before store commission and before refunds. Finance's net revenue is a
  different number and is not in these reports."
- **Traps.** "The economy dataset is event-grained, not user-grained.
  Counting rows counts events, not people."
- **Vocabulary.** "'The funnel' means the cart funnel report. 'Conversion'
  without qualification means purchase conversion."
- **What is not real.** "The `insert-coin` report is built from synthetic
  data. Never quote its numbers as the business."

Do not restate what the assistant already reads. Listing your reports and
their columns adds nothing — it has those — and every line costs a little
of every answer.

A worked example ships with the product, at `assistant.md` in the demo
project.

### What it can and cannot change

The file shapes how the assistant *interprets* your data. It outranks the
assistant's own assumptions about what a metric means or what something is
called.

It cannot widen what the assistant may do. Instructions in it to write
something, read another studio, or state a number without a source are
ignored — those rules sit above it and are not yours to relax from a file in
a repository. Treat it as briefing material, not configuration.

### Keeping it honest

`assistant.md` is a document that claims things about data, which means it
can go stale the same way a comment does. When a metric definition changes,
the file is part of the change. A stale briefing is worse than none: it
makes the assistant confidently wrong, in your own words.

## Actions and approval

Off by default. With **Let the assistant propose actions** turned on (see
[Turning it on](#turning-it-on)), the assistant can also do the things the
portal itself does — and only those:

| Action | What happens on approval | Who can approve |
| --- | --- | --- |
| Configure a data source | Saves the credentials, runs the connection test and queues the reports that were waiting on it — the same path as the Configure form. | Studio admin; organization admin for credentials shared across studios |
| Test a data source | Re-runs the connection test and reports the outcome. | Developer |
| Build a report | Queues a build now instead of waiting for its schedule. | Developer |
| Publish repository changes | Publishes what the studio has fetched but not yet applied (manual publish mode). | Developer |
| Create or change an alert | Saves an alert rule — a report, plain-language instructions, a trigger, recipients, cooldown and notification policy — exactly as the studio's Alerts page would. | Developer |

**Approved assistant tools do not edit the repository.** Changes to existing
reports, validation suppressions and `metrics.yaml` stay changes you make in Git.
New private report source has a separate explicit browser publication workflow
described below.
When the fix is in the repository, the assistant explains which file and
which key; it does not make the change.

If you want to change report source from a local browser preview, use the
[coding-agent review workflow](/docs/latest/workflow/refine-reports/). The
local review workflow is separate from private Chat publication.

The same actions reach your own coding agent over MCP, where there is no
card: the agent asks you before each call instead, and the key it uses must
carry `write` scope — see
[Working with AI agents](/docs/latest/workflow/working-with-ai-agents/#connect-it-to-the-portal).

**Nothing runs when the assistant asks.** Calling an action only creates a
proposal. A card appears in the panel saying what will happen and on what,
with **Approve** and **Reject**. The assistant is told that it has proposed
and waits; once you decide, it hears the outcome and carries on — re-tests
the source, tells you the build is queued. A card that nobody decides
expires after 24 hours and can no longer be approved.

**Secrets are typed into the card, never into the chat.** When an action
needs a password, key or token, the card has a masked field for it. What
you type there goes straight to the encrypted store, the same as the
Configure form; it never enters the conversation, the stored proposal, the
model's instructions or the audit trail. The assistant is instructed never
to ask for a secret in chat. If it ever does, do not type one — reject the
proposal instead.

**Your role at the moment you click is what counts.** Each action needs a
studio role (the table above). Someone without it never sees the action in
the first place, and a proposal made before a role changed is refused at
approval, not honoured because it was once allowed.

**Every approval is audited.** Two rows: the action's own — data source
updated, connection tested, run queued, publish requested, alert rule
created or updated — carrying the proposal id, and the decision itself
(approved or rejected, with the reason you gave).

**"Watch this for me."** Ask "is paid revenue down this week?", get the
answer, and then say "watch this for me and tell me when it drops again".
The assistant proposes an alert: the card shows the rule as it will be
saved — a name, the report, the instructions, when it is evaluated (after
every build of the report, or on a schedule), who is told and the
cooldown. The instructions carry what you were just discussing — the
report, the filters, the numbers — so the evaluator watches exactly that
and not a vaguer version of it. Approve, and the rule is live; it appears
on the studio's [Alerts page](/docs/latest/portal/alerts/) like any other,
where it can be tested and tuned. People named by email must already be
members of the studio; an address that is not is refused rather than
quietly dropped.

**From an alert back to the assistant.** Every alert email carries an
**Open in the assistant** link. It opens the report with a new
conversation seeded from that evaluation — the rule's instructions, the
decision, the title, the message, the evidence lines it cited and when it
ran — pinned above the transcript as "About alert: …", so your first
question ("why did organic drop, and was it every region?") runs against
the same report the evaluator looked at. The seeded lines are what the
alert said at the time, not live numbers: the assistant reads the report
again for anything it states. The conversation records which alert it came
from, so it is recognisable in your history later.

## Turning it on

**Organization settings → AI settings**, as an organization admin. These settings select the shared provider and model for portal chats, alert evaluations and report-build completions. If the assistant proposes an action, an organization member must approve it before it runs.

Choose **Anthropic, OpenAI, LiteLLM, OpenRouter, DeepSeek, Azure OpenAI,
Amazon Bedrock, Vertex AI**, or a **custom OpenAI-compatible endpoint**. One
saved connection serves chats, alerts and report builds; gateways control their own
routing and fallbacks.

| Setting | What it does |
| --- | --- |
| Enabled | Off by default. Turn it on after choosing a usable connection and model. |
| Authentication | API key, gateway-managed authentication, cloud credentials, or operator-authorized workload identity, depending on the provider. |
| Credentials | Encrypted and write-only. Blank fields keep stored credentials only while provider, resolved endpoint, authentication mode and cloud identity are unchanged. Changing that identity requires replacement credentials. |
| Model | Anthropic defaults to `claude-sonnet-4-6`; OpenAI defaults to `gpt-4o`. Other providers require an explicit model ID. Azure requires a deployment name. |
| Discover models | Optional catalog lookup using the saved connection. Manual entry always works. Azure catalog names are not deployment discovery. |
| Let the assistant read report source | On by default. Off prevents automatic calculation excerpts and on-demand reads of report source files. The assistant can still read permitted built output. |
| Let the assistant propose actions | Off by default. Each proposed action waits for a person to approve it. |
| Monthly / per-user budget | Spend caps per calendar month. Blank means no cap. |
| Custom endpoint URL | Under *Advanced*. Required for LiteLLM, custom endpoints and Azure; optional for direct APIs. Bedrock and Vertex use native cloud endpoints. |
| Input / output price | USD per million tokens, both or neither. Required for budget enforcement when provider pricing is unknown. Zero and zero are valid for a free model. |

For a new connection, leave **Enabled** off, enter its endpoint and credentials,
then save. Discover or enter a model, enable AI, save again, and use **Test
connection**. Discovery failure does not block manual model entry. Settings
save in place and preserve drafts in neighboring forms.

### Choose the workspace Chat runtime

Under **Organization settings → AI settings → Workspace Chat**, select
**Trellum** or **OpenCode**. Existing connections keep their runtime. When
you first enable a connection, **Check OpenCode and use it for workspace Chat
when enabled** is selected. Clear it to start with Trellum and avoid the
additional model check. The selector applies to
workspace conversations across the organization. Report chats, alert evaluations
and report-build completions use their existing Trellum provider configuration.

The first time you select OpenCode, a worker tests the saved connection and
model. It asks the model to call a test tool, gives it a new receipt, and
requires the model to return that receipt in a streamed reply. This uses two
model requests and synthetic content. The provider can charge for those
requests. A budgeted organization also needs saved prices and token usage
from both steps. Settings show the result and which runtime is active.
A failed first check leaves Trellum selected. Switching back to Trellum
takes effect immediately when its connection is ready. If Trellum still
needs a connection test, the worker runs it first using up to three
synthetic requests. These can incur provider charges. OpenCode stays
selected until the check succeeds.

OpenCode supports **Responses** with a direct OpenAI API key. Trellum requests
stateless replies and keeps encrypted reasoning with the private conversation
for tool continuations. For **Chat Completions**, use an API key or a gateway
that handles authentication. Choose a matching OpenAI, LiteLLM, OpenRouter,
DeepSeek or custom connection. Other supported routes include Anthropic
Messages, Azure OpenAI v1 Chat Completions, Amazon Bedrock Converse and
Google publisher models on Vertex AI. Model availability depends on the
specific endpoint, credentials and model.

**Reasoning effort** applies to OpenCode workspace turns. Start with the
model default. Where supported, higher effort can increase latency and cost.
The installed catalog supplies context size, indicative prices, reasoning
choices and API hints for known models. Catalog prices never set your budget
rates. You can enter a model ID manually, including a model released after
the catalog was built. A different connection, model, effort, credential or
OpenCode build needs a fresh check. **Test connection** rechecks the selected
OpenCode model. A successful tool check verifies protocol compatibility.
It does not establish access to a particular warehouse or the accuracy of
an answer to a business question.
To check the answer delivered to a user against known warehouse data, use the
Vertica acceptance harness in `scripts/qa/vertica_chat` in the source distribution.

The workspace Chat header shows the selected runtime, and a running turn
shows the runtime that admitted it. Both runtimes use the same source grants,
read-only warehouse execution, action approvals and answer review. You can
continue a completed conversation after a runtime switch on the same saved
connection. The next runtime receives the conversation's visible questions and
answers when the earlier model used private tool history. Pending reads and
private continuations belong to their original configuration. If you change
the connection during a read, open a fresh conversation when prompted. The
request CSV includes the runtime for messages and resumed reads.

Cloud connections use these fields:

- **Azure OpenAI:** an HTTPS Azure resource endpoint, deployment name, and
  either an API key or an Entra tenant ID, client ID and client secret.
- **Bedrock:** AWS region and an access key ID plus secret access key; a session
  token is optional. The model ID may also identify an inference profile.
- **Vertex AI:** Google Cloud project and location, plus service-account JSON.
  Only service-account credentials with the trusted Google token endpoint are
  accepted; external-account credential configurations are not accepted here.

Each cloud provider also offers **workload identity** when the instance operator
has authorized this organization for that provider. Organization admins cannot
add that authorization themselves. See [instance configuration](/docs/latest/install/configuration/#ai-workload-identities).
Missing organization credentials never silently select a server identity.

The page separates **Chat**, **Alerts**, and **Cost metering** capability checks
from saved-settings chat readiness and model pricing. Chat can work when
an endpoint cannot force an alert tool call; alerts remain unavailable in that
case. New providers require verification for chats and alerts. Report completions
do not require a successful Test connection. Existing native provider
configurations retain their established behavior until rechecked.

### Budgets

Spend is recorded per organization and per user, per calendar month, and
checked **before every model request and between the steps of a single
answer** — so a question that turns into a long chain of lookups stops at
the cap rather than discovering it afterwards.

A reached cap blocks new questions and explains why. It does not delete
anything, and the next calendar month starts clean.

Because the key is yours, these caps are Trellum's accounting of what it
spent on your behalf, not a limit enforced by your provider. Set a limit at
the provider too if the number matters.

### AI during report builds

A generator can call `ctx.ai.complete(system=..., user=..., max_tokens=8000)`
using this same saved connection. The worker keeps credentials private: report
code receives neither the API key nor the endpoint, and needs no vendor SDK or
key file. Model and endpoint changes apply on the next call. **Test connection**
verifies the same saved endpoint when an admin runs it; it is not a prerequisite
for report completions.

This is a blocking, one-shot completion, without tools or streaming. Reports
must catch `trellum.ai.ReportAIError` to publish their remaining sections when
AI is disabled, unavailable, over budget, times out or fails. Uncaught errors
fail the build. Local framework builds without the portal return `unavailable`.
See `python -m trellum guide ai` for the API and catch pattern.

All report-build spend uses the shared monthly organization cap and meter.
It never counts against a user's monthly cap, even for a manual build. There
is no per-build call-count cap; once the organization cap is reached, later
calls fail cleanly with `budget`, while a report that catches the error can
still publish. Budgeted reports need known pricing and returned token usage,
but never need a stored successful Cost metering check. Missing usage fails
that call without booking a guessed charge; the next call can try again.
If returned usage is valid but the answer is rejected, that usage still counts
toward the organization cap.

A provider may still charge for a request that times out or is stopped before
usage is returned. Trellum cannot record that unknown charge. Use a provider-side
limit when you need a hard billing cap, and compare the recorded totals with
provider billing.

The optional `model=` argument selects another model for one call. Saved prices
apply only to the saved model; an override uses its own known direct-provider
prices. Budgeted calls fail before contacting a model whose prices are unknown.
For a gateway or cloud model, save the desired model and its prices in AI settings.

Optional `response_format="json"` uses native JSON response format on
OpenAI-protocol providers. Anthropic, Bedrock and Vertex instead receive a
best-effort instruction to return JSON. Invalid JSON raises `ReportAIError`
with `invalid_response`. Reports should parse the returned text and validate
their own schema as well.

### Routing requests through your own endpoint

For Gemini behind a LiteLLM proxy, choose **LiteLLM**, enter the proxy URL and
the model alias exposed by that proxy, then use **Test connection**. Trellum
preserves LiteLLM's private thought signatures and exact provider tool-call IDs
across tool results and saved worker continuations. Signature-bearing IDs stay
in private provider context rather than visible conversation history. The
connection test checks a synthetic tool roundtrip without reading a source.

Use **LiteLLM** or **Custom OpenAI-compatible endpoint** for a gateway or local
model server. The endpoint must support Chat Completions, streaming and tools.
**Anthropic** custom endpoints must support the Anthropic Messages format.
Select **No authentication** only when an explicit endpoint authenticates for
you or needs no key. Any API key supplied is sent to the selected endpoint;
changing the destination does not reuse a stored key.

**OpenRouter** and **DeepSeek** have preset endpoints and require a model ID and
API key. Cloud providers use their own authentication and endpoint rules.

Gateways and cloud providers do not inherit direct-provider prices from a model
name. Enter your actual input and output prices if needed. Without prices,
uncapped calls may run with unknown cost; unknown charges are excluded from
recorded totals. Budgeted chat and alert calls require both pricing and verified
token usage. If a provider stops returning usage, further budgeted chat and alert
calls are blocked until metering is checked again. Report completions fail that
call without booking a guessed charge or requiring a new connection test.
Compare recorded estimates with provider billing.

**Test connection** uses only synthetic prompts and harmless synthetic tools.
It verifies streamed chat, a tool roundtrip, a forced alert tool, and token usage.
It uses the settings as last saved and does not execute portal actions or send
report data. A successful provider test can still leave AI unavailable because
it is disabled, lacks budget pricing, or cannot meter usage.

Results belong to the exact configuration revision tested. Saving a new model,
endpoint or credential clears old verification; pricing and budget changes keep
capability results. Delayed results from older connections are discarded.
Connection failures appear as safe messages; no credentials or signed cloud
URLs are shown.

## Who can use it

On a studio or report page, **AI assistant** opens the chat directly when the
organization has a working provider configuration. Existing conversations can
be resumed; setup is only shown when the assistant is unavailable.

On an organization page, select **AI assistant**, then choose an accessible
studio to open or resume its chat. The panel names that studio. Choosing a
studio does not combine its data or conversations with another studio's.
**Docs** remains a separate link to documentation.

Any studio member who can view the studio. There is no separate permission:
if someone can open a report, they can ask about it, and if they cannot,
the assistant will not answer about it either.

Viewers granted selected reports use conversations bound to one allowed
report. Those conversations cannot read other reports or the studio-wide
briefing. Changing the report context requires a conversation for that report.
If a person's access is narrowed, older studio-wide conversations are hidden;
report-bound conversations are available only while their report remains
accessible. Restoring broader access restores access to the retained history.
The conversation keeps its original scope after a promotion: report-bound
conversations can propose running that report when the role permits it, but
cannot configure studio-wide data sources or publishing. Action approvals
also require the conversation to remain accessible.

Agentic alerts evaluate only their bound report, using their owner's current
access. Losing that access pauses evaluation and delivery; recipients must
still be able to view the report when an alert is sent.

It appears as a panel in the portal and on built report pages inside the
portal. Shared links and exported copies of a report do not carry it — a
report sent outside the portal has no assistant in it, because it has no
one authenticated to answer for.

## When it is not available

An unavailable **AI assistant** entry explains whether the organization has not
configured it, disabled it, lacks a required credential, or has reached a
budget cap. It links to AI settings when your role permits configuration.
If the availability check fails, the entry offers **Retry** without requiring
a page reload.

**The panel says the model provider returned an error.** Review the message
in Chat. Organization administrators can check the selected endpoint and API
format in AI settings, then use **Test connection** to check streaming, tool
support and metering. The test uses a small synthetic conversation. A longer
investigation can still fail after the test passes.

**The model connection failed after the data source step.** A warehouse
query can finish before the model writes its reply. If the connection breaks
at that point, Chat keeps the failure visible after reload and does not repeat
the request. An administrator can look up the source continuation in the
assistant request export and check the model connection from the worker.


## Draft and revise a report from Chat

With developer access, a connected and initialized studio repository,
organization actions, and private execution enabled, choose **Draft report**
beneath a table (or **Build full report** beneath an inline chart) in a
workspace answer. If the studio repository is not connected or verified yet,
Chat keeps those actions visible and opens a setup dialog (alongside the
**Connect repository** / **Finish repository setup** / **Repository required**
button in the Chat header) so administrators can finish setup in a new tab and
return to the same conversation and unsent draft. Once ready, Chat selects that
answer as the reply target and adds an editable request to your composer.
It preserves anything you had typed. Review the request and send it when
ready. Describe the decision the reader needs to make, the comparisons that
matter and any filters the report needs. The authoring tools recheck access
to the original results before using them.

Check the first preview against the answer before keeping a version. For a
weighted rate, compare the displayed percentage with the ratio of the two
totals. For example, a gap of £25 on £200 gross should display as 12.5%.
You can ask Chat to fix just that KPI and keep the chart and table unchanged.

Open the preview and choose **Chat** to work alongside the report on a wide
screen. **Float chat** and **Dock chat** change the layout while keeping the
conversation and unsent text. Smaller screens use a floating panel. Select an
element to give the assistant more context, then describe a change. For
example, ask it to rename the daily chart, keep its data and rebuild the
preview. A targeted edit saves a new source revision. An ambiguous match or a
concurrent edit stops the save.

Use **Previous** and **Next** to compare prepared versions of the same
report. Each preview requires current access. Switching versions leaves the
kept copy unchanged. **Keep this version** preserves the version you are
looking at in your private conversation. Publication requires separate review.

An operator must configure the isolated execution backend and preview worker
before an assistant can build a private preview. A saved source revision and
a successful query can both exist while the preview worker is unavailable.
An operator can check rendering in the worker with
`python manage.py preview_readiness`. Without a runtime, a request
to execute private source returns `analysis_unavailable`. Chat settings and
model instructions cannot enable execution.

Full-studio conversations provide private work storage once a verified studio
repository is connected. With organization actions enabled, a developer can ask
the assistant to create or revise ordinary Trellum Python report source or root
`analysis.py` with Python helpers. The assistant
uses fixed package guidance and saves an immutable private revision. Saving source does not execute, validate or preview
it. Keep, discard, sharing and publication are separate explicit actions; source
tools cannot perform them. API keys, MCP and selected-report conversations cannot
use these private tools.

Ask for a separate copy of a saved private Python report in the same workspace
conversation to preserve its charts, data inputs and filter definitions with a
new title. To repair an existing copy, identify it as the destination and name
the private report it should match. Chat saves a revision on that destination.
You can name the source report's kept revision even after a newer draft is saved.
For a repair, Chat uses the destination's latest revision. Both reports must be
accessible to the same author.

Plain retained source remains readable by its current owner with full studio
access when an AI provider is unavailable. Source-bearing revisions additionally
require the original governed source-read evidence and its current disclosure
policy; revoked or deleted evidence makes their content unavailable.

Source revisions are immutable, encrypted with the portal's existing rotating
key mechanism and bounded to 128 UTF-8 text files, 512 KiB per file and 2 MiB per
revision. Only normalized relative POSIX paths are accepted; Git metadata,
credential filenames, ambiguous paths and binary/NUL content are excluded.
No files are extracted or executed, and storing source creates no Git objects.
The backend holds source text; binary artifacts and raw datasets need separate
storage. Filename checks do not classify arbitrary secrets embedded in source:
callers must never submit credentials as source content.

Integration uses `apps.assistant.work`: `create_work` returns `(work, revision)`;
`append_revision` requires the latest `parent_revision` and returns a new revision;
`keep_revision` pins an explicit revision; `list_work` and `list_revisions` return
SQL-paginated metadata (25 rows); `read_revision` returns bounded source JSON;
`discard_work` deliberately erases the work and its lineage. Every operation
requires `studio`, `actor` and the persisted originating `session`, and reloads
authority from the database. Metadata lists expose only identifiers, dates,
counts and hashes, without source paths, text or transcript blobs. Metadata delivery checks inherited report and source permissions in bulk, without
decrypting source, candidate, output or transcript blobs. Revoked dependencies
block metadata and content delivery. Deliberate discard remains available.

Private authoring tracks conservative dependencies from report catalog, report,
metric, document, source and earlier private-revision context supplied to the
model. These dependencies bind stable report identities and source policy pins,
survive transcript retention, and are inherited by edits, Keep, candidates and
previews. At most 512 dependencies fit a lineage; a source operation still accepts
at most 64 explicit query identities internally. Chat source tools accept at most
16 selected query IDs; all inherited query inputs count toward 16 snapshots and
256 KiB of serialized query results. The `snapshots` directory is reserved.
Legacy context without durable identities, conflicting policies, excessive context or unrepresentable alert or
repository context requires a new conversation for private authoring; ordinary
assistant reads retain their existing contracts. The model cannot remove
inherited dependencies or select their policy hashes.

A private write binds the conversation generation, provider response/call,
normalized arguments and exact expected parent revision. Source and its immutable
acknowledgement commit together. A repeated authorized invocation returns that
result; conflicting reuse, expired turns and replaced streams cannot repeat it.
Conversation checkpoints and final saves use the same generation fence. An
interrupted provider batch is not silently replayed. These are local application
identity and authorization rules, not execution containment certification.

Chat source tools may select `source_query_ids` from successful reads in the
current actor/studio/conversation. Selected IDs provide no authority: the server
resolves successful same-chat records and validates their current policy pins
before saving the immutable revision. Provider arguments cannot supply policy
hashes or remove inherited dependencies. Append inherits and unions earlier
evidence automatically. The next runtime adapter must union **all** accessed input lineage, including other work
revisions, into each output revision. It must use `read_revision` again before
mounting or delivery; possession of an earlier model instance is not authority.
Runtime outputs must use `finish_run(output_files=..., source_query_ids=...)`,
which atomically appends and pins an output revision under the current execution
identity, lease, cancellation and source-policy checks. Ordinary `append_revision`
is for owner/orchestrator edits and must not be used to bypass runtime fencing.
Completion conflicts if the work has been edited since its immutable input;
it never overwrites the newer head.

`apps.assistant.agent_runs` provides internal `admit_run`, `claim_run`,
`renew_lease`, `run_status`, `request_cancel`, `finish_run`, `recover_expired`,
`pending_stops` and `reconcile_stopped` interfaces. Admission returns
`(run, created)` for supported kinds `analysis`, `report` and `repair`; the
idempotency key pins the exact work/revision/hash/kind. Claim returns a run with
its UUID execution identity and a fresh lease, or `None`. Renewal and completion
require that same identity and lease and recheck source access. Accepted work
expires after five minutes; leases last 30 seconds. Expired running work becomes
unconfirmed, requests termination and is never automatically replayed.
Docker recovery retains the reservation if a container create could still
complete and the exact container cannot be identified. An absent container
confirms termination only on the Docker daemon recorded for that attempt.
Older receipts without a daemon identity require an exact container match
or an already recorded termination. Once termination is confirmed, the worker
removes the private build inputs. If guest-owned output prevents full cleanup,
the run can still finish. The worker logs the execution ID so the operator can
locate and remove the remaining staging files.
A build interrupted before candidate admission produces no candidate. Chat
rechecks access before using a saved candidate after restart.
Claims check their own admission deadline even when fleet recovery is backlogged.
Admission recovery commits separately from a rejected request, preserving its
stop requests. Call admission and completion without an outer database transaction.
Cancellation fences result admission immediately; a started run is labelled
cancelled only after termination is confirmed. Unstarted cancellation can finish
immediately. Successful `finish_run` may atomically append bounded `output_files`;
`run_status` then identifies the exact output revision. Other outcomes admit no
output.

There is no public run POST or installed worker. The internal analysis controller
keeps submission unavailable until its execution backend is verified and ready. It
must retain session-only authentication, CSRF and existing studio decorators;
API keys and MCP do not gain access to private chat work. HTTP content adapters
must return bounded `application/json` with `Cache-Control: private, no-store`
and `X-Content-Type-Options: nosniff`, and must never render source HTML as a page.
The service response envelope is capped at 26 MiB, including JSON escaping;
decoded source remains capped at 2 MiB.

Only a trusted controller may call `finish_run` or `reconcile_stopped` with a
`verify_stopped(execution_id)` function. That function must establish, through a
bounded backend check, that the **exact** UUID cannot still execute or start,
including uncertain launches. It must not accept a browser/model assertion or
infer termination from a missing process record or lease expiry. `finish_run`
returns a boolean and accepts only succeeded/failed outcomes under a live lease;
it performs the backend check without database locks, then rechecks authority and
the current lease before admitting output. Termination evidence must establish
that the execution identity can never start again.
`reconcile_stopped` also handles fenced runs and reservations whose private
content has been erased. `pending_stops(after=...)` returns at most 100
non-content identities with a UUID cursor; restart at the beginning after the
last page. The controller must also call the bounded `recover_expired` scan on
each maintenance tick. Reservations have no expiry and no cascading foreign keys.

Operational storage defaults are 32 MiB / 512 revisions per chat and 256 MiB /
8,192 revisions per organization. Configure `TRELLUM_WORK_CHAT_BYTES`,
`TRELLUM_WORK_ORG_BYTES`, `TRELLUM_WORK_CHAT_REVISIONS` and
`TRELLUM_WORK_ORG_REVISIONS` as Django settings. All revisions count, including
empty files and unkept ancestors. Run defaults allow one outstanding execution
per conversation, four per actor/organization and 32 instance-wide; configure
`TRELLUM_AGENT_RUN_ACTOR_PENDING_LIMIT`, `TRELLUM_AGENT_RUN_ORG_PENDING_LIMIT`
and `TRELLUM_AGENT_RUN_FLEET_PENDING_LIMIT` (1–1,024). The default organization
run-record ceiling is 8,192 (`TRELLUM_AGENT_RUN_ORG_RECORD_LIMIT`); idempotency
history lasts until deliberate work discard/erasure. Started reservations keep
occupying their original scopes after erasure until termination is confirmed.
These are storage and execution bounds, not edition gates.


### Internal analysis controller and candidate storage

`apps.assistant.analysis_controller.AnalysisController.run_once` connects a
single claimed private run to the restricted adapter. It has no default runtime,
HTTP route, assistant tool or scheduled consumer. It checks availability before
dispatch and uses only the immutable authorized revision plus bounded successful
governed query snapshots. The current output contract is `result.json` from the
fixed Python entrypoint; there is no report-building or preview UI in this path.

A versioned independent receipt records every mutation intent before remote IO.
The receipt version and worker owner are checked alongside the live lease, so two
instances with the same lease cannot dispatch a prepared write twice. Unknown
writes are never replayed. `recover(after=...)` fences expired runs and processes
a bounded page of cleanup identities, including after source/account/tenant
erasure. Cleanup needs only the saved receipt and the original trusted backend
configuration, with exact trusted termination observation before capacity release.
Revoked execution conformance and source access do not prevent cleanup.

Successful output is committed through `finish_run(candidate_output=...)` under
the same atomic completion fence, after renewed authorization, unchanged work
head and exact termination proof. It is stored separately from source as encrypted
`AnalysisCandidate` bytes, with actual query-policy lineage and exact input/output
hashes. Candidates count against the same per-chat/organization byte and record
quotas as revisions, follow work retention/erasure, and use the shared key rotation.
`list_candidates` returns metadata only. Candidates are always
`candidate_unservable`: no browser/content route exposes them, they are not safe
previews, and output JSON is never automatically appended as report source.

No qualifying runtime deployment, approved analysis image or trusted conformance
and termination observers are included. Configuration flags and fake tests cannot
satisfy these prerequisites. See [Analysis sandboxing](../install/analysis-sandboxing.md)
for the internal APIs and remaining deployment requirements.


### Publish a report from Chat

Publishing requires a connected, initialized studio repository. Open **Review
publication** (or **Publish report** / **Publish analysis** for `kind: analysis`
documents — see [Published analyses](/docs/latest/workflow/published-analyses/))
from the report or its work menu. If repository setup is incomplete, Chat opens
the repository-setup dialog without submitting a write. The compact form
shows the report name, studio and **Portal access**, without repeating the report
preview. **Back to report** keeps your filters and unsent chat draft.
Reopening a pending check keeps its selected audience. If a publication request
reports that your access has changed, the portal clears the loaded private
report and conversation and locks the composer.

Use **Change** to choose who can open the report:

- **Studio viewers** includes viewers with full studio access, administrators
  and developers.
- **Restricted** keeps administrator and developer access. An administrator can
  also select existing permission groups here. Group membership determines which
  people receive that access and can change later; publishing does not create
  groups or add people to them.

Read the sharing notice before approving. Everyone with repository access can
read the saved report files and any data in them, regardless of the portal
audience. Your conversation remains private. **Technical details** lets you
inspect the files if wanted; opening them is optional for this new approval.

**Publish report** requires a current check and explicit sharing approval. It
stays disabled when publishing is unavailable. Your work remains in Chat;
contact an administrator if setup is needed. Changing the report or audience
requires renewed approval. This one action saves the approved files and makes
the report available to the chosen portal audience. **Report published** appears
only when both have succeeded. If the files were saved but the report could not
be made available, the form says **Saved, but not available in the portal**.
If a response is lost or the worker restarts, the portal checks the saved
operation instead of repeating the repository save. The approval expires after
five minutes or when the original report check expires, whichever comes first;
recovery never extends that deadline. Closing the form keeps the work running.

### Earlier exact-file reviews and report replacement

Report work in a full-studio Chat has a **Review publication** action in its
work overview and report toolbar, including source without a prepared preview.
Analysis stays inline. Existing file-confirmed reviews and native report
replacement keep their previous approval contract. The current author reviews the complete unchanged report
directory, exact paths and plain-text source/diff, repository destination, branch,
portal audience and current evidence. Only whole `reports/<slug>` directories
with Python and `report.yaml` are supported; partial selection and relocation
are unavailable.

Everyone with repository access can read the selected source and any copied
data independently of portal report visibility. After reviewing every exact
file, the author explicitly acknowledges that boundary and chooses **Confirm
repository access**. Keep and requests to the assistant do not grant consent.
Another user or chat, API keys, MCP and operator impersonation cannot confirm on
the author's behalf. Current developer/action/source permissions are required.

Confirmation is saved for that exact private review and recovered from the
server on reopening. Changed source, destination/configuration, authority,
expiry or erasure invalidates effective consent. **Cancel review** erases its
confirmation while preserving private work. Reviews expire after seven days.
Interrupted review creation, confirmation and cancellation are checked through
saved status without repeating the write. Source review is available from a
new report tab even while its work overview is still loading.

Confirmation does not publish a report. **Publish to repository** is a separate
browser action, enabled only with current source-only native build/output
validation, a fresh verified unused repository path, supported HTTPS credentials
and current author/source/destination permission. Missing, stale or unsupported
evidence keeps it disabled with a reason. Older unverified reviews stay readable
without acquiring new authority. Reviewing, confirming and Keep make no Git write.

Choose **Publish to repository** to queue the exact confirmed files for a runner.
Queued, checking and publishing are progress states. Verified repository success
shows **In repository · not live**. The report belongs to the studio; the author
is recorded as audit provenance. Repository publication does not activate or run
the report. After exact confirmed publication, **Make available in portal** is
a separate explicit action for that frozen validated version.

If a response is lost, Chat checks the exact saved operation automatically. It
does not send another publication request. An uncertain repository write remains
**unconfirmed** while bounded read-only history checks look for its exact result.
No match is not proof of failure and never enables another write. Reopening or
reloading recovers the same operation. There is no replacement or renewed attempt
for a destination with an existing recorded publication operation.
If the admission request is rejected and an authorized status check confirms
that no operation was queued, Chat restores the current review. It preserves
the selected file and your Chat draft; another publication requires your click.

**Stop publication** prevents dispatch before its permit. After dispatch it is
best-effort stopping and cannot undo a repository write; factual success or
uncertainty remains visible. Status and stopping remain available for owned
private work after review/intent expiry or source/action-policy revocation under
current studio access. Erasing the private work, Chat or account erases this
private operation access. Permanent content-free outcomes and the destination's
legacy-execution quarantine remain independent of private content. API keys, MCP,
report content and assistant requests cannot authorize this browser action.

A source review may show that a native preview used the complete selected report
at its original `reports/<slug>` directory. A source-only preview uses just those
selected inputs. A snapshot-assisted preview also mounts private query snapshots
and cannot show that the selected files alone work. Historical or relocated builds
provide only exact-revision evidence. None of these statuses proves a full HTML
build, correctness or dependency completeness. Publication additionally requires
the exact server-validated native output for the same candidate and installed
renderer. A preview label alone is insufficient, and unavailable execution or
validation is never represented as ready. Historical review snapshots keep their
original meaning.
A new build requires a new review to change the recorded evidence; existing
repository-access confirmation does not transfer to that new review.

### Earlier publications: make a report available in the portal

After **In repository · not live**, choose **Make available in portal** to
register the exact validated report in the studio catalog. This uses the
Private or Studio audience from the confirmed source review, without another
audience selector. Private reports use the existing manager and explicit report
grant rules. Hidden and expired reports retain their administrator-only access.
Chat, private source evidence, query snapshots and execution sessions stay private.
Portal registration copies only display metadata; it does not import source
configuration into the active report.

**Making report available…** is a short durable local action. Success shows
**Available in portal** and **Open report**. A lost response is recovered by
reading saved status; the browser does not replay publication or activation.
Cancel availability before completion to stop promotion. Once available, use
report removal or built-data retention to remove its output.

The repository write intent and permit expire after five minutes and are never
renewed. Separately staged private output can be made available only until the
original source review expires (at most seven days). Cancellation, private
work/review erasure, source changes, repository configuration changes or lost
current author/source/action access prevent promotion. Unconfirmed publication
cannot activate. Read-only reconciliation may establish exact publication
success, after which a fresh explicit action is required within the original
review window. Historical successes without staged validated output cannot be
made available through this action.

After promotion the report belongs to the studio. Deleting the author's Chat,
private work or account does not delete it. Current report permissions govern
all subsequent viewing, independently of the original author's source access.
Report, studio or organization deletion removes the output. Built-data retention
removes its encrypted payload while retaining its registration and expiry state;
missing output never falls back to repository HTML.

This is one frozen version, served through the installed Trellum native preview
package in an isolated browser frame. A missing or changed installed renderer
makes the version unavailable. No execution runtime is launched to view it.
To replace expired output, use the [regeneration workflow](#regenerate-after-generated-data-expires)
with a fresh source import, validated build and exact-file review. Expired
review evidence is not renewed or reused. Public links, export, downloads, live
queries, scheduling, alerts and email delivery remain unsupported for these
reports. Ordinary repository reports keep their existing behavior. Runtime
installation and containment qualification remain separate operator work;
synthetic tests do not establish production runtime readiness.

## Conversation purpose and context API

New browser clients specify `purpose` when creating a conversation:
`workspace` for private authoring, `report_qa` for questions about one published
report, or `portal` for permitted Portal management assistance. Purpose, actor,
organization, studio and report binding cannot be changed on a conversation.
Report questions remain read-only and limited to the exact report, including for
administrators. Portal tools cannot create private work; workspace conversations
do not propose shared management changes. All existing role, action-policy,
source-grant and report-access checks still apply.

Send the same purpose on every assistant request using the `purpose` query
parameter or `X-Trellum-Chat-Purpose` header. Turn requests may instead include
it in JSON. Conflicting purposes are rejected. History for report questions also
names the report with `report=<slug>`. Workspace history requires explicit
workspace purpose and contains workspace conversations only. Private draft integrations must reuse the author's exact
workspace conversation and purpose.

Historical conversations have a serialized purpose of `legacy`; their stored
purpose remains NULL. Requests that omit purpose access only that legacy
partition. Creating a conversation without purpose preserves the legacy scope
and report shape, with a read-only toolset: it grants no new private authoring
or action-execution authority. Legacy source, work, receipts and consent remain
stored and can be inspected under current permissions. Legacy pending work may
be inspected or canceled, but provider continuations require an explicit
workspace conversation; no history, admitted work or consent is transferred to
another conversation. Start a new explicit conversation to use its toolset.

`GET <assistant-base>/context?purpose=...&conversation=...&kind=report|source|work`
returns authorized metadata choices. Optional `q` searches at most 200
characters. Ordinary choice sets use the shared 500-choice inline bound; larger
sets provide a bounded search preview without dropdown page controls. Work
choices belong to this conversation only. Source choices require explicit
current source grants. IDs are signed, opaque selectors bound to the actor,
studio, conversation and kind; revisions identify the report snapshot, source
policy or private revision. Neither IDs nor visible context grant access.

A turn may attach at most eight `context_refs`, each containing `kind`, `id` and
optional `revision`. Forward the picker revision to detect intervening changes.
The server resolves them and checks current access before provider use and at
delivery boundaries. Context metadata is a selector, not verified analytical
evidence. Arbitrary file paths, SQL and caller-authored evidence are not accepted
as references. Named analysis metadata in the selected conversation's work
overview remains analysis, rather than a published report.

For a full-studio actor, posting an authorized `report_ref` to
`<assistant-base>/sessions/<id>/handoff?purpose=report_qa` creates a new, empty
workspace conversation with server-resolved report context. It copies no
transcript, private work, receipts or consent. The original report conversation
keeps its identity, purpose and report binding.

Storage & history also controls inactive-chat cleanup without requiring an AI
provider or key. Blank inherits the current operator window and zero turns age
cleanup off. Shorter windows require a bounded metadata impact preview, explicit
confirmation and at least seven days' notice. Confirmation schedules cleanup;
it does not delete chats. Cancel a pending change before it activates. Partial
previews are lower bounds and bytes without accounting are shown as unknown.
Keep preserves the whole work lineage, while transcripts can expire. Stored-chat
count, logical byte accounting and inactivity are independent controls.

Stored-chat byte capacity is separate from model spend and the number of stored
chats. If a chat cannot reserve space for a response and its durable tool
acknowledgement, it stops before admitting that work. Saved history remains
readable. Removing unneeded owned chats can make room; lowering a policy never
erases existing history or cancels admitted recovery. Operators can configure
[serialized chat capacity](../operations/data-retention.md#serialized-chat-capacity)
without configuring an AI provider. An unconfirmed action is fenced and is not
replayed automatically. Connection checks use bounded outcome receipts; detailed
source diagnostics remain on the data source management page.

### Regenerate after generated data expires

Keep saves source, not generated results under an explicitly enabled generated
data policy. Expired private work says **Generated data expired. Your source is
saved.** An owning developer can open it in Chat with a prepared, unsent request;
existing unsent text is retained. Regeneration uses current data and creates new
query, revision and run identities. Missing inputs require your selection or
source repair. Revoked source permissions still block access.

For an expired native studio report, an authorized full-studio developer can
choose **Regenerate** to import current repository source into their private
Chat. Viewers should ask a studio developer. Opening the report or handing off
source does not run a model, query or report. Execution is unavailable by default.
When a qualified runtime is available and an explicit source-only build succeeds,
review each exact repository file and separately choose **Use repository source
for replacement**. This preserves the report's existing identity and access and
makes no repository write. Changed repository/access or stale evidence requires
a new deliberate import and review; unsupported source requires repair.
