# Backups & restore

## What is worth backing up

| Where | What | Back it up? |
|---|---|---|
| The database | organizations, studios, users, permissions, encrypted secrets (SSO, repository tokens, data-source credentials), run history, favorites, audit log | **Yes** |
| Data volume — uploaded files | data-source files uploaded through the portal, at studio or organization level | **Yes** — no other copy exists |
| Data volume — audit archives | `/data/archive/audit/`, when `RETENTION_AUDIT_ARCHIVE=true` | **Back up separately** — the built-in backup job does not include this directory |
| Data volume — built output | materialized project roots, rendered report output | No — rebuilds from your repository |
| Object storage — built output | the same, when `TRELLUM_STORAGE_BACKEND=s3` | No — same reason, and your bucket has its own durability |
| Data volume — git checkouts | working copies of each studio's report repository | No — re-cloned on demand |
| Containers | nothing | Disposable |

## They run by default

There is nothing to enable. The `backup` service starts with the stack, because
the bundled database has no replication and no point-in-time recovery, so these
dumps are the entire recovery story — and a backup you have to remember to turn
on is one that is off on the instances that needed it.

Nightly, into a **separate `backups` volume** — not the data volume it protects,
which would not survive the failure it exists for:

| File | What |
|---|---|
| `db-<stamp>.dump` | `pg_dump --format=custom`, **verified** with `pg_restore --list` before it counts |
| `studios-<stamp>.tar.gz` | Studio state, excluding git checkouts and query caches, both reproducible |
| `orgs-<stamp>.tar.gz` | Organization-level uploaded data-source files |
| `status.json` | What the last run did — read by the `backups` health check |

The job stages the dump and both upload archives before publishing the dump.
A failed dump, unreadable directory listing in the dump or failed upload archive
marks the run as failed. The last success timestamp stays unchanged. Retention
(`BACKUP_KEEP_DAYS`, default 14) runs after a successful backup and any
configured mirror copy.

If you moved the database to one you operate yourself, backups follow it — the
service uses `DATABASE_URL` rather than assuming the bundled container.

## Getting them off the host

The default PostgreSQL image keeps backups on the host. For SSH copies,
use the optional `docker-compose.backup-remote.yml` overlay. It builds a backup
image with rsync and an SSH client. The destination also needs rsync.

Use a dedicated, absolute remote directory, such as `host:/trellum`.
**The mirror deletes timestamped Trellum dumps and upload archives at the
destination that are absent from the source.** Files with other names and
local health records are excluded. Keep independent, versioned recovery
copies if you need protection from deletion on the source.

Set both variables in `.env`. Point `BACKUP_SSH_DIR` at a directory outside
the checkout that contains only the backup identity (for example `id_ed25519`
with mode 0600) and a `known_hosts` file with the independently verified
destination host key. The backup container mounts this directory read-only.
SSH must work without interactive prompts.

```bash
BACKUP_REMOTE_TARGET=backups@nas.internal:/trellum
BACKUP_SSH_DIR=/etc/trellum/backup-ssh
```

Include the overlay with your usual Compose files whenever you start or
update the backup service. For the base installation, run

```bash
docker compose -f docker-compose.yml -f docker-compose.backup-remote.yml up -d --build backup
```

Check the destination and run a recovery exercise from a copied set. With a
remote target configured, a missing transport or failed copy marks the run as
failed and keeps the local files. Without a target, the health check reports
`kept on this host only`.

!!! danger
    Store `SECRET_ENCRYPTION_KEY` somewhere separate from the backups. A backup
    plus the key in one place is a single point of compromise — and without the
    key, a restored database cannot decrypt a single stored credential.

## Knowing they still work

```bash
docker compose exec web python manage.py doctor
```

The `backups` check fails when the newest verified backup is older than
`BACKUP_MAX_AGE_HOURS` (default 36). That is the alert that catches a backup
service which died six weeks ago — otherwise discovered by needing it.

The check also verifies that the dump and both upload archives named by
the successful run exist as nonempty regular files. For older status files
without a backup stamp, it checks the set matching the newest dump. A
presence check cannot establish that the contents will restore correctly.

It also fails if the bundled database is in use and **no** verified backup
exists at all. The bundled database is a supported way to run; running it with
nothing to restore from is not.

### Prove a backup actually restores

```bash
docker compose run --rm --entrypoint /bin/sh backup /restore_drill.sh
```

`pg_restore --list` reads the archive directory. The drill restores the
newest trusted dump to a scratch database, requires a clean restore, checks for
users and organizations, and verifies that the audit, membership and migration
tables can be read. It drops the scratch database it created and records the
result in `drill.json`. A failure, including a failed cleanup, fails the
`backups` check. A missing drill is reported as `never restore-tested`.

Run the drill after setup and on a schedule appropriate to your recovery
objectives. Retain the output, backup identifier, elapsed time and any corrective
actions. Separately test restoring uploads, audit archives and encryption keys
on an isolated installation, including a sign-in and a representative report.
The database drill alone does not exercise those steps.

## Restore

These commands restore the bundled Postgres service and assume its default
database user and name. If `DATABASE_URL` points to an external database,
restore the dump to that configured database using your database operator's
procedure; the Compose `db` container is not running in that setup. Before
restoring, stop web, the combined `worker` or split coordinator and runners,
and the backup service on all hosts so nothing is using the database or shared
data directory. These commands show the single-host Compose case; in a
multi-host installation, use your orchestrator to apply the stop and selected
topology start across all hosts.

```bash
docker compose stop web worker coordinator runner backup
docker compose exec -T db pg_restore -U trellum -d trellum_portal --clean --if-exists \
    < /path/to/db-<stamp>.dump
docker compose run --rm --no-deps web sh -c "cd /data && tar -xzf /backups/studios-<stamp>.tar.gz"
docker compose run --rm --no-deps web sh -c "cd /data && tar -xzf /backups/orgs-<stamp>.tar.gz"
```

For the default combined-worker topology, stop any split services left running
and start the base stack. For a split topology, enable the profile and start
web, coordinator, and the configured number of runners (three in this
example):

```bash
# Default combined worker
docker compose stop coordinator runner
docker compose up -d

# Or split coordinator and runners; adjust runner count to match your install
docker compose --profile split up -d --scale runner=3 web coordinator runner backup
```

Then run the health check:

```bash
docker compose exec web python manage.py doctor
```

Afterwards, rebuild report output from each studio dashboard (Run All) or simply
wait for the schedules to come round.

!!! note
    To undo a bad **upgrade** rather than recover from a disaster, use
    `scripts/rollback.sh`, which restores its recorded database snapshot and re-pins both previous images.
    See [Upgrades](/docs/latest/install/upgrades/).
