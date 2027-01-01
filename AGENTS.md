# Agent guide

This is the main instruction file for AI coding agents working in this
repository, whichever model or tool you use. Read it before changing code.
People should start with [CONTRIBUTING.md](CONTRIBUTING.md).

For a request to set up Trellum for use, start with the
[pre-install guide](docs/customer/workflow/set-up-with-an-agent.md).
Prefer local authoring in a suitable existing user project. Confirm before
creating a repository or granting portal access. Respect server-only access.

## Repository

- This is a monorepo with two layers. The AGPL-3.0-only portal is in `apps/`
  and `trellum_portal/`. The standalone reporting framework is in `trellum/`;
  report-building agents also follow [trellum/AGENTS.md](trellum/AGENTS.md).
- The framework never imports Django, the portal or an application module, and
  CI enforces this. The portal consumes it through
  `trellum/docs/COMPATIBILITY.md`.
- Both layers share one version: `trellum_portal/__init__.py` and
  `trellum/__init__.py` must agree.
- New core code goes in `apps/` or `trellum/`. Do not add paid editions,
  licence gates or capability caps.
- Keep tenant boundaries, roles, MFA policy, append-only audit records,
  encryption, resource bounds and the support-bundle schema intact.

## Required reading by area

| Changing | Read first |
|---|---|
| Any portal page, API, list, action or background job (deep examples beyond summary below) | [docs/performance-patterns.md](docs/performance-patterns.md) |
| Pages, forms, selectors, dialogs, shared controls | [docs/design-system.md](docs/design-system.md) |
| Forms, saves, polling, navigation | [docs/forms-and-navigation.md](docs/forms-and-navigation.md) |
| Models or migrations | [docs/MIGRATIONS.md](docs/MIGRATIONS.md) |
| Framework APIs, components, report schemas or artifact formats | [trellum/docs/COMPATIBILITY.md](trellum/docs/COMPATIBILITY.md) |
| Reports built with the framework | [trellum/AGENTS.md](trellum/AGENTS.md) |

## Rules for every feature

**User experience comes first.** Performance work is invisible: it must not
change layouts, controls or interactions that users already know. Any visible
change needs explicit product approval. Before review, compare the changed pages
with `main` on desktop and mobile. Specifically:

- Changing a dropdown, select, tab or toggle applies immediately; there is no
  Apply or Go button. Typing in a search box applies automatically after a short
  pause (about 400 ms); there is no Search button.
- Dropdowns and pickers never paginate. Show every choice, with instant search.
  For a genuinely huge set, switch to search-as-you-type; never show
  Previous/Next pages.
- Pages for realistic studio sizes (tens to low hundreds of items) look and
  behave exactly as on `main`. Server-side bounds stay out of sight until well
  above that.
- Never make the user press Retry, Refresh or Apply for something the system can
  resolve or apply by itself. Poll and retry quietly.
- Keep navigation reachable. A new page needs a visible entry for the roles that
  use it.

Then:

1. **Bounded cost.** Page and API work stays flat as data grows. Paginate in
   SQL with 25 rows by default, never make per-row queries, and byte-bound
   payloads. Load primary content first and secondary sections independently.
2. **No unbounded waits.** Every external call has a timeout, and the timeout
   really stops the work. Anything slow at realistic scale becomes a durable
   background action: transactional admission, a `202` response with a status
   URL that the UI polls, a worker lease, and no silent re-run. Never
   automatically retry a write with an unknown outcome; show it as
   unconfirmed.
3. **JavaScript-first.** The portal is a JavaScript application; don't build
   or test a separate no-JavaScript mode for pages, filters, search, pickers or
   switchers. Settings saves keep their existing real HTML forms enhanced by the
   shared save handler. Fetches are abortable, keep one request in flight per region, and reject stale
   responses. Polling stops when the tab is hidden or the view unmounts.
4. **Reuse shared UI.** Use the shared controls and the settings save
   contract. Don't write another per-page submit pattern or reload the
   document after a routine save. Saving preserves scroll, focus and
   neighbouring drafts, and shows saving, saved, error and unconfirmed states.
5. **Permissions.** Resolve access with `apps/core/request_access.py` and
   filter reports with `visible_reports(..., request=request)`. Never widen an
   existing role gate. Add new routes to
   `apps/core/tests/portal_e2e/routes.json` (large ~917 KB manifest — query or
   update via `apps/core/tests/portal_e2e/manifest.py` or targeted `rg`/Python;
   never read the whole file into context).
6. **Lean tests.**
   - Write logic and PostgreSQL tests, plus one Chromium desktop browser check
     for each new UI.
   - Mark scale, timing, other-engine, mobile and real-process tests
     `@pytest.mark.heavy`, or add them to the heavy rules in `conftest.py`.
     Run heavy tests only before merging a performance-sensitive change or a
     release.
   - A performance fix includes one heavy test showing the bound.
   - For UI changes, also look at the rendered page on desktop and mobile.
     Passing tests do not prove the layout.
7. **Backward compatibility.** Existing studio reports, `report.yaml` /
   `metrics.yaml` declarations, built report artifacts and the documented
   contracts in `trellum/docs/COMPATIBILITY.md` must keep working across
   upgrades without breaking changes. Introduce new options additively with
   defaults that preserve existing behavior and output; guide authors away from
   superseded options with validator or development warnings rather than
   breaking existing studio repositories.

## Workflow

- Do product work in a task branch and git worktree, never directly on `main`.
- Keep PRs small and focused on one concern.
- Build and integrate the complete feature before handing it over for user
  feedback. During development, run `python scripts/test.py local <paths>` for
  affected behavior, permissions, persistence and recovery. Run relevant
  migration, syntax and visual checks. Provide a working local review instance
  and identify simulated or unavailable integrations.
- Let the user try the feature and address their feedback before full portal
  verification. Do not run the full portal suite or broad test matrices during
  implementation or while awaiting feedback, even in the background, unless
  the user explicitly requests it.
- Once the user has tried the feature and agreed the flow works, run
  `python manage.py makemigrations --check` and, for broad changes,
  `python scripts/test.py portal` on the integrated candidate before reporting
  final technical readiness. Aim for one final broad run per completed feature;
  repeat only when changes, failures or unresolved concerns justify it.
- **Batch independent tool calls in parallel** (file reads, edits, searches)
  rather than one file per turn.
- **Targeted reads on large files (`>15 KB`):** Grep for target symbols first
  and read only the relevant line ranges (`StartLine..EndLine`) instead of
  loading whole files into context. When editing a large file, also check its
  top declarations/imports and grep for any state variable, setting, or signal
  you modify within that file.
- Update the relevant framework API, framework guide (including topic and bundle
  registration), customer documentation, and changelog with every feature. State
  explicitly when the feature needs no portal UI changes.
- Add a short, plain-language `[Unreleased]` entry to `CHANGELOG.md` when a
  change is user- or operator-facing (read only the top ~40 lines, not the full
  file). Describe the user outcome without file paths, CSS IDs, or internal
  symbols, and note when a feature requires operator setup or opt-in. At
  release time, consolidate `[Unreleased]` and get maintainer approval of the
  release notes per `trellum/RELEASING.md` before tagging.
- When a task is merged or finished, run the `cleanup-after-task` skill
  (`.agents/skills/cleanup-after-task/SKILL.md`) to remove stale `.artifacts/`
  screenshots, prune merged worktrees, and delete merged local branches.
- Commit messages, code comments and docs state product facts. Product
  strategy, roadmap reasoning and research belong in the maintainers' private
  planning notes, not in this repository or its history. Never reference
  other products as inspiration.
- Never commit credentials, send real email, or call paid providers in tests.
  Merging to `main`, pushing, releasing and deploying need explicit maintainer
  approval.

## Delegation

- Where supported, delegate bounded research, mechanical tasks, implementation
  and test execution. Follow applicable workspace model selection and actual
  worker capacity. The lead plans, reviews diffs and verification results,
  and integrates passing changes promptly on the authorized task branch.
- Give one worker ownership of a small change through implementation, focused
  checks and follow-up. Pass along findings already available and avoid
  separate worker stages or duplicate runs without a specific need.
- Parallelize independent tasks only with disjoint files and separate
  worktrees. Run overlapping tasks in sequence and serialize tests that
  share a database.
- Give each worker a compact, self-contained brief with the objective,
  acceptance criteria, checkout and allowed files, relevant instructions,
  implementation constraints, exclusions and exact checks. Ask for the
  commit SHA where applicable, files changed, commands and results, and
  remaining issues.
- For desktop and mobile visual QA, delegate screenshot capture and inspection
  where supported. Ask for the verdict and screenshot paths only, keeping raw
  screenshots out of the lead's context.

## Launching the portal for someone to review

Use `./scripts/demo.sh --dev-login`. Set `TRELLUM_DEMO_PROJECT` and
`TRELLUM_PORT` to run beside an existing instance. Always hand the person the
three instant-login links the script prints, for admin, member (studio
developer) and viewer:

    <base>/dev-login/?as=superuser
    <base>/dev-login/?as=developer:demo/demo
    <base>/dev-login/?as=viewer:demo/demo

They work only because the overlay runs the web process with DEBUG settings.
Use them on local or LAN review instances only, never on one reachable from
the internet.

## Local report previews

Creating or updating a report for a person includes opening it for review;
do this automatically without waiting for a separate request. Build and
validate the report, run `python -m trellum review start reports/<slug>`,
then follow `python -m trellum guide review`. Open the printed report URL
in the browser available to the user, verify the intended report loads, and
share a clickable link. A folder path alone is not a completed handoff.
On a remote/headless host, use the agent's browser integration; the CLI's
attempt to open the host browser does not prove the user can see it. If
opening is unavailable, explain that limitation and provide a working link.
Poll with `--report <slug>` and rebuild before replying. Build changed source
first with `--no-serve`, or pass `--rebuild`. Skip the local review session
for explicitly requested build-only/source-only work, CI or unattended
publication; honor an explicit request for a plain preview or no browser.
