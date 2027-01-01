# Trellum portal feature tour

[Explore the interactive tour](https://trellum.dev/tour/) at your own pace.
Use Previous and Next, or choose a feature directly. Each slide includes a
real screenshot, an explanation of what to look for, and relevant documentation.
Nothing advances automatically; open any screenshot at full size for detail.

The illustrative user/agent dialogue describes ordinary repository work with
report definitions and source files. Screenshots show the actual portal and
reports; they are not a recording of a coding agent performing the work. The
portal's optional Buddy assistant is separate from the coding agent used to
author reports.

Screenshots use an isolated demo with synthetic data. Console pages use
neutral Dark mode, and report documents use the demo project’s Trellum Dark
theme. Every image is 1280 × 720 and uses the same 16:9 frame on desktop and
mobile. Sparse pages and reports use smaller capture viewports to keep their
content legible.

## Walkthrough

| Step | Feature | User and coding agent |
|---|---|---|
| 1 | A shared home for reports | **User:** Can my team explore the data themselves? **Agent:** Build reports in a repository, then use the optional portal as your team's shared home. |
| 2 | Connect your sources | **User:** Use our database and acquisition budget. **Agent:** Declare source names in the project. Reference each source by name in report code. A portal admin can choose a connector and save credentials for builds. Local builds use separate credentials. |
| 3 | Build with your coding agent | **User:** Create a revenue and retention report. **Agent:** Use Codex, Claude Code, or your preferred agent to edit the report code and configuration, build locally, and validate the output. |
| 4 | Define metrics once | **User:** Keep revenue consistent across reports. **Agent:** Define it in metrics.yaml. Reports claim metric IDs; the catalog shows their definitions, versions and usage. |
| 5 | Review and publish with Git | **User:** Show me the changes before publishing. **Agent:** Review the diff and commit history, then publish the reviewed revision. This demo shows the initial choice to use an existing repository or create one. |
| 6 | Put events beside the numbers | **User:** Mark releases and campaigns. **Agent:** Add events.yaml declarations in Git. The portal calendar and report charts show their context. |
| 7 | Follow the whole experiment portfolio | **User:** Which tests are running, and what changed? **Agent:** The overview reads declared tests and their built results, including confidence intervals and lifecycle status. |
| 8 | Schedule and inspect builds | **User:** Keep reports fresh and show failures. **Agent:** Operations shows schedules, build status, validation and logs. These demo builds completed successfully. |
| 9 | Control access and sharing | **User:** Can we share a report safely? **Agent:** Use organization and studio roles, plus configurable share links, passwords and expiry. Sharing is disabled in this demo. |
| 10 | See which reports get used | **User:** What does the team actually read? **Agent:** Report Analytics tracks views and unique viewers so you can review report usage. |
| 11 | Query at view time when needed | **User:** Can some reports show current detail? **Agent:** Authors can declare live queries. They need a backend; the organization controls query limits. |
| 12 | Describe what should trigger an alert | **User:** Watch for a drop in retention. **Agent:** Write a report-specific rule in plain language. This unsaved example needs an AI provider and delivery setup before it can run. |
| 13 | Set up the optional assistant | **User:** What must be configured before readers can ask a follow-up? **Agent:** Optional Buddy needs an administrator-configured provider, model and data access. It is not enabled here. |
| 14 | Reports that people can explore | **User:** What else can a report show? **Agent:** Store Health is a separate retail example: comparison KPIs, filters, chart annotations, revenue and margin in Trellum Dark. |

## What the demo shows

- The public [demo gallery](https://trellum.dev/demo/) serves interactive
  reports only. It is not a hosted portal. The portal is a self-hosted backend;
  see [Try Trellum locally](https://trellum.dev/docs/latest/install/try-it/).
- The demo repository includes a separate worked analysis, **Where Northwind
  loses buyers**, with two fixed synthetic September 2026 captures. Capture and
  build timestamps describe artifact creation, not the reporting period. The
  analysis format and local workflow are covered in
  [Publish an analysis](https://trellum.dev/docs/latest/workflow/published-analyses/).
- The portal screens use the Nova Play organization and Product Insights
  studio. Demo sources are synthetic local SQLite (`demo_db`) and CSV
  (`ua_budget`). The Data sources screenshot shows report counts for
  each saved source in the **Used by** column. **Add data source** opens the
  [connector catalogue](https://trellum.dev/#sources). Portal credentials stay
  on the server, and local builds use separate credentials.
- The assistant is shown in its actual unconfigured state; no AI responses
  are staged. The demo has no Buddy provider. It also has no remote Git
  repository or email configuration. The repository screen is setup, not a
  completed remote sync. The alert is
  unsaved, and AI-backed alert evaluation and delivery are not demonstrated.
- Portal operations show successful seeded builds. The portal reads built
  experiment results and declared event annotations; this tour does not claim
  that an agent created a diff, changed a report, or synchronized Git during capture.
- The local coding agent and portal Buddy are separate. Buddy is optional and
  requires an administrator to configure a model provider.
- Store Health is a separate synthetic retail report, not part of Nova Play's
  game data.

## Screenshot refresh recipe

Use a clean checkout of the target revision and the repository demo setup.
Set a unique `TRELLUM_DEMO_PROJECT`, an unused `TRELLUM_PORT`, and
`TRELLUM_BIND_ADDRESS=127.0.0.1`, then run `scripts/demo.sh --dev-login`.
An isolated portal test database and Chromium can also render the demo imported
with `manage.py import_project`. Keep generated environment files untracked.

Name the synthetic organization Nova Play and its studio Product Insights.
Wait for the seeded report builds and their metrics and experiment summaries
to finish. In the demo stack, use the seeded administrator through the
DEBUG-only direct sign-in route. Leave remote Git, email, sharing and AI
providers unconfigured.

Capture the actual pages with Chromium, with Dark console mode and the demo
project's Trellum Dark report theme. Use the existing
`website/static/media/tour/*.png` names. Every final PNG is 1280 × 720.
Use the capture viewports below and resize proportionally to the 1280 × 720
output. Capture with browser device scale factor 2.

Leave the alert example as an unsaved condition/timing draft; do not submit or
test it. For the assistant screenshot, scroll to the Workspace Chat runtime
and provider connection fields with AI disabled and no saved provider key. Some longer pages continue below the captured viewport.
Optimize PNGs losslessly after export. Keep all `tour.html` image dimensions
at 1280 × 720 and use the shared 16:9 image frame at every breakpoint.
Review every image for completed content, matching captions and accidental
credentials. The analytics screen shows only local demo activity.

If you started a dedicated Compose demo for capture, use its project name
and generated environment file with `docker compose down -v` and the base,
demo and dev-login Compose files.

## Capture viewports

The images are in `website/static/media/tour/`.

| Browser viewport | Tour images |
|---|---|
| 1280 × 720 | Assistant, Data sources, Live queries, Repository, Sharing |
| 1600 × 900 | Alerts, Analytics, Experiments, Player Overview, Reports, Store Health |
| 1920 × 1080 | Annotations, Metrics, Operations |
