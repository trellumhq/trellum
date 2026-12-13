# Data retention

Run history, audit rows, assistant transcripts, sessions and expired invitations
have no natural ceiling. On one host they share a disk with the database and
studio data; in a multi-host deployment, the database and persistent studio
storage are shared across the hosts. Cleanup keeps these stores within the
configured retention policy.

Cleanup runs on the coordinator when `CLEANUP_ENABLED` is true. Private generated-data coverage additionally needs explicit organization activation.

## See what it would remove

```bash
docker compose exec web python manage.py cleanup --dry-run
```

Changes nothing and estimates what an invocation could remove. Assistant
cleanup reports bounded pages and rechecks activity before any real change.

## The policy

| Setting | Default | What it removes |
|---|---|---|
| `RETENTION_RUN_DAYS` | 90 | Finished runs older than this |
| `RETENTION_RUN_KEEP_PER_REPORT` | 10 | …but always keep the newest N per report, at any age |
| `RETENTION_RUN_OUTPUT_DAYS` | 14 | Blanks the stdout/stderr tails of older runs, keeping the row |
| `RETENTION_AUDIT_DAYS` | 365 | Audit rows — authorization, administration, and system events |
| `RETENTION_AUDIT_ACCESS_DAYS` | 90 | Audit rows — authentication and data-access events (higher volume, shorter forensic half-life; see [Logs & monitoring](logs-and-monitoring.md#the-audit-log)) |
| `RETENTION_AUDIT_ARCHIVE` | `true` | Export the doomed audit window to gzip NDJSON under `DATA_DIR/archive/audit/` before deleting it, so a retention purge never destroys the record outright. Set `false` for hard delete. |
| `RETENTION_REPORT_VIEW_EVENT_DAYS` | 90 | Raw report-view events used for unique member and share-link counts; daily view totals are retained separately |
| `RETENTION_ASSISTANT_SESSION_DAYS` | 180 | Assistant conversation transcripts |
| `RETENTION_INVITATION_DAYS` | 30 | Accepted or expired invitations |
| `RETENTION_TMP_RUN_HOURS` | 48 | Build scratch directories on disk |
| `RETENTION_BUILT_DATA_DAYS` | `0` (off) | Built report output. Off by default: your reports keep their data until you delete the report. Set a number of days only if your own policy requires it |
| `RETENTION_ABANDONED_UPLOAD_DAYS` | 90 | Uploaded data-source files that nothing points at any more |
| `RETENTION_DORMANT_DAYS` | `0` (off) | Days without a sign-in before an account is warned by email. `730` (24 months) is the intended value |
| `RETENTION_DORMANT_DISABLE_DAYS` | 30 | Days after that warning before sign-in is switched off |
| `RETENTION_DORMANT_ERASE_DAYS` | `0` (off) | Opt-in: days after *that* before the account is erased automatically. Off means erasure stays a human decision |
| `CLEANUP_CRON` | `17 3 * * *` | When it runs |
| `CLEANUP_ENABLED` | `true` | Whether it runs at all |

Age windows use days except `RETENTION_TMP_RUN_HOURS`, which uses hours. Setting
an age window to `0` disables that age-based purge or dormancy action (retaining
the data or leaving the account active). `RETENTION_RUN_KEEP_PER_REPORT` is a
count, not an age window. A compliance hold needs retention controls that can
be disabled.

### The two windows an organization can set

`RETENTION_BUILT_DATA_DAYS` and `RETENTION_ABANDONED_UPLOAD_DAYS` are also
settable per organization, and they behave differently from each other on
purpose. The dormancy windows below are instance-wide only.

**Generated report data is offered as a seven-day choice in Organization → Data retention.**
It is not automatically enabled on upgrade or new organization setup.
`RETENTION_BUILT_DATA_DAYS` still defaults to `0`. Existing explicit organization
and operator settings keep their legacy behavior and do not enable expiry of
private Keep previews. A positive operator setting remains a ceiling: blank or
organization `0` inherits it. With operator `0`, organization `0` means off;
a positive organization value remains an explicit choice. Operator zero alone
is neither private activation nor evidence of an intentional global hold.
Use `CLEANUP_ENABLED=false` to pause automated cleanup.

An admin prepares a bounded metadata impact estimate in that same settings
surface. Enabling private coverage or shortening the effective window requires
an unchecked informed confirmation and at least seven days' future notice.
Confirmation schedules a policy; neither saving nor reading its status deletes
data. Uploads save independently and cannot activate generated-data expiry.
Longer/off changes preserve data and cancel pending reductions; extending a
legacy window applies that preservation immediately while private activation
still waits for its separate confirmation. Operator ceilings remain in force.

Once explicitly activated, results/previews expire N days after successful
generation. Reading, Keep and preparing a copy do not renew the clock. Keep
retains source and query recipes, not generated results. Report identity,
parameters, original uploads, external source tables, repository files and
permanent receipts remain. Embedded values in retained source may remain.
Regeneration uses current data and requires available inputs, current authority
and an execution runtime; historical reproducibility is not promised. The
ordinary private execution runtime is unavailable by default.

Estimates visit bounded pages of report generations, private families and query
results. They show affected kept previews, known logical bytes, unknown ages,
unknown byte measurements, unverified reconstruction gaps and unevaluated
protection outcomes. Counts overlap. Partial estimates disclose that additional
data may be affected. No encrypted graph is scanned to prepare the estimate,
and logical bytes do not predict physical disk/backup reclamation. Cleanup
rechecks policy and active/uncertain work; a date never releases held capacity.
An age-based report estimate can include native output that cleanup must defer
while a source review remains open. Cleanup checks again on a later pass after
the review expires; it never removes that protection to match the estimate.

Any operator change invalidates an estimate. After explicit activation, an
operator change or out-of-band organization setting change pauses the activated
policy until fresh informed confirmation; it cannot silently shorten its window.
Use the settings form for policy changes. Existing unactivated legacy policies
continue to resolve their existing operator ceiling. Cancellation and lost admin
authority prevent a pending activation. Scheduled activation is separate from
later bounded cleanup; a stopped coordinator resumes durable progress.

Turning it off never means bytes pile up forever. Data whose owner is gone — a
deleted studio's output, an upload nothing points at — is swept on
`RETENTION_ABANDONED_UPLOAD_DAYS` regardless of this setting.

Expiring built output removes the report's *output*, not the report. Its
history, schedule, favourites and share links all survive, and the next build
fills it back in.

**`RETENTION_ABANDONED_UPLOAD_DAYS` has no ceiling**, because no public claim
rides on it. It is housekeeping: an organization may set it to anything,
including `0` for forever. The clock does not start when the file was uploaded —
it starts when nothing references the file any more.

### Closing accounts nobody uses

Everything else here deletes data. This one closes people's accounts, so it is
**off by default** — an upgrade that quietly started deleting your staff
accounts would be indistinguishable from a bug. Set `RETENTION_DORMANT_DAYS=730`
to run it.

Once on, an account nobody has signed into for that long is **warned, then
disabled, and that is the end of the pipeline as shipped**. Any sign-in at any
point resets all of it:

1. **Warned.** An email to the address on the account, naming the date below
   and saying that signing in once cancels it. Nothing else changes.
2. **Sign-in switched off**, `RETENTION_DORMANT_DISABLE_DAYS` later. Nothing is
   deleted; an operator can turn the account back on from the built-in
   admin site at `/admin` by enabling **Is active** and saving. Reactivation
   automatically clears the old dormancy warning and records who reactivated
   the account in the instance audit trail. It does not change the last sign-in
   time: if the account remains dormant, it can receive a fresh warning and
   the full grace period before being disabled again.
   Erasing a disabled dormant account is a human decision, made on
   [the erase screen](#deleting-one-person-on-request) — with one edge worth
   knowing: if the disabled account was an organization's only admin, nobody
   in that org can reach that screen, and an operator promotes someone first.
   The last-admin guard stays, because an adminless organization is the worse
   failure.
3. **Erased automatically — only if you opt in** by setting
   `RETENTION_DORMANT_ERASE_DAYS`. Then, that many days after stage two, the
   account gets exactly the erasure described under
   [Deleting one person on request](#deleting-one-person-on-request), equally
   permanent — except not scoped to one organization: dormancy is a fact
   about the account, so the account goes everywhere it exists at once.

The stage clocks run from the day the **warning was actually sent**, not from
the threshold. If mail is not configured or delivery fails, no warning is
recorded, and an account with no recorded warning is never disabled and never
erased — the policy stalls instead of running silently. Setting
`RETENTION_DORMANT_DISABLE_DAYS=0` stops it after the warning and turns erasure
off with it: an account is never erased without its dead sign-in first giving
somebody the chance to notice.

Two kinds of account are never touched at any age. **Operator accounts**
(`is_superuser`, `is_staff`, operator-console access) — the break-glass account
is exactly the one that legitimately goes years unused, and erasing the last one
would lock you out of your own instance. **Already-erased accounts**, whose
clock stopped when they were erased.

An account that has never been signed into at all ages from the day it was
created. A pending invitation is not an account and is not covered here — it
expires on its own and is swept by `RETENTION_INVITATION_DAYS`.

Org admins see who is approaching all this under Organization settings → Data
retention, in time to tell a colleague on long leave to sign in once.

## What it will never delete

These are not configurable, because getting them wrong loses something you
cannot get back:

- **Runs that are still active.** Queued, starting or running, at any age.
- **The newest runs per report.** A quarterly report would otherwise lose its
  entire history to a 90-day window.
- **Anything in the current calendar month (UTC).** Monthly build minutes are derived
  from run records, so deleting a recent run would quietly hand quota back.
  Shortening `RETENTION_RUN_DAYS` below a month does not change this.
- **LLM spend records.** That is a billing ledger, not a log. Assistant
  *transcripts* age out; what they cost does not.
- **Explicitly kept private source work.** The storage foundation keeps the
  selected immutable revision and its lineage inside its originating private
  conversation. Transcript expiration clears messages while preserving a minimal
  conversation and source-policy evidence. Unkept work in that conversation still
  expires. Source edits and Keep refresh the conversation's activity timestamp.
  Deleting that conversation requires
  deliberately discarding its kept work first. Account or organization erasure
  still removes private source content.
- **Unconfirmed agent execution reservations.** Non-content capacity records
  survive content/account deletion. A started execution occupies capacity until
  a trusted controller confirms termination of its exact execution identity;
  an expired lease does not release it. This foundation starts no executions.
- **An uploaded file a data source still points at.** At any age. Uploads are
  yours, not ours to expire; only a file nothing references any more is
  eventually tidied away, and `RETENTION_ABANDONED_UPLOAD_DAYS` counts from the
  day it stopped being referenced.
- **A report whose last successful build is unknown.** The built-data window
  reads the last build that *succeeded*, so a report failing nightly still ages
  out on schedule. Where that date is not known — a report built before this
  window existed — the output is left alone rather than guessed at.

Run log tails are blanked rather than deleted: the tails are most of the bytes,
while the row itself is what history and quota accounting need.

## Knowing it is still happening

```bash
docker compose exec web python manage.py doctor
```

The `retention` check fails if cleanup has not run for `CLEANUP_MAX_AGE_HOURS`
(default 48). The failure mode this guards against is not dramatic — the disk
fills months later on an instance nobody was watching — which is exactly why it
needs to be a check rather than something you notice.

It also reports how much is sitting there past its window right now. On an
instance where cleanup is running that number stays near zero; a large one is
the sign to look at the check above it.

Each run records what it deleted, so "what went last night" is answerable
without reading container logs.

## Retention and your backups

Deleting data from the volume does not delete it from backups that already
contain it, and no retention setting here reaches inside a backup archive.

`docker/backup.sh` archives `studios/` — which includes built output and
uploads — and `orgs/`, keeping `BACKUP_KEEP_DAYS` (default 14) of them. So a
report purged on day 30 can still exist inside backup archives until the last
one containing it rolls off, up to 14 days later.

This matters if you are answering a question about your own retention policy:
the accurate statement is that data is deleted within its window and then
disappears from backups as those age out — not that it is gone everywhere the
moment the sweep runs. If your policy needs a tighter guarantee, lower
`BACKUP_KEEP_DAYS`; the two windows are independent and you must set both.

A restore needs nothing special. The clock lives in the database, so anything
restored past its window is purged by the next nightly sweep rather than
starting a fresh 30 days.

!!! warning
    Restoring the database from one point and the data volume from another can
    leave a report marked as already expired while its files are back on disk.
    The sweep skips rows it has already purged, so that combination is not
    self-healing. Restore both halves from the same timestamp.

## Deleting one person on request

Everything above is automatic and about *time*. A subject-access or erasure
request is neither: it is about one person, and it arrives on a date you do not
choose. Organization settings → Members → the person gives you both halves.

Often nobody has to ask you at all: **a person can delete their own account**
from their Account page. It runs the same erasure described below, across every
organization they belong to at once, after they type their email address (and
password, on password accounts) to confirm. Two cases still need an admin: an
organization's only admin must hand the role to someone else first, and
instance operators are removed through the built-in admin site at `/admin`
rather than a button on their own page.

**Export** produces a JSON file of everything this installation holds about
them that your organization is entitled to see. That answers an access request
and a portability request together, and it is worth running *before* an
erasure, because afterwards there is nothing left to export.

**Erase** removes their personal data. It does not delete the account row — it
scrubs the identifying columns and marks the account erased. That distinction
is deliberate and is what lets both obligations be met at once:

- The person is gone. Name, address, credentials, sessions, second factors,
  memberships, favourites and assistant conversations are deleted, and
  addresses recorded inside audit entries are scrubbed along with them.
- The record survives. Audit entries, report views and run history keep their
  shape and lose their subject, so "how many actions did the erased account
  take" is still answerable and still distinguishable from anonymous or
  system activity. Deleting those rows to satisfy an erasure request would
  destroy the accountability record you are separately obliged to keep.

Some things stay because they were never personal data: reports the person
wrote, delivery schedules they configured, and LLM spend records.
Those belong to the organization, not to them.

**Erasure is scoped to your organization.** If the person belongs only to
yours, the account is erased across the installation. If they also belong to
another organization, only your organization's copy goes — you cannot erase an
identity another tenant still employs, and you are not told which ones those
are. The confirmation screen says which of the two is about to happen, and
lists exactly what will be deleted, anonymised and kept, before you confirm.

The erasure and its audit event commit together. When the audit event cannot
be recorded, the portal cancels the erasure. Personal data downloads also
require an audit event before the file is returned.

## Files left by deleted studios and organizations

Deleting a studio — or a whole organization, which an org admin can do from
Organization settings → Studios — removes database rows but leaves files on
the data volume, deliberately: an accidental deletion should be recoverable
for a while. Members of a deleted organization keep their accounts; only the
memberships go, and the audit history survives with the organization's name
on it.

Cleanup reclaims the files on `RETENTION_ABANDONED_UPLOAD_DAYS`: once nothing
owns them, built output and uploads alike are just abandoned bytes, whatever
they used to be. The window counts from the deletion, not from when the files
were written, so a studio deleted yesterday keeps its full window however old
its contents are.

The git checkout under `/data/studios/<org>/<studio>/repo/` is not swept — it is
a copy of a repository you still have. To reclaim it, or to reclaim everything
immediately rather than waiting out the window:

```bash
docker compose run --rm web du -sh /data/studios/<org>/<studio>
docker compose run --rm --user root web rm -rf /data/studios/<org>/<studio>
```

!!! warning
    There is no undo. Check the path twice — the directory above it holds every
    other studio in that organization.

## Assistant age cleanup

Assistant chats inherit `RETENTION_ASSISTANT_SESSION_DAYS` (180 by default)
unless an organization selects its own window in Storage & history. Zero
disables age cleanup; invalid operator or persisted values refuse cleanup.
Shorter organization windows require the scheduled confirmation flow below.

Inactivity uses meaningful writes to `updated_at`: turn claims/checkpoints,
trusted authoring context writes, source/run/review/publication admission and
private work edits.
History reads and polling do not renew it. Cleanup rechecks activity and current
work under the shared work lock followed by the conversation row lock.

Each assistant page examines at most 100 chats with a two-second monotonic
work budget and a one-second maximum per SQL statement. The command also reads
and writes bounded target-progress metadata in separate short transactions. Lock waits are capped at 100 ms and busy work is deferred. A durable
cursor resumes the next page and a new pass revisits deferred rows. Large legacy
graphs are deferred intact: the collector guard limits graph rows/edges to 512
and stored content to 32 MiB. No dependent revision is deleted to fit that bound.

Active or uncertain turns, source reads, private continuations, runs, previews,
review/publication operations and independent started reservations defer age
cleanup, including expired leases without confirmed stops. Approval already
admitted for a management action also defers it; an obsolete unapproved proposal
does not. Age cleanup never releases uncertain execution capacity.

Keep preserves the entire kept work lineage, trusted authoring context and
source-policy evidence. Only expired transcript state and inactive source SQL/
result snapshots are cleared; unrelated unkept work can be removed. An empty
kept shell is reported unchanged on later passes. Explicit erasure retains its
stronger content-removal and stop-request behavior. Billing, audit, permanent
publication facts and independently held capacity retain their existing rules.

`cleanup --dry-run` reports a read-only, bounded concurrent estimate. Assistant
outcomes distinguish chat deletion, transcript clearing, unrelated work removal,
kept protection, unchanged shells and active/uncertain/busy/oversized deferrals.
These categories overlap and must not be summed as deleted items. Partial pages
are not complete totals. Transcript logical byte totals remain unknown; stored
content bounds are not a promise about physical disk space reclaimed or backups.

### Organization chat inactivity policy

Organization settings → AI → Storage & history manages inactivity independently
of provider configuration and stored-chat count. Blank inherits the current
validated operator default (normally 180 days); zero disables age cleanup;
1–36500 selects an organization window. Invalid operator or persisted policy
values pause chat maintenance with failed cleanup health rather than selecting
a destructive fallback.

Meaningful writes, saved work and previews extend activity. History reads and
status polls do not. Keep preserves the entire work lineage, including later
revisions, runs and previews; an eligible kept chat can still lose its transcript
and unrelated drafts. Active or uncertain work is deferred. Published files,
studio-owned reports and independent execution reservations retain their existing
protections. Explicit erasure and backup retention are separate policies.

Equal, longer and disabled windows apply directly. Every shorter effective
window, including off-to-finite and a return to shorter inherited settings,
requires a read-only impact preparation and current-admin confirmation. The
confirmation schedules a future effective date at least seven days away; it
never starts deletion. A pending change can be canceled before activation.

Impact preparations freeze a cutoff and session high-watermark, read metadata
only, and expire after 24 hours. Each worker tick examines at most 100 sessions
for at most two seconds. After 10000 sessions or 30 cumulative seconds it reports
partial lower-bound counts; additional eligible chats may be affected and require
explicit acknowledgement. Once organization accounting is complete, the preview
shows measured chat bytes for the checked sessions, including stored messages,
trusted context and recovery records. It excludes report files and unused
reserved capacity; recovery transcript bytes are counted once. Incomplete
accounting remains unknown. Estimates
are concurrent snapshots, never disk-reclamation promises or exact future
deletion totals. Actual cleanup rechecks policy, activity and protection state.

Reopening AI settings restores your latest unexpired preparation for the current
organization and policy. It resumes read-only progress checks without starting
another estimate or confirming a policy. A new estimate requires fresh
acknowledgement. Saving a different policy clears the previous preview and any
pending change. Policy saves, confirmation, cancellation and activation commit
with their audit record; an unconfirmed save must be checked before retrying.

An operator changing the inherited default affects organizations that inherit
it. Treat a shorter default as an explicit operator retention decision with
appropriate notice; the organization confirmation workflow cannot authorize an
operator setting change. Any operator, policy-version or confirming-admin context
change conservatively invalidates preparation or cancels pending activation.
Automatic cancellation records a reason in the audit log with the policy change.
The coordinator continues bounded pages every 30 seconds when cleanup is enabled,
rotating activation, preparation and sweep work; activation occupies a separate tick.

### Serialized chat capacity

Chat capacity measures logical serialized UTF-8 bytes, including JSON escaping,
provider continuation data, trusted authoring context, titles, fixed metadata
allowances and durable recovery receipts. It does not measure PostgreSQL disk,
indexes, WAL, backups or independently bounded private outputs.

The operator settings `TRELLUM_CHAT_SESSION_BYTES` and `TRELLUM_CHAT_ORG_BYTES`
default to 24 MiB per chat and 512 MiB per organization. Separate recovery pools
(`TRELLUM_CHAT_SESSION_RECOVERY_BYTES`, `TRELLUM_CHAT_ORG_RECOVERY_BYTES`) default
to 8 MiB and 128 MiB. These settings use integer bytes, accept 64 KiB through
1 TiB, and require no AI key. Count, byte, inactivity and private-output limits
are independent. Lower limits preserve existing content and admitted recovery.

Upgrades add nullable measurements. Before allowing new growth in an existing
organization, run `python manage.py backfill_chat_storage --organization ID`
repeatedly until its bounded, restartable pages report complete. Existing debt
is retained, including over-limit history. Reads and erasure remain available;
there is no automatic history truncation. Outstanding uncertain operations keep
their reservations even after erasure or a lease deadline. A timeout alone is
not proof that their effects stopped.

New requests stop before model calls or tool mutations when required response
and acknowledgement space cannot be reserved. A rejected request preserves
saved history; reduce its size or remove unneeded owned chats. Chat request
bodies are limited to 64 KiB, provider inputs to 8 MiB, response/tool frames to
4 MiB, and trusted authoring context to 64 KiB. Existing narrower protocol and
private-output limits still apply. Provider and tool inputs also have structural
limits; saved arguments and provider lineage are never truncated to fit.

A legacy item above the backfill worker's 64 MiB inspection ceiling, or outside
its structural inspection bounds, is reported for operator attention and remains
unmeasured. The worker does not erase it or declare that organization complete.
These safeguards do not establish retroactive hard bounds for old content.
