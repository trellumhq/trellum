<p align="center">
  <img src="website/static/trellum-lattice.svg" width="72" height="72" alt="Trellum">
</p>

<h1 align="center">Trellum</h1>

<p align="center">
  Build interactive reports, explain findings, and present decisions.<br>
  Build with your coding agent or the self-hosted AI workspace, refine in the browser, review every definition in Git, and share with your team.
</p>

<p align="center">
  <a href="https://trellum.dev/">Website</a> ·
  <a href="https://trellum.dev/demo/">Reports &amp; analyses</a> ·
  <a href="https://trellum.dev/docs/latest/">Documentation</a> ·
  <a href="https://github.com/trellumhq/trellum">Source</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="LICENSE">AGPL-3.0-only</a>
</p>

<p align="center">
  <a href="https://github.com/trellumhq/trellum/actions/workflows/framework.yml"><img src="https://github.com/trellumhq/trellum/actions/workflows/framework.yml/badge.svg" alt="Framework CI"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/license-AGPL--3.0--only-0F766E" alt="AGPL-3.0-only">
</p>

Trellum turns data from spreadsheets, files, HTTP APIs, and databases into
reports, written analyses, and slide presentations that people can explore in a
browser. SQL is optional. Report authors and coding agents use Python to load
data and compose reports, with definitions kept in ordinary project files.
Trellum supplies interactive filters, charts, KPI cards, tables, themes,
exports, validation, and portable HTML output. The source stays readable to
people, coding agents, and code review tools.

## Connect data and build a report

The studio catalogue offers **26 built-in connection and file types** plus
six types of values, including secrets. Connect databases such as PostgreSQL
and BigQuery, spreadsheets and files, Firebase Analytics, or one of eight
Beta providers such as Google Play, Stripe, and Amazon S3. For other systems,
use the **Custom connector** for HTTPS APIs or bring your own Python reader.

[![Add data source catalogue with cards for databases, cloud services and files](website/static/media/connector-catalogue.png)](website/static/media/connector-catalogue.png)

After setup, the **Used by** column shows how many reports reference each
source. In this synthetic demo, 11 reports use `demo_db` and two use
`ua_budget`.

[![Saved studio sources with connection status and a Used by column](website/static/media/tour/portal-datasources.png)](website/static/media/tour/portal-datasources.png)

For example, choose **Firebase Analytics**, enter the GA4 property and app
stream IDs, and save a key for a service account with GA4 Viewer access. Name the source
`app_analytics`, list it in your report's `data_sources`, and call
`ctx.read_source("app_analytics")` in the Python generator to get daily
active users as a DataFrame. The generator reads the source directly and
can join, filter, or chart the rows in Python.

The portal stores credentials encrypted. Local builds use credentials from
your environment, with the same source name in your project's configuration.
The screenshots show synthetic setup data.
[See connector setup and supported reads](docs/customer/portal/connecting-your-data-sources.md).

## Install for local authoring

[Give your agent the setup guide](docs/customer/workflow/set-up-with-an-agent.md)
before it creates anything. Have the agent reuse a suitable existing repository
and ask before creating one or granting portal access. Use the project's
Python 3.11+ environment. To create one, run these commands from the project root.

```bash
python -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install trellum
```

If you already have an active environment, run `python -m pip install trellum`.
For database drivers, use `python -m pip install "trellum[drivers]"`.
Portal data-source credentials stay on the server. Local builds need separate data access.
If access is server-only, follow your organization's server workflow.
Administrators can start with [portal deployment](docs/customer/install/overview.md).

For a first Trellum setup, run `python -m trellum.init` from the project root,
including in an existing Git repository. If the project already uses Trellum,
run `python -m trellum setup project` when you need agent guidance, bundled
skills and hooks. Ask your agent to build and validate the first report, then
open it with `python -m trellum review start reports/<slug>`.
See [Working with coding agents](docs/customer/workflow/working-with-ai-agents.md)
and [Browser refinement](docs/customer/workflow/refine-reports.md).

[Try a report](https://trellum.dev/demo/store-health/) · [Quick start with sample data](#quick-start-with-sample-data) · [Self-host the portal](#optional-self-hosted-collaboration)

## Watch Trellum in action

**Why did late deliveries spike in September?** Follow the investigation
from a question in Chat to a report, a decision brief and an alert.

[![Play the report walkthrough showing a Q3 fulfilment draft and its regional breakdown](docs/assets/walkthrough-report.png)](https://trellum.dev/static/media/report-walkthrough.mp4)

[▶ Watch the full walkthrough · 2:01](https://trellum.dev/static/media/report-walkthrough.mp4) ·
[Choose a chapter on the website](https://trellum.dev/#walkthrough)

| Jump to the video | What to look for |
| --- | --- |
| [0:00 · Ask in Chat](https://trellum.dev/static/media/report-walkthrough.mp4#t=0) | Compare regions and turn the result into a private draft. |
| [0:18 · Refine a chart](https://trellum.dev/static/media/report-walkthrough.mp4#t=18) | Select the North bar and ask for a breakdown by channel. |
| [0:30 · Publish](https://trellum.dev/static/media/report-walkthrough.mp4#t=30) | Review the audience and source before sharing an eligible report. |
| [0:44 · Present the evidence](https://trellum.dev/static/media/report-walkthrough.mp4#t=44) | Follow the late-delivery finding into a slide deck. |
| [0:57 · Shared metrics](https://trellum.dev/static/media/report-walkthrough.mp4#t=57) | Inspect definitions and see which reports use each metric. |
| [1:08 · Annotations](https://trellum.dev/static/media/report-walkthrough.mp4#t=68) | Compare the spike with the carrier change on the calendar. |
| [1:15 · Email and PDF delivery](https://trellum.dev/static/media/report-walkthrough.mp4#t=75) | Set a schedule and choose recipients. |
| [1:26 · Operations](https://trellum.dev/static/media/report-walkthrough.mp4#t=86) | Inspect a failed build and its log. |
| [1:40 · AI alerts](https://trellum.dev/static/media/report-walkthrough.mp4#t=100) | Write a rule in plain language and check the test result. |

### Try three workflows

Expand a walkthrough to watch it here, or download the captioned MP4 for
playback controls. The examples use synthetic data.

<details>
<summary><strong>Build locally with a coding agent and review a change</strong> · 0:49</summary>

![CLI setup installs analyst and design skills. Select Revenue in the browser, request Gross revenue, inspect the Python diff, and verify the same value after rebuilding.](docs/assets/videos/local-review.gif)

[Download MP4](docs/assets/videos/local-review.mp4?raw=true) · [Agent setup](docs/customer/workflow/set-up-with-an-agent.md) · [Browser review](docs/customer/workflow/refine-reports.md)

The demo starts from an existing Trellum project. The review sends a request
about one card. The source change, validation and updated report show how to
check the result.

</details>

<details>
<summary><strong>Filter a report, inspect evidence and present a decision</strong> · 0:50</summary>

![Compare device trends in Store Health, change the theme, inspect export options, then follow frozen Northwind funnel evidence from an article into a four-slide presentation.](docs/assets/videos/explore.gif)

[Download MP4](docs/assets/videos/explore.mp4?raw=true) · [Open Store Health](https://trellum.dev/demo/store-health/) · [Read the analysis](https://trellum.dev/demo/checkout-findings/) · [Present the slides](https://trellum.dev/demo/checkout-presentation/)

Store Health’s daily trend follows the device filter. The 28-day comparison
stays fixed. The Northwind article and slides use a separate September snapshot.

</details>

<details>
<summary><strong>Control source access and review organization settings</strong> · 0:50</summary>

![Review studio roles, choose eligible users for shared and studio sources, inspect Chat discovery, and find MFA, single sign-on, API key policy and audit history.](docs/assets/videos/access.gif)

[Download MP4](docs/assets/videos/access.mp4?raw=true) · [Roles and groups](docs/customer/portal/access-control.md) · [AI permissions](docs/customer/portal/ai-assistant.md) · [Data sources](docs/customer/portal/connecting-your-data-sources.md)

For Chat to read a shared source, the organization must approve the source
and the studio must grant read access. Making a source discoverable lets
people request access. The demo leaves the permission changes unsaved.

</details>

### Tour the self-hosted portal

[▶ Watch the portal tour · 3:00](https://trellum.dev/static/media/portal-tour.mp4) ·
[Browse the screens at your own pace](https://trellum.dev/tour/)

This earlier tour uses the Nova Play demo. The 0:10 chapter shows the earlier
Data sources screen. For the current catalogue and setup steps, see
[Connecting your data sources](docs/customer/portal/connecting-your-data-sources.md).
The recorded setup screens have external sharing and the assistant disabled.

| Area | Video chapters |
| --- | --- |
| Reports and sources | [0:00 Library](https://trellum.dev/static/media/portal-tour.mp4#t=0) · [0:10 SQLite and CSV](https://trellum.dev/static/media/portal-tour.mp4#t=10) · [0:24 Player overview](https://trellum.dev/static/media/portal-tour.mp4#t=24) |
| Project files | [0:40 Metric versions](https://trellum.dev/static/media/portal-tour.mp4#t=40) · [0:52 Git repository](https://trellum.dev/static/media/portal-tour.mp4#t=52) · [1:06 Events](https://trellum.dev/static/media/portal-tour.mp4#t=66) |
| Team workflows | [1:18 Experiments](https://trellum.dev/static/media/portal-tour.mp4#t=78) · [1:30 Schedules and builds](https://trellum.dev/static/media/portal-tour.mp4#t=90) · [1:42 Share links](https://trellum.dev/static/media/portal-tour.mp4#t=102) |
| Usage and queries | [1:54 Report analytics](https://trellum.dev/static/media/portal-tour.mp4#t=114) · [2:04 Live queries](https://trellum.dev/static/media/portal-tour.mp4#t=124) |
| Monitoring and reading | [2:14 Alert rules](https://trellum.dev/static/media/portal-tour.mp4#t=134) · [2:28 Assistant setup](https://trellum.dev/static/media/portal-tour.mp4#t=148) · [2:42 Store Health](https://trellum.dev/static/media/portal-tour.mp4#t=162) |

## Explore reports on desktop and mobile

<table>
  <tr>
    <td width="76%" valign="top"><img src="docs/assets/store-health.png" alt="Desktop Store Health report with comparison KPIs, filters, and revenue and margin trends"></td>
    <td width="24%" valign="top"><img src="docs/assets/report-mobile.png" alt="Mobile Conversion report with summary KPIs and a store funnel chart"></td>
  </tr>
  <tr>
    <td>Store Health on desktop</td>
    <td>Conversion on mobile</td>
  </tr>
</table>

Both examples use synthetic data. Explore interactive charts, filters, and
tables in the [report demos](https://trellum.dev/demo/).

## Explain findings and present decisions with an analysis

<p align="center">
  <a href="https://trellum.dev/static/media/report-walkthrough.mp4#t=44"><img src="docs/assets/walkthrough-analysis.png" alt="Trellum presentation draft generated from captured report evidence, showing frozen source provenance, navigation slides, and Present mode controls"></a>
  <br>
  <sub>Multi-slide decision presentation authored from frozen report captures with full source provenance (<a href="docs/customer/workflow/published-analyses.md">published analyses guide</a> · <a href="docs/customer/workflow/local-analysis.md">local analysis workspace</a>).</sub>
</p>

Turn one or more filtered report views into a written story or an ordered slide
presentation: the question, captured chart evidence, assumptions, and a
recommended next step.

- **Capture straight from any report:** Open a report, set the filters, choose
  **Capture for analysis**, and send it directly to the portal AI workspace with
  your question or context (**Send to AI workspace**), start from **Analyses →
  Create analysis**, or upload saved captures with **Attach evidence**.
- **Present or read:** Build a long-form Markdown article or a slide presentation
  (`title`, `text`, `image`, and `image-text` layouts) with **Present** mode
  for meetings, document reading, and print-ready layouts.
- **Frozen evidence in Git:** Captured PNGs and source context (`evidence/`) stay
  committed alongside your Markdown or YAML; refreshing source reports never
  mutates the evidence behind a published finding.

Read [Where Northwind loses buyers](https://trellum.dev/demo/checkout-findings/),
or open the [Northwind checkout presentation](https://trellum.dev/demo/checkout-presentation/)
and choose **Present** to try the synthetic four-slide walkthrough. See its
[Markdown source](trellum/demo/reports/checkout-findings/),
[slide YAML](trellum/demo/reports/checkout-presentation/slides.yaml), and
[the analysis and presentation guide](docs/customer/workflow/published-analyses.md).

## What Trellum gives you

- **Reports as code.** Data access, transformations, layout, checks, and
  reusable metric definitions live beside one another in a repository.
- **Interactive output.** Readers can filter data, change themes, inspect
  charts and tables, and export results without editing the report source.
- **Reusable business metrics.** Define a metric once in `metrics.yaml`, claim
  it from reports by ID, and track the definition and version carried by each
  build.
- **Checks before publishing.** The validator catches missing columns, broken
  filter wiring, weak metadata, unsafe custom code patterns, and other errors
  that can otherwise produce a plausible but incorrect dashboard.
- **Portable builds.** A report compiles to HTML, JSON, and local assets that
  can be served from a simple web server, object storage, or the Trellum
  platform.
- **Published analyses &amp; presentations.** Keep written findings, assumptions,
  ordered slides, and frozen report captures together in Git; later report
  refreshes do not change published evidence.
- **A normal Git workflow.** Review report definitions and source files in a
  pull request, see why a number changed, rebuild an earlier commit, or revert
  a report change with the tools your team already uses.

## Quick start with sample data

Install the synthetic demo, initialize passive agent skills, build one report,
and start a local browser preview:

```bash
python -m trellum.demo --dest trellum-demo
cd trellum-demo
python -m trellum.run reports/store-health --no-serve --portable
python -m trellum serve --background
```

See [Try Trellum locally](https://trellum.dev/docs/latest/install/try-it/)
for Windows commands and the optional portal demo.

The build is in `output/store-health/`. `trellum serve --background` prints
the local URL and returns. A portable build keeps its browser assets beside the
reports, so you can copy the output tree to another static host without assuming
assets exist at the domain root.

### Refine the report in your browser

Ask your coding agent to keep a live browser review open on your local repo:

> Start a live review of reports/store-health. Keep listening for my browser
> feedback, update and rebuild the report, and reply in the review panel.

Follow the [browser refinement guide](docs/customer/workflow/refine-reports.md)
for the command loop and the boundary between local source editing and the
self-hosted portal AI workspace.

SQLite and the demo work with the base install. Install the optional data
drivers when you need the supported warehouses, cloud files, or object storage:

```bash
python -m pip install "trellum[drivers]"
```

## Build with Codex, Claude Code, Cursor, or any coding agent

Trellum works cleanly inside your existing coding harness on your existing
subscription — Codex, Claude Code, Cursor, Gemini CLI, or a human in a terminal
all operate on the same Python files and CLI scripts.

`trellum setup project` wires a repository passively without replacing your own
configuration:

- **Passive bundled skills** in `.agents/skills/` and `.claude/skills/`
  ([`trellum-analyst`](trellum/skills/trellum-analyst/SKILL.md) for root-cause
  rigor and ratio hygiene; [`trellum-design`](trellum/skills/trellum-design/SKILL.md)
  for executive inverted-pyramid composition and visual validation);
- **Agent guidance** in `AGENTS.md` and `CLAUDE.md`, plus Claude session/tool
  hooks that keep CLI contract docs fresh;
- **Optional portal MCP connection** (`trellum setup portal`) so your coding
  agent can read published outputs, queue builds, or manage alerts over a scoped
  personal API key while keeping credentials out of agent transcripts.

```bash
trellum setup project
python -m trellum
python -m trellum guide queries format components validation
python -m trellum data
python -m trellum metrics
```

A standard build, validate, and browser-launch loop from any coding agent run:

```bash
python -m trellum.run reports/my-report --test --no-serve
python -m trellum.run reports/my-report --no-serve
python -m trellum validate output/my-report
python -m trellum review start reports/my-report
```

Credentials stay in your local, Git-ignored `.env`; the report source, passive
skills context, and `.env.example` stay reviewable in Git.

## What a report looks like

Each report is a small directory with familiar files:

```text
reports/revenue-overview/
├── report.yaml    # name, description, theme, schedule, data sources
├── queries.py     # optional module for data loading or SQL queries
└── generator.py   # pandas transformations and report components
```

`generator.py` composes data sources, filters, KPI rows, charts, tables, panels,
and annotations. Standard components share the browser runtime and validation
rules; custom Python and HTML (`RawHTML`) remain available for visualizations
beyond built-in components. See the complete
[framework guide](trellum/README.md) for the component and authoring APIs.

Projects can also keep reusable definitions in `metrics.yaml`. A report claims
a metric by ID to reuse its aggregation settings and record the definition
version. Authors still supply the underlying data and review the calculation;
claiming an ID does not automatically execute the metric's documented SQL.

<p align="center">
  <img src="docs/assets/portal-overview.png" alt="Trellum portal experiment portfolio with lifecycle, overlap timeline and report-backed results">
  <br>
  <sub>Experiment lifecycle and report-backed results in the self-hosted portal. <a href="https://trellum.dev/tour/">Explore the interactive feature tour</a>.</sub>
</p>

## Connect databases, files, sheets, and APIs

Install the optional driver for your database and create a named source.
Use your own host, database, and user settings in this PostgreSQL example.

```bash
python -m trellum datasource add warehouse --type postgres --host db.example.com
python -m trellum data warehouse
python -m trellum query "SELECT current_date AS as_of" --source warehouse
```

The example hostname is a placeholder. `datasource add` tests the connection
and may prompt for credentials. For file readers, provider-specific reads, and
custom sources, run `python -m trellum guide data-sources`.

## Git-native from the first report

Your report project is an ordinary Git repository. Branches can hold report
experiments, pull requests can review data-loading and metric changes, commits
provide a version history, and a revert restores a previous definition. Pinning a Trellum
version and rebuilding from a known project commit makes the code and checks
behind a report reproducible. Teams can tag important report states and use
their normal CI and deployment process to publish them.

## Optional self-hosted collaboration

The framework is host-independent and does not import the platform. When a team
needs more than portable files, the included Docker platform adds:

- **[Chat and report authoring](docs/customer/portal/ai-assistant.md).**
  Viewers can ask about permitted data and published reports. In the Chat
  pilot, authors can turn eligible PostgreSQL or report-query results into
  private drafts. Creating and publishing reports requires developer access
  or higher and the appropriate source permissions.
- **Source-level AI governance:** Users and permission groups scoped cleanly per
  data source, organization-admin principal ceilings on org sources, one-click
  in-chat access requests, and strict read-only SQL/SSRF/file guards;
- **Organizations, studios &amp; security:** Roles, MFA, SSO, personal API keys,
  encrypted data-source credentials, and append-only audit logs;
- **Scheduling, Operations &amp; proactive monitoring:** Git repository
  publishing, cron builds on isolated workers, [build inspection](docs/customer/operations/logs-and-monitoring.md),
  [email and PDF deliveries](docs/customer/portal/email-delivery.md),
  [AI alerts](docs/customer/portal/alerts.md), shared annotations and
  [external share links](docs/customer/portal/share-links.md).

The portal, coordinator, and runners can run as separate services. Across
servers, they use the same PostgreSQL database, and web, coordinator, and runner services
must mount the same persistent data directory at the same path. Optional
S3-compatible storage holds built reports; shared files are still required
for uploads, project files, live build logs, and scheduled cleanup. See
[deployment sizing](https://trellum.dev/docs/latest/operations/sizing/).

Choose a deployment shape:

| Goal | Guide |
|---|---|
| Try it locally | [Try it locally](docs/customer/install/try-it.md) |
| One production server | [Deploy on one server](docs/customer/install/docker-compose.md) |
| More builds on that server | [Scale builds](docs/customer/install/scale-builds.md) |
| Runners across servers | [Run across multiple servers](docs/customer/install/multiple-servers.md) |

```bash
git clone https://github.com/trellumhq/trellum.git
cd trellum
cp .env.example .env
# Set the required values documented in .env.
docker compose up -d --build
docker compose exec web python manage.py doctor
```

Open the configured `PORTAL_BASE_URL` and complete the first-run setup. The
[Docker Compose guide](https://trellum.dev/docs/latest/install/docker-compose/)
covers production configuration, report sandboxing, backups, and upgrades.

| Standalone Python framework | Optional self-hosted platform |
|---|---|
| Build and validate reports &amp; analyses | Team home for reports, analyses &amp; presentations |
| Passive coding-harness skills + live browser review | AI Workspace with inline charts &amp; source-level governance |
| Interactive filters, charts, tables, themes | Scheduled builds, email/PDF deliveries &amp; AI alerts |
| CLI, Python APIs, and agent-readable guides | SSO, MFA, audit logs, and scoped share links |

## Install from a checkout

Use this path when contributing or trying the current development version:

```bash
git clone https://github.com/trellumhq/trellum.git
cd trellum
python -m pip install -e ./trellum
python -m trellum.demo --dest ../trellum-demo
```

For platform development, install the portal and test dependencies and run the
focused suites described in [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

Trellum is licensed under [AGPL-3.0-only](LICENSE). Third-party software and
contributor material retain their stated terms; see [NOTICE](NOTICE),
[trellum/THIRD-PARTY.md](trellum/THIRD-PARTY.md), and the repository licence
files.

Your data, SQL, and report content retain their own terms. Generated reports
include the Trellum browser runtime and links to its corresponding source and
licence. See [trellum/docs/LICENSING.md](trellum/docs/LICENSING.md) for the
detailed boundary.

Copyright © 2026 Apollo Meijer.
