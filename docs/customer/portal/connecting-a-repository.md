# Connecting a repository

A studio syncs its reports and analyses from one Git repository, branch and
reports directory. You can connect a repository you already use. Read-only
Chat and existing published items are available while setup is incomplete.

## Connect and verify a project

Open **Studio settings → Repository** as a studio administrator. Choose
**Yes** to use an existing repository. Sign in with a configured Git provider
or enter the HTTPS clone URL. Choose **No** to create a private repository.
Create it through a configured provider or open your Git host, add a README
for the first commit, then return to **Paste HTTPS URL**. For HTTPS, choose public access or supply a repository-scoped read
token. Open **Connection options** to change the branch or reports directory, such as `reports` or
`analytics/reports` in a monorepo. The portal verifies that target in the
background. With manual publishing, review and publish the initial import to
finish setup.

A valid existing Trellum layout works with its report and analysis sources.
A new project can start with one committed `trellum.yaml` at the project root.
The default manifest contains:

```yaml
schema_version: 1
```

For `analytics/reports`, commit the marker at `analytics/trellum.yaml`.
If the selected directory uses a different final name, include that name in a
`reports_path` field. The project is still valid when no reports are committed yet.

Use **Preview initialization or repair** to see the marker and the local
initialization command (`python -m trellum.init <subfolder> --non-interactive`).
Running `python -m trellum.init` in a local clone adds missing project files,
including `trellum.yaml`. If the selected reports directory uses a final name
other than `reports`, add `reports_path: "<name>"` to `trellum.yaml` before
committing. Commit the changes you want to share and push them to the selected
branch. A pre-existing manifest is preserved, so fix an invalid marker
explicitly after reviewing it. Keep credentials and `.env` out of Git.

To change the URL, branch or reports directory, first choose **Disconnect
repository**. Disconnecting clears the saved repository credentials and pending
sync and publish requests. Published reports and analyses, their built output
and portal data-source credentials are retained. For a studio with previously
published files, reconnect to the original destination. Use a new studio for
a different project, so its sources cannot replace those already published.

The Repository page also shows **Publishing**, pending changes and publish
history. See [Publishing from Git](/docs/latest/portal/publishing-from-git/).

## Push-triggered builds

Polling is the fallback. For immediate builds, add a webhook in your git host
pointing at the studio's webhook URL, using the shared secret shown next to
it. Deliveries are verified with HMAC; unsigned or mismatched requests are
rejected. A delivery to a studio that publishes manually fetches only: the
change set waits for someone to publish it.

## What happens on a sync

1. The repository is fetched (sparse and partial, so large repositories stay
   cheap to sync)
2. What publishing the branch would change is worked out by diff — commits,
   reports added, modified or removed, project-root files, declared data
   sources — and recorded on the studio
3. In **Automatically**, that change set is published straight away; in
   **Manually** it waits for a person
4. Publishing validates every `report.yaml` first, then copies the changed
   report directories into the studio and re-scans
5. Only the changed reports rebuild — a one-line SQL change does not rebuild
   the studio
6. Reports deleted from the repository are removed from the portal; their
   built output is kept
7. The data sources the commit declares are mirrored into the studio's
   [Data sources](/docs/latest/portal/connecting-your-data-sources/) page

## Which files reach the studio

Git sync copies the selected reports directory into the studio's `reports/`
directory. It does not copy your entire repository into the studio project.
Alongside the reports, it reads these files from the **parent of the selected
directory**:

- `trellum.yaml` is read for project verification when present.
- `config.yaml`, `metrics.yaml` and `events.yaml` are copied into the project
  and included in report builds.
- `assistant.md` and eligible `.md`/`.txt` project notes under `context/` are
  copied for workspace Chat (when report-source sharing is enabled); they are
  not included in report build sandboxes.
- `data-sources/config.yaml` is read as source declarations. The portal
  generates the build's data-source configuration from those declarations and
  the connections configured in the portal, rather than copying this file as-is.

For example, if the selected directory is `analytics/reports`, put
`metrics.yaml` at `analytics/metrics.yaml` and source declarations at
`analytics/data-sources/config.yaml`.

A declared file source can also bring in a committed file outside the reports
directory, such as `data/demo.sqlite`. Its path is relative to that same project
root (`analytics/data/demo.sqlite` in the example). Publishing copies the file
from the published commit, subject to the instance's file-size and per-publish
data-file limits. Paths must stay inside the project and refer to regular files;
symlinks and portal-owned destinations are rejected. Publishing does not
overwrite a source's portal-managed upload. See
[Connecting your data sources](/docs/latest/portal/connecting-your-data-sources/)
for declarations, uploads and configuration status.

Other sibling directories and arbitrary root files are not copied into the
studio project. For example, `.cursor/rules/`, `AGENTS.md`, and `CLAUDE.md`
stay local to your coding agent and are not copied to the portal assistant; use
`assistant.md` and `context/` for shared studio notes. The one-time
`import_project` command below follows the same project-file rules and does not
expand what later Git syncs copy.

## Access tokens

Use a token with read access to exactly the one repository for Git sync.
Configure publishing credentials separately if your workflow requires write access.

## Migrating an existing project

Already have a project directory outside the portal? Import it in one shot
instead of recreating it by hand — **the studio must already exist** (create
it first in **Manage studios → + New studio**; `import_project` only fills
an existing studio's project root, it does not create one):

```bash
docker compose run --rm -v /path/to/your/project:/seed web \
  python manage.py import_project <org>/<studio> /seed
```

Use `docker compose run -v ...`, not `docker compose exec` — `exec` runs
inside the already-started `web` container, which has no way to see a path
on your host unless it was already mounted when the stack came up. `run`
starts a fresh, throwaway container from the same image with the extra
mount attached, then exits once the import finishes.

This copies `reports/`, `data-sources/`, `config.yaml`, `events.yaml`,
`metrics.yaml`, `assistant.md`, and eligible `.md`/`.txt` notes in `context/`
from the source directory into the studio, imports any
`data-sources/config.yaml` entries as data sources (credentials still need
to be entered in the portal UI), and re-scans the registry. When you
later connect a repository to this studio, the first import compares its
existing report sources and project settings with the selected branch before
copying files. Commit matching sources or use a new studio if the repository
contains a different project.

## Next

- [Publishing from git](/docs/latest/portal/publishing-from-git/) — automatic
  and manual publishing, and the publish history
- [Connecting your data sources](/docs/latest/portal/connecting-your-data-sources/)
  — what the repository declares, and where the credentials go
- [The framework](/docs/latest/framework/the-framework/) — how reports are written
- [Build failures](/docs/latest/troubleshooting/build-failures/)
