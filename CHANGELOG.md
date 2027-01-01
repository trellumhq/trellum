# Changelog

All notable changes to Trellum are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.18.0] — 2027-01-01

### Added

- Beta report readers for Google Play, Google Ads, AppsFlyer, Adjust, Stripe, Vercel, RevenueCat, and Amazon S3. Administrators can configure and test these sources from the catalogue, and reports can read them with `ctx.read_source()`.
- The Firebase Analytics connector reads GA4 daily active users for one app stream in portal and standalone reports. Studio and organization administrators can store an encrypted Google service account key and test the connection from Data sources. The reader preserves returned zeros, missing days and GA4 quality warnings.
- Searchable data source catalogue with provider icons and recommendations in studio and organization settings. Providers open the source form with the type selected. The Custom connector entry guides users to HTTP API setup or report-side Python and Secret values for sources beyond the out-of-the-box catalogue.

### Changed

- The website, GitHub README, and connector guide walk through the source catalogue and saved sources with screenshots and an example of reading Firebase Analytics in a report.
- Portal badges, chips, and filters now use compact rectangles. Longer labels, including data source connection timestamps, wrap with centered text and even spacing. Clickable labels highlight the whole box on hover without underlining the text or shifting the layout.

### Fixed

- Connector cards keep Beta badges beside their titles and use consistent heights across catalogue rows. Select any connector to create a data source, including types already in use.
- Data source lists align status, scope and actions across compact rows. Open **Details** for source descriptions or **File details** for the current filename and upload controls. The row’s **Manage** link has a padded hover target.
- Custom connector options sit side by side where space permits and stack on narrow screens. Connector headings align with their icons and source sections use consistent spacing.
- Data source pages load their styles before the first paint, and create forms start with the fields for the selected source type.

## [0.17.0] — 2026-12-31

### Added

- Studio administrators can connect repositories using optional GitHub App, GitLab, or Bitbucket sign-in. Repository setup uses explicit creation and initialization proposals, recognizes versioned `trellum.yaml` and existing legacy projects, verifies the chosen branch and report directory, and preserves existing portal content when disconnecting.

- Chat can attach interactive clarification cards for up to four questions and a studio report picker above the composer. Plain replies remain supported.
- The README now links to video chapters for the report and portal tours and
  includes walkthroughs of local review, interactive reports, presentations
  and source access settings.

### Changed

- Chat explains repository setup when a developer or administrator drafts, keeps, or publishes work. Administrators can open setup in a separate tab and return to the same conversation and unsent draft.

- Repository setup starts with a choice to connect an existing repository or create a private one. Studios without hosted sign-in can create a repository on their Git host and return to connect it by HTTPS.

- Portal authoring requires a connected and initialized studio repository to save or publish reports and analyses. Chat history, permitted reads, inline charts and tables, and existing private work remain accessible.

- Workspace Chat checks permitted repository notes and matching metric definitions before choosing a data source in either runtime. It includes authorized warehouse mappings and bounded calculation excerpts from related reports, with source paths and line numbers. Note search now supports case-insensitive text and keyword matching.
- Added a pre-install guide for coding agents and a static `/llms.txt` index. The README, agent instructions and portal now clarify repository reuse, local installation and separate data access for local and portal builds.
- Updated Python dependencies and GitHub Actions, with NumPy requirements
  specific to Python 3.11 and Python 3.12 or later.
- Stable releases now publish the same standalone wheel to GitHub Releases and PyPI from one tagged release workflow, with the existing PyPI approval and Trusted Publisher.

### Fixed

- Chat notes the studio repository requirement upfront when asked to create, save, or publish a report without a ready repository, avoids asking dead-end clarification questions in studios with no data sources or reports, and explains `schema.table` qualification and allowed SQL aggregations when `query_source` rejects a query.
- Chat asks for unresolved metric, time range, and conversion choices together using interactive clarification cards and uses the report picker when a report choice is needed.
- Workspace Chat keeps permitted repository metric and report evidence when you choose an offered clarification option, including when a warehouse read resumes in either runtime.
- Adjusted mobile `#assistantClarify` max-height in AI Workspace Chat (`static/assistant-workspace.css`) so 44px touch-target choice cards and step navigation remain unclipped above the composer on phone viewports.
- Workspace Chat opens the authorized SQL evidence after an interrupted model explanation when the completed query result is still available. Chat reports the interruption and preserves the original rows.

## [0.16.1] — 2026-12-15

### Changed

- Simplified Portal Chat into a direct agent harness: the model now streams Markdown replies naturally and calls authorized read/authoring tools without an intermediate `submit_answer` review loop, lexical prose bans, or rigid pre-query SQL rewriting, while preserving all multi-tenant access controls, explicit source read grants, read-only SQL enforcement, timeouts, row/byte caps, audit logging, metering, mid-stream revocation safety, and durable worker execution.
- Private AI workspace report execution (`TRELLUM_ANALYSIS_ENABLED`) is now enabled by default in Docker deployments and can be toggled live without a restart in Operator → **Instance settings** (`/instance/settings`), while keeping `TRELLUM_ANALYSIS_ENABLED=false` as a deployment-level override.

### Added

- Optional `render_chart` Chat tool so the model can attach interactive inline charts (`line`, `bar`, `area`, `pie`, `donut`) grounded in authorized tool results from the current turn.
- Safe, fixed-vocabulary actionable SQL error hints across Vertica, PostgreSQL, and remote SQL engines (identifying missing columns/tables, syntax errors, `GROUP BY` errors, ambiguous columns, division by zero, type/function mismatches, permission errors, and timeouts without exposing raw database text, row values, or credentials).

### Fixed

- Vertica catalog search pushes schema, grant, and search-term filters directly into both table and view catalog branches and filters scalar types in Python instead of running an in-database `REGEXP_LIKE` scan across the full catalog.
- Vertica `RUNTIMECAP` cancellations are classified as confirmed timeout failures rather than user cancellations so durable Chat continuations can degrade gracefully instead of aborting the turn.
- Read-only `describe_source` reads whose worker lease expires (`unconfirmed`) now return recoverable error guidance to Chat and no longer block an immediate session retry, while unconfirmed data queries continue to stop safely.
- Timed-out follow-up queries in turns that already have query evidence return guidance to deliver the available figures promptly; `source_query failed` logs now include a safe fixed `reason` category; continuation handoff polling intervals were tightened, and `turn_limit` continuation failures report a specific message.
- Private AI workspace execution now distinguishes disabled deployment configuration (`TRELLUM_ANALYSIS_ENABLED=false`), Instance settings being off, split `web`/`worker` mismatches, and missing sandbox images from runner capacity exhaustion; logs image preflight errors; reports runner private-execution readiness via `WorkerHeartbeat` and the new `private report runtime` check in `/system` and `manage.py doctor`; and documents the settings in `.env.example` and configuration docs.
- When private execution is disabled or unavailable, Chat now hides Python-report authoring tools (`run_private_source`, `edit_private_report`, `copy_private_report`, `save_private_table_report`), refuses unbuildable Python report/analysis saves at the server boundary (while keeping `kind: analysis` documents working), and guides source-first turns to deliver rendered inline charts/tables instead.
- Any pre-existing unbuilt private report draft now shows `Not built` / `View status` in Chat instead of `Open report`, and opens an explicit build-status panel (queued, building with auto-refresh, failed with diagnostic, or disabled deployment setting) instead of a blank frame.

## [0.16.0] — 2026-12-13

### Added

- Organization admins can select Trellum or OpenCode for workspace Chat. New connections offer a streamed model and tool check before switching to OpenCode. AI settings include offline model hints and a choice of reasoning effort. Workspace Chat and request exports identify the active runtime.
- On installations with private execution enabled, report authors can draft a report from a Chat table, edit a chart alongside its preview and compare prepared versions before deciding which to keep.

### Changed

- The homepage demonstrates live queries with a sample customer lookup and
  shows what a client sees when a shared report link opens or expires.
- The homepage shows a sample email and PDF, compares saved and live query
  results, lists deployment and access options, and keeps authoring examples
  at a consistent height when switching tabs.
- The homepage now includes chapter navigation for both tours and interactive
  examples of Python data sources, chart review and filterable reports.

### Fixed

- Vertica Chat can find authorized tables, views and columns beyond the catalog preview by searching before applying result limits. Empty or partial previews include guidance for refining the search.
- Chat accepts ordinary clarification questions without report picker fields and supports limitations that explain what could not be verified.
- A request to clarify a measure or period first can be answered before reading a source. For a simple dated Vertica lookup, Chat can deliver the returned measure directly after rechecking the query and its source grant.
- A bounded sample of a Vertica table no longer prevents Chat from answering a subsequent exact daily lookup on that table. Chat checks both results and cites only the final lookup.
- An unavailable project document or disabled metric source no longer blocks an independently checked daily Vertica result when no document content was read.
- Workspace Chat can ask the model to supply a missing argument for a single source read before sending it to the worker.
- Chat recognizes an HTTP 403 refusal when a gateway returns an HTML error page during a send. It keeps gateway diagnostics out of the conversation and never retries the refused request automatically.
- In the single-query pilot, Chat recognizes requests for a reviewed, compact or daily table and keeps the full analysis when the question also asks for a briefing or recommendation.
- Switching back to Trellum on a connection verified only for OpenCode now runs any required native connection test before switching.
- A model connection failure after a data source step stays visible when reopening Chat. Unconfirmed requests are never replayed automatically.
- Private report authoring instructions now give the renderer's percentage units and query snapshot format before the longer reference material.
- For a single-day Vertica measure, Chat catches a plain unfiltered sum or a comparison of the database clock with itself before querying the warehouse.
- Private report follow-up edits now keep tracking a saved draft even when execution has not completed or is unavailable, and multi-draft selection prompts no longer switch the system prompt into read-only wording.
- Vertica Chat SQL guidance and AST validation now reject unsupported `ORDER BY ... NULLS FIRST/LAST` syntax with an explicit `CASE WHEN ... IS NULL` sort alternative.
- Protected private preview rendering in confined Docker workers now falls back to a throwaway `network=none`, read-only, default-seccomp/AppArmor sibling container of the worker's verified image digest when nested Bubblewrap user namespaces are restricted; `TRELLUM_ANALYSIS_ENABLED`, `TRELLUM_ANALYSIS_BACKEND`, and `TRELLUM_PRIVATE_ANALYSIS_IMAGE` are now wired through `base.py` and `docker-compose.yml` (still disabled by default).
- Portal menus fade into place and stay within the viewport. Search fields in upward-opening pickers and the assistant stay put while results load.
- Data Sources keeps status labels readable and actions visible when the sidebar leaves less room for the table.
- Manage, Run and More menus open within the viewport without resizing the table or shifting the page.
- Paired portal settings with their labels and kept actions spaced when they wrap. Operator and retention tables now stack on phones, and single sign-on opens with only the selected provider's fields visible.
- Studio role dropdowns on invitations now sit directly below the studio name. Portal navigation preserves the sidebar position and application highlight while switching pages.
- Portal menus now close consistently on Escape and a second click. Report drawers keep keyboard focus inside, return it to the opener and stay clear of the floating assistant.
- Aligned menu and drawer animations, including reduced-motion behavior. Fixed report options reopening after a quick dismissal.
- Improved spacing in the mobile Reports toolbar, invitation form and AI settings. Stat captions wrap, long page titles remain readable and mobile filters have larger tap targets.
- Redact nested audit credentials and common credential-bearing URLs in
  application diagnostics. Container access logs now omit request URLs,
  referrers and user agents while retaining request IDs.
- Require an audit event for personal data, audit log and AI insights downloads
  and for account erasure. Protect CSV text from formula interpretation.
- Reduce data loaded for Chat history and audit exports. Resolve membership
  summaries and sole-admin checks without per-organization queries, and scrub
  matching audit addresses in one database update.
- Report backup and restore errors reliably, reject incomplete database
  restores and supply an optional Compose overlay for SSH backup copies.
  Production readiness checks now match the exact localhost hostname.
- Pin the licence notice generator so the portal and runner images build
  with their third-party licence texts.
- Upgraded Django to `6.1.4` to resolve `CVE-2026-132092` and `CVE-2026-124827`.

## [0.15.5] — 2026-12-10

### Changed

- Streamlined AI chat SQL execution across all 9 remote SQL engines (Vertica, PostgreSQL, MySQL, ClickHouse, SQL Server, Redshift, Snowflake, Trino, Databricks):
  - Replaced brittle per-engine user/role/grant/ownership catalog interrogation with server-side read-only sessions (`TRANSACTION READ ONLY` / `BEGIN READ ONLY` / `readonly=1` / `ApplicationIntent=ReadOnly`), `SELECT`-only SQL AST validation, bounded timeouts, and row/byte caps—so any admin-approved data source that works in reports works reliably in AI chat.
  - Batched multi-table `describe_source` schema discovery into a single catalog query across all remote SQL engines, eliminating N+1 schema timeouts.

## [0.15.4] — 2026-12-10

### Fixed

- Vertica AI chat `describe_source` now reads wildcard schema metadata in 1–2 batched catalog queries (`v_catalog.columns` and `v_catalog.view_columns`) instead of looping up to 100–200 sequential per-table queries, eliminating schema timeouts on large Vertica clusters.
- Increased the SQL source-read execution timeout in `apps/assistant/source_queries.py` from 10 seconds to 25 seconds (within the 30-second worker lease) for analytical warehouse queries.

## [0.15.3] — 2026-12-10

### Fixed

- Relaxed overly rigid AI chat privilege and column-type checks across all SQL sources (Vertica, PostgreSQL, MySQL, ClickHouse, SQL Server, Redshift, Snowflake, Trino, Databricks):
  - Vertica, SQL Server, Snowflake, Trino, and Databricks privilege validation now uses a write/DDL/admin denylist instead of brittle exact-string allowlists (preventing false rejections on harmless read-only/UDx/metadata grants while still blocking all write, DDL, admin, and grant-option privileges).
  - Expanded recognized scalar column types and stopped aborting schema discovery or queries when an unqueried column on an accessed table has an exotic non-scalar type (returned values are still validated as bounded scalars).

## [0.15.2] — 2026-12-09

### Changed

- Streamlined portal and framework CI test pipelines:
  - Added AST-based schema-risk classification for previous-release `migration-safety`: skips when no migrations changed since the previous release, runs a forward `migrate` smoke for purely additive migrations (new tables, nullable/`db_default` columns, indexes), and scopes frozen schema checks to affected apps (excluding browser, host-sandbox, and AI orchestration suites) when migrations alter or remove existing schema.
  - Added PR diff scoping for leaf portal apps, PR-touched browser test execution, change-gated Docker sandbox jobs, and parallel test execution (`--workers 4` in portal CI, `pytest-xdist -n 2` in framework CI).
  - Removed 22 pure UI/layout/pixel-audit, showcase, smoothness, historical migration, and line-count tests; moved remaining heavy visual/UI browser suites, mobile/WebKit matrices, and internal eval harnesses to opt-in `heavy` while keeping core functionality, security/RBAC/tenant isolation, JS runtime, and live E2E Chromium+WebKit smoke tests active.
  - Fixed `opensandbox` collection-time skipping, cached test preview installation hashes, and gated unconditional review screenshots behind `TRELLUM_WRITE_EVIDENCE`.

### Fixed

- Vertica AI chat now supports read-only users whose `SELECT` and `USAGE` privileges come through custom read-only roles or inherited schema privileges, while continuing to reject superusers, administrative roles (`dbadmin`, `pseudosuperuser`, `dbduser`), admin/grant options, object ownership, and any write or DDL privileges.
- Vertica AI chat schema inspection now supports views (`v_catalog.views` / `v_catalog.view_columns`), `uuid` and qualified `interval` columns, `SELECT DISTINCT` grant checks for large catalogs, and skips unsupported exotic column types during schema discovery instead of aborting the whole read.
- Cleaned up module/function size limits in `_assistant_sql_remote.py` and `_assistant_sql_connections.py` and aligned the PostgreSQL pre-execution auth error test.

## [0.15.1] — 2026-12-09

### Added

- Network SQL data sources (Vertica, PostgreSQL, MySQL, ClickHouse, SQL Server, Redshift, Trino) now support unified `tls_mode` (`disable` by default, `require`, or `verify-full`) and an optional PEM `tls_ca_cert` bundle shared across reports, connection tests, and AI chat.

### Fixed

- Pre-execution SQL connection, DNS, TLS, and authentication failures in AI chat are now reported as confirmed failures with safe diagnostic messages instead of unconfirmed worker stops, and `source_queries` logs safe warning metadata (engine, kind, state, error class) when a source read fails or expires.
- Previous-release schema qualification preserves test class names when replaying JUnit failures. Fake executor processes cannot signal real host process groups, and metric query bounds cover warm and expired session-policy caches.

## [0.15.0] — 2026-12-08

### Added

- Studio members show effective roles and their organization, direct-assignment and permission-group origins. A read-only source ownership inventory reports local/shared overlaps without reading credentials.
- AI settings includes organization and studio source data access, with every connection listed and its Chat setup requirements explained. Administrators can open the same settings from Chat access cards.
- Source access offers an explicit Everyone audience for current and future studio members, and Everyone in organization approval policies. Existing sources retain their selected audiences. Administrators can open source access from organization or studio Data sources, then move from shared-source approval directly to the chosen studio. Source discovery and read permissions have separate controls.
- Chat can run bounded, read-only analytical SQL through MySQL, Vertica, ClickHouse, SQL Server, Redshift, Trino, Databricks, Snowflake, BigQuery, SQLite and DuckDB connections, using connector-specific authorization and SQL dialect checks.

### Fixed

- Vertica Chat TLS connections load system-trusted certificate authorities while retaining required encryption and hostname verification.
- Partial source saves invalidate grants only when the source name is actually saved.
- SQL Server Chat metadata accepts standard Unicode text and date-time columns while retaining its scalar-type restrictions.
- First local credential bindings retain the existing nonsecret connection-lifecycle option without copying shared credentials.
- Studio credential saves and draft tests retain secrets only from the same owner, and shared write requests cannot silently fall back to a local binding. AI grants follow the effective source binding; local overrides disable shadowed shared grants and removing an override requires explicit AI re-enablement.
- AI source pickers and connection details share a responsive field row without crowded status badges.
- Gemini tool conversations preserve signed function-call metadata across settings tests, streamed replies and worker continuations, including LiteLLM's private metadata and signature-bearing tool-call IDs.
- SQLite Chat reads accept authorized common-table expressions while preserving base-table and view restrictions.

### Upgrade notes

- Apply the additive source-audience migration and update web and worker processes together. Drain affected source mutations before upgrading; do not enable Everyone audiences while older processes are still running. Existing selected audiences are retained.
- Review existing local/shared source overlaps with `python manage.py source_ownership_inventory --org <slug>`. This command is read-only. Independent local credential copies are not rotated or removed automatically.
- Remote Chat SQL reads require dedicated read-only credentials, verified TLS and the connector-specific setup described in the data-source guide. Existing SSH tunnels remain unavailable to Chat reads.

## [0.14.0] — 2026-12-07

### Added

- Developers with report-source access can use Options → Open in Chat. Native reports open a private copy of verified repository source. Repository-built reports open with the published report attached for review and planning.
- Pilot organizations can receive a table and optional chart directly from a single report or approved metric query. Chat renders the returned cells and checks the query scope before delivery. Workspace authors can turn a PostgreSQL or report-query table into a private report, open its preview, and edit the same draft.
- Pilot workspace Chat can reconcile PostgreSQL actuals against targets from an authorized tabular source using matching keys, dates and units. The answer gives the total gap and the largest shortfall.
- The Chat pilot can compare two periods directly in PostgreSQL and show their dates, totals and change.

### Changed

- Chat progress uses plain language while preparing replies.

- Chat clarification uses a searchable report chooser and the main reply composer. Clarification text renders links and emphasis, and replies omit the generic assistant-explanation heading.
- The assistant's instructions focus on analysis and reporting, allow brief requested humor, and redirect unrelated advice without querying data.

- Pull request Pages previews run independently of production Pages deployments. Changes limited to approved website templates, media, styles, or the Pages workflow skip the portal runtime jobs. Pages still runs its website tests and exports the site.
- The previous-release schema check runs two parallel browser shards and a separate Docker host lane, each with its own upgraded database.

### Fixed

- Operations preserves keyboard focus on the Upload control during a data source refresh.

- The integration harness uses Docker-assigned ports for managed S3 emulators and tears down selected profiles after successful or failed startup.

- Clarification replies use the authorized visible report revision and preserve answers when report context cannot be resolved.

- Replacing an exact private preview updates its saved link. Chat attachment controls wait for conversation restoration before accepting changes.

- If AI availability changes during an open-report lookup, Chat preserves the unsent draft.

- Failed queued edits retain their original target and preserve newer reply drafts. Uncertain gateway failures do not offer another submission; disabled-assistant refusals retain configuration guidance.

- Retire stale source-continuation queue markers after mixed-version upgrades so later chats can proceed.
- Recheck the current actor, report and source access, attached context and AI settings before each provider retry, including after role changes.
- Bound private report snapshot expansion while encoding rows and preserve nullable large integer identifiers exactly.
- Queued chart requests retain their original report revision when their text is edited.
- Continuation progress polls read bounded status metadata and load the selected conversation once when its reply is ready.

- Workspace Chat continues accepted source questions on the worker when you close the chat or leave the page. Reopening the conversation shows the saved reply.

- After a private report edit, Chat uses the authorized current revision for ordinary follow-ups without carrying a stale duplicate attachment. Queued chart requests keep their captured revision.

- Chat corrects analytical answers that join a column label to a numeric table value before displaying them.

- Chat follow-ups use the selected inline chart's settings when answering questions or producing a revised chart.

- Source-backed questions in the Chat pilot lead with a concise, evidence-backed explanation, including dates, values and change for a comparison. Explicit table or raw data requests can still display query results directly.

- Viewer Chat explains which saved-report actions require developer access and can still answer permitted data questions inline. Preparing or keeping a private report preview rechecks developer access after a role change.

- Chat follow-ups about the open private report edit that report, including after switching between reports. Other attached drafts can supply reference material.

- Chat follow-ups can recover from a table submission by citing earlier query cells in a reviewed answer. Table answers still require a query from the current question.
- When the model omits a required tool argument, Chat identifies the missing field and stops before running any tools in that response.

- Wide Chat answer tables scroll horizontally instead of compressing dates and labels into single-character columns.

- Chat links eligible administrators to AI access settings for restricted sources and shows a typing hint in the message composer.

- Private report previews restore each report’s selected toggle filters when you switch between reports.

- Workspace Chat copies the saved private report revision, preserving its charts, filters and data inputs. Chat can copy a kept revision after newer drafts are saved. Repairing an existing copy adds a revision to that copy.
- Publication review shows the reason when a private snapshot cannot be published, instead of leaving sharing information loading.
- Workspace Chat resumes completed private report builds when preview storage is low. Previews use the remaining quota, and unavailable previews no longer block the conversation.
- Private report builds retain their original dataset loader across edits and deliver previews with snapshot annotations and metrics. Bound ratio bars can omit the separate `y` column.
- Private previews of chart edits can retain the original Store Health theme, filters, annotations, metrics, and charts.
- Double-clicking Send in Chat keeps the newly started reply running.

- Follow-up report edits retain the selected private work and append revisions, including when a chart needs more columns from its original report dataset.

- Workspace Chat continues accepted turns when you navigate away. Reopening the workspace restores the conversation, selected work, and unsent draft. Sending queued report requests never stops a running reply.
- Short confirmations retain the selected report during private chart authoring. Complete built-report datasets can supply private interactive snapshots with filtered ratio bars and numeric sliders.

- The release schema check retries the v0.13.0 frozen browser test once when private-review preparation hits the recognized advisory-lock race. The retry must pass on the upgraded schema, and the corresponding current test must pass.

- Opening a current private report in Chat prepares its existing source revision again when the installed renderer changes.
- Private publication reviews and resumed Chat report runs can prepare their original previews without a replacement request.
- On phones, the Chat launcher leaves the Cancel loading button reachable during navigation.
- Portal startup defers Analysis document rendering imports. Idle verification workers leave private report reviews available, and reading the upload limit no longer creates instance settings.
- Workspace Chat queries authorized data sources by default. Published report data is available when asking about a report.
- Chat's structured answer instructions explain that each assessed check must cite every execution used by the answer's claims or charts.
- Chat specifies the fields for reconciling actuals with targets so table-only references do not trigger avoidable retries.
- Chat confirms a successful private report build from the worker result. Renaming a draft preserves its data and creates a revision of the same report.
- Pilot Chat can display a successful report query even if the model omits its presentation details. A completed PostgreSQL read can also return its authorized rows directly to the conversation.
- Workspace Chat recognizes when a PostgreSQL source name was submitted as a report and directs the read to the authorized database. Report reads with date bounds now require a date column.
- Private report workers identify their own build containers during recovery, so installations sharing a Docker host can build reports concurrently.

## [0.13.0] — 2026-12-04

### Added

- Add an organization-admin **AI insights** page (`/orgs/<org>/settings/ai-insights`) with 7/30/90-day usage, error-rate, latency (`avg` and `p95`), and spend tiles, a **Needs attention** failure and pending source-access panel, daily/studio/surface/source/tool breakdowns, an expandable filterable turn-telemetry log (`AssistantTurnLog`) with instant-apply filters, debounced search, and review-limited rejection summaries, privacy-preserving metadata capture (never storing chat prompts, replies, SQL, or secrets), audited CSV export (`assistant.insights.export`), GDPR export/preview/single-org erasure handling, and configurable `RETENTION_ASSISTANT_TURN_LOG_DAYS` cleanup.

### Fixed

- Harden the AI assistant `submit_answer` review gate (`apps/assistant/answer_review.py`): document `date_range`/`currency` schemas and chart-type property scopes, ignore benign cross-type optional keys and normalize null optionals / string `y` columns across inline charts, match stringified numeric SQL cells (such as Postgres `NUMERIC`) cleanly against numeric `expected` values while preserving strict `NULL != 0` and `bool != int` boundaries, allow grounded entity identifiers and BI schema tokens containing digits (such as `GOP3` and `d7_retention`) from verified conversation metadata/cells while keeping standalone number/date/unit guards intact, eliminate placeholder Catch-22 rejections in non-analysis modes, provide pinpoint rejection feedback across `intended`, `checks`, `claims`, and evidence references, and increase retry headroom to 5 attempts.
- Reduce Docker Engine daemon pressure during report builds (`apps/runner/sandbox.py`) by using one-shot `stats(stream=False, one_shot=True)` sampling throttled to every 10 seconds and skipped while container inspection is unavailable.
- Expand live Chat qualification scenarios (`apps/assistant/tests/qualification_journey.py`) and add schema-validator parity, LiteLLM quirk recovery, and log-replay contract tests (`apps/assistant/tests/test_answer_review_contracts.py`).

## [0.12.0] — 2026-12-03

### Added

- Add **Data Source AI Governance**, organization-level AI access ceilings, Permission Groups visibility, and safe AI discovery & access requests:
  - Add source-level `OrgSourcePolicy` (approved users and permission groups on organization-scoped `DataSource` rows) so studio-level `SourceReadGrant` configurations can only enable or narrow within organization-approved principals, removing per-table/path/sheet allowlist boilerplate while preserving read-only SQL/SSRF/file/tenant protections and fail-closed enforcement.
  - Integrate AI access management and one-click pending request queues directly into Organization & Studio **Data sources** tables, `#ai-access` sections on source edit pages, and **Permission groups** (`Overview`, `Access`, and `Effective access` tabs).
  - Add `ai_discoverable` (`Discoverable` by default, with a `Hidden from unauthorized users` toggle) so AI chat (`list_data_sources` + `suggest_source_access_request`) can inform unauthorized users using strictly safe metadata (`name`, `type`, `scope`, `description`, `approver_role`, `request_status`) — never exposing URLs, paths, schemas, or credentials — and present an interactive **Request access** / **Cancel request** card backed by persisted `SourceAccessRequest` rows with audit logging and GDPR erasure/export support.

- Add native **Trellum Analysis** (`kind: analysis`, `article` and `presentation` formats) authoring, evidence capture, isolated previewing, and Git + native portal publication directly in the Portal AI Workspace: support **Analyses → Create analysis**, live-report **Options → Capture for analysis** with destination chat selection, optional **Context for chat** notes, **Add to chat** (stay on report with quick **Capture another** / **Open chat** toast) and **Add & open chat** actions, private report draft **Use as analysis evidence** with optional context note, analysis preview **Select** + **Queue** element feedback, and `.trellum-capture.json` **Attach evidence** uploads; display attached evidence thumbnails and context notes on composer chips; render `analysis_document` drafts in isolation inside the bounded `trellum.preview.worker` sandbox with canonicalized PNG evidence and `analysis-script-hashes.json`; show attached evidence and provenance in the **Publish analysis** drawer with studio default analysis audience; commit `evidence/<stem>.png` + `<stem>.json` sidecars via Git publication; and deliver published `Report.KIND_ANALYSIS` pages with permanent source quarantine and admin **Access** links.
- Add verified inline charts (`bar`, `line`, `area`, `stacked_bar`, and `doughnut`) to AI assistant chat replies, built via `trellum.preview.build_inline_chart` from Trellum framework chart components and rendered lazily with vendored Chart.js (`/_vendor/chart.umd.min.js`) without blocking text-only chats or touching report chart registries. Users can click bars, points, slices, or card actions to quote exact chart values into the composer reply strip, toggle `stacked_bar` absolute vs percentage scales, expand charts in a modal, inspect the verified data table, download CSV, or launch a full Private Report request from a chart.

- Add explicit direct OpenAI Responses selection with private stateless
  continuation, protocol-specific connection checks and model catalog labels.
  Existing providers retain their protocols. A separate opt-in, loopback-only
  review profile starts without a key and limits live Chat to authorized reads
  of fabricated report data; it does not enable generated-code execution.

- Add opt-in qualification of multiple provider/model configurations through
  the Chat answer workflow, with synthetic report evidence, follow-up checks
  and separate answer-capability and usage observations.

- Add disconnected input-sealing and read-only observation contracts with
  bounded manifest and filesystem checks and explicit partial/unknown outcomes.
  Public entry points refuse operation until trusted lifecycle admission exists;
  this component does not enable execution or qualify a runtime.

- Add bounded private input staging for the Linux qualification worker, with
  exact byte and tree verification, exclusive file creation and explicit
  partial-write and helper-stop uncertainty. Staged inputs require independent
  read-only sealing and authorization before execution.

- Add a disconnected Linux qualification collector for fixed stopped-output
  files, with descriptor and mount checks, bounded immutable bytes and explicit
  uncertain helper cleanup. It does not enable sandbox execution or admit output.

- Add explicit **Make available in portal** for confirmed private Chat
  publications. Preserve the reviewed audience and publish validated output as
  a studio-owned report, with private Chat content kept separate. Activation
  uses the original review window, independently of Git write expiry. Frozen
  output follows report access and built-data retention; source quarantine and
  execution restrictions remain in place.

- Add explicit **Publish to repository** after exact-file disclosure confirmation
  in private Chat. Queue the reviewed files atomically, recheck current browser
  and source authority in the runner, and recover uncertain outcomes with bounded
  read-only checks. Verified success shows **In repository · not live**; stopping
  cannot undo an accepted write and publication never activates a report.

- Add an internal single-attempt GitHub publisher for exact reviewed source,
  with durable write permits, encrypted plans and read-only outcome recovery.
  Uncertain writes cannot be replayed, and private erasure preserves permanent
  outcome records and destination quarantine. Repository writes do not activate
  reports.

- Bind new private publication reviews to exact validated native output and
  its installed renderer. Add internal atomic publication admission with
  permanent destination quarantine and content-free receipts; earlier reviews
  retain their meaning. Admission alone does not write to Git or activate reports.

- Prepare private publication reviews with automatic background repository
  checks. Recover the exact operation after interrupted responses or reloads,
  and invalidate confirmation when its evidence expires or changes. Preparing
  a review does not publish its source.

- Add bounded read-only GitHub repository verification for new private source
  reviews. Bind fresh branch and destination evidence to the exact source and
  repository configuration, with private retention and cancellation. Earlier
  reviews and consent retain their semantics; verification does not publish source.

- Preserve eligible private report directories during restricted preview builds
  and bind source review evidence to the executed files. Distinguish selected
  source from private snapshot inputs; keep evidence encrypted and retain
  metadata-only Chat history. Preview builds do not publish source.

- Review exact private report files in Chat and explicitly confirm broader
  repository access as their author. Bind confirmation to the current source,
  destination and permissions; reconcile interrupted review requests without
  repeating writes. Confirmation does not publish or activate a report.

- Add encrypted immutable private source reviews and durable destination
  quarantine across repository ingestion, legacy builds and report delivery.
  Reviews do not authorize disclosure, Git publication or report activation.
  Preserve queued build requests during synchronization and keep busy recovery
  work from interrupting other studios.

- Allow encrypted private analysis source and validated same-chat query selection,
  with fixed result guidance and cumulative snapshot limits. Keep analysis work
  outside report navigation; execution requests remain unavailable without admission.

- Add a bounded v1 standalone analysis-data export and validation contract, with
  an internal authorized reader for quarantined private analysis results.

- Add an offline analysis-runtime qualification CLI with strict operator profiles,
  an eleven-control evidence inventory and synthetic probe preparation. It cannot
  launch probes, qualify a runtime or activate execution.
- Build ordinary report generators into bounded native preview documents through
  an explicit package command. Private report runs preserve relative helpers and
  authorization dependencies, validate input layout before claiming execution,
  and require separate validation and rendering of their output. Execution stays
  unavailable without verified runtime controls.
- Package the trusted preview renderer in a fixed read-only installation shared
  by web and workers, with an operator check for installation identity and actual
  rendering readiness. Restricted runtime policies report unavailable explicitly.
- Let the existing chat agent create, read and revise private report source with
  package guidance, exact revision checks and durable turn identities. Copied
  report and source permissions remain attached through edits and retention.
  Saving source does not execute it or publish it to Git.
- Open private native reports beside Chat with named tabs, version-specific
  Keep, private work history and mobile Chat/Report navigation. Preparation uses
  the matching installed package in a restricted process and rechecks source
  permissions before metadata or content delivery. Draft work stays outside Git.
- Connect private analysis runs to versioned execution receipts, cleanup after
  content erasure and encrypted output candidates. Output remains unservable,
  and execution requires independent runtime and termination verification.
- Add package-owned native private previews with bounded document validation,
  embedded assets, linked filters, charts, KPIs and tables. Unsupported executable
  content fails explicitly; execution and portal serving are separate integrations.
- Add an optional OpenSandbox adapter with persisted mutation intents, bounded
  output quarantine and separate conformance and termination evidence contracts.
  Private analysis execution remains unavailable without verified runtime controls.
- Add private conversation source storage with encrypted immutable revisions,
  explicit retention pins, inherited source-policy evidence and bounded quotas.
- Add internal durable agent-run admission, lease fencing, cancellation and
  termination-confirmed reservations. No execution backend or run endpoint is enabled.
- Add a full-page Chat workspace for users with full studio access, with private
  paginated conversations, deep links and the existing inline answers and source evidence.

### Changed

- Redesign the landing page around Trellum as an AI-native data studio powered by Git with a slimmer hero, a full-width HiDPI walkthrough video player with timestamped chapters, an interactive local/cloud/Portal Git flow switcher, operational portal suite cards, source-level governance, and a 30-second agent quickstart (without a `Beta` badge in the portal sidebar or website preview).
- Make the Operations report view more compact and eliminate layout shifts during live runs: expanding a report now updates in place without rebuilding the page, opens directly on the live or latest terminal inside a fixed-height tabbed panel with a one-line health summary, moves run history and validation checks into separate tabs with status badges and historical log selection, and opens per-run recovery and diagnostic evidence in a compact modal dialog instead of inline table rows.
- Include run `id` in `/api/reports/<slug>/status` history entries so operators can open any historical run's log tail directly in the Operations terminal.

- Redesign the AI assistant composer `+ Add context` popover, context chips,
  and unified focus ring (segmented category tabs, search with keyboard
  navigation, compact kind-badged pills, click-outside dismiss, and no double
  focus outline); keep streaming turns running cleanly in the background when
  switching chats, show Thinking + live auto-refresh when returning to an
  in-flight conversation, and add 3-state conversation indicators in the
  workspace sidebar (seen/active, pulsing `Working…`, and `New reply`).

- Upgrade AI workspace polish and interaction: color-code Draft (blue), Kept
  (green), and Changed (amber) badges across both the sidebar and work header;
  redesign the Analysis view into a Research Brief with a top action toolbar
  (`← Back to chat`, `Ask about this analysis` attaching the analysis context
  chip, and `Build report from this`), collapsible `Key findings` from the
  conversation turn, top-placed notes, humanized wrapped column headers,
  right-aligned tabular numbers, and single-page vertical scrolling without
  nested table scrollbars; and add a **Reply** button beside Copy/Pin on
  assistant messages with a docked composer reply strip, quoted user bubbles,
  and jump-to-original navigation.

- Release the server-side in-flight assistant turn claim immediately when the
  user clicks Stop (fencing any abandoned turn, closing unadmitted trailing
  tool calls so the conversation stays usable, and avoiding false
  `A reply is still streaming in another tab.` conflicts on immediate
  follow-up sends), show explicit server SSE errors directly instead of
  masking them as unconfirmed outcomes, and classify mid-stream provider API
  errors and transport disconnects accurately instead of misreporting them as
  protocol failures.

- Add read-only tabular file (`file`: CSV, Excel, Parquet), Google Sheets
  (`google_sheets`), and OneDrive/SharePoint (`onedrive`) support to Portal AI
  Chat via source-level `SourceReadGrant` access, `describe_source`, and the
  `read_tabular_source` durable worker tool (5,000-row / 2 MiB snapshots,
  50-row previews, 50 MiB file/download bound, secret scrubbing, and zero
  credentials or network access in the sandbox).

- Add read-only `http_api` Data Sources (HTTPS-only, encrypted Bearer, custom
  header, query-parameter, or Basic auth injection, SSRF & redirect protection,
  secret scrubbing, and automatic normalization of array, columnar, keyed-map,
  and envelope JSON/CSV responses with optional `json_path`) across both
  standalone framework reports (`ReportContext.read_source`) and Portal AI Chat
  (`fetch_api_source` durable worker tool gated by `SourceReadGrant`,
  without exposing credentials or internet access to the sandbox).

- Raise `submit_answer` per-check evidence reference limit from 8 to 32 (matching
  the evidence catalog ceiling) so multi-table investigations citing more than 8
  queries can complete cleanly, and include `Toggle.css()` in native private
  report previews so toggle filters and normalization pills render with dark
  theme styling.

- Align private build-evidence snapshot verification with the 8 MiB snapshot
  limit, raise the default assistant turn deadline to 240 seconds for
  multi-table investigations, and allow valid extra intended-context entries in
  `submit_answer` without false-positive rejections.

- Expand native private report preview with `BarChart`, `StackedBar`,
  `ComboChart`, `AreaChart`, `DoughnutChart`, `ComparisonTable`, toggle
  filters, and `FilterBar.propagate_to` (with plain-text escaping, 250k cell
  preview budget, 8 MiB sandbox output limit, read-only `snapshots/` mount for
  `analysis.py`, and updated CSP script hashes).

- Decouple exploratory `query_source` snapshots from chat previews: queries now
  fetch up to 5,000 rows (2 MiB, 8 MiB cumulative per private run) into full
  sandbox snapshots while returning a compact 50-row preview (with total row
  count) to the chat transcript and evidence UI.

- Move selected report/analysis version and retention details out of the left
  sidebar into a compact expandable header bar above the report, add centered
  workspace loading overlay and clicked-button spinner feedback when opening
  reports, and fix floating review dock button alignment and contrast to match
  the framework `.fwrv-bar` layout.

- Collapse per-turn Chat tool steps and exploratory queries into a single
  expandable `Worked for …` / `Working…` disclosure directly above each
  assistant response, allow non-blocking switching between conversations while
  a chat is active, remove the empty-state `No reports in this chat yet.` note
  from the sidebar, and clarify scalar-only single-query rules on
  `query_source` / `describe_source` to prevent `jsonb_agg` and parallel-call
  errors.

- Refine dark-mode typography and Chat layout: raise dark-mode Chat and shell
  primary text weight to 500 (keeping metadata at 400 and emphasis at 700),
  render assistant replies as unboxed full-width prose while keeping user
  messages in right-aligned bubbles, turn collapsed exploratory query bars into
  quiet inline rows, frame the active conversation and its nested work items as
  one grouped card in the sidebar, widen the chat canvas, and keep the
  conversation list and visible transcript intact across transient reconnects
  and background tab revalidation.

- Attach the Chat clarification prompt seamlessly to the top of the composer
  as a unified tab, keep the latest assistant question scrolled cleanly into
  view above it, and remove glossy bubble gradients in favor of clean neutral
  surfaces.

- Redesign in-chat report and analysis output cards as compact horizontal
  artifact cards with icon tiles and compact Open buttons, using crisp solid
  surfaces and quiet grounding shadows across Chat bubbles, query bars,
  clarification cards, and the composer.

- Bundle self-hosted DM Sans (weights 400–700, SIL OFL) as the portal console
  typeface with clean font smoothing; add an interactive clarification prompt
  card docked above the Chat composer supporting A/B/C/D choices and an open
  custom answer field (backed by optional structured `questions` on
  `submit_answer` clarification responses); and replace text Copy/Pin buttons
  on assistant messages with compact icon buttons.

- Format numeric `answer_review` cell values cleanly with thousands separators
  and bounded decimals (eliminating raw floating-point tails like
  `.400000000000`), smoothly scroll expanded `<details>` disclosures into view
  in Chat, add subtle reduced-motion-safe Chat micro-animations (3-dot thinking
  wave, pulsing activity indicator, rotating disclosure chevrons, and live
  entrance motion), and tighten KPI label brevity in `trellum-design`.

- Advance active `work` context references when `append_private_source` creates
  a new revision within the same turn (and refresh composer `work` chips when
  work metadata updates), fixing the false `Source access changed` abort when
  editing a private report via the Review Dock or an attached draft reference.

- Fix non-USD currency guidance (`format="number"` + currency code) and typed
  `date` guidance for `FilterBar` `date_range` in `report-starter` and
  `trellum-design`; allow negated verification/approval disclaimers (e.g.
  "not independently verified", "no approved canonical metric") in
  `answer_review`; surface a sanitized 1-line exception diagnostic on failed
  private sandbox builds; and polish Chat UI by collapsing `answer_review`
  audit notes into a disclosure, grouping consecutive exploratory queries into
  one bar, and fixing "1 row returned" pluralization.

- Set `VolumeOptions.NoCopy = True` on Docker sandbox volume subpath mounts so
  empty `/analysis/output` directories stay writable by the non-root sandbox
  user, log bounded container stderr/stdout on non-zero sandbox exits, allow
  `AT TIME ZONE` in exploratory PostgreSQL reads, and include the native private
  preview v1 component contract in `report-starter` guidance.

- Report every offending field and lexical category together when `submit_answer`
  rejects a draft, emit safe structured server logs for answer-review rejections,
  allow standard `IS [NOT] DISTINCT FROM` predicates in read-only exploratory
  PostgreSQL queries, and include the bundled `trellum-analyst` skill in Portal
  Chat's cached system prompt for ordinary analytical questions as well as
  report builds.

- Ship built-in `trellum-analyst` and `trellum-design` agent skills in the
  `trellum` package, installed into `.agents/skills/` and `.claude/skills/` by
  `python -m trellum.init` / `trellum setup project` (and cleanly removable via
  `trellum setup project --remove`), exposed via `trellum guide analyst design`,
  and bundled into Portal Chat's `report-starter` guidance.

- Reuse the Trellum framework's review overlay modules (`trellum.review.inject.native_overlay_js`)
  inside portal private report previews, adding Chart.js point/range targeting,
  inline element comment popovers, numbered pins, and a viewport-pinned floating
  review bar wired to Chat.

- Support an authenticated HTTPS gateway address for the isolated live Chat
  review, with secure cookies and exact-origin CSRF settings while retaining
  the loopback-only application listener.

- Open private reports at their measured content height, keeping Chat visible
  during loading and preserving drafts when navigation is cancelled.

- Give report status messages room inside their panel, without leaving a gap
  when no message is shown.

- Widen the desktop sidebar to 280px, keeping report content and Chat overlays
  aligned with the shared navigation width.

- Let private and published native reports grow to their content height so the
  page scrolls instead of a nested report frame. Keep report tools and the Chat
  overlay reachable, and show the page scrollbar only when content overflows.

- Add compact report publication approval with a visible sharing notice,
  optional technical details and existing-group access selection. Keep the
  report frame and chat draft when leaving the form, and reconcile uncertain
  operations without repeating publication. One explicit approval queues the
  repository save and portal activation; show published only after the report
  is available. Preserve approval deadlines and resume local activation after
  a worker restart without repeating the Git write. Clear private state and
  lock the composer when current account access is refused, including during
  publication checks. Restore the selected audience when reopening a pending check.
  Hide cancellation controls after successful publication.

- Let administrators select existing permission groups for a report before
  publication. Bind the reviewed audience to current group grants and apply
  assignments atomically when the report becomes available in the portal.
  Refuse changed group mappings during audience lock acquisition and preserve
  full-size grant identifiers in browser responses.

- Offer seven-day generated-data retention in organization settings with bounded
  impact estimates, explicit confirmation and a future start date. Preserve
  existing policies until confirmed, allow cancellation, and recheck policy and
  active work during cleanup. Slow report-file deletion does not block Chat
  writes across the instance. Keep upload saves separate from generated-data
  approval and defer native output cleanup while its studio has an open review.
  Let the isolated Chat review worker prepare retention estimates without
  activating cleanup or deleting data.

- Connect expired private reports to retained source in Chat without sending
  the draft. Add owned repository-source import, review and explicit native
  report replacement, preserving report identity, permissions and links.
  Admit the chat and source import atomically and protect pending replacement
  preparation during generated-data cleanup.

- Add native report regeneration from freshly verified, unchanged
  repository source. Require new exact-file confirmation and preserve the
  report identity, permissions and links during atomic output replacement.
  Retain content-free generation history, reserve replacement capacity, and
  recover expired source imports without releasing live reader slots.

- Add bounded expiry of private generated data while retaining report
  source, query recipes, Keep references and original generation evidence.
  Clear candidate, preview and staged copies together, refuse expired output,
  and preserve active or uncertain work and its capacity reservations.
  Keep inactivity cleanup accounting for partial failed or cancelled queries.
  Read query results and expiry markers together during concurrent cleanup.

- Exercise repository quota warnings with bounded context reads and make
  tool-deadline stream checks independent of prompt preparation time.

- Retain encrypted query recipes with private report source and freeze each
  revision's selected query snapshots. Fresh reads can replace execution inputs
  without dropping inherited access restrictions or moving earlier Keep pins.
  Preserve recipes before clearing original query SQL during Chat retention.

- Share bounded repository `context/` notes between local analysts and studio
  Chat through literal search and cited line ranges. Recheck source-sharing
  permissions, preserve inherited authoring restrictions, and reconcile note
  changes from Git and project imports without loading every note into Chat.

- Bound serialized Chat content and reserve durable recovery space before
  admitting model calls or tool actions. Account for existing history in
  bounded, resumable batches without erasing over-limit content, and show
  measured chat storage in inactivity-policy previews when accounting is ready.

- Review and schedule shorter organization Chat inactivity policies with a
  future effective date, cancellation and resumable impact estimates. Apply
  policy changes atomically with their audit record and continue cleanup in
  bounded worker batches while preserving active, uncertain and kept work.

- Recheck Chat activity and operation state during bounded inactivity cleanup,
  preserve kept work, and report deferred cleanup separately from completed
  deletions. Expired proposal reads cannot replace an admitted approval, and
  one chat cannot run overlapping management approvals.

- Configure stored-chat limits independently of AI setup, reconcile repeated
  chat creation, and review deletion of owned history with explicit kept-work
  discard. Lower limits preserve existing chats and unsent drafts. Bound manual
  deletion by related records, stored payload size and database work time.
  Keep chat-deletion confirmation targets comfortably tappable on phones.

- Distinguish You and Trellum messages with shared speaker labels and bubble
  colors across Chat and report widgets. Keep drafts editable when AI is
  unavailable, show role-aware setup guidance, and recover readiness through
  bounded read-only checks without submitting the draft.

- Reconcile private report titles and preview readiness after asynchronous
  preparation without another chat message or repeated preparation.

- Show conversations and their named reports and analyses directly in the Chat
  sidebar, without nested collapsible headings.

- Refine private Chat work rows with Draft, Kept and Changed badges, a continuous
  selection background and selected source/output details below the list.

- Compact the private conversation tree with outline icons and per-item action
  menus, retaining readable names, work states and phone touch targets.

- Use a shared Portal and AI workspace shell with private conversation trees,
  named analysis and full-width report views. Native previews reuse framework
  element selection in an optional authoring chat overlay with editable queued
  requests. Context chips, message bubbles and activity feedback share one UI.

- Separate Workspace authoring, published-report questions and Portal assistance
  with immutable conversation purposes and server-enforced tool permissions.
  Context pickers expose authorized report, source and current-chat work
  references; report handoffs start empty Workspace chats. Historical sessions
  retain their identity and read-only access without acquiring new permissions.

- Add an opt-in local Chat review workspace with fabricated sales data, private
  analysis, native report previews, Keep and simulated publication. Its dedicated
  profile preserves normal installation behavior and performs no live model,
  generated-code or GitHub execution. A second dedicated project can review a
  newer build without replacing the first instance or its saved work.

- Deliver private Chat analysis as authorized inline tables and notes, and prepare requested reports in the existing native pane. Reconcile private run continuations after reloads and lost responses; exploratory cells retain structured answer review.
  Keep older results reachable in the chat while limiting hydrated tables to four results at a time.
  Preserve focused tables after successful continuation and account for escaped data in provider evidence limits.

- Add durable private Chat run admission, worker orchestration and session status, cancellation and candidate-reference continuation. Execution remains unavailable without a trusted runtime.

### Fixed

- Harden portal security, CSP compliance, mobile touch targets, and console navigation flows: escape quotes in `static/metrics_overlay.js` `esc()`, close `#metModal` cleanly on `Escape` (including from inside chart iframes) with a Tab focus trap and background `inert`; replace inline `<script>` / `onsubmit` / `onclick` / `onchange` handlers in `templates/alerts/*`, `templates/portal/index.html`, and `static/portal.js` with CSP-safe external listeners and `data-confirm` confirmations; add a double-submit guard on `/alerts/new`, clear premature `"Draft changed"` banners, and sanitize non-JSON preview errors in `static/alert-editor.js`; keep URL, history, and sidebar state synchronized on failed or repeated in-place Metrics navigations and preserve the `Portal` area `active` / `aria-current="true"` state across Catalog and Metrics swaps; add `aria-current="page"` on `Manage my chats` in `templates/_org_nav.html`; fix Operations health-strip transitions, focus return from `View log` / `View run log`, live Diagnostics modal refresh after copy/button focus, `CSS.escape` on slug selectors, Escape precedence and drawer focus trapping in `static/portal.js`, `Ctrl+K` suppression and failed-jump-list state in `static/console-shell.js`, and popover focus, ranged-event keyboard `Enter`, and empty list state in `static/annotations_calendar.js`; improve mobile (`<=767px`) font sizes and `>=44px` tap targets on `#listSortSelect`, alert `.page-kicker` breadcrumbs, and `templates/reports/metrics.html`, and raise light-mode `--text3` contrast in `static/ui.css`; eliminate N+1 queries and honor `?lines=` in `api_system_log`, guard missing `reports/` in `import_project`, combine `AlertRule.clean` report checks into one query, and derive `is_native` from `native_bytes` in `apps/reports/registry_rows.py`; fix landing-page CLI commands (`trellum setup project` / `trellum review start`), `preload="none"` / `pendingSeek` chapter seek behavior, `Copy prompt` label restoration in `website/static/site.js`, `--down` argument detection in `scripts/demo/chat-{,live-}review.sh`, and standalone `trellum/docs/analysis-results.md` decoupling.
- Wrap the inline chart review popover action buttons (`#fwrvPop .fwrv-row`) cleanly and place `Use as analysis evidence` (`#fwrvPopCapture`) on a full-width secondary row inside `trellum/static/css/review.css` so all four buttons stay contained inside the popover bounds.
- Fix repeat **Capture for analysis** picker state, focus/scroll jump, and overlay positioning on live reports: move the pick prompt and confirmation toast to the bottom of the viewport so they do not cover sticky report filters, highlight the full chart card without focusing or scrolling to the first chart on open (appearing pre-selected), keep pick mode active if re-selected and exit cleanly on menu switches or `pagehide`, wait for recent chats to populate before enabling submit so a pre-selected last-used chat is not raced or overwritten, and guard `trellum/static/js/runtime/export.js` against re-entrant captures or removing an active delivery modal during picker cleanup.
- Stop presentation slides (`presentation_view: slides`) inside auto-sizing native iframes from creeping wider and jittering between slides (`100svh` ↔ iframe height feedback loop) by passing the parent's true viewport height (`--fw-viewport-height` and `--fw-host-sticky-offset`) from `static/native-report-frame.js` into `static/native-report-layout.js`, scoping `trellum/static/css/components/presentation.css` viewport sizing to `--fw-viewport-height`, and bounding `image-text` evidence image height; also clarify **Destination chat** options (`Untitled analysis chat #<id> · HH:MM (last used)`), live destination hint, and confirmation toast destination labels in `static/report_menu.js`.
- Render Alerts `"Test now"` and `"Test draft"` animated loading feedback (spinning button state and live Run log status card) via static `static/alert-detail.js` and `static/alert-editor.js` so `script-src 'self'` CSP never blocks feedback.
- Hide technical hover metadata banners (`#fw_*` IDs, component kinds, and shortcut hints) and inline target-selector chips from the report Select overlay while keeping clean data-point pills and structured context metadata.
- Keep `%(filter)s` in `apps/runner/stats.py` `Percentile.template` for Django 6.1.3 compatibility so Operations run statistics and per-report run history APIs succeed, guard `apps/assistant/publication_flows.py` `read()` against mid-poll torn reads during publication continuation, and mark `restored = true` in `static/assistant-private-reports.js` `reopen()` so initial `/work` refreshes do not reopen or dismiss explicit user selections.
- Style the root document surface and `color-scheme` in `trellum/static/css/base.css` so built reports match their active dark/light theme inside the console report host.
- Unify root scrollbar and theme surface (`overflow-y: auto` with dark/light `color-scheme` and subtle thin thumb, dropping forced `overflow-y: scroll` / `scrollbar-gutter: stable` and `#fff` host iframe flash), eliminate white flash when opening or refreshing native reports by holding previous frame height cleanly and revealing newly mounted frames after initial layout and paint (`opacity: 0` + dark root `srcdoc` surface), and upgrade compact publication progress into an animated multi-step stepper with per-step active/done/error states.
- Fix preparing or generating a private report preview in the AI assistant workspace scrolling the page down to the bottom instead of starting at the top (clear stale `pageScroll`/`scroll` state on fresh preparation, reset window scroll to `0`, and disable browser scroll-anchoring on the expanding report container while preserving scroll restoration when returning to an already-prepared report from Chat).
- Fix AI assistant workspace report authoring chat workflow, private preview filter theme, and collapsible sections: increase the overlay height (`460px` wide clearing the report toolbar on desktop and full height on mobile) and add a `Minimize` control (`#privateOverlayClose`), automatically reopen the overlay when returning to a report if it was open before switching or if the conversation is actively working, scroll `#assistantMessages` to the bottom on overlay open and report-to-chat return, refresh open live reports in place when a chat turn produces a newer preparation without closing the authoring chat, align `#chatSelectedTree` and unselected `#privateChatView` flush inside the active sidebar card without a two-stage expansion jump on chat switches, enlarge the sidebar conversation delete trash icon, load vendor `slimselect.css` before `filter_bar.css` in `trellum/preview/render.py` so private preview dropdowns keep the dark theme, and move the `.fw-collapsible-toggle` click handler from `trellum/static/js/data_loader.js` into `trellum/static/js/runtime/ui_handlers.js` with refreshed `trellum/preview/script-hashes.json` so collapsible sections unfold inside native private previews without double-toggling in standard reports.
- Fix AI assistant workspace card deduplication, background query resumption, scrolling, clarification sizing, and incomplete-turn feedback: include `work` on analysis `private_result` descriptors and backfill matching cards by `candidate` so prior analyses are not duplicated at the bottom of the chat; poll and auto-resume detached `source_wait`/`private_run_wait` turns in the background (even during active resume) while keeping workspace sidebar `Working…` status aligned with active background work so conversations do not show `New reply` prematurely; settle `#assistantMessages` scroll-to-bottom after flex height and live evidence updates; let `#assistantClarify` expand naturally to available height without forcing an inner scrollbar while preserving message and composer visibility; require `submit_answer` to always finish turns with a written reply in chat alongside any analysis or report work; and show an inline notice when an idle chat ends on an unanswered user turn.
- Fix unavailable conversation escape and deletion flows in AI Workspace: add per-conversation delete controls in `#chatHistoryList`, a `Manage my chats` link in the workspace sidebar, and inline recovery actions (`Delete conversation`, `Start new chat`, and `Manage my chats`) inside `403`/`404` banners; handle `409 kept_work` responses with a direct `Review deletion` link to `/orgs/<org>/my-chats/<id>/delete`; warn before discarding private work that already produced chat outputs; and recover cleanly from post-discard `403` responses without wiping the conversation sidebar.
- Harden AI assistant turn recovery, live chat switching, UI accessibility, and data-source enforcement across workspace and panel modes: stop/deadline interruptions during read-only tools and multi-tool batches no longer wedge sessions in `chat_recovery_pending`; `turns.release` reclaims `claim:` and `provider:` storage reservations atomically; switching live workspace chats detaches active SSE streams without aborting them, resumes polling across tab hide/show and transient errors, and preserves deep-linked unread status and attached context chips; context picker switches, `Escape` key precedence, composer focus/clipping on desktop and mobile (44px touch targets), and WCAG AA contrast across Light and Dark themes are resolved; analysis tables and findings avoid prototype collisions, sibling reply stealing, and hidden toolbar states; native preview `script-hashes.json` matches rendered scripts; HTTP API validation blocks non-ASCII paths, multicast/NAT64 SSRF addresses, mixed-array crashes, and embedded-credential leakage; `sqlglot` AST checks accept `date_bin`/`to_char` and reject zero-column `SELECT`; and session views enforce bounded body reads, atomic proposal claiming, API-key isolation on `/available` and `/budget`, and `visible_reports` filtering on legacy sessions.

- Align Chat regression fixtures and status checks with storage accounting and
  shared composer feedback; browser captures work without an artifact-path override.

- Preserve the assistant launcher's header footprint while availability loads,
  and exercise model qualification turns through durable Chat checkpoints.

- Keep oversized tool-delivery errors consistent in history and live status,
  and count compatibility-stream fragments without repeated SDK snapshots.

- Distinguish recognized provider credit and quota failures from temporary rate
  limits, stop without retrying quota failures, and show sanitized Chat error
  messages while retaining the question draft.

- Keep report date-range controls the same height as dropdown filters and keep
  bulk-selection actions together beside wrapping filter labels.

- Stop and remove private report frames when returning to Conversation, while
  preserving the draft and restoring the report through its authorized preview.

- Keep assistant lifecycle handlers in the owning studio document so hosted
  report frames can navigate and unload without accessing an unmounted panel.

- Preserve metering when function arguments exceed JSON nesting limits, and
  discover paginated Anthropic model catalogs within the 500-entry bound and
  shared request deadline.

- Use temporary screenshot directories for Chat browser checks when no artifact
  output path is configured.

- Restore frozen report content after browser cache returns, recover timed-out
  reads, exclude native registrations from source reconciliation queues, and
  record cancellation atomically with private staging erasure.

- Keep preview validation, fresh repository checks and report activation
  distinct in private publication review.

- Recover rejected publication admission through authorized saved status while
  preserving reviewed files and Chat drafts. Briefly unavailable operation reads
  retain the original identity and never repeat an uncertain publication request.

- Parse audit call sites independently of quote style, excluding comments and
  examples from audit-registry completeness checks.

- Retain native validation when rendering finishes during private publication
  review preparation, without waiting indefinitely on invalid finished output.

- Cancel unfinished native preparation when its private source review is
  canceled or fails, preserving running reservations until confirmed termination
  and retaining completed private previews. Explain stale review evidence in
  readable messages.

- Synchronize private publication-review browser checks with completed background
  results while retaining separate rendering and consent checks.

- Recover brief local storage contention during private review admission,
  confirmation and cancellation without repeating uncertain writes.
  Keep earlier reviews reachable after a rejected new request, while recovering
  any committed operation by its exact identity.

- Prevent recursive repository copying from including quarantined source after
  changing the report root to an ancestor directory.

- Classify destination-quarantine audit events as mutations.

- Identify namespace-creation denials in the operator preview readiness check
  with a fixed reason code while retaining the failed state and withholding
  raw process diagnostics.

- Let studio developers upload and replace upload-enabled studio files from
  Operations, matching the existing upload permissions.

- Show permission-denied pages in the console with a clear access explanation,
  the current account and a return link to reports or studios.

- Give the login email field explicit mobile email-keyboard hints and disable
  automatic capitalization and spellchecking when entering an address.

### Upgrade notes

- Upgrade the portal and runner images together to `v0.12.0`; standalone
  framework users install `trellum==0.12.0`.
- Apply the portal database migrations through the normal portal upgrade
  workflow (`apps/assistant` `0011`–`0016`, `apps/datasources` `0009`–`0010`,
  `apps/orgs` `0026`–`0029`, `apps/reports` `0030`–`0033`, `apps/studios` `0014`).
- Migration `apps/assistant/migrations/0016_source_level_grants.py` fails closed
  on upgrade by disabling legacy relation-scoped PostgreSQL `SourceReadGrant`
  and `OrgSourcePolicy` rows whose `relations` list was restricted to specific
  tables (anything other than empty/null or `["*"]`), so those grants do not
  silently widen into whole-source access. Review and re-enable affected
  PostgreSQL sources under **Data sources → AI access** (including organization
  ceilings where applicable).
- Existing Chat history needs logical-byte accounting before new content can
  grow. After migration, run `python manage.py backfill_chat_storage --organization ID`
  for each organization with saved chats, repeating its bounded pages until
  `complete` is true. Reads and deliberate erasure stay available. The command
  retains oversized history and uncertain operations; see
  [serialized chat capacity](docs/customer/operations/data-retention.md#serialized-chat-capacity)
  for limits and cases that need operator attention.
- Existing agent projects can refresh managed instructions and install the
  bundled `trellum-analyst` and `trellum-design` skills by running
  `python -m trellum setup project` after upgrading. Rebuild published reports
  to pick up the updated review overlay, presentation slide viewport sizing,
  dark/light theme surfaces, and runtime fixes.

## [0.11.0] — 2026-11-19

### Added

- Add string, secret, text, number, boolean and JSON data sources. Store values
  encrypted, inject them only into builds that declare the source, and read them
  through `ctx.read_text()` or `ctx.read_value()`. Text-mode file sources accept
  TXT, JSON and YAML uploads.
- Let reports call `ctx.ai.complete()` through the organization's saved AI
  connection without copying provider credentials into the report build.
  Record report usage against the organization, separately from personal caps.

### Changed

- Make browser review the default handoff when an agent creates or updates a
  report. Build and validate first, open the review URL, share a clickable link,
  and keep listening for scoped feedback. Explicit build-only, CI, plain-preview
  and no-browser requests remain supported.
- Check for newer stable releases from the CLI overview used at agent session
  start, reusing the daily cache, bounded wait, offline behavior and opt-outs.
- Guide articles and presentations through local evidence capture and review,
  including unpublished source reports. Add analysis scaffold next steps and
  clearer source-building controls in the combined analysis workspace.
- Reuse filter row indices and batch cascading dropdown updates, reducing
  allocations and redundant callbacks while retaining valid child selections.

### Fixed

- Return the documented AI concurrency error reliably by consuming a bounded
  request before closing a rejected broker connection.
- Keep deeply nested, malformed AI broker replies catchable as completion errors.
- Keep scope dropdowns aligned with the active dataset and dispose old controls,
  listeners and subscriptions before scope replacement. Keep retained live
  results and recreated datasets responsive to local filtering.
- Replace uploaded files across supported file types or remove their contents
  without deleting the data source. Preserve original bytes on failed saves
  and refuse occupied replacement destinations.
- Protect files referenced by multiple data sources during upload replacement,
  removal and source edits. Preserve recovery contents and report an unconfirmed
  file change if filesystem rollback fails.
- Preserve existing database and dataframe readers alongside scalar sources.
  Keep saved scalar types and secret classification intact, including cleared
  and multiline values and significant whitespace. Filter secrets from report
  artifacts and build logs, including Python string and byte representations,
  writes across nested builds, custom numeric exception payloads and custom
  component data keys,
  while preserving framework markup and identities.
- Keep secret-filtered logging safe for cyclic dictionaries, lists and tuples
  without modifying report-owned objects. Preserve exception context flags when
  a secret matches a boolean value.
- Retain saved secret protection when repository scalar declarations change,
  and discard older connection-test results after switching to a scalar type.
- Detect missing studio checkouts and report files on page load and startup,
  then restore published files during sync even when the commit is unchanged.
  Remove reports left by a failed publish when restoring the previous version.
  Bound inline file inspection for large registries and leave them unchecked
  when complete verification would exceed the request budget.
- Keep long filter bars usable on phones, improve demo card and table spacing,
  and preserve visible events in the Player Overview trends. Give A/B comparison
  intervals more space and simplify the visual-upgrade guide's navigation.
- Handle missing CSS color components and alpha in image and PDF captures.
- Keep run-statistics filters and inline email previews compatible with the
  updated Django release. Register file removal in the audit event taxonomy.
- Price report AI model overrides separately, retain known usage when rejecting
  an answer, retry confirmed overload responses, and isolate broker cleanup
  failures from report termination and other runs.

### Maintenance and documentation

- Let Docker assign the integration harness's SSH host port and pass its actual
  mapping to the test client, avoiding collisions with an occupied default port.
- Update GitHub Actions and Python dependencies with compatible supported
  interpreter, connector and browser versions. Keep Python 3.11 framework
  installs, the HTTPX SDK transport, isolated Snowflake emulator and pinned
  CI browser image compatible.
- Refresh the Portal Tour and explain Trellum's data questions, interactive
  reports, dashboards, articles and presentations. Clarify viewer read access
  and developer/admin authoring and publishing permissions.

### Upgrade notes

- Upgrade the portal and runner images together to `v0.11.0`; standalone
  framework users install `trellum==0.11.0`.
- Apply the additive AI-usage migration and scalar data-source choices migration
  through the normal portal upgrade workflow.
- Rebuild reports to embed the updated filter, capture and responsive runtime.
  After rebuilding, remove report-local `fw-dropdowns-ready` workarounds that
  delete stale SlimSelect wrappers; the framework now owns that cleanup.
- Existing agent projects receive refreshed managed instructions by running
  `python -m trellum setup project` after upgrading. The startup notice checks
  for updates; it does not install them automatically.
- Report AI usage checks use recorded completions, not a guaranteed provider
  spending ceiling. Concurrent requests and provider work with unknown outcomes
  can exceed recorded spend; use provider-side limits for a hard billing cap.

## [0.10.1] — 2026-11-08

This recovery release includes the [report components, visual improvements and
other changes prepared for 0.10.0](https://github.com/trellumhq/trellum/blob/v0.10.1/CHANGELOG.md#0100--2026-11-08).
The 0.10.0 pipeline pushed only the portal image before signing failed; no complete
GitHub release, runner image or PyPI package was published. Use 0.10.1 for the
complete paired upgrade.

### Fixed

- Resolve release image digests from the explicit GHCR repository before signing
  and attesting portal and runner images. Local Docker aliases are never used as
  publication references; failed or malformed registry lookups stop the workflow.
- Resolve website documentation links outside the customer guide to the matching
  repository snapshot, preserving release-specific destinations and anchors.
- Run previous-release restore and live-source compatibility tests on a Docker
  host while retaining the pinned browser environment for the remaining suite.
  Both required lanes test the previous code against the upgraded schema.

### Upgrade notes

- Follow the [0.10.0 upgrade notes](https://github.com/trellumhq/trellum/blob/v0.10.1/CHANGELOG.md#upgrade-notes-1)
  for the combined upgrade from 0.9.5. The [visual upgrade guide](https://github.com/trellumhq/trellum/blob/v0.10.1/trellum/docs/report-visual-upgrade.md)
  distinguishes changes applied when reports are rebuilt from optional features
  authors enable explicitly.
- Vertica integration verification is deferred for this release because the
  required image-registry credentials were unavailable; no Vertica tests ran.

## [0.10.0] — 2026-11-08

### Branding

- Add reusable lattice wordmarks, favicon formats and a shared login/setup lockup.

### Added

- Bound large treemap detail lists to 200 rows per page while retaining every
  leaf, and reject oversized cohort and period inputs before expanding them.
  Preserve chart and table focus during redraws and retire removed chart subscriptions.

- Add optional native linear trend fits to LineChart and ScatterChart, with
  filter-reactive populations, descriptive fit details, bounded input handling
  and source-colored overlays. Existing charts keep trends disabled.
- Optional `Grid(color_cycle="theme")` assigns stable theme palette positions
  to direct single-metric Line/Area/Bar tiles across filtering and theme changes.
  Existing Grid colors and explicit/category colors remain unchanged. The
  showcase and Player Overview opt into the setting for their six-chart grids.

- Ordinary LineCharts now mark each dated event with a small in-plot marker and
  show its name beside the marker only where the whole name fits the actual chart
  area, including on narrow charts. Crowded names collapse to markers, with exact
  names and original dates on selection and in a compact "All N events" list; the
  separate rail, name key and repeated type text are removed. Explicit
  grouped/full modes remain available; native captures keep collapsed event
  identities without changing screen state.

- A curated component tour with six purpose-based navigation cards and distinct
  table/chart views. Detailed developer fixtures remain available in source.
- A native visual upgrade report with actual v0.9.5 comparisons and clear
  automatic versus opt-in guidance, plus component-selection guidance for agents.
- Monthly cohort retention, heatmap and weighted-total comparisons in the
  Monetization demo; a native stage-count Sankey in Conversion; distinct
  compact trend colors in Player Overview.
- Optional UTC calendar coverage notes and exact bucket hover context for
  BarChart, with a native eight-chart example.

- Optional bounded UTC period comparisons and per-series original-date context
  for ordinary LineChart tooltips, with a native flat/grouped comparison example.

- Optional ComboChart header summaries for one explicit axis and final series,
  preserving chart values, legends, formats and CSV.

- Optional Sankey header summaries for complete paths or a declared adjacent
  boundary, preserving exact supplied records and existing graph admission.

- Optional TreemapChart header summaries over final leaf entries, with
  conservative numeric eligibility and native filtered examples.

- Optional StackedBar header summaries for one exact final bar series in
  original units, with explicit input eligibility.

- Optional HeatmapChart headers summarizing current aggregate cell entries,
  with explicit population scope and conservative numeric eligibility.

- Bounded snapshot MetricView summaries, optional MiniKpi result bindings and
  ordinary DataTable column formats, with a Marketing geography example.
- Optional ScatterChart header summaries for point-entry counts and x/y
  minimum, maximum or unweighted mean, preserving existing plots.

- Optional shared controls and fixed plot heights for StackedBar, with native
  Traffic Composition examples and validation of shared control owners.

- Optional FunnelChart header summaries for a named stage, largest current
  stage entry or stage-entry count, with native examples and validation.

- Optional DoughnutChart header summaries for current category-entry totals,
  maxima and counts, with explicit scope, guarded amounts and native examples.

- Ordinary LineCharts now distinguish no-result states and identify retained
  live selections; `result_presentation=False` preserves the previous presentation.
- Live-query KPI rows and ordinary tables identify displayed selections and
  returned-row scope, with `live_context=False` available for existing layouts.
  Added native Line result examples and a standalone Live Result Examples demo.

- Native synthetic acquisition Overview example with seven KPI cards, compact
  daily summaries, doughnut breakdowns and collapsible detail in the component
  showcase. Player Overview adds six compact daily trends and collapsible
  Engagement/Revenue details while preserving its existing data and cards.

- Per-dataset live-result identity and subscriptions, with owned retries,
  abortable requests and a 30-second client deadline. Redraws retain queried
  rows; source replacement and stale responses cannot overwrite newer results.
  Existing report layouts and live-query endpoint contracts remain unchanged.

- Optional Sankey charts for supplied complete paths or adjacent transitions,
  with exact details, bounded snapshot validation, native filters and CSV export.
  Native captures support completed empty and zero-flow results.

- Optional CohortTable for precomputed observations and supplied forecasts, with
  provenance, whole-cohort filtering, sampled milestones and raw CSV export.
  Added independent native examples; existing PivotTable selectors are unchanged.

- Optional HierarchyTable with expandable additive leaf-fact summaries, exact
  decimal totals, explicit completeness states and CSV independent of expansion.
  Snapshot validation rejects ambiguous identities and incomplete source scope;
  existing table defaults and selectors remain unchanged. Added native examples.

- Optional keyword-only BarChart and AreaChart header summaries with explicit
  plotted-series scope, validated series selection and statistic formatting.
  Added native examples; default plots and existing LineChart summaries remain
  unchanged.

- Optional keyword-only DataTable row drill-down through existing dropdown
  owners, with raw string keys, clearable selection context and explained
  local-search/report-filter empty results. Child dropdowns can explicitly
  clear on parent changes. Added native daily observation examples and
  validation excluding live-connected drill-down; defaults and CSV stay intact.

- Optional keyword-only DataTable header and declared total-footer pinning in a
  bounded, keyboard-scrollable region. Defaults and comparison/workspace tables
  remain unchanged; matching totals and native capture scope are preserved.

- Optional keyword-only DataTable totals declare additive sums and weighted
  ratios over matching delivered rows before display limits, using bounded
  decimal arithmetic and independent completeness reasons. Added native
  examples and API guidance; existing cells, CSV and wrapper totals stay intact.

- Opt-in `DataTable.row_limit` selector with bounded All display and full-population CSV.

- Optional observed-day monthly averages for ordinary daily LineChart and vertical
  BarChart: explicit reporting intervals, complete additive daily inputs, clipped
  guides and a native coverage table. Default plots and CSV remain unchanged.
  Section captures include coverage; isolated opted-in analysis captures direct
  authors to the report section. Added API guidance and synthetic native examples.

- Optional keyword-only LineChart `series_availability` rules withhold incomplete
  supplied observations as null gaps, preserving measured zeros and independent
  sibling metrics. Static row positions and filtered bound sums/ratios are
  supported; dynamic splits reject nonempty rules. Metric-labeled selected-data
  reasons follow plot/month/event context and respect legend visibility.
  Summaries and CSV use masked values. Added native examples and API guidance.

- Add optional daily calendar-month labels and plot dividers to LineChart,
  AreaChart, vertical BarChart, StackedBar and ComboChart; preserve default
  output and supplied observations. Include native synthetic examples.

- Optional keyword-only LineChart `forecast_series` styling for explicitly
  supplied static, bound wide-series and bound ratio datasets. Selected lines
  retain supplied data and gain dashed strokes, hollow theme-following markers
  and a matching symbol on their existing legend chip. Empty declarations
  preserve current output; dynamic stack splits are rejected. Added API and
  upgrade guidance, plus deterministic native examples; generation and missing
  value aggregation semantics are unchanged.

- Optional keyword-only `category_colors` on dataset-bound LineChart/StackedBar
  category splits and static/live DoughnutChart labels. Explicit shared domains
  map string categories to theme palette slots, with per-chart fixed overrides
  and conflict validation. Default payloads, values, ordering and chart geometry
  are preserved; added native deterministic examples and API/upgrade guidance.

- Optional keyword-only `header_context` text on every built-in chart, rendered
  below the title/LineChart summary without changing plot dimensions. Context is
  escaped, wraps in narrow panels and remains independent of report selections;
  omitted and blank values add no markup.

- Optional keyword-only DataTable and ComparisonTable `cell_shading` with
  author-defined raw-unit targets and higher/lower direction, exact static
  numeric boundaries, theme-relative fills, a wrapping target key and accessible
  cell outcomes. Default appearance, colored-number rules and CSV remain intact;
  added deterministic native table examples and API/upgrade guidance.

- Keyword-only report Theme roles for favorable, unfavorable, forecast and context
  small text, with authored colors for all thirteen built-in themes and legacy
  aliases for custom themes. KPI status text and ComparisonTable auto colors use
  these tones; palettes, authored rules, values and component layouts remain.
  Added deterministic native status-text examples and API/upgrade guidance.

- Horizontal report BarChart value columns with keyword-only `show_values`
  control, plus optional StackedBar visible absolute totals and fitting normalized
  percentage labels (both off by default). New stack context explains population
  scope and label eligibility. Added deterministic bar showcase examples while
  preserving plotted data, styles, heights, tooltips and CSV units.

- Optional report KPI availability/completeness, declared cohort age with separate
  observed/supplied forecast values, and explicit relative-percent or percentage-point
  comparisons. Metric reasons sit below rows; unavailable comparisons retain current
  values. Missing mixed-row constants and undefined legacy ratio comparisons display
  dashes, while true zero auto changes are neutral. Added validated API documentation
  and deterministic filterable KPI state examples.

- ComboChart left/right axis descriptions and grouped native legend buttons with
  bar/line symbols, separate controls for matching captions on opposite axes,
  keyword-only unit descriptions, and deterministic live/static showcase examples.
  Existing plotted data, scales, heights, nearest tooltips and CSV are preserved.

- Report heatmaps use a theme-hue quantity scale for nonnegative cells, with
  explicit global/relative scale context, distinct absent coordinates and
  default fitted values (keyword-only `show_values=False` hides them). Added
  deterministic heatmap examples and responsive axis-slot sizing; existing
  aggregation, palettes and data/export boundaries remain.

- Report treemap hierarchy colors, an encoding key, fitting labels and native
  expandable full-path details with exact values. Keyword-only optional tile
  shares default off and use the complete eligible supplied/filtered population.
  Existing geometry, supplied-color behavior and CSV scope remain; deterministic
  treemap examples and sizing/color limitations are documented.

- Compact PivotTable rows, grouped category headers and a distinct grand-total
  band, plus keyword-only opt-in header/first-dimension freezing. Selectors,
  calculations and CSV scope remain unchanged.

- Ordinary report LineChart dots adapt to current plot spacing while isolated
  finite measurements remain visible, including zero beyond 400 labels. Optional
  keyword-only `tension` enables curves (straight by default), with validation and
  deterministic density, gap, interpolation and filtered-ratio examples.

- Optional explicit report ComparisonTable context for supplied periods, metric
  units, favorable directions and unavailable reasons, with textual change
  outcomes and static/filterable comparison examples. Raw CSV units are retained.

- Compact report doughnut rings with wrapping value/share legends, keyboard
  visibility controls, optional labeled center totals and explicit value formatting.
  Shares and CSV retain all current-result categories; total/share context explains
  empty, zero, incomplete, signed and nonfinite inputs. Added deterministic
  doughnut showcase examples, honored static percentage-label options, and
  enabled CSV downloads in reports containing only doughnut charts.

- Added optional alignment, full-number and precision presentation to KPI
  components, stacked MiniKpi labels, and mobile expansion for filtered KPI rows.
- Standalone report `Dropdown` labels, searchable wrapping choices and disabled
  empty feedback; underlined wrapping `TabGroup` tabs, searchable view selectors
  and an optional panel-width-responsive `sidebar` mode. Nested and sibling views
  preserve independent state, URL restoration and chart visibility.
- A database-free report component showcase in the demo gallery, with interactive
  charts, layouts, KPI presentation, report controls, table search/export and
  date-range examples.
- `LineChart(height=...)`: the plotting area is 220px (`"balanced"`, the
  default) at every viewport width, with optional `"compact"` (160px) and
  `"roomy"` (320px) sizes. The title is now kept in tile grids. Other charts keep
  their sizes.
- `LineChart(header_summary={...})`: an optional right-aligned mean, sum, last,
  min or max of one plotted series, recomputed from the filtered, aggregated
  series on every update, with an em dash when nothing is plottable. New
  validator checks `line-chart-height-invalid` and `line-chart-summary-invalid`.
- Seed editable source/metric context and investigation guidance during project
  setup and demo installation, preserving existing notes and ignoring local
  analysis result exports by default. Removal tracks files actually created by
  setup and deletes only unchanged owned scaffolds; edited notes and ignore
  protection for retained results stay in place. Unchanged guidance generated
  before context scaffolding is still recognized during removal. Windows setup
  and removal reject reparse points and pin scaffold directories against
  replacement while preserving edited notes and exports.

- Administrators can include hidden, expired and disabled reports on the regular
  Reports page with a default-off option. Cards and lists identify repository
  hiding, disabled builds, availability expiry and expired retained output.
  The accessible switch sits beside search and sorting in stable responsive
  rows, with an Admin view notice and existing More category overflow.
  Repository visibility stays authoritative; discovery does not publish reports
  or change their audience.
- `trellum setup project --remove` takes back the agent integration safely:
  the fenced block in `CLAUDE.md`/`AGENTS.md` or an unedited pointer file, the
  Claude Code hooks setup wrote, and the portal server entry it wrote. Your own
  instructions, other hooks, other MCP servers and `.env` are left as they
  were; edited or unparseable files are kept and reported, with exit status 1.
  `--remove` is refused for the other setup modes before anything is written.

- Structured assistant answer review with bounded corrections, evidence cell reconciliation and private draft handling before chat delivery.

- Explicit assistant source grants, scoped PostgreSQL schema discovery and read-only queries with durable execution, cancellation and query evidence.
- Optional canonical metric calculations with explicit report bindings, period and freshness checks, and structured evidence cards.
- Offline assistant evaluation fixtures and a scorer for supplied structured captures, with model accuracy reported separately from calculation checks.

### Changed

- Structure AI alert explanations into a summary, why it matters, next check, and supporting figures across the run log, draft preview, and email.

- `trellum init` and `trellum setup project` end with a summary of the
  guidance and hook files written, the `trellum doctor` command to check them
  and the `--remove` command to undo them.
- Setup and removal keep the line endings and trailing newlines of files you
  already have, and no longer escape non-ASCII text in the JSON files they
  update.

- Enable keyboard sorting for ordinary report tables, reveal chart CSV controls
  on keyboard focus, and keep Toggle focus outlines inside their boundaries.

- AreaChart defaults use lighter overlapping fills and translucent additive
  stacked bands that follow the preceding visible series. The component
  showcase includes deterministic static and filterable examples.

- Present report date ranges with readable locale-aware dates, paired endpoint
  labels, quieter presets, recorded-date context, unavailable-bound feedback
  and viewport-bounded keyboard-accessible pickers. Range calculations and
  URL behavior are preserved.

- Report comparison tables use a subtle theme-border group divider and primary
  value emphasis, with the existing compact striped DataTable presentation.

- Display report KPI comparisons as subtle pills within their existing line
  height, and use readable tabular values for inline and stacked MiniKpi metrics.

- Fit report Grid columns to the available panel width, up to `columns`, with
  configurable minimum cell widths and narrow-panel fallback. Automatic tile
  grids retain chart titles, controls and chart-owned heights; keyword-only
  `show_titles` and `show_controls` can omit redundant context per Grid.
- Keep SplitPane children and chart context together, preserve the declared
  ratio while both pane minimums fit, and stack by panel width. Configure
  minimums with keyword-only `left_min_width` and `right_min_width`.

- DataTables use compact spacing, subtle alternating rows and numeric column
  alignment. Search and stable sorting cover every supplied row before display
  limits; CSV exports all current matches in the chosen order with an accurate
  count. Static exports retain raw numeric precision and honor `columns`.
- `LineChart` now defaults to a 220px plotting area at every viewport width
  (previously 180 to 380px depending on the window, 200px in tile grids), and
  keeps its title in tile grids. Pass `height="roomy"` for 320px.
- Remove the former waitlist notice from the website privacy page.

- Refresh the checkout presentation with four visual decision slides, stage
  comparisons and an explicitly hypothetical recovery scenario. Presentations
  can opt into a single-slide view with a read-all option.

- Showcase reports, written analyses, and presentations in the README, with
  desktop and mobile screenshots side by side and direct links to synthetic demos.

### Maintenance

- Add a standalone runner-host Compose preset with required shared storage,
  paired release images, pool configuration and multi-host verification guidance.

- Run the opt-in heavy portal CI suite on a native runner with Docker, Compose
  and database drivers so live database and restore checks execute alongside
  browser tests.

- Require explicit optimizer opt-in and a clean dedicated repository worktree;
  verify checkout identity before reverts and respect agent permission settings.
  Check both rename paths and preserve unusual filenames in guidance restrictions.

- Verify portal data-source materialization against live PostgreSQL and MySQL
  through the framework resolver, including credential isolation.

- Update pyasn1 and OAuthlib with compatible allauth and Databricks dependencies.

- Give the ordinary portal CI suite a 20-minute job budget and stop on the
  first test failure so its traceback and test report are available promptly.

- Pin external CI actions to verified upstream commits while retaining weekly
  dependency-update checks.

- Add weekly and manual vulnerability scans for published portal and runner
  images, plus grouped weekly dependency updates.

### Documentation

- Add a customer GitHub Actions recipe for validating report changes before merge.

- Default local human report previews to review mode, with scoped feedback
  polling and rebuild-before-reply guidance. Setup refreshes the managed
  guidance in existing projects while preserving their custom instructions.

- Explain which repository files reach a studio during Git sync, including
  nested project roots, assistant instructions and declared data files.

### Fixed

- Keep optional trend validation compatible with chart objects that predate
  trend declarations, and keep optional chart scripts owned by their components.

- Resolve visual-upgrade demo images through packaged resources, including
  source checkouts launched directly from the demo directory.

- Explicit `LineChart.colors` now applies to unsplit dataset-bound series;
  omitted colors and category-split mappings retain their previous behavior.
- Retiring a replaced LineChart canvas no longer detaches the new canvas's
  filter and theme binding.

- Keep report toggle dimensions stable during responsive iframe resizing by
  animating only their colors.

- Include public framework API and compatibility guides in the standalone wheel.

- Shared report CSV downloads now quote headers and lone carriage returns,
  preserving field boundaries and exact text without changing ordinary cells.

- Native PNG, PDF and analysis-section captures now support modern computed
  report colors in multi-row striped/shaded tables and Pivot bands. Temporary
  clone conversion retains sRGB color, alpha and current table bounds without
  changing on-screen styles. Rebuild report HTML/runtime assets to apply.

- Clarify the Live Ops demo's embedded snapshot, 300-event result scope and
  separate top-15 actor ranking in its report introduction and gallery description.
- Document both fixed-evidence analysis examples in the demo guide.
- Populate audit action choices with ordered, organization-scoped probes instead
  of transferring duplicate history rows. Add a concurrent composite index for
  large histories with uneven action usage across organizations; preserve all labels.

- Keep nested and adjacent report tab panels independent when switching tabs or restoring tab selections from a URL.
- Keep Reports and Analyses mounted while switching catalogs, and retain page
  content during Metrics and native navigation. Loading feedback appears only
  for slower transitions and remains visible through primary content readiness.
  Exhausted catalog request timeouts clear loading feedback on initial entry and
  history restoration, retain existing rows, and show a recoverable failure.

- Recover abandoned local report sandboxes after a worker restart, including
  cancelled runs, while retaining the admission fence until termination is
  confirmed and preventing automatic replay of unknown outcomes.

- Upgrade and roll back portal and runner images as a verified pair, with
  preflight image checks, paired backup manifests and guarded database recovery.
  Preserve Docker-only hosts and explicitly paired legacy-backup recovery.

- Send report recovery emails only to current recipients whose failure
  notification was accepted for the same incident and email address. Reports
  that recover before their buffered failure notice is sent stay quiet.

- Associate report filter labels with native and plugin controls, and expose
  selected toggle states without changing the layout.

- Save local token caches and credential configuration atomically with private
  permissions and coordinated updates; support CLI secret input through stdin
  or environment variables while retaining existing arguments.

- Keep the report assistant Close button reachable above console navigation.

- Keep report recovery notices functional under enforced Content Security
  Policy, recover automatically when storage returns, and show rejected or
  unconfirmed rebuild requests without automatically repeating them.

- Keep dense chart event labels readable and expose crowded events through
  keyboard-accessible details, included in report image and PDF exports.

- Strengthen theme regression checks for spaced names, light/dark classification
  and three-digit hex colors.

- Remeasure lazy report content before clipping emailed snapshots to their
  height limit, with bounded viewport growth and settling.

- Keep the demo Sessions per DAU metric unbound so the metrics catalog
  demonstrates an unmonitored definition.

- Engagement experiments can declare `outcome_type="engagement"` to avoid
  purchase-specific payer/revenue warnings. Purchase validation remains the
  default, and experiment statistics are unchanged.
- Reactivating an account in the admin clears its old dormancy warning and
  records who reactivated it. A retention sweep cannot disable it from a
  stale candidate; future dormancy requires a fresh warning and grace period.

- Render readable assistant analysis with evidence placeholders, specific clarifications and visible business-analysis rationales; compare declared intent with executor metadata while preserving private draft and source-continuation checks.
- Include the psycopg 3 driver required for bounded assistant source reads in
  framework driver installations.

- Align the pinned SQLGlot parser and Snowflake emulator dependencies so the
  framework integration suite can install with all engine coverage intact.

- Supply current authorized source metadata to assistant conversations and preserve historical permission fingerprints during discovery.

- Clarify that read-only assistant access includes authorized source queries, and remove contradictory published-report-only guidance.

- Reject incomplete metric dimension-day coverage and unsafe report aggregations when explicit execution semantics are declared.
- Give the assistant bounded metric definitions for project-wide access while
  keeping report-scoped conversations isolated from the shared registry.

- Keep report studio names, metadata and header controls readable across themes,
  use light text on Blossom headers, and match footer source links to the page text.

- Website links include a Nova Play report image for social previews, and the
  public demo gallery is no longer blocked by robots.txt.
- Keep permitted Studio-audience reports available when Private items exist and
  report-scoped access is not configured, without exposing restricted content.
- Reject unsupported new Private publications without interrupting valid report
  imports; retain saved audiences across repository changes and rebuilds.
- Explain report access configuration failures within the portal and allow
  administrators to restore Studio audience or revoke assignments explicitly.
- Report viewers no longer send the developer-only share-links and activity
  requests on every report load, which filled the browser console and server
  logs with `403 Forbidden` responses. Developers and admins keep the Share and
  Activity menu items, including Share's settings and link revocation while
  organization sharing is switched off. The server role checks are unchanged.
- A report left open past its session now sends the whole window to the sign-in
  page, with the report as the return page, instead of silently failing to
  refresh. This includes reports shown inside the console, where the shell
  navigates rather than only the report frame. Permission-denied responses,
  server errors and network failures do not sign anyone out, and public share
  and embed pages are unchanged.

### Upgrade notes

- Rebuild and redeploy generated report artifacts with the matching framework
  release. Installing the package does not update existing static HTML or
  bundled assets. Review the [report visual upgrade guide](trellum/docs/report-visual-upgrade.md)
  for representative desktop and mobile comparisons.
- LineChart plots now default to 220px at every viewport width. Existing
  explicit colors are honored for unsplit dataset-bound series. Review custom
  sizing and color lists after rebuilding.
- Ordinary LineChart event names now fit beside in-plot markers where space
  permits; crowded names remain available on selection and in the compact event
  list. Use `event_labels="full"` or `"grouped"` to retain those alternative
  presentations. Rebuild complete report output to apply the new default.
- Grid `columns` now sets the maximum number of columns. Set it explicitly when
  an existing automatic grid relied on the previous layout ignoring that count.
- DataTable `max_rows` limits displayed rows; search and sort cover the matching
  population before the display limit, and CSV exports all matching supplied rows in the selected sort order.
  Review reports that relied on the former truncation behavior.
- Apply the five portal migrations: assistant 0008 and 0009, core 0016, and
  reports 0028 and 0029. Back up first, upgrade portal and runner images as a
  pair, run the normal migration procedure for your deployment topology, and
  verify health and schema after startup.

## [0.9.5] — 2026-10-26

The v0.9.4 release did not publish any images because its vulnerability scan
failed. Version 0.9.5 includes all 0.9.4 changes and upgrade notes below; the
v0.9.4 tag is retained unchanged.

### Security

- Update certifi to 2026.10.19 to remove compromised emSign certificate
  authorities (GHSA-6q48-6c7w-9gw2).
- Update Pillow to 13.0.0, including its framework minimum, to fix image-decoder,
  encoder and bundled-library vulnerabilities reported by the release scan.
- Constrain filelock to patched 4.2.1 for lock-database file overwrite and
  unlink vulnerabilities (CVE-2026-112940).
- Update Snowflake Connector to 5.1.0 because the 4.x line requires vulnerable
  filelock versions. Version 5.1.0 also updates its bundled certificate roots;
  use protobuf 6.33.6 to satisfy the connector's dependency bounds.

### Changed

- Document scoped source lookup, targeted builds and visual verification for small review styling requests.

- Poll review status every 500 ms during recent queued or active agent work,
  while retaining each surface's existing idle cadence and pausing hidden pages.

- Align the analysis workspace selection controls, annotation cards, conversation and message composer with report review, and label unsent annotations separately from submitted conversation.

- Animate the in-chat activity indicator while review work is active, with a static indicator for reduced-motion preferences.

- Review controls and conversations use consistent typography, softer theme surfaces and compact desktop controls while retaining touch targets on phones.

### Documentation

- Clarify provider-specific email verification requirements for first-time SSO
  linking, including OneLogin claim mapping and AD FS setup limitations.

### Fixed

- Reconnect after Snowflake SSO session expiry for replayable reads, retaining
  bounded retries and preventing replay of writes or unconfirmed outcomes.

- Support alert checks and required decisions with Anthropic models that reject
  forced tool choice, including Claude Sonnet 5.5. After updating, run Test
  connection in AI settings to replace any previously failed alert check.
- Enable automatic report recovery by default, retaining explicit opt-out,
  bounded attempts and checks for writes and unconfirmed outcomes.
- Preserve read-query recovery through harmless Vertica connection contexts,
  status checks and supported reporting expressions.

- Generate review feedback identities that can be passed directly to CLI activity and reply commands.

- Mark review activity unconfirmed after observation failures and keep observing
  final feedback replies at the idle cadence after a session ends, including
  across the final report rebuild and reload. Keep the ended conversation
  reachable for reading after reply notifications disappear.

- Preserve acknowledged feedback when an older workspace poll finishes, keep
  ended workspace activity scoped to its analysis, and require the original
  session or feedback identity before a reply completes review work.

- Require an explicit Build or Rebuild action before generating a selected
  source report in the review workspace.

- Keep empty datasource placeholders from blocking queries against other
  configured sources; selecting the empty source still explains how to configure it.
- Disable date presets when date bounds or preset counts are missing or malformed
  so selected dates cannot become `NaN`, and keep obsolete
  live lookup responses from replacing a newer filter selection.

### Added

- Project setup now configures a reporting timezone, reporting-day start, and
  separate daily Metrics build time. Report date helpers and Metrics lookback
  windows use the reporting day; timestamp queries can obtain its UTC bounds.
  Metrics reports can inherit the project build schedule on repository sync,
  while explicit report schedules and alert schedules remain independent.

- Add a bounded, provider-free Chromium timing harness for standalone report
  review and analysis chat, with correlated JSON samples and separate build costs.

- Show feedback pickup, factual agent activity, elapsed time and stale presence
  beside each request in report review and analysis workspace conversations.
  Agents can report bounded activity updates with `trellum review activity`
  without completing work or consuming queued follow-ups.

### Upgrade notes

- Upgrade both portal and runner images to v0.9.5. For source installations,
  reinstall dependencies with `-c constraints.txt`; standalone framework
  projects must reinstall `trellum/requirements.txt` to obtain Pillow 13.0.0
  or newer. No new database migrations are introduced by this security update.
- Snowflake installations now require Connector 5.1.0 or newer. Existing
  Trellum account, password/browser SSO, warehouse, database and schema settings
  continue to work. Certificate revocation uses best-effort CRL checks
  (`ADVISORY`) in place of OCSP fail-open; allow the certificate chain's CRL
  endpoints through outbound network policy. Linux credential caching remains
  disabled. macOS and Windows browser SSO users may need to sign in again
  because cached 4.x tokens are not reused. Custom report code using native
  Snowflake APIs should review the
  [Connector 5.x upgrade guide](https://docs.snowflake.com/en/developer-guide/python-connector/python-connector-upgrade),
  including removed `Connection.connect()`, `region` and `converter_class`
  interfaces. Validate custom integrations in a separate environment before
  upgrading; some Snowpark, Snowflake ML and SQLAlchemy packages require 4.x.

- Projects without reporting settings retain UTC/midnight date helpers and
  receive no automatic build schedule. Configure existing projects with
  `python -m trellum setup reporting`; existing Metrics reports inherit the
  daily schedule only when their manifest uses `schedule: {project: metrics}`.
- After updating, rerun **Test connection** in AI settings if an Anthropic
  alert check previously failed because forced tool choice was unsupported.

- Reports with external side effects or detached work must set
  `recovery: {replay_safe: false}` in `report.yaml`. Previously admitted runs
  retain their recorded recovery policy.

## [0.9.4] — 2026-10-25 (not published)

### Changed

- Document scoped source lookup, targeted builds and visual verification for small review styling requests.

- Poll review status every 500 ms during recent queued or active agent work,
  while retaining each surface's existing idle cadence and pausing hidden pages.

- Align the analysis workspace selection controls, annotation cards, conversation and message composer with report review, and label unsent annotations separately from submitted conversation.

- Animate the in-chat activity indicator while review work is active, with a static indicator for reduced-motion preferences.

- Review controls and conversations use consistent typography, softer theme surfaces and compact desktop controls while retaining touch targets on phones.

### Documentation

- Clarify provider-specific email verification requirements for first-time SSO
  linking, including OneLogin claim mapping and AD FS setup limitations.

### Fixed

- Support alert checks and required decisions with Anthropic models that reject
  forced tool choice, including Claude Sonnet 5.5. After updating, run Test
  connection in AI settings to replace any previously failed alert check.
- Enable automatic report recovery by default, retaining explicit opt-out,
  bounded attempts and checks for writes and unconfirmed outcomes.
- Preserve read-query recovery through harmless Vertica connection contexts,
  status checks and supported reporting expressions.

- Generate review feedback identities that can be passed directly to CLI activity and reply commands.

- Mark review activity unconfirmed after observation failures and keep observing
  final feedback replies at the idle cadence after a session ends, including
  across the final report rebuild and reload. Keep the ended conversation
  reachable for reading after reply notifications disappear.

- Preserve acknowledged feedback when an older workspace poll finishes, keep
  ended workspace activity scoped to its analysis, and require the original
  session or feedback identity before a reply completes review work.

- Require an explicit Build or Rebuild action before generating a selected
  source report in the review workspace.

- Keep empty datasource placeholders from blocking queries against other
  configured sources; selecting the empty source still explains how to configure it.
- Disable date presets when date bounds or preset counts are missing or malformed
  so selected dates cannot become `NaN`, and keep obsolete
  live lookup responses from replacing a newer filter selection.

### Added

- Project setup now configures a reporting timezone, reporting-day start, and
  separate daily Metrics build time. Report date helpers and Metrics lookback
  windows use the reporting day; timestamp queries can obtain its UTC bounds.
  Metrics reports can inherit the project build schedule on repository sync,
  while explicit report schedules and alert schedules remain independent.

- Add a bounded, provider-free Chromium timing harness for standalone report
  review and analysis chat, with correlated JSON samples and separate build costs.

- Show feedback pickup, factual agent activity, elapsed time and stale presence
  beside each request in report review and analysis workspace conversations.
  Agents can report bounded activity updates with `trellum review activity`
  without completing work or consuming queued follow-ups.

### Upgrade notes

- Projects without reporting settings retain UTC/midnight date helpers and
  receive no automatic build schedule. Configure existing projects with
  `python -m trellum setup reporting`; existing Metrics reports inherit the
  daily schedule only when their manifest uses `schedule: {project: metrics}`.
- After updating, rerun **Test connection** in AI settings if an Anthropic
  alert check previously failed because forced tool choice was unsupported.

- Reports with external side effects or detached work must set
  `recovery: {replay_safe: false}` in `report.yaml`. Previously admitted runs
  retain their recorded recovery policy.

## [0.9.3] — 2026-10-20

### Fixed

- Recognize tenant-bound Microsoft Entra ID-token email domain verification
  when linking an organization member or provisioning an allowed new account.
- Keep Test sign-in from updating stored identity claims for an already-linked
  account.

### Upgrade notes

- For Entra accounts whose email lacks `email_verified: true`, add the optional
  **ID-token** claims `email` and `xms_edov` to the app registration. Trellum
  requires Boolean `xms_edov: true` with matching tenant, issuer, subject and
  email. Trust only tenants authorized to manage the organization's identities;
  domain confirmation is not individual mailbox verification. Keep existing
  optional claims and the registered callback URI unchanged, then run a fresh
  **Test sign-in**. Application consent alone does not provide these claims.

## [0.9.2] — 2026-10-20

### Fixed

- Use the configured public URL for OpenID Connect authorization callbacks and
  token exchange, including deployments behind HTTPS proxies.

### Upgrade notes

- Check that the instance Public URL (or `PORTAL_BASE_URL` when empty) is the
  externally reachable HTTPS address. Keep the exact callback shown in SSO
  settings registered at the identity provider, including its trailing slash.

## [0.9.1] — 2026-10-20

The v0.9.0 tag was never published: its images failed the release
vulnerability scan. 0.9.1 is the first release with the 0.9.0 changes, so
when upgrading from 0.8.0, also read the 0.9.0 section of `CHANGELOG.md`,
including its upgrade notes.

### Security

- Update aiohttp to 3.14.4 (and yarl to 1.25.1) for CVE-2026-111064 and
  GHSA-2g87-pp6c-29x5: the aiohttp server had no initial request or header
  timeout, and several limits were missing or unbounded.

## [0.9.0] — 2026-10-19 (not published)

### Added

- Bounded report-stage failure evidence and durable automatic recovery for
  explicitly replay-safe reports, with recovery disposition in run history. A
  report opts in with `recovery: replay_safe: true` in `report.yaml`; see
  *Troubleshooting build failures* for what qualifies.
- Preserve successful report artifacts while replacement builds run or fail.

### Changed

- Keep query execution, diagnostics and Decimal conversion together within
  the process-wide query limit.
- Split a chunked DataSource (`chunk_by="month"` or `"week"`) into its period
  files without copying the whole frame, both while rendering and while the
  build measures chunk sizes for its details. A two-million-row report needs
  about 460 MB less peak memory and builds about 30% faster. The chunk files,
  their sizes and row order are unchanged.
- Serialize a DataSource's text columns without checking every value for a
  date or NaN when the column holds only text and empty values. A build that
  sends two million rows to the browser finishes about 15% sooner; data.json
  and chunk files are byte-for-byte unchanged.
- Start the portal's web workers and runworker without loading pandas, numpy
  and pyarrow. They load on the first request or build that uses them, so an
  idle process holds about 75 MB less (163 MB to 87 MB per process; about
  230 MB across the default two web workers and one runworker). Everything
  `trellum.data` and `trellum.rendering` export is unchanged.
- Require pandas 3.0 (images pin 3.0.6). Text built from Python strings is now
  pandas' `str` dtype instead of `object`; PivotTable still treats it as a
  dimension, and `df_to_json_records` still writes a missing text value as
  null. The Snowflake connector is installed without its `[pandas]` extra,
  which caps pandas below 3; pandas and pyarrow are required directly. Report
  code that relies on pandas 2 behaviour may need changes; see
  `trellum/docs/MIGRATIONS.md`.
- Return repeated text from `query_df` as pandas `category` columns: a text
  column whose values are at most half distinct (titles, platforms, dates as
  text) holds one small code per row instead of one string. For DB-API
  sources the codes are built while the rows are read, so the two-million-row
  Economy Firehose demo builds with a 640 MB peak in 15 s, where 0.8.0 needed
  2.1 GB and 47 s and could not build under the default 1.5 GB cap at all.
  DataSource serialization and chunk splitting use the codes directly. Output
  is unchanged, but report code that uses `.map()` then arithmetic,
  `pd.to_datetime()` then `<`/`>`, `.min()`/`.max()`, `fillna()` with a new
  value or `+` with a string on such a column must be updated:
  `python -m trellum guide upgrade` lists each fix, and a build that fails on
  one prints a hint pointing there. `query_df(..., compact_text=False)`
  returns plain text.
- Send the ordinary Broken alert for a report's first failed build, with
  bounded automatic-recovery status and a link to its build history.
- Allow 60 minutes for report builds by default, retaining explicit
  `TRELLUM_RUN_TIMEOUT` overrides and the five-second termination grace.
- Contain direct Windows report builds in a Job Object so successful runs can
  publish and stopped process trees can be confirmed before recovery.

### Fixed

- A monitor's metadata strip (`ctx.set_header(meta=...)`) updates on each
  auto-refresh, not only after a full page reload.
- The portal no longer reads an empty or half-written `_meta.json` while a
  build's attribution step rewrites it; the file is now replaced atomically.

### Upgrade notes

**Report code may need changes for pandas 3 and category text columns.** Run
`python -m trellum guide upgrade` against your reports before upgrading the
report-runner image; it lists each pattern to change (`.map()` then
arithmetic, `pd.to_datetime()` then `<`/`>`, `.min()`/`.max()`, `fillna()`
with a new value, `+` with a string). A build that fails on one prints a hint
pointing there. Pass `compact_text=False` to `query_df` to keep plain text
columns while you migrate. See `trellum/docs/MIGRATIONS.md`.

Apply the migrations `runner.0008`, `runner.0009` and `runner.0010`: a new
`RunRecovery` table and nullable `Run` columns. `runner.0009` builds two
indexes concurrently, outside a transaction, so queue writes continue while
it runs. Update the portal, the coordinator, every worker and the matched
report-runner image to v0.9.0 together.

Builds now get 60 minutes by default instead of 30. An explicit
`TRELLUM_RUN_TIMEOUT` keeps its value.

Automatic recovery is off until a report sets `recovery: replay_safe: true`.

Rebuild reports with a metadata strip to pick up the auto-refresh fix.


## [0.8.0] — 2026-10-17

### Added

- Add **Test sign-in** to the organization's single sign-on settings. An org
  admin can run a real OpenID Connect round trip, or check a directory login,
  and see what would happen -- identity provider reached, email claim, whether
  the domain routes, whether the email is verified, whether the person would be
  signed in, created or refused, and which permission groups would be granted
  or removed -- without anyone being logged in, linked, created or synced, and
  without leaving the admin's own session. The last result, who ran it and when
  are kept on the page and audited as `sso.test_signin`. Turning on **Enforce
  SSO** or turning off password login before a successful test now shows a
  non-blocking warning.
- Send invitations by email from the invitations page, with **Send invitation
  by email** (disabled while mail is not configured), explicit delivery
  feedback instead of silent failure, and **Resend email** for pending
  invitations (once a minute per invitation), audited as `member.invite_resend`.
- Add a **Manage studio access** page for each organization member. An
  organization home with more than 200 studios pages its studio list.
- Show "Loading <page>…" with **Cancel loading** (or Esc) while the console
  opens a page. After 15 seconds it says the page is still loading and keeps
  waiting; only Cancel or Esc stops it.
- Add an **Operator console** entry to the shell sidebar for operators.
- Add `EMAIL_TIMEOUT` (default 10 seconds, must be positive) to bound every SMTP
  connect and read, including SMTP configured in instance settings.
- Add the audit actions `registry.refresh_requested`,
  `registry.refresh_finished`, `member.invite_resend` and `run.auto_enqueue`.
- `scripts/demo.sh --dev-login` prints one-click admin, member and viewer
  login links for local review, and seeds fixtures as the invoking user on
  Linux. It runs development settings with unauthenticated login links: use
  it only on a machine nobody else can reach.

### Changed

- Sign in in two steps. The login page asks for the email first and sends
  single sign-on users straight to their identity provider; everyone else
  continues to a password page (**Directory password** for directory logins)
  at `/login/password` that shows the email read-only with a **Use a
  different email** link. Where single sign-on is configured, **Sign in with
  a password instead** skips the redirect. SSO enforcement is re-checked on
  the password step, and a POST to `/login` that already carries an email and
  password still signs in in one request.
- Show a clearer page when single sign-on fails after the identity provider
  answers. "We couldn't sign you in" gives a plain-language cause for each
  refusal (and for cancelled, expired or provider-reported errors), a Try again
  button, and a short reference. The reference is recorded on the
  `auth.sso_denied` audit row, so an administrator can search for it in the
  audit log.
- Make single sign-on routing failures visible. The SSO settings page warns
  about listed email domains that are not yet verified (and when no domain
  routes at all), and refuses to turn off password login while no domain
  routes. The portal logs a warning when a listed domain is unverified.
- Search now lives in the page it searches. The top bar no longer carries a
  "Search reports" box on every page, and the phone search button is gone.
  Reports, Analyses and Operations have their own search field in the folder
  bar before Sort (the first row on phones), with an "N of M" count and a
  "Clear search" button when nothing matches. A new search icon in the top
  bar, with a Ctrl+K badge, opens "Jump to a report": your studio's reports
  and analyses, filtered as you type, with the arrow keys, Enter to open and
  Esc to close. Ctrl+K focuses the page's own search field where there is one
  and opens the jump list everywhere else. Metrics, Report Analytics and
  category filters now read "Search ...".
- Keep a summary of each report's build, runtime, experiments and metric
  usage in the database, refreshed in the background by the workers. An
  unchanged report is confirmed from a file stamp (or the object ETag on
  remote storage) instead of re-reading its sources. The catalog,
  `/api/registry`, Operations, Experiments and Metrics read these summaries and
  the build history instead of each report's files, so page and API requests
  no longer read object storage.
- The Reports and Analyses catalog loads in slices of 50 reports with the same
  category tabs, instant search, sorting, cards and list; beyond 500 reports it
  offers "Show more" and searches on the server. Cards show every tag and the
  full description, and the catalog and Operations search the same fields:
  name, description, tags, category, studio and slug.
- `/api/registry` returns the same report row for the paged and unpaged call,
  Operations and `api/system/status`, built from the report summaries and
  build history. Without `?page=` it still returns the whole registry, now of
  both kinds unless `kind` is given; `has_output` is `null` until a worker has
  observed the report.
- Operations reads up to 500 reports at once and asks larger studios to search
  to narrow the list, and offers **Download** only when a stored file exists.
  **Reload Registry** runs on a worker: the page shows Scheduled and then the
  result. If no worker has taken it after a minute, the page says it is still
  waiting for a worker and the button works again; a worker that starts
  within 10 minutes still runs it, and after that it ends with a clear
  message.
  `POST api/system/registry/refresh` answers `202` with an `operation_id` and
  `status_url` instead of the report count.
- Experiments and Report Analytics keep every row on one page with instant
  filtering and sorting; a studio with more than 200 experiments or reports
  pages them and searches on the server.
- Pickers keep instant search for up to 500 choices; longer lists search on
  the server as you type, with a "keep typing" hint. Delivery, metric and
  alert pickers apply as soon as you choose.
- List search boxes (members, groups, studios, invitations, data sources,
  member studio access) and the Server logs filters apply by themselves:
  selects at once, typing after a short pause. The Search and Apply filters
  buttons are gone.
- Data sources list 50 per page in the portal. `GET api/datasources` still
  returns every source; pass `?page=` or `?limit=` (up to 200) for one page
  with `total`, `page` and `has_next`. Invalid values return `400`, and a
  page past the end is empty.
- Run data-source connection tests in a separate process that can be stopped,
  at most 2 at a time per source and 4 per studio or organization in each web
  process; a refused test says "Another connection test for this source is
  still running." After a passing saved check, a worker queues the reports it
  unblocked, and the queueing survives a restart.
- System health and an organization's uploaded-file usage are measured by the
  coordinator while the page is open -- about every minute, every five for
  uploads -- in a separate process with a time limit. The page shows "Checked
  2 minutes ago" and has no refresh buttons; without a usable coordinator it
  measures in the request as before. An organization with no uploaded files
  shows 0 MB.
- The Metrics page fills in usage and charts by itself from the report
  summaries; while reports are still being indexed, usage reads "measuring
  usage…" rather than unused. Each metric lists every report that uses it, up
  to 500, with a searchable list beyond that.
- Build the generated Metrics report's comparison workspace as pages of 25
  monitored metrics, with search across all metrics, page links and deep links
  to the right page; metric definitions are listed once. After upgrading, the
  coordinator rebuilds the Metrics report once by itself.
- Report pages load the PNG and PDF export libraries on first export instead
  of on every page, and say so if they cannot load; the Inter font ships as
  WOFF2.
- Serve report widget scripts and vendored assets without a session or
  database work, cached for five minutes. They set no cookie, no longer send
  `Vary: Cookie`, and no longer count as session activity; idle and revoked
  sessions are still enforced on the next request.
- Cache the AI assistant's availability for 30 seconds per process. Saving the
  assistant configuration clears the cache on that process; others follow
  within 30 seconds.
- The annotations calendar reads a large `events.yaml` several times faster.
- Phone layout of console-hosted reports: the report header is one compact row
  (freshness left, labelled Options and Monitor right), annotation chips scroll
  on one row, and the shell header buttons share one neutral bordered style.
- Document required portal performance patterns in
  `docs/performance-patterns.md` with a new-feature checklist, and track a
  tool-neutral `AGENTS.md` agent guide.

### Fixed

- Run the nightly retention cleanup and the daily release check. Since at
  least v0.4.6 the coordinator removed both jobs right after it started, so
  cleanup never ran and `manage.py doctor` failed its retention check.
- The console top bar no longer jumps while a page loads. The AI assistant has
  one slot, in the same place on every page, and its space is reserved from
  the first paint, so the health warning and Docs link stop shifting when the
  assistant finishes loading. The assistant button, its unavailable entry and
  the organization picker now share one look.
- Opening the live log of a build that has just been requested shows an empty
  "waiting" state instead of a 404.
- Ending an impersonation that is no longer active returns 404 instead of a
  server error.
- Use white text in the Classic Dark report header.
- A report left open in a background tab refreshes as soon as it is shown
  again when an update is due, instead of waiting for its next interval, and
  its "Updated … ago" label follows the new data. A hidden tab no longer runs
  the refresh timer, and a resumed tab no longer reloads twice.

### Security

- The report catalog and `/api/registry` list only reports the viewer can
  open. While selected-report access is not enabled
  (`TRELLUM_REPORT_SCOPED_ACCESS_READY`), earlier releases listed private and
  selected-scope reports, with their names and metadata, to viewers who could
  not open them.
- Throttle password reset: one mail per address every two minutes and ten
  requests per client address every 15 minutes
  (`PASSWORD_RESET_EMAIL_COOLDOWN_SECONDS`, `PASSWORD_RESET_IP_MAX_REQUESTS`,
  `PASSWORD_RESET_IP_WINDOW_SECONDS`). The page is always the neutral "if an
  account exists" page, and the mail is sent outside the request, so neither
  a delivery failure nor the response time reveals whether an account exists.

### Upgrade notes

**Before upgrading, run retention cleanup once.** Earlier releases never ran
the scheduled cleanup, so `manage.py doctor` reports `[FAIL] retention:
cleanup has never run` and `scripts/upgrade.sh` stops at its preflight. On the
running instance, preview with `docker compose exec web python manage.py
cleanup --dry-run`, then run `docker compose exec web python manage.py cleanup`.
This first run deletes everything past its retention window that accumulated
since installation; review the dry-run counts and the `RETENTION_*` settings
first. From this release the coordinator runs cleanup nightly. `doctor` must
pass as a whole: an install whose backup service has not completed a run yet
also fails its backups check, and `scripts/upgrade.sh` stops on that too.

Apply the additive migrations `datasources.0007`, `orgs.0025`, `reports.0027`
and `runner.0007`: new tables and nullable columns only. Update the portal,
the coordinator, every worker and the matched report-runner image to v0.8.0
together. Older workers do not run **Reload Registry** (after a minute the
page says it is still waiting for a worker; after 10 minutes the action ends
with a message), do not queue reports unblocked by a data-source check, do not
build report summaries and do not build the paged Metrics workspace. Existing
sessions stay signed in.

Report summaries fill in the background after the upgrade: a few seconds for a
dozen reports, longer for studios with large report output. Until then the
catalog shows each report's latest finished build.
`manage.py reconcile_source_summaries` runs one batch by hand.

When the upgraded coordinator first starts, it queues one rebuild of each
studio's generated Metrics report that is enabled, present and not
idle-paused; sparklines and charts return when that build finishes. This
happens once per installation and is not retried. If the runner image is
still on an earlier release, or the build fails, run the Metrics report from
Operations once the image is updated; a paused Metrics report is rebuilt
when it is resumed.

Rebuild other reports to pick up lazy-loaded export libraries, WOFF2 fonts,
the Classic Dark header and the background-tab refresh fix.

Scripts calling `POST api/system/registry/refresh` must accept `202` and poll
`status_url`. `GET api/datasources` rejects invalid `page` or `limit` values
with `400`. `EMAIL_TIMEOUT` must be a positive number of seconds; the portal
refuses to start otherwise. Edge caches that allow-list vendored assets must
also allow `/_vendor/fonts/*.woff2`.

## [0.7.0] — 2026-10-15

### Added

- Pause the scheduled refresh of reports nobody has viewed for an
  organization-configurable number of days, set under **Org settings →
  Auto-refresh** (60 by default, up to 3650; `0` never pauses and resumes
  paused reports). Portal and share-link views count as activity; reports
  with an enabled email delivery or schedule-triggered alert are exempt.
  Paused reports show an **Auto-refresh paused** badge in card and list views
  and restart through **Resume** in Operations, which also queues a rebuild.
  Pauses and resumes are audited.

### Changed

- Show the analysis and its source reports on separate full-width **Analysis**
  and **Reports** workspace pages, with the shared queue in an overlay drawer
  and **Report only** and **Analysis only** views without workspace controls.
  Switching pages or source reports keeps filters, selection drafts and scroll
  positions.
- Add focused local and parallel portal test commands, CI timing reports,
  and a portal check that also reports for documentation-only changes.

### Fixed

- Build analyses in the Docker report sandbox, where staging beside the
  writable output mount failed on its read-only parent. A failed build keeps
  the previous artifacts; a successful rebuild removes obsolete ones.
- Use the report theme font for chart labels, matching report headers and
  metadata, including after theme changes and font loading.
- Reject live-query rate limits too large to store instead of failing with a
  server error.
- Make `scripts/demo.sh`, `scripts/upgrade.sh`, `scripts/rollback.sh` and
  `scripts/check-docker.sh` executable, so the documented `./scripts/demo.sh`
  and `scripts/upgrade.sh` commands run on macOS and Linux.

### Upgrade notes

Apply the additive `reports.0026_report_idle_refresh` migration before starting
the new portal. Update the portal, every worker and the matched report-runner
image to v0.7.0 together; older workers do not pause idle reports, and analysis
builds need the new runner image. The migration starts every existing report's
idle clock at upgrade time, so no report is paused until the organization's
threshold (60 days by default) has passed after the upgrade. Organizations that
want every schedule to keep running regardless of views should set
**Auto-refresh** to `0`. Rebuild reports to apply the chart label font.

## [0.6.0] — 2026-10-13

### Added

- Add local analysis sessions that build and preview Git-authored articles or
  presentations, with a private capture inbox and review-poll delivery for
  selected report evidence. A shared workspace includes a report picker and one
  queue; source selections add frozen evidence, while analysis selections request edits.
- Add versioned presentation slides with four layouts, stable annotation
  targets, a readable no-JavaScript view, and a slide player with keyboard,
  mobile, deep-link and fullscreen controls.
- Add a release-only Compose overlay that pins matched portal and runner images
  to one required version and removes source image build definitions.
- Offer organization Assistant access through an accessible-studio picker, with named conversation scope and visible availability reasons and retry.
- Add permission-scoped assistant alert discovery with stable identities and
  settings revision tokens that reject stale approved or MCP updates.
- Compare two studio metrics with shared dates, independent chart splits,
  mobile stacking and URL history. Show chart availability, units, definition
  grain and build freshness without displaying snapshot KPI totals.
- Add in-place alert draft tests with isolated preview results billed to the
  requesting developer.
- Add shared delivery management for organization admins and instance
  superusers, with owner repair, scoped pause, future schedule defaults and
  transport outcome reporting.
- Add alert condition results, interpreted evidence windows, repeat/episode
  notification policies and audited reconciliation of uncertain deliveries.
- Add dedicated data source editors with draft credential testing, separate
  saved and draft results, and protection against obsolete test responses.
- Add a Capture for analysis icon, image preview and persistent instructions
  for importing frozen evidence into an analysis.

### Security

- Bound local capture submissions by loopback, Host, Origin, session token,
  image validation and request size; keep pending evidence outside the Git
  repository and generated output.

### Changed

- Refresh the website product tour and report-review screenshots at 2× resolution.
- Remove the incomplete offline bundle generator and clarify that offline
  installation and upgrade bundles are not currently provided.

- Preserve cents in shared currency formatting below the compact-total boundary.
- Reserve search shortcut space beside the input, show the platform shortcut, and remove duplicate placeholder hints.
- Evaluate alert conditions during cooldown, keeping condition truth separate
  from notification suppression; deduplicate build and schedule triggers.
- Separate System Health diagnostics from Instance Settings. Keep detailed
  workers and build execution in Fleet, preserve legacy settings submissions,
  and save instance, security and email connection edits in place.
- Group instance settings into independently saved Identity, Networking, Email
  and Limits sections while keeping security and email delivery actions separate.

### Fixed

- Exclude report-accepted inactive filters from the live health badge while
  keeping their status and rationale in its filter detail panel.
- Keep Operations polling confined to summary statistics, preserving expanded
  history memory values. Calculate average and percentile durations from
  successful runs while retaining failed-run counts, memory and latest details.
- Recompute bound last-value metric KPIs from the final retained date under
  date and dimension filters, including restored filter state.
- Fetch the report registry without the browser cache so catalog changes appear
  after Back navigation.
- Preserve scheduled delivery settings when their creator is deleted, and skip
  ownerless schedules during delivery.
- Keep metric detail controls visible with one modal scroll area, and preserve
  the selected metric, date range and chart breakdown when opening its page.
  Keep a separate Metrics overview link. Rebuild reports to include automatic
  chart breakdowns in saved URLs.
- Isolate alert tests from live notification history and all email paths.
  Record transport acceptance, partial delivery and failures explicitly; start
  cooldown only when at least one recipient is accepted for delivery.

### Upgrade notes

Apply the additive alert and delivery migrations: `alerts.0003`/`0004`,
`core.0015`, `orgs.0024` and `reports.0024`/`0025`. Update the portal and all
workers together; older workers do not enforce delivery pause or alert claims.
Existing cooldown timestamps are preserved. Alert rules default to repeating
while their condition remains met after cooldown, replacing the previous LLM
novelty suppression; evaluations now run and consume budget during cooldown.
Existing alert runs retain unknown legacy outcomes and are excluded from new
live notification history. Transport acceptance does not confirm inbox receipt.
Rebuild reports with the matched framework to include the capture preview and
guidance; the portal supplies the updated capture menu icon.

## [0.5.0] — 2026-10-10

### Added

- Add native AI provider connections for Anthropic, OpenAI, LiteLLM, OpenRouter,
  DeepSeek, Azure OpenAI, Amazon Bedrock, Vertex AI and custom compatible
  endpoints. Organization AI settings support model discovery, encrypted
  credentials, gateway-managed authentication and operator-authorized cloud
  workload identities for assistant chats and alert evaluations.
- Add a persistent report status strip with the report build time and optional
  labeled metadata such as the last event time. Authors can set metadata with
  `ctx.set_header(meta=...)`; the strip remains visible in Monitor view, and
  report titles use a compact 12px size.

### Changed

- Save AI settings in place and bind connection tests and capability checks to
  the saved configuration revision. Cloud providers use native streaming and
  authentication flows with bounded requests and shared tool handling.

### Fixed

- Preserve v0.4.6 compatibility while the new AI configuration schema is
  installed by adding a follow-up compatibility migration for existing portal
  releases.
- Stop incomplete AI turns when inference or tool continuation is interrupted,
  and avoid nested credential retries in cloud identity requests. Close Azure
  identity transports with their OpenAI client.

### Security

- Require explicit operator authorization before organizations can use cloud
  workload identities and keep private provider continuation data out of
  session exports.

### Upgrade notes

Apply the additive `orgs.0022_orgassistantconfig_auth_mode_and_more` migration
and `orgs.0023_assistant_config_previous_release_compat` before starting the
new portal. The follow-up migration keeps inserts from the previous portal
release compatible during an application rollback. Existing keyless gateways
with a configured base URL are migrated to gateway-managed authentication.
Review saved AI settings after upgrading.

Workload identity is disabled by default. To enable it, configure
`ASSISTANT_WORKLOAD_IDENTITY_ORGS` on web and alert-evaluating worker processes
with provider-to-organization-ID lists, configure the corresponding cloud
identity on the host, then restart those processes. Deploy the matched portal,
worker and report-runner images. Rebuild reports to include the persistent
status strip and metadata in their generated output. No database change is
needed for the report metadata feature.

## [0.4.6] — 2026-10-09

### Added

- Add a 56px mobile report toolbar with native Options and scope pickers. Move
  theme selection into Options and show a Monitor link that preserves filters
  and fragments without exposing internal frame parameters.

### Changed

- Open top-level authenticated report apps installed on Android or iOS in
  Monitor by default when their launch URL does not specify a display mode.
  Explicit modes and browser and hosted navigation keep their existing behavior.

### Fixed

- Keep report drawers focused and correctly layered when opening or closing
  native mobile pickers.

### Upgrade notes

No database migrations are required from v0.4.5. Update the portal and worker
images and the matched report-runner image to v0.4.6, then restart the services.
The shared menu bundle updates previously built portal reports without a
rebuild. Reload installed apps to receive the updated runtime.

## [0.4.5] — 2026-10-09

### Added

- Add the per-data-source `new_connection_per_query` opt-in. It opens a fresh
  session for each uncached framework query and cleans it up when the query
  finishes; existing connection reuse remains the default. Eligible remote
  disconnects receive bounded retries. This mode supports independent queries
  through framework helpers and does not support shared temporary tables,
  transactions or direct driver session access. Configure it in the repository
  data-source definition, the portal's data-source setting, or the matching
  `<CREDENTIAL_PREFIX>_NEW_CONNECTION_PER_QUERY` environment variable.

### Upgrade notes

Update the portal and worker images and every configured report-runner image to
v0.4.5, then restart those processes so newly started runs use the new code.
After the upgrade, enable `new_connection_per_query` for the data source that
needs it. The option is off by default, and no database migration is required.

## [0.4.4] — 2026-10-09

### Changed

- Allow models without listed prices when both budgets are blank. Enforcing
  either budget for an unlisted model requires input and output prices;
  unpriced usage remains without a cost estimate rather than being counted as
  zero.
- Name the shared organization configuration **AI settings** for report chats
  and alert evaluations. Show saved availability and pricing state on the page
  and update it after an in-place save; connection tests continue to report
  readiness from the saved configuration.

### Upgrade notes

Apply the additive `alerts.0002_alert_run_nullable_cost` and
`orgs.0021_assistant_model_pricing_help_text` migrations. Update the configured
portal/worker and report-runner images to v0.4.4, then restart web and worker
processes so they run the upgraded code.

## [0.4.3] — 2026-10-09

### Fixed

- Retry recognized remote database disconnects during report queries using a
  fresh connection and, when configured, a fresh SSH tunnel. Recovery is bounded,
  logs each retry and keeps completed query results; failed or partial results
  are never cached. Permanent errors and manually managed session state are not
  automatically replayed.

### Upgrade notes

Update the portal/worker image and the configured runner image to v0.4.3,
then restart the worker processes so newly started builds use the new runner.
Builds already running
continue with the runner image they started with. Rerun reports whose previous
builds failed because of a remote database disconnect. This release does not
include a customer database fix.

## [0.4.2] — 2026-10-09

### Added

- Operator Server logs page with retained application events, live filtering,
  tracebacks, linked build output and bounded export. Worker startup, build
  completion, stop signals and orphan cleanup include diagnostic context.

### Fixed

- Keep active report containers running when Docker status inspection temporarily
  fails; log the monitoring outage and recovery without inventing an exit code.
- Filter Operations by aggregate failures and individual build outcomes, keeping
  labels and counts current as builds move between states.
- Clear the previous failure title, color and log when retrying a report, and
  keep queued or running attempts separate from completed run history.
- Include runner memory and termination evidence in completed run logs, and
  distinguish observed memory peaks from configured allocations and caps.
- Keep local live queries available while review mode is active.
- Refresh repository completion and uploaded-file status without reloading the
  page or discarding other edits.
- Render the report catalog without waiting for favorites or subscriptions,
  reject outdated Operations responses, and restore history scroll after
  delayed catalog content is ready.
- Keep live-query parameter values literal, restrict portal DuckDB file access,
  and render ordinary table, pivot and dropdown values as text.
- Enforce API credential scope, MFA enrollment and single-use codes, verified
  SSO identity linking, and safe login redirects.
- Store personal studio themes separately from access grants, and revoke public
  report access when an organization is suspended.
- Confine datasource paths and repository staging to their owning storage,
  validate existing runner networks, and keep live-query manifests private
  across local serving, object storage and the supplied edge worker.
- Update authentication and datasource dependencies with publisher fixes.

### Changed

- Rename the report-history Server Log drawer to Build activity to distinguish
  it from the application logs.
- Save ordinary organization and studio settings in place, with shared progress,
  validation and error feedback that preserves scroll, focus and newer drafts.
- Confirm data-source settings before testing the connection, and bind test
  results to the saved configuration so obsolete checks cannot overwrite it.
- Document the shared form, refresh and navigation contract for contributors.

### Upgrade notes

Apply the additive `studios.0013_studio_preference` and
`core.0014_server_log_event` migrations. Existing access grants are preserved
and should be reviewed against approved access. Rebuild generated reports to
apply the framework and runner fixes. Deploy the updated edge worker with the
portal; custom gateways, legacy manifest objects and cached responses need the
steps in the [storage guide](docs/customer/install/storage.md#private-live-query-manifests).

After migrations complete, restart every web, worker and coordinator process so
application log capture begins. Capture starts after upgrade and does not
backfill historical logs. Trellum does not ingest host, kernel or Docker daemon
logs. Log capture and retention settings remain operator-controlled through
`SERVER_LOG_CAPTURE_ENABLED`, `SERVER_LOG_RETENTION_DAYS`,
`SERVER_LOG_MAX_ROWS` and optional `SERVER_LOG_SERVICE` settings.

## [0.4.1] — 2026-10-09

**Incomplete release:** The portal image was published, but image signing and
release publication did not complete. This release is unsigned and is not
recommended for installation. Use v0.4.2 instead.

### Added

- Operator Server logs page with retained application events, live filtering,
  tracebacks, linked build output and bounded export. Worker startup, build
  completion, stop signals and orphan cleanup include diagnostic context.

### Fixed

- Keep active report containers running when Docker status inspection temporarily
  fails; log the monitoring outage and recovery without inventing an exit code.
- Filter Operations by aggregate failures and individual build outcomes, keeping
  labels and counts current as builds move between states.
- Clear the previous failure title, color and log when retrying a report, and
  keep queued or running attempts separate from completed run history.
- Include runner memory and termination evidence in completed run logs, and
  distinguish observed memory peaks from configured allocations and caps.
- Keep local live queries available while review mode is active.
- Refresh repository completion and uploaded-file status without reloading the
  page or discarding other edits.
- Render the report catalog without waiting for favorites or subscriptions,
  reject outdated Operations responses, and restore history scroll after
  delayed catalog content is ready.
- Keep live-query parameter values literal, restrict portal DuckDB file access,
  and render ordinary table, pivot and dropdown values as text.
- Enforce API credential scope, MFA enrollment and single-use codes, verified
  SSO identity linking, and safe login redirects.
- Store personal studio themes separately from access grants, and revoke public
  report access when an organization is suspended.
- Confine datasource paths and repository staging to their owning storage,
  validate existing runner networks, and keep live-query manifests private
  across local serving, object storage and the supplied edge worker.
- Update authentication and datasource dependencies with publisher fixes.

### Changed

- Rename the report-history Server Log drawer to Build activity to distinguish
  it from the application logs.
- Save ordinary organization and studio settings in place, with shared progress,
  validation and error feedback that preserves scroll, focus and newer drafts.
- Confirm data-source settings before testing the connection, and bind test
  results to the saved configuration so obsolete checks cannot overwrite it.
- Document the shared form, refresh and navigation contract for contributors.

### Upgrade notes

Apply the additive `studios.0013_studio_preference` and
`core.0014_server_log_event` migrations. Existing access grants are preserved
and should be reviewed against approved access. Rebuild generated reports to
apply the framework and runner fixes. Deploy the updated edge worker with the
portal; custom gateways, legacy manifest objects and cached responses need the
steps in the [storage guide](docs/customer/install/storage.md#private-live-query-manifests).

After migrations complete, restart every web, worker and coordinator process so
application log capture begins. Capture starts after upgrade and does not
backfill historical logs. Trellum does not ingest host, kernel or Docker daemon
logs. Log capture and retention settings remain operator-controlled through
`SERVER_LOG_CAPTURE_ENABLED`, `SERVER_LOG_RETENTION_DAYS`,
`SERVER_LOG_MAX_ROWS` and optional `SERVER_LOG_SERVICE` settings.

## [0.4.0] — 2026-10-08

### Added

- Configure separate default audiences for new reports and analyses. A
  repository manifest can set `initial_audience` to `studio` or `private` for
  the first import; later imports preserve the item's audience.
- Save, test and select named outbound email API connections alongside SMTP.
  Built-in choices cover SendGrid, Amazon SES, Mailgun, Postmark, Brevo,
  Resend, Mailjet, MailerSend and Mailtrap Email Sending. Custom HTTPS supports
  a bounded JSON mapping editor with synthetic previews and revision-bound
  simple/report tests.

### Fixed

- Prevent runner concurrency races during report builds and data-source
  materialization, and refresh repository sync status after queued work.
- Fix the Pages export test fixture for the checkout analysis.

### Changed

- Raise the default report build timeout from 10 to 30 minutes. Explicit
  `TRELLUM_RUN_TIMEOUT` settings continue to take precedence.
- Set SSO domain verification off in supplied new-install and demo
  configuration. Existing environment files retain their configured behavior.

### Documentation

- Start website onboarding with a copyable prompt for an AI coding agent.
  Explain reports from spreadsheets, files, APIs, databases and extracted
  document data, and show browser review in the Trellum Dark theme.

### Upgrade notes

The portal upgrade applies additive migrations for email API connections,
report audiences, and studio audience defaults. Existing reports and analyses
start in the Studio audience, preserving existing access; the new defaults
apply to items discovered later.

Deploy this release to every web and worker process before enabling Private
items. Keep `TRELLUM_REPORT_SCOPED_ACCESS_READY=false` until the rollout is
complete. In `edge-signed` mode, also wait at least
`TRELLUM_CDN_COOKIE_TTL_SECONDS` after removing the last old process before
setting readiness to `true`, so legacy studio-wide grant cookies expire.
Follow the [report-content security guide](https://trellum.dev/docs/latest/operations/securing-report-content/)
for rollout and rollback restrictions.

Existing `.env` and demo environment files keep their SSO domain-verification
setting; if it is absent, verification remains enabled.

## [0.3.0] — 2026-10-08

### Added

- Publish Git-authored analysis articles with Markdown, contents navigation,
  captured evidence, author metadata, and report permissions and sharing.
- Capture chart and section views with filter and source context, then import
  them into an analysis using the framework CLI. Captures remain fixed when
  the source report changes.
- Include a complete Northwind checkout analysis in the packaged demo, portal
  demo, and public gallery, with fixed evidence and reproducibility notes.

### Fixed

- Allow Docker Engine 25 for report sandboxes with bind-backed data storage,
  while retaining the Engine 26 requirement for named-volume subpath mounts.
  Add a Compose override, an installation compatibility check, and storage
  migration instructions. Unknown Docker API versions now stop worker startup.

- Make selected report toggles, tabs, date presets, and dropdown items follow
  the active theme, with readable text across all built-in palettes.
- Align the report table's sort label, dropdown, and direction control.
- Make System health reachable from the operator sidebar and show a live
  header warning when worker or other quick health checks need attention.
- Align inline settings dropdowns and action buttons, reserve space for select
  arrows, and let crowded rows wrap controls without squeezing action labels.
- Keep account recovery codes within narrow phone layouts.
- Align audit-log date filters with their actions and keep table action menus
  inside the viewport, including their inline role controls.
- Give documentation more reading space, preserve sidebar scroll position,
  and prevent active links and long table content from shifting the layout.
- Keep narrow funnel-stage labels clear of the chart's axis labels.

### Changed

- Align documentation and feature checks with the current open-source platform.
- Add an interactive portal walkthrough with fourteen feature screenshots.

### Documentation

- Add a clearer chooser for single-server deployment, build scaling, distributed
  runners, and shared storage.
- Explain how to request changes from a report through the local browser review
  loop, and distinguish source editing from the portal's Q&A assistant.
- Clarify multi-host deployment requirements: shared PostgreSQL and a shared
  data directory for web, coordinator, and runner services, even with object storage.
- Document existing studio runner pools and distinguish memory admission
  budgets from Docker and unsandboxed process limits.
- Align feature, installation, backup, and workflow guides with the current
  implementation, and check canonical documentation routes and anchors before
  release.
- Explain documentation release snapshots and contributor test prerequisites.
- Remove unnecessary version callouts, share exact release pins within
  installation and image-verification examples, and check those pins in CI.

### Upgrade notes

The standard portal upgrade applies the additive `reports.0022_report_kind`
migration. Existing entries remain reports; analyses use the same access and
sharing controls, with their own audience. Captured evidence is republished to
that audience independently of access to the source report.

Upgrade the framework used by report builders and rebuild existing reports to
apply the corrected theme colors. Analysis articles and their evidence stay
fixed until their Git sources are changed and rebuilt.

The default named-volume sandbox still requires Docker Engine 26 or newer.
Engine 25 installations can use the documented bind-backed storage setup;
existing installations do not need to change storage mode.

## [0.2.2] — 2026-10-06

### Fixed

- Preserve sidebar scroll position across console navigation and mark Data
  retention as the active page.
- Correct documentation that referenced the previous console navigation.

### Changed

- Align the website and documentation with the portal's neutral light/dark
  surfaces and teal actions.
- Add a real portal slideshow and a three-minute captioned
  [product tour](https://trellum.dev/tour/) with a readable transcript.
- Refresh README and package imagery with Trellum Dark, explain the coding-agent
  and Git workflow, and distinguish report demos from the self-hosted portal.

No database migration or report rebuild is required by this patch.

## [0.2.1] — 2026-10-06

### Fixed

- Publish the 0.2.0 improvements under a fresh package version because PyPI
  cannot reuse a filename from a deleted release. No runtime behavior changed.
- Update installation and signature-verification examples to v0.2.1.

## [0.2.0] — 2026-10-06

### Fixed

- Keep the landing-page preview at a stable height while switching between
  report cards and the report view.
- Keep ordinal slider endpoint labels inside their filter control so they do
  not overlap neighboring filters.
- Replace placeholder installation commands and outdated image-content claims
  with instructions for the published portal and runner images.
- Load the demo configuration when removing its Docker stack from a new
  terminal, and report teardown failures accurately.

### Changed

- Lead the README with Store Health and bring charts earlier in the Store
  Health and Player Overview demos.
- Add a first-user guide for the Python package and local Docker demo, and a
  feature index linking to the framework and portal documentation.
- Document the portal's Metrics catalog and Report Analytics.
- Correct demo descriptions to work with both small and full synthetic data.

### Upgrade notes

- Rebuild existing reports to receive the slider layout fix. No database or
  report-authoring contract changed.
- Existing copied demo projects retain their files. Copy the revised examples
  into a new directory to compare layouts before replacing your own edits.

## [0.1.1] — 2026-10-06

### Changed

- Corrected the standalone PyPI package description and documentation links,
  and clarified named `pip install trellum` instructions in the README, site,
  and agent guidance.
- Clarified standalone onboarding and restored the original illustrated
  personal blog.
- No runtime behavior changed.

## [0.1.0] — 2026-10-06

Trellum brings its reporting framework, self-hosted platform, documentation,
and demos together in one AGPL-licensed project.

### Added

- A self-hosted control plane for organizations, studios, Git-backed report
  publishing, scheduled builds, data-source management, sharing, alerts,
  annotations, experiments, and operational health.
- A standalone Python framework that builds themed, interactive reports as
  portable HTML and JSON, with filters, governed metrics, validation, live-query
  support, and source-linked runtime metadata.
- Isolated report execution with a dedicated non-root runner image, read-only
  containers, bounded resources, and network egress denied by default.
- Versioned customer documentation, a synthetic ten-report demo gallery, and a
  single Pages site at `https://trellum.dev/`.
- Signed portal and runner images, software bills of materials, a standalone
  wheel, verified backup and restore tooling, audit logs, and retention controls.

### Licensing

- Owned Trellum code is released under AGPL-3.0-only. Third-party and
  contributor notices retain their own terms.

[Unreleased]: https://github.com/trellumhq/trellum/compare/v0.14.0...HEAD
[0.14.0]: https://github.com/trellumhq/trellum/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/trellumhq/trellum/compare/v0.12.0...v0.13.0
[0.10.0]: https://github.com/trellumhq/trellum/compare/v0.9.5...v0.10.0
[0.9.5]: https://github.com/trellumhq/trellum/compare/v0.9.3...v0.9.5
[0.9.4]: https://github.com/trellumhq/trellum/compare/v0.9.3...v0.9.4
[0.9.1]: https://github.com/trellumhq/trellum/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/trellumhq/trellum/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/trellumhq/trellum/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/trellumhq/trellum/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/trellumhq/trellum/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/trellumhq/trellum/releases/tag/v0.5.0
[0.4.3]: https://github.com/trellumhq/trellum/releases/tag/v0.4.3
[0.4.2]: https://github.com/trellumhq/trellum/releases/tag/v0.4.2
[0.4.1]: https://github.com/trellumhq/trellum/releases/tag/v0.4.1
[0.3.0]: https://github.com/trellumhq/trellum/releases/tag/v0.3.0
[0.2.2]: https://github.com/trellumhq/trellum/releases/tag/v0.2.2
[0.2.1]: https://github.com/trellumhq/trellum/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/trellumhq/trellum/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/trellumhq/trellum/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/trellumhq/trellum/releases/tag/v0.1.0
