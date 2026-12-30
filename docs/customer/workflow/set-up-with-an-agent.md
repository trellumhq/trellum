# Set up Trellum with a coding agent

Give this guide to your coding agent before installing anything. For “set up
Trellum”, start with local report authoring. A portal is optional for local work.

## Copy this request

> Help me build my first Trellum report. Check whether my current repository
> fits and ask before creating a repository or giving a portal access. Install
> Trellum in the project's Python environment. Help me connect to my data
> without sharing secrets in chat. If access is server-only, explain the limit
> and stop the local setup. Otherwise build and validate a report with my data,
> open it for me and share the review link.

## Choose the workspace

- For an administrator setting up a portal, start with [deployment options](https://trellum.dev/docs/latest/install/overview/).
  Reuse an existing installation when available. Portal administration does
  not require a local authoring environment.
- Check whether this machine may access the data. If only the server can,
  explain that local builds against that source are unavailable. Use the
  organization's approved server workflow. Never export portal secrets.
- Inspect the open project, its ownership and its reports before choosing it.
  Prefer a suitable existing repository. An unrelated checkout is a reason
  to ask which project to use. A separate repository can make sense for
  different access rules. Ask before creating one or granting portal access.
  The reports belong in the user's project, typically under `reports/`.
  You don't need a checkout of Trellum's source code.

## Install in the chosen project

Use the project's Python 3.11+ environment and dependency manager. On a new
machine, restore the project's dependencies even if the portal already runs.
If you need a virtual environment, run `python -m venv .venv` and activate it
with `source .venv/bin/activate` (PowerShell: `.venv\\Scripts\\Activate.ps1`).

With pip, install and check Trellum in that environment:

```bash
python -m pip install trellum
python -m trellum
```

For optional database drivers use `python -m pip install "trellum[drivers]"`.
From the project root choose the applicable command:

- **First Trellum setup**, even in an existing Git repository — check for
  conflicting project files, then use `python -m trellum.init` to create
  the `trellum.yaml` project marker, report and source folders, settings and agent guidance.
  In a monorepo, pass the project subfolder to the command.
- **Existing Trellum project** — preserve its reports and source declarations.
  Use `python -m trellum setup project` if agent guidance or hooks need setup.

## Verify local access

Check [source declarations](https://trellum.dev/docs/latest/workflow/analytics-repository/) in
`data-sources/config.yaml`. For a new source, see
`python -m trellum datasource add --help` and use secure input where supported.
For an existing source, preserve the declaration. Have the user supply their
own authorized credentials privately through the local environment or a
Git-ignored, untracked `.env` using the declared local prefix. Keep secret
values out of chat, logs and Git. Portal data-source credentials stay on the server.
A portal API key gives no local database access.

Verify access with a limited read against the intended source, such as a
permitted read-only query or opening the required local file. Listing a
source proves only that it is declared. If access fails, explain the blocker
and leave local setup incomplete. Never substitute demo data.

## Confirm the first report works

Agree on a question, use `python -m trellum guide report` and author or select
a report using that source. Replace `my-report` with its folder name.

```bash
python -m trellum.run reports/my-report --no-serve
python -m trellum validate reports/my-report
python -m trellum review start reports/my-report
```

Open the printed URL in the user's browser, verify the intended report loads
and share the link. Follow `python -m trellum guide review` for feedback.
Local author setup is complete only after data access, build, validation and
browser review all succeed. Report any unverified step.

For sharing, get approval before [connecting the same repository](https://trellum.dev/docs/latest/portal/connecting-a-repository/).
Verify the configured branch and reports directory in the studio, then configure [portal access to data](https://trellum.dev/docs/latest/portal/connecting-your-data-sources/)
separately and verify the published report on the server.
