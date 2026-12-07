# Internal native report replacement service

The backend is exposed through the owned browser adapters described below;
it has no assistant tool or scheduled regeneration. It does not activate generated-data policy or supply an execution runtime.
The ordinary private execution runtime remains unavailable by default.

On an active native report, an authorized developer can choose **Edit in Chat**
to import the current repository source into a private work. **Open in Chat** opens
its conversation. **Attach private draft** selects the authorized revision and
preserves the user's unsent message. Editing this copy leaves the published
artifact in place. Updating the source in the configured repository requires a
separate repository change. Replacement then requires a fresh import of those
bytes, a validated build and explicit replacement approval.

Expired reports explain missing or disabled AI, disabled authoring, and
unavailable source access. Organization admins can open AI settings from that
notice; developers are directed to an organization admin. Viewers are directed
to a studio developer. Reading these notices never creates a conversation or
starts regeneration.

Native source handoff supports browsers without `crypto.randomUUID`, including
LAN HTTP review sessions, using cryptographically random operation identities.
Returning to a persisted report page resumes reads of the same operation and
does not repeat its admission request.
Definite admission refusals clear the saved operation so reload does not wait
for work that never started. Unknown outcomes keep their original operation
identity. Switching conversations clears the previous regeneration context;
Back restores that conversation's own status.

## Source import

`remote_verification.admit_native_source(report_id, expected_receipt=...,
operation_id=..., studio=..., actor=..., session=...)` durably admits a read-only
source import. `native_source.run_once(id, **context)` runs one explicitly
admitted attempt; `read`, `resolve` and `cancel` use that same identity. Reads
never dispatch work. A stopped, cancelled or expired attempt is never replayed.

The server resolves the current Report, artifact receipt/digest, permanent
quarantine, repository configuration and source directory. Current developer,
full-studio, action and source-sharing authority are required. The source is
fetched from the current configured ref through the existing fixed-host GitHub
reader and kill/reap supervisor. No generic quarantined-path read is enabled.
No original-author work, conversation, query recipe or credential is read.

The supported source directory contains at most 16 Python/report.yaml files,
256 KiB total text and eight relative levels. Trees, blobs, modes, UTF-8 bytes,
Git blob hashes and the final unchanged remote ref/repository are verified.
Symlinks, submodules, other file types, missing source, changed configuration,
truncation and larger directories refuse and require source repair. These are
source-import bounds, not changes to ordinary report authoring limits.

The existing verifier's pinned DNS/HTTPS transport, 512 KiB response, 3 MiB total
wire budget, 20-second child alarm and 25-second independent kill/reap deadline
remain in force. This mode permits at most 41 read requests and 400 KiB private
result output. Native source result JSON uses UTF-8 without ASCII escaping and
retains the independent output byte ceiling. Both verification modes share two
process slots and session advisory locks. Cancellation and erasure never release a live process slot.
Recovery must acquire that slot's session lock after its durable hard deadline.
Shared verifier recovery retires at most 32 expired unclaimed imports per call
and is also run before new native-source admission. It preserves their durable
identities. A running import becomes terminal only with its exact expired slot
and an acquired controller lock; a live reader retains both state and capacity.
Status reads never dispatch or perform that recovery.

Admission is bounded to 32 rows per workspace conversation, 1024 per organization
and 32 pending/running native imports. Successful import creates new private
work owned by the current actor, with current report-source and studio-source
policy pins and an explicit empty snapshot selection. Source bytes are charged
by the ordinary work quota. The import retains only encrypted content-free
manifest/observation evidence; it does not retain a second source copy. It never
executes, queries, sends a model request or publishes Git. Observation freshness
is five minutes; stale imports require a new explicit import/build/review.

## Review and explicit approval

After a separately authorized successful build and native preparation,
`review_preparation.prepare_replacement(source_import, candidate=..., **context)`
creates a fresh immutable SourceReview schema 4. Legacy schemas 1–3 and add-only
publication are unchanged. The selected source hash must equal the exact fresh
repository import. The controller request witness must prove
`native_preview_source_only`, `preserved_report_directory_v1`, and zero extra
inputs. The existing installed-package validation evidence must resolve exactly.
Edited and snapshot-assisted source refuse with a source-repair outcome.

The schema binds the report PK, current receipt UUID/digest, expiry marker,
quarantine UUID/generation, repository/configuration generation, fresh commit,
root/directory tree, exact file manifest/source hash, author authority and current
metadata/audience/access identity. Metadata is frozen for this operation.

Use the existing session-only exact-source summary/file tokens and explicit
unchecked disclosure confirmation. `review_views.confirm` and
`source_review.confirm_disclosure` retain their existing trusted-adapter contract;
source confirmation alone does not approve replacement. The browser adapter must
remain session-only, CSRF protected, reject impersonation, and verify every
server-issued summary/file-view binding. It must label the subsequent action as
using existing repository source for replacement. Do not route schema 4 through
Git publication; add-only admission refuses it.

`native_replacement.admit(review, displayed_digest=..., operation_id=...,
browser={'session': authenticated_cookie_session_key}, **context)` is the separate
explicit replacement approval. It validates the current browser session/MFA
policy through the existing publication session binding. It reserves the full
new payload while old native bytes still count. Pending/held reservations are
also included in ordinary native activation's byte check. One replacement
occupies one existing report slot and does not consume a second report count.
Approval lasts at most one minute and remains bounded by the review deadline.

## Finalization, reconciliation and cancellation

`native_replacement.finalize(operation_id, **context)` performs one local atomic
replacement. It does no network, rendering, execution or Git IO. It verifies the
prepared envelope outside locks, then rechecks all durable source, output,
consent, browser and expected-version evidence inside the mutation transaction.

Lock order is studio safety, shared work advisory lock, owned conversation,
current authority policy rows, report, repository, current artifact and operation.
Source policy locking is bounded to 512 identities per relevant organization
policy relation and report grants to 128; larger policy scopes refuse. Parent
policy rows fence new FK insertions, and existing actor/policy/grant rows are
locked explicitly. Row locks are nonblocking; native transactions set a
one-second statement timeout and 100 ms lock timeout. Native expiry uses the
same studio safety boundary and report/current-artifact locks. Private erasure,
cancellation and payload expiry serialize through the shared work lock.

The old slot contributes only scalar facts to NativeReportArtifactHistory.
NativeReplacementReceipt is permanent and content-free, with a new receipt UUID
and the previous receipt/digest. Neither contains source, output envelopes,
credentials or private account/work references. A single transaction archives
those facts, conditionally swaps the existing OneToOne slot, sets last_built_at
to the successful candidate generation time, clears data_expired_at, and commits
the operation result and audit acknowledgement. Audit failure rolls all of this
back. Expected receipt/digest fencing prevents two approvals from both winning.

Report PK, slug, metadata, audience, permissions, favourites, existing history and
share-link rows are preserved. Permanent quarantine and existing anonymous-native
refusal remain in force. No legacy runner is used. No Git PublicationAttempt is
created or marked successful.

`native_replacement.read(id, **context)` reconciles only local durable facts.
It distinguishes replaced, cancelled, expired, needs-input and revoked-access
without retrying any mutation. Duplicate finalization returns the same receipt.
Stale/unknown/held accepted rows retain reservations; status does not release
capacity. `cancel(id, **context)` cancels an uncommitted approval with its audit
acknowledgement, even after action/source revocation. Completed receipt facts
survive private erasure; that erasure removes the private status/approval row.
Permanent receipts are not replacement access authority.

New artifact generation time/original size fields are nullable. No historical
clock or size is guessed or backfilled. An already-expired legacy artifact whose
original size was not retained records unknown size in history. New activations
and replacements record the actual successful candidate clock and original size.

Browser handoff, polling controls, preparation scheduling and expired-report
actions are separate adapters; policy rollout remains separate from these services.
A caller must not present source import as successful generation. A successful
conditional test through synthetic controller/package seams does not qualify a
runtime or enable real regeneration.

## Owned browser and runner adapters

`regeneration_views` provides session-only CSRF-protected handoff, import
status/cancel, replacement preparation and explicit approval/status/cancel.
The handoff binds server-resolved report PK, expected receipt and operation UUID;
chat admission reuses the same current-actor workspace key after a lost response.
A new chat and its source import commit together under the studio safety and
private-content locks. Rejected source or receipt checks consume no chat slot.
A content-free owned handoff lookup resolves that exact UUID without admitting
anything. Status handlers never call workers or recovery.

`RegenerationPreparation` binds one source import, candidate and ordinary preview
job. It is bounded to 32 rows per conversation and 1,024 per organization and
protects pending work through retention's existing protection scope. Pending
preparation also defers expiry of the studio's published native generation;
cancellation or completion ends that protection without releasing other holds.
The runner
processes at most two imports, two preparations and two approved replacements
per pass, filtered by its pools. Imports share the existing verifier's session
locks, capacity and hard-deadline recovery. Preparation reuses existing preview
workers and `prepare_replacement`; replacement finalization uses the existing
atomic service. No new execution runtime or model/query admission is supplied.
Expired heartbeats never release reservations. Held/unknown approvals retain
backend reservations; source/access/version failures are reported without
relaxing evidence freshness or repeating browser writes.
