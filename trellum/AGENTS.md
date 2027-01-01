# Trellum -- Agent Workflow Guide

Trellum is a Python toolkit for exploring data, building interactive reports
and dashboards, and writing analysis articles or presentations with captured
evidence. Sources can be databases, spreadsheets, files or APIs; SQL is optional.
Reports use reusable charts, tables, KPIs, filters and themes and build to HTML
and JSON. They can run locally or be published to a static host. The optional
Trellum portal adds shared access, scheduled builds and team workflows; local
report authoring and browser review do not require it.

For “set up Trellum”, default to local authoring. Administrators can start
with the portal. Prefer a suitable existing repository and ask before creating
one or granting portal access. Install Trellum in the project's Python
environment for local work. Never copy server data-source secrets to a local machine.
If data access is server-only, explain the limit and use the approved server
workflow. Only mark local author setup complete after verifying local data
access and building, validating and opening the first report.

For a new project within an existing repository, run
`python -m trellum.init <project-folder>`. It writes a versioned `trellum.yaml`
marker if it is missing. Existing report layouts can be verified without a
marker. For portal authoring, connect and verify the chosen branch and
reports directory under Studio settings → Repository.

See the [pre-install setup guide](https://github.com/trellumhq/trellum/blob/main/docs/customer/workflow/set-up-with-an-agent.md).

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
the project's interpreter. Its version line checks at most once per local
calendar day against the connected studio portal (when `.mcp.json` or
`.cursor/mcp.json` configures a `trellum` server) or the public releases feed,
and reuses that day's result. Report builds and `review start` also surface any
connected-portal version mismatch. If an update or portal sync command is
shown, tell the user and include the command; continue their task without
changing packages automatically. Offline, CI and opted-out checks stay quiet.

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
