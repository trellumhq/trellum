# Logs & monitoring

## Where logs are

Open **System → Server logs**, or the permanent **Server logs** sidebar link,
as an instance operator. This page retains application events from the web,
worker and coordinator processes in the shared database. It includes worker
startup settings, queue activity, build outcomes, stop and timeout signals,
orphan cleanup and application exceptions. The older report drawer is named
**Build activity**: it summarizes report history.

Filter by minimum severity, time, service, worker, report, run or request ID,
or search message text. Pause live updates while investigating, expand an
event for its traceback and context, and open its run for build output and
memory evidence. Copy an event or download filtered NDJSON (at most 1,000
events). Global logs and exports are unavailable while impersonating a user.

Application logs also continue to container stdout, capped by the supplied
Compose configuration at 10 MB × 5 files per service:

```bash
docker compose logs -f web worker
```

With the split topology, include the `coordinator` and `runner` services too.
For multi-host deployments, collect logs from each host's container runtime.

### Coverage and retention

Apply database migrations and restart the web/worker/coordinator processes
after installing this feature. Capture begins in each updated process; it
does not import earlier container logs. Defaults retain seven days and at
most 20,000 events, with periodic pruning. Configure
`SERVER_LOG_CAPTURE_ENABLED`, `SERVER_LOG_RETENTION_DAYS`,
`SERVER_LOG_MAX_ROWS` and optional `SERVER_LOG_SERVICE` in the environment.
The root `LOG_LEVEL` controls which application messages are emitted.

Capture uses a bounded asynchronous queue so a database failure or log burst
does not block report execution. Events can be lost during overload, database
outages or abrupt process termination. The collector reports loss when it
recovers and falls back to stderr during persistence failures. Console logs
remain a separate diagnostic source.

The page does **not** collect Linux kernel OOM records, Docker daemon logs,
reverse-proxy/access logs or arbitrary process stdout. Report stdout/stderr
are available through linked runs: active files where accessible, otherwise
the bounded tails retained with the run. These tails may omit earlier output.
For a suspected host OOM, inspect host/kernel and Docker state alongside the
application timeline. A connection-close message alone does not establish
which component caused the failure.

Trellum scrubs common credential patterns from stored events, application
console messages and build-output responses. The bundled Gunicorn access log
omits request URLs, referrers and user agents. It records method, protocol,
status, size, duration, client address, time and the response request ID.
Configure reverse proxies and external collectors separately. Never print
credentials in report code. Arbitrary free text can still contain secrets,
and previously collected logs are unchanged.

## Following one report build

A build crosses four processes: `web` accepts the request, a row lands in the
run queue, the worker claims it, and a throwaway sandbox container runs the
report code. Comparing timestamps across four logs is not a diagnosis.

Every response carries an **`X-Request-ID`**, and log lines written while
serving that request carry the same ID. Search for it to find the enqueue
event, then follow its **run ID** through worker and build events. The request
ID is request-scoped; it is not automatically propagated into the asynchronous
report process. For console logs, search for the run ID:

```bash
docker compose logs web worker | grep '<run-id>'
```

If your reverse proxy already stamps `X-Request-ID`, the portal keeps yours
rather than inventing a new one, so the id in their logs and these agree.

## Shipping logs somewhere

```bash
LOG_FORMAT=json      # one JSON object per line
LOG_LEVEL=INFO
```

Text stays the default because `docker compose logs` is read by a person. JSON
lines carry the request id, and the fields a build cares about — run id, studio,
slug, duration, exit code — as real fields rather than buried in a message.

The JSON console formatter excludes common secret-named extra fields. Avoid
putting credentials in message strings; console formatting is not a guarantee
of complete redaction.

## Health

```bash
docker compose exec web python manage.py doctor
```

The same checks appear on the operator `/system` page. They cover the database,
the encryption key, disk space, the framework pin, the worker fleet, the report
sandbox, the storage configuration, **whether the schema matches the running code**, whether
**backups** are recent and verified, and whether **retention** is still running.

Instance operators also have a permanent **System health** link in the console
sidebar. A warning appears in the header when the local worker, migration, disk,
backup, or retention checks need attention and refreshes about every 30 seconds.
Worker and coordinator warnings call out when repository sync, report builds, or
scheduled reports are paused. The header stays quiet when these quick checks are
clear; `/system` remains the full diagnosis. The summary endpoint at
`GET /api/system/health` is session-authenticated, operator-only, and not cached.

`GET /healthz` is the liveness endpoint the compose healthcheck uses: database
reachable, 503 if not.

`GET /api/version` reports what is running and whether the schema matches it —
see [Upgrades](/docs/latest/install/upgrades/).

## The audit log

The portal records authentication, authorization, data access, administration
and system events. Organization administrators and operators can review an
organization’s events under **Organization settings → Audit log**. Sign-ins
and failed attempts without a resolved organization stay instance-scoped
and do not appear in an organization’s dashboard.

Audit rows cannot be edited or deleted through the admin. Monitor application
logs for audit recording failures. Most operations continue if an event cannot
be written. Personal data, audit log and AI insights exports require a recorded
event before download. Erasure rolls back if its event cannot be written.

When an operator acts as a user, every row from that session names **both** —
the action carried the customer's permissions, and the operator who took it.

### The dashboard

Filterable by category (authentication / authorization / data access /
administration / system), action, actor, outcome (success / denied /
failure), and date range — every filter composes with the others and is
linkable. A text search box scans the visible window's action, target, and
metadata. A "recent denials" panel surfaces refusals — SSO or otherwise — above
the fold, and each row expands in place to its full detail: metadata, IP,
user agent, and the impersonator when there was one.

**Export CSV** streams the currently filtered rows (capped at 100,000; a
full-history handoff is what the archive below is for) and — because
exporting the trail is itself worth knowing about — records its own
`audit.export` row. In audit and AI insights CSV downloads, a leading
apostrophe protects formula-like text. The stored values are unchanged.

### Retention

Two windows, both in days, both accepting `0` for "keep forever":

| Setting | Default | Governs |
|---|---|---|
| `RETENTION_AUDIT_ACCESS_DAYS` | 90 | Authentication and data-access events — sign-ins, SSO denials, report views, exports, downloads, live queries. The highest-volume categories, and the ones with the shortest forensic half-life. |
| `RETENTION_AUDIT_DAYS` | 365 | Authorization, administration, and system events — role/group changes, config edits, impersonation, retention's own summary row. The compliance record; it stays long. |

With the default `RETENTION_AUDIT_ARCHIVE=true`, cleanup exports the doomed
window as gzip NDJSON under
`<DATA_DIR>/archive/audit/<org>/<YYYYMM>.ndjson.gz` before it is deleted. Set
it to `false` for hard deletion without an archive.

### GDPR posture

The trail can contain IP addresses, user agents, identity references and
attempted or asserted email addresses. Audit metadata redaction covers
credential-like keys inside objects and arrays. Only a six-character token
suffix and a Boolean password-policy flag are allowed through those key checks.
Keep credentials out of free text.

Full account erasure keeps a pseudonymous actor ID and replaces matching
addresses in known email fields on the relevant audit events. Removing a
person from one organization while they retain another membership preserves
their account. Existing archives and backups have separate retention and
access policies. See [Data retention](data-retention.md).

### Recording the right client address

```bash
TRELLUM_TRUSTED_PROXIES=1
```

Behind a reverse proxy, the address the portal sees is the proxy's — the same
value for every user, which makes the column useless for an investigation. Set
this to the number of proxies **you** operate and the client address is read
from `X-Forwarded-For`.

Only the hops your proxy appended are trusted. Anything a client puts at the
front of that header is ignored, because it is client-supplied: trusting it
blindly would let anyone write any address into your audit trail, which is worse
than a consistently wrong one. Left at `0`, the connection address is used.

Assistant retention records its own `cleanup_assistant` OpsState: page counters,
resume cursor, sweep start, last completed pass and failures/deferred work. A
successful cleanup of another target does not reset this record. Doctor flags
assistant failures, deferrals, stale progress or an overdue completed pass.
Inspect active/uncertain work through its existing recovery controls; age
cleanup does not prove a process stopped. Oversized legacy graphs require a
separate bounded erasure/maintenance procedure and remain intact in this sweep.
Dry runs do not write health heartbeats, audit records or cursor progress.

Assistant inactivity maintenance records its own `cleanup_assistant` progress,
completion cursor, deferrals and safe failure code. A successful cleanup of
another target does not establish assistant health. An inherited off policy can
still have finite organization overrides; those require current cleanup health.
The coordinator continues one bounded page per tick, rotating activation, impact
and sweep work at a 30-second interval. PostgreSQL connection-scoped advisory
locking serializes manual/nightly and coordinator cursor writers and releases
on connection loss. Impact pages use a ten-second recoverable lease; replaying
a page only repeats metadata reads, not deletions. Preparation expires after
24 hours. Non-pending impact metadata is removed in bounded batches after a
30-day expiry grace. No provider, filesystem or process-stop probe runs inside
age cleanup. Inspect deferred uncertain/oversized work rather than releasing
its reservations through maintenance.
