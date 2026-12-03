# Private generated-data expiry service

`apps.assistant.generated_data_retention.sweep_page(org_id=...)` removes
payload only under an explicit effective organization revision. Legacy built
settings alone do not enable it. Do not call private erasure queryset methods
as an operator cleanup API.

`apps.orgs.generated_retention` owns scope-v1 activation. Nullable organization
activation/version/pending/due fields and `GeneratedRetentionImpact` are additive;
no migration activates, backfills clocks or erases existing rows. The resolver
requires `CLEANUP_ENABLED`, an explicit valid revision, matching operator and
organization days, an effective timestamp and a positive resolved window.
Positive operator days cap the chosen window; blank/zero inherits a positive
ceiling. Operator zero does not imply activation or a global hold.

Policy mutations take the shared work scope lock, an organization policy lock,
then the organization row, and recheck
current active administrator, expected version and operator binding. Preparation
binds exact legacy choice, prior activation, version and operator. Confirmation
requires acknowledgement on every estimate, ready state, actor ownership,
nonexpired context and at least seven days remaining notice. The proposed date
is eight days after preparation and estimates expire after 24 hours. Longer/off
changes cancel pending reductions. Extending an unactivated legacy window
preserves data immediately while private coverage still requires notice.
`activate` promotes only one due, unchanged, currently authorized envelope and
never calls cleanup. Operator or out-of-band field changes invalidate activated
policy resolution conservatively; a fresh estimate is required to resume.

The existing retention settings surface uses separate shared-save forms for
built policy and abandoned uploads. Four session/CSRF/admin adapters expose
change, confirm, cancel and actor-bound metadata status. GET never dispatches.
The dedicated script reuses the existing observation poller: abortable reads,
hidden/unmounted pause, stale-response guard, quiet recovery and no write retry.

The coordinator registers one 30-second continuation only when cleanup is
operationally enabled. Its org-owned tick rotates due promotion, leased impact
preparation and a private sweep page; these are separate calls. Durable OpsState
rotates organizations and the existing sweeper persists each organization's
keyset. Each metadata preparation page has at most 100 identities, one-second
statements, 100ms lock waits and a two-second budget. Its maximum total is 10,000
identities/30 seconds, then ready/partial. A ten-second lease permits read-only
page replay after interruption. Summary and cursor commit together. No graph
is decrypted: reconstruction and active/uncertain protection are explicitly
unverified until actual cleanup checks. A continually busy scope can yield a
partial estimate with unknown coverage. Thirty-day-old unscheduled preparation
metadata is pruned in batches of 100.

`apps.orgs.generated_retention_guard.expire_report` fences legacy ordinary/native
expiry with studio safety, the shared work lock and an organization policy lock. It reloads the
current organization window and report generation before invoking the existing
eraser. The shared work lock and database transaction end before ordinary
storage IO. Only the organization policy lock spans that IO, so its policy
mutations fail busy while Chat and other organizations can proceed. Native
import/replacement or execution/preview/storage holds defer
the studio conservatively, without decrypting report bindings or releasing any
reservation. Legacy filesystem expiry continues through its existing active-run
and source-summary fencing. No replacement/source service is rebuilt.

The service removes candidate payloads, all prepared envelopes and bound private
staged publication envelopes together. It retains source revisions, query
recipes, Keep references, execution and publication receipts, original manifests,
digests, byte counts, executed-input witnesses and titles. `retained_byte_count` is nullable: NULL reads as
the original byte count for legacy accounting, and zero means erased payload.
Private work quotas count retained bytes and still count tombstones as records.
The service makes no claim about physical database files or backups.

Candidate age starts at successful fenced candidate admission (`created_at`).
Prepared and staged copies inherit that identity and clock through their
candidate relationship. Creating a copy, reading it or using Keep cannot renew
it. Source query results use successful `finished_at`, retain their original
result digest and size, and expose `result_expired_at` instead of presenting an
empty object as a successful empty result. Original SQL and referenced recipes
survive this generated-data sweep. Source-result erasure uses the existing
receipt update hooks so Chat records and ledgers change transactionally.

An authorized tombstone remains readable as metadata. Content reads refuse it
with the existing private error response contract; history authorization still
checks every inherited pin, and prompt evidence does not hydrate erased result
rows. Expiry supplies no replacement access authority. Preparation, evidence
resolution, staging and activation recheck the exact candidate and cannot use a
tombstoned generation. Regeneration must create new rows and query identities.
Existing preview status distinguishes expired data from retained source.
Regeneration adapters and runtime availability remain separate from policy scheduling.

## Transaction and progress contract

The order is studio safety lock, shared work advisory lock, conversation row,
organization policy row, then candidate/query and dependent rows. Ordinary payload saves and copy admissions also take the shared work lock to
serialize immutability checks with erasure. The service
uses no Git or filesystem operations. Policy identity, effective date and exact
generation are rechecked under these locks. Accounting participates in the
existing work/conversation/ledger order. No path acquires studio safety after
work. Locks and erasure are held through one family transaction, including
bounded legacy recipe capture. A missing recipe/SQL, changed authority or failed
quota rolls back the family intact.

The existing assistant retention protection checks cover turns, uncertain work,
source reads, runs, preparation, continuations, recovery markers, review
preparation, remote verification, publication and activation. Live source reviews
and all execution, preview and storage holds add protection. Neither expired
leases nor heartbeat age establishes termination. This service never releases
execution, publication or storage capacity.

Each page selects at most 100 identities using generation-time/UUID keysets.
Each family has at most 100 payload identities and 32 MiB of logical payload.
Recipe preservation visits at most 100 revisions and 100 candidate pin sets
with the existing bounded recipe contract. This includes legacy query pins
which were recorded only on a candidate. Statements have a one-second limit, lock waits 100 ms, and the
page transaction work has a two-second budget. Source payload size is checked in
SQL before loading it. Encrypted prepared/staged graphs are never loaded to erase them. When an old
contract candidate lacks the separate executed-input witness, the service
size-checks and verifies that single bounded candidate and its retained source,
then preserves its original witness before erasure in the same transaction. Scan indexes are added concurrently in a separate
expansion migration.

`OpsState` stores policy identity, phase/keyset cursor, page counters and pass
counters per organization. A changed policy restarts selection. Phases visit
candidate families, completed source results, then unknown-age source queries.
Finishing a pass resets the cursor so deferred identities are revisited on the
next pass. A checkpoint interruption may replay selection; tombstone transitions
are idempotent. Counters overlap and describe logical payload removals and
separate deferrals, not deleted database rows. Dry run validates the same bounded
predicates, pending recipe totals and
receipt metadata/quota checks without inserting recipes, erasing payload or
persisting progress.

New contract candidates preserve their content-free executed-input witness in
nullable encrypted immutable metadata. Legacy contract candidates undergo the
bounded witness preservation above;
missing or unverifiable original evidence defers the family intact.

Legacy staged rows lack a scalar candidate binding. A family with any such
staging in its work defers intact for bounded metadata reconciliation. Unknown
completion dates, missing reconstruction inputs, oversized families and held
operations also defer. These are explicit limitations, not inferred deletion.

Studio-native artifacts have separate ownership and retain their existing
expiry behavior. Removing a private family does not assert that a published
studio copy vanished, change permanent quarantine or authorize replacement.

The internal unchanged-source native replacement service is described in
[native-report-replacement-service.md](native-report-replacement-service.md).
It uses a separate explicit review/approval, preserves report identity and
quarantine, and does not activate policy or register production dispatch.
