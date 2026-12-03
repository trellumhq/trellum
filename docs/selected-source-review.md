# Private source review and legacy quarantine

The private Chat review pane supports exact-file disclosure confirmation followed
by an explicit **Publish to repository** action. A runner processes the admitted
operation in the background. Verified repository success is **In repository · not
live**; native activation remains unavailable.

`apps.assistant.source_review.create_review` accepts an exact latest work revision,
its complete selected path list, a normalized slug, and an explicit report
audience (`private` or `studio`, with empty grants). It obtains current same-chat,
developer and organization action authority through `private_runs.authority` and
reads source through `work.read_revision`, including inherited policy checks.
Reading source does not approve its disclosure to repository readers.

Only a complete single directory `reports/<slug>` is supported. The YAML slug
must agree. Layout is preserved; partial selections, sibling helpers, dependency
manifests, relocation and selected audience grants are refused. Python parsing
and bounded YAML parsing never import or execute the selected code. Static
checks do not prove dependency closure or runtime safety.

The encrypted immutable snapshot binds source text and file hashes/byte counts,
path mapping, policy pins, repository row/configuration generation, branch/path,
observed base identity, provisional bounded addition diff, explicit audience and
evidence to one digest. A cached inbound remote head is never fresh verification. Legacy schema-1
addition diffs have an **unverified base**. New schema-2 reviews bind the fresh
path-absence observation described below; the UI labels additions as checked
only while that evidence remains effective. Candidate evidence is resolved by
the existing candidate reader and must match the exact source revision. Legacy
candidate builds relocate their inputs and cannot verify the publication layout.
New preserved-directory evidence is described below. Reviews always return `publishable: false`. The immutable evidence records
disclosure as unresolved at creation; effective author confirmation is a separate
current status, and native activation remains unavailable.

`read_review` rechecks current source authority and reports changed source,
configuration or observed head as stale. `list_reviews` uses SQL pagination at
25 rows and rechecks inherited policy without decrypting snapshots. Metadata
listing does not attest current destination readiness; use `read_review` for
status. `cancel_review` erases a snapshot, including after source-policy
revocation. Work, conversation, account and tenant erasure cascade to reviews.
Snapshots expire after seven days; cleanup deletes at most 100 per invocation.
There are limits of 32 reviews per conversation, 1,024 per organization and
3 MiB per snapshot, in addition to source and diff limits. Expired rows count
against capacity until erased. Opening or canceling a review reserves no slug.

`StudioRepo.configuration_generation` is maintained by a PostgreSQL trigger,
including queryset updates and configuration changes that later change back.
Repository identity also binds the row, so deletion/recreation is a new identity.
Credential values are never copied into a review or fence.

## Durable quarantine contract

`apps.reports.quarantine._install_new_target` is a server-owned prohibition
primitive for a future approved publisher. It has no external registration and
accepts no approval Boolean or model evidence. Its caller must eventually prove
its own durable explicit approved admission **before any outward Git write**.
Installing the prohibition does not itself authorize that write.

The content-free `SourceQuarantine` record binds a stable numeric studio identity
(no cascading foreign key), normalized slug, generation, repository identity,
configuration generation, source path and attempt UUID. Initial generation is
one; repeated admission is idempotent only for the same exact destination and
attempt. It stores no source, transcript, grants, tokens or credentials. There is
no release, expiry or release-to-legacy API. Repository replacement, revocation,
private content erasure and publisher lease expiry cannot erase it. Later
confirmed publication or native activation must preserve this prohibition.

Admission refuses existing registry rows, target filesystem/output paths and
active runs, checking report and denormalized run identities independently.
It checks declared YAML aliases in at most 1,024 immediate report directories
per materialized repository/project root, using byte/event/depth-bounded YAML
reads. More directories or ambiguous YAML fail closed. Studios are limited to
1,024 quarantines. Remote output storage and edge delivery are unsupported for
new admission until independent bounded collision evidence is available.

Lock order is existing Git sync lock when used, then the studio safety advisory
lock, then report row, then run row. Installation also takes the existing Git
sync lock before examining checkout paths. Clone materialization independently
takes the safety lock, including direct clone calls. Copying, importing and scanning take the
nonblocking session safety lock. Inbound publication holds it across validation,
copy, scan and downstream shipping. Direct `_copy_reports` and declared-file
shipping also take it. Recovery dispatch, claim and executor preflight take the
shared nonblocking transaction advisory lock. Ordinary enqueue persists its
intent under the report-row lock even during synchronization; that existing
registry row already prevents new-target quarantine installation. The worker
still locks and rechecks before execution. Busy recovery intents stay pending
while the dispatcher continues with other studios. Installation
takes the exclusive session lock then a short transaction and locks current repository
configuration. Filesystem checks are local and bounded; no external call occurs
in this transaction. Lock contention refuses/defer work; no transaction spans
copying, credentials or process creation.

The installer refuses every existing report/active-run collision. Consequently,
a committed start claim remains a collision after releasing its short lock and
before process setup: installation cannot slip into that interval. This protocol
supports new targets only, not live replacement. All registry writers that could
create targets must participate in this protocol; direct administrative SQL or
uncoordinated filesystem writers are outside the application contract.

Full/incremental inbound copy checks directory identity and declared YAML alias
before replacing any report directory. Report/root-file copying and declared-file
shipping also check the actual repository source against stored quarantined paths,
including after repository configuration or row replacement. Recursive copies
also reject ancestors containing a quarantined path before any materialization.
Import checks before bulk copying and
rejects symlinks. Registry scans independently exclude held directories/aliases.
Enqueue, recovery dispatch, claim and executor preflight refuse held identities.
Authenticated report HTML/assets and public share entry/assets deny before output
reads or CDN grants. Central output-root and CDN-grant entrypoints also deny. Email snapshot
delivery denies before reading or rendering output. Assistant repository file
reads also check the target quarantine.
Ordinary report permissions and `disabled` behavior remain separate.

A publisher still needs current compatible build/base evidence, atomic approved
admission, unknown-write reconciliation and independently qualified activation.
The review and observation services do not provide Git write authority.

## Trusted author disclosure confirmation

The current private work author can open **Review publication** from Work in
this chat or the report toolbar, even without a prepared preview. Analysis stays
inline. Review supports the whole unchanged `reports/<slug>` directory only.
The trusted surface shows exact paths, hashes, source and provisional addition
diffs as plain text, plus repository row/host, branch, path and an explicit
Private or Studio portal audience. Explicit grants are not supported here.
Repository URL userinfo, paths, queries and fragments are never returned as a
label. Repository readers can read selected source and copied data independently
of portal visibility.

**Confirm repository access** records the author's acknowledgement only after
an explicit unchecked disclosure acknowledgement and exact file review. It does
not publish, install quarantine, validate the publication layout, verify a fresh
remote base or activate a report. Candidate evidence matches a source revision
only. Execution and trusted preview availability remain deployment prerequisites.
There is no publish button or approval tool for agents, MCP, API keys or automation.

Session-only endpoints under `api/assistant/sessions/<session>/`:

- `POST work/<work>/review`: exact revision, audience and operation UUID; server
  resolves the whole manifest, destination and same-revision candidate, returning
  202 with a durable operation identity and status URL.
- `GET review-operations/<operation>`: current authorized operation/check state,
  freshness and resulting review identity.
- `POST review-operations/<operation>/cancel`: cancel the check and erase its
  review/confirmation without erasing private source or Chat.
- `GET work/<work>/review-status`: bounded current revision and review identities
  for one authorized report work item, without reading source or snapshots.
  An optional review identity checks whether a canceled review still exists; an
  optional operation UUID recovers that exact admission. At most 32 operation
  identities are returned, without encrypted requests or transcript reads.
- `GET reviews/<review>`: authorized summary, current staleness and effective
  durable confirmation, without source bodies.
- `GET reviews/<review>/files/<index>`: one bounded exact source and provisional
  addition diff, with a server-issued file-view binding.
- `POST reviews/<review>/confirm`: explicit action plus summary and every
  ordered file-view binding; no Boolean can manufacture review authority.
- `POST reviews/<review>/cancel`: erase the review and confirmation while
  retaining private work, including after inherited source-policy revocation.

Bindings expire after 15 minutes and name the exact digest, review, actor,
conversation, studio and signed-in browser session. The browser marks expired
file views for rereading and restores the authorized file list if a binding
expires during confirmation. Confirmation and its required
bounded audit acknowledgement commit together. Duplicate confirmation records
one event. A separate one-to-one consent record never changes the encrypted
immutable snapshot. It follows review/work/account/tenant erasure and is bounded
by review quotas and the seven-day lifetime. Author identity remains private
work/review/audit provenance, not permanent report ownership.

Creation, source reads and confirmation recheck current same-author/chat
authority, developer role, action policy and inherited source access. Cancellation
keeps own-chat authorization so the author can erase a review after losing source
access. Work-status metadata requires own-chat developer authority and current
inherited source access; it does not decrypt source or review snapshots.
Source revision, repository row,
configuration generation (including changed-back configuration), observed head,
policy revocation, expiry and erasure invalidate effective confirmation. Operator
impersonation cannot use the source-review endpoints. Cookie authentication,
CSRF and current shared MFA
policy remain required. Responses are private/no-store and nosniff; writes use
strict schemas and a 128 KiB body cap, summaries a 256 KiB envelope, and one-file
responses an explicit bounded JSON envelope. Source is delivered on demand.
Metadata overview remains SQL-paginated at 25, without source/transcript loading.

The browser retains tokens and source only in the mounted review's memory,
clears them on chat/report switch or departure, aborts stale reads, and pauses
polling while hidden. Unknown creation, confirmation and cancellation
acknowledgements are reconciled by reading saved status, never by replaying the
write. Work status also supplies the current revision when a report opens before
the secondary work overview finishes loading. Renewal recovery uses the exact
admitted operation and its durable review link; an earlier or unrelated
review does not resolve the unknown outcome. Reloading and reopening a
saved review reads authoritative confirmation again. Cancellation does not
remove the independent permanent quarantine contract.

Complete output validation, approved outbound admission, Git writes and
uncertain-write reconciliation, replacements/conflict assistance and tested
activation remain subsequent publication work.

## Preserved native preview evidence

New restricted preview requests can use `trellum_build_layout_v1`. Eligible
complete `reports/<slug>/` inputs keep their original paths and bytes, including
relative Python helpers. The bounded YAML slug must match the normalized
directory slug. Other supported private roots and historical manifests continue
using the relocated `trellum_build` contract and weaker revision-only evidence.
Neither operation imports generators in admission, review or the trusted renderer.

The adapter invokes only the installed interpreter and `trellum.preview.build`
module with the validated immutable request directory and `result.json` output.
The new request identity covers that directory as well as operation, input
manifest, revision, attempt, image, profile and output contract. An immutable
`execution_contract` identifier in the independent receipt distinguishes this
operation; missing identifiers decode as legacy for cleanup. Receipts retain no
source paths, source text or snapshot values.

At successful fenced completion the controller's actual request supplies a
bounded private witness: original input paths, hashes and byte counts, operation,
directory, image and profile. It is stored inside the candidate's encrypted
content envelope, follows candidate/work erasure, and cannot come from guest
JSON. The witness is capped at 64 KiB and is charged in the candidate's existing
private storage byte count alongside the artifact bytes. Authorized candidate reads reconstruct the receipt's request hash from
this witness and compare the complete original source manifest. Successful run,
quarantine, exact termination and current source authorization checks still apply.
Legacy artifact lists remain readable; they cannot manufacture this witness.

Only new reviews can record `native_preview_source_only` with
`preserved_report_directory_v1`. If the actual request also mounted private query
snapshots, the status is `native_preview_snapshot_assisted`; this does **not**
show that selected source alone works. The extra paths/hashes/counts are bound
without copying snapshot values into evidence. Authorization-only policy pins
are distinct from mounted inputs.

These statuses describe the completed native-preview command and its inputs.
They do not attest to output validation or rendering, which remain separate
preparation steps, or to a full ordinary HTML/report build, semantic correctness,
general dependency closure or publication readiness.
Reviews remain unpublishable. Review digests bind this evidence; reads recheck
its candidate binding, and changed evidence invalidates effective disclosure
confirmation. Existing immutable reviews and consent never upgrade after a new
build. Read-only remote verification is described below; approved publisher
admission, Git writes and native activation remain unavailable. Default execution qualification and preview
namespace readiness remain unavailable as before. Synthetic transport/process
tests do not establish containment.

## Internal fresh remote observation

`apps.assistant.remote_verification` provides an internal service. The session-only
publication review UI dispatches explicit review intents through it; there is
no agent, MCP or API-key verification adapter:

- `admit(work, revision, selected_paths=..., slug=..., idempotency_key=..., **ctx)`
  returns a durable record. `ctx` is the current studio, actor and same-chat
  session. Admission requires current author, developer, action and inherited
  source authority, the exact latest revision and a complete supported selection.
- `run_once(record_id, **ctx)` explicitly claims at most one attempt. Call it
  outside a database transaction. It uses fixed trusted code; callers cannot
  supply an adapter. A pending record expires after five minutes. Claimed work
  has a 45-second lease and is never silently retried. A retry is a new admission
  identity. `recover()` expires pending work, recovers expired reservations and
  erases up to 100 retained terminal records per call.
- `read(record_id, **ctx)` returns sanitized `pending`, `running`, `success`,
  `unsupported`, `collision`, `failure`, `stale` or `cancelled` state, and minimal
  proof only for current success. Authorization failures refuse access.
  `cancel(record_id, **ctx)` revokes the binding and erases proof, including
  after source/action revocation. Work/account/chat/tenant deletion cascades to
  private requests and results. Independent content-free process reservations
  survive erasure until the owning process is reaped or its hard lifetime ends.
- `create_review(..., verification=record_id)` resolves that internal record
  identity against all current inputs. It accepts no caller SHA or absence flag.
  `resolve` is the server-owned binding resolver; it is not an approval tool.

The first adapter accepts only canonical `https://github.com/<owner>/<repo>`
(with optional `.git`), a restricted ASCII Git branch, and `reports/<slug>`.
Explicit ports, SSH/local/enterprise URLs, userinfo, query/fragment, encoded
separators and alternate hosts are unsupported. Existing inbound Git support is
unchanged. Requests go only to `api.github.com:443` using validated public DNS
addresses, pinned TCP destinations and certificate verification with that TLS
hostname. Mixed public/private DNS answers fail. Public/no-auth configuration
sends no authorization; `https_token` uses only the current matching StudioRepo
credential. No environment, proxy, CLI credential or response URL is consulted.

The protocol pins GitHub API version `2026-03-10` and accepts only explicit
`{"hash_algorithm":"sha1"}` with lowercase 40-character object identifiers.
It reads repository numeric/node/owner identity, hash algorithm, exact
`/git/ref/heads/<quoted-branch>`, the commit and its nonrecursive root tree. If
`reports` is absent in that complete tree, the proof says so. Otherwise `reports`
must be a normal tree and its complete nonrecursive tree must exclude the exact
target (case ambiguity also refuses/collides). Any target entry is a collision.
Repository identity and exact head are checked again at the end. Provider URLs,
source blobs and recursive trees are never fetched. No Git command, source
import, dependency install or write occurs. Missing resources (including 404),
redirects, authorization/rate-limit failures, unknown hashes, changed identities,
wrong objects, truncated trees and malformed schemas all refuse evidence.

Concrete bounds: eight GETs, 512 KiB per decoded body, 544 KiB per wire response
(including headers/chunk framing/trailers), 16 KiB parsed headers, 8 KiB header or
framing lines, 3 MiB total wire bytes, JSON depth 16, 2,048 immediate entries per
tree and 255-byte ASCII names. Duplicate keys, nonfinite numbers, ambiguous
names, invalid names/paths and inconsistent object types/modes fail closed.
The trusted stdlib child receives at most 8 KiB of private stdin; stdout is
limited to 4 KiB of allowlisted proof and stderr to 4 KiB, never disclosed.
The child has a 20-second alarm including DNS/connect/read/parse. The supervisor
has an independent 25-second kill-and-reap watchdog, bounded pipes and a minimal
environment. An absolute attempt deadline also prevents delayed launch from
outliving the lease. There are two global process slots, 32 globally pending or
running records, 32 retained records per chat and 1,024 per organization. Requests
are encrypted, at most 32 KiB; proof is encrypted, at most 4 KiB. Private retention
is seven days. Short nonblocking PostgreSQL locks serialize admission, quotas,
claims and completion; network operations never run in their transactions.
Session slot locks retain capacity while a local supervisor owns a subprocess.
No raw provider response, credential or exception detail is persisted or logged.

New verified reviews use immutable snapshot schema 2. Stable repository
configuration (row identity and generation, branch and path) is distinct from
historical inbound observed-head fields. Cached `remote_sha`, `remote_checked_at`
and local published-head changes cannot manufacture or replace this proof and
are not changed by verification. Legacy schema-1 snapshots and consent preserve
their original semantics. Evidence is fresh for five minutes after successful
completion; current authority, exact source/selection/configuration and binding
are rechecked both at completion and review read. Cancellation, erasure, missing
records, expiry, source edits, configuration change-back or row replacement
invalidate effective verification and disclosure confirmation. Renewing requires
a new attempt and a new immutable review, with fresh exact-file disclosure
confirmation; previous consent never transfers.

This is a bounded point-in-time provider observation of one path, not a lock,
commit-signature attestation, alias/dependency closure proof, local registry or
storage collision proof, preview-output validation or future write authority.
All reviews remain `publishable: false`. The existing Review publication flow uses this observation automatically.
Future publication must independently
check expected head, perform normal expected-head updating and satisfy admission,
quarantine and activation requirements. An absence proof neither installs nor
releases quarantine.

Protocol references: [repository hash algorithm](https://docs.github.com/en/rest/repos/repos?apiVersion=2026-03-10#get-the-hash-algorithm-for-a-repository)
and [exact reference](https://docs.github.com/en/rest/git/refs?apiVersion=2026-03-10#get-a-reference).

`read_review` exposes `remote_base_verified` as the effective current Boolean,
computed solely by the server. It is false for legacy or stale reviews. The
immutable snapshot's evidence describes its creation-time observation and must
not be used on its own as current verification authority.


## Durable preparation in Review publication

**Review current source**, and an actual change to the audience selector, each
admit one explicit operation. The browser supplies a random UUID, revision and
audience; the server resolves the complete single report directory and current
candidate. Migration 0019 adds `ReviewPreparation`: an immutable encrypted
request (audience, candidate identity/binding and verification digest), revision/work and
verification foreign keys, state, and the resulting immutable review link.
Verification quotas bound operations too: 32 retained per chat, 1,024 per
organization and 32 globally pending/running checks. Verification retention
cascades to operations; source/chat/account/tenant erasure does likewise.

Admission persists operation and verifier in one transaction and returns HTTP
202 with the operation UUID and an authorized root-relative status URL. No
request, status read or file read performs external IO. The browser keeps only
the UUID in session storage, scoped to the chat and work item. Lost create
acknowledgements use a SQL identity lookup; they never repeat admission or use a
latest-completed review as evidence of that request. Reload/reopen restores the
saved identity. A fresh tab can discover the most recently admitted operation
from a bounded metadata list; separate tabs retain their own identities.
After an explicit admission rejection, an authorized lookup checks that exact
UUID. An existing operation still recovers normally; only confirmed absence
restores the earlier saved identity for reopening. Unknown responses keep their
new identity and do not fall back to an earlier review.

Review admission, confirmation and cancellation may retry a known rolled-back
local transaction after private-storage lock contention. These server retries
are limited to ten, with 50 ms pauses inside a one-second retry window. Each
attempt rechecks current authority. Other failures and unknown outcomes are not
retried, and the browser does not resend the write.

`apps.assistant.review_preparation` runs a dedicated runner-role thread after
the worker heartbeat. It honors `TRELLUM_RUNNER_POOLS` through the work's studio
pool; coordinator-only workers and `runworker --once` start no review poller.
Each tick selects at most two pending operations in SQL, reconstructs current
authority and candidate selection, and invokes the existing fixed verifier
outside transactions. Internal verifier rows without explicit review operations
are never dispatched. Successful stored verification can finish local review
creation after restart without another network call. A short transaction
rechecks current inputs, creates the schema-2 snapshot and links it atomically.
Concurrent ticks/materialization are harmless. Temporary private-storage lock
contention leaves an operation intact. Claimed expired attempts are terminal;
there is no automatic network replay.

Shutdown sets a trusted cancellation event consulted by process supervision.
The worker waits up to 30 seconds for the review thread. The supervisor kills
and reaps the child before releasing its process reservation; the thread closes
its database connections when it finishes. If a stalled read prevents shutdown,
the wait ends with a warning and retains unconfirmed reservations. The timeout
does not prove termination. Erasure does not release a held process slot.
Mutating operation and attempt transitions audit identifiers and sanitized states, never source,
credentials or provider error bodies.

Checking and unsuccessful checks preserve source, Chat and existing reviews.
No provisional snapshot is automatically created. Legacy source-only reviews
remain readable with their original disclosure semantics; a failed new check
does not downgrade an earlier schema-2 review. Cancellation revokes evidence,
fences late materialization and erases that operation's review/confirmation.
No new review can resurrect a cancelled operation.

The UI displays checking, current path absence, unsupported configuration,
collision, failure and expired/changed evidence. A verified-additions heading
uses only the current server `remote_base_verified` Boolean. Expiry removes
that claim and invalidates confirmation. A new explicit intent is required for
renewal; polling only reads status and pauses while hidden or unmounted. Every
new review identity/digest clears file receipts, source view, acknowledgement
and confirmation display. Source-only native build evidence remains distinct
from native builds with private query snapshots. Neither means complete output
validation. Consent remains explicit broader repository access, and every
review remains `publishable: false`.

### Native output and internal admission

New schema-3 reviews may bind `installed_native_validation_v1` output from the
existing durable private preview preparation. The fixed installed worker validates
native input, reconstructs the document and checks its installed executable asset
manifest. The stored output has a nullable versioned contract and content digest;
legacy null values provide no validation evidence. The review binds the exact
output/preparation, candidate/revision/binding, byte count, digest and renderer.
Reads recheck current candidate/source authority, preparation success, output
integrity and installed renderer. Installation inspection happens before mutation
transactions. A later preparation never changes an existing review or its consent.
Schema-1 and schema-2 snapshots retain their historical meaning.

Automatic review preparation requests the existing native preparation when the
trusted installation and capacity are available, and waits for that exact job.
Missing, failed or unavailable native validation still permits source review and
explicit disclosure confirmation. Source-only and private-snapshot-assisted input
labels remain distinct from native output validation. All review responses still
return `publishable=false`.

Cancellation or a failed review operation cancels only its dedicated unfinished
preparation. This remains possible after source access is revoked. A running
preparation retains its reservation until its supervisor confirms termination;
late output cannot complete a canceled job. Finished private previews and Keep
pins remain available under their existing source permissions.

If native preparation finishes while its output evidence is being read, review
completion defers to the next pass to resolve the successful output. An already
finished output that fails validation still produces an unverified source review.

`apps.assistant.publication_admission.admit` owns admission for the trusted
explicit browser Publish adapter. Agents, Keep, disclosure confirmation and
automatic review never invoke publication admission. It admits only a current,
confirmed schema-3 review with preserved-directory source-only build evidence,
validated native output, fresh remote proof and exact current source, author,
chat, destination generation, expected parent and audience. Snapshot-assisted and
legacy evidence cannot be downgraded into eligibility.

Admission owns its outer commit. Lock order is Git synchronization session lock,
studio safety session lock, nonblocking private-content transaction lock, then
nonblocking repository row lock. Bounded local filesystem collision inspection
runs under the session locks before the transaction. The transaction rechecks
current bindings and records encrypted immutable intent, permanent independent
receipt and permanent quarantine together; failed audit acknowledgement rolls all
three back. Session locks remain held through commit. No network, subprocess,
Git transport or renderer execution occurs in admission.

Intents expire after at most five minutes and have session/organization count and
byte bounds. Authorized status rechecks private eligibility; cancellation or
bounded expiry cleanup erases private intent only. Exact live identities are
idempotent; changed inputs, cross-chat identities, expired/cancelled operations
and same-target alternatives refuse. Receipt and quarantine contain destination,
hash and attempt identities, no source/result/transcript bytes or credentials,
and survive private, account, tenant and repository erasure. There is no attempted
commit hash at admission, fence release or activation. A receipt never
recreates erased consent or authorizes a future write without current private
authority.

## Internal one-shot publisher

`apps.assistant.publisher` provides explicit internal `prepare`, `run_once`,
`status`, `cancel`, `recover` and `reconcile` services. The explicit private
browser queue below is their only automatic dispatch adapter. Agent tools and
MCP cannot invoke publication or issue approval. All
review responses still say `publishable: false`; repository success is never
live activation and never releases `SourceQuarantine`.

`prepare(intent_id, **context)` reauthorizes the immutable admission, current
source/disclosure/native output and configured HTTPS token. It obtains the Ref
node from the immutable repository node, qualified branch and expected head,
then reads complete bounded root/reports trees. It verifies their Git SHA-1
object hashes and computes the exact resulting tree locally. Only the approved
UTF-8 bytes in new regular files under `reports/<slug>` become base64 additions;
unrelated tree entries and modes are preserved. Unsupported names/layouts,
non-SHA-1 repositories and missing/unsupported authentication refuse explicitly.
No source is imported or executed.

An immutable encrypted `PublicationPlan` follows intent erasure. A separate
permanent content-free `PublicationAttempt` binds its digest, expected parent
and resulting tree, repository/ref identities, receipt/quarantine generation,
portal actor and fresh opaque marker. The actor is internal provenance, not
report ownership. GitHub determines Git authorship from the configured token.
The commit OID is unknown until GitHub creates it.

`run_once` claims a prepared attempt with a durable lease and independent global
execution reservation (two slots). It repeats remote absence/head checks and
current local authority before committing a dispatch permit and its audit
acknowledgement. This commit is the local authorization linearization point.
Only then can a fixed trusted subprocess issue **one** `createCommitOnBranch`
mutation, using `branch.id`, `expectedHeadOid`, approved additions and no
deletions. `clientMutationId` is an echo, never a server idempotency guarantee.
A dispatch permit is permanently spent even if the process crashes before
sending. No transaction spans network/process work.

The isolated standard-library transport pins validated public DNS answers to
`api.github.com` with TLS hostname validation. It uses no redirects, proxies,
ambient GitHub login, credential helpers or retries. The current configured
nonempty token travels only in private in-memory pipes. Per-process wall/CPU,
address-space, request, nesting, header/wire/input/output and tree/history
bounds apply. The parent independently kills and reaps the fixed worker before
releasing its durable reservation. Lease expiry or loss of a controller does
**not** release an orphan reservation. If termination cannot be established,
capacity remains occupied; there is no online force-release API. Operator
cleanup requires independently establishing termination first.

Cancellation/erasure before the permit blocks dispatch. Afterwards it stops
work best-effort but cannot recall an accepted GitHub request. Validated success
is retained independently of private approval; malformed/lost responses,
transport failure after permitting and crashed permits remain `unconfirmed`.
Expired/replaced workers cannot record stale completion state.

`status` is a local read and performs no cleanup or remote IO. `recover` changes
only bounded expired local attempt state; it never sends a mutation or frees
unproven process capacity. `reconcile` requires fresh current developer/action
access and the same repository configuration/credential generation and fence,
including after private erasure. It uses one fixed read-only query for at most
32 reachable history commits and verifies immutable repository/ref, exact
parent/tree/message/marker and actual commit OID. Branch advancement can prove
historical success. A later rewind does not erase an already observed success;
the current branch head and historical success are separate facts. No match,
exhausted/truncated/inaccessible history, or a branch still at its original head
never proves that a delayed write cannot succeed and never enables resubmission.
There is no renewal, replacement or second attempt for an existing receipt.

Tests use synthetic provider responses and local processes. They establish no
live GitHub integration, arbitrary-code containment or runtime readiness.


## Explicit private browser publication

After reviewing every exact selected file, the author confirms broader repository
access. This saves disclosure consent only. The separate **Publish to repository**
action is enabled only for a current confirmed schema-3 review, source-only native
build and validated output, verified unused remote path, supported configured HTTPS
token, and current author/source/destination policy. Historical snapshots retain
`publishable=false`; the browser receives a separate current eligibility field and
readable unavailability reason. Missing evidence is never inferred from a preview
label, cached branch head or runtime availability.

The cookie-session developer POST at `reviews/<review>/publish` requires CSRF,
full-studio visibility, an explicit action, bounded operation UUID, exact digest
and purpose-specific signed token. The token binds actor, originating private Chat,
studio, signed-in browser session and exact review/digest. Impersonation and API-key
requests are refused. GET, source review, confirmation, Keep and preview cannot
create dispatch authority. Reports remain studio-owned; the actor is audit provenance.

Admission commits the private `PublicationOperation` queue record, encrypted intent,
independent permanent receipt, quarantine and audit acknowledgement together under
the existing session-lock/outer-commit contract. Neither preparation nor remote IO
runs in the request. `202` returns a stable operation ID and authorized status URL;
it does not mean published. Exact duplicate submissions recover the same operation.
Changed identities/session bindings refuse; internal intents cannot be upgraded to
browser dispatch records. Retention is bounded to 32 operations per private Chat
and 1,024 per organization, in addition to admission's pending/byte quotas.

`publication_operations.process_next` selects at most two due UI records per tick,
filtered by runner pool. Coordinator-only and diagnostic `--once` workers start no
publication thread. Private queue claims have a three-minute lease and delay
contended work. Engine process slots remain independently authoritative. Source,
actor, consent, destination and the originating authenticated browser session are
rechecked before preparation and the final one-use permit. Shutdown stops further
dispatch and uses the engine's bounded supervisor; no lease-only capacity release
is introduced. Arbitrary internal intents and prepared attempts are never scanned
for dispatch.

Local status and cancellation require fresh full-studio access and original
work/actor/Chat ownership. They do not load source, reconstruct consent or perform
remote IO. Completed/uncertain outcomes remain readable after review or intent
expiry/deletion while the originating private work remains. The nullable review
reference is deliberate. Private work, Chat or account erasure deletes the private
operation and browser session binding; independent permanent engine facts and
quarantine remain. Guessing a permanent attempt ID grants no browser lookup access.
Cancellation remains available after source/action-policy revocation. Before a
permit it prevents dispatch; afterwards it is best-effort stopping, never an undo
claim. Factual success and uncertainty take precedence over a stop request.

Unconfirmed operations schedule at most eight read-only history checks, with
exponential delay capped at five minutes. Exhaustion or unavailable current recovery
authority stops scheduling without turning absence into failure or issuing a new
mutation. Successful facts survive later branch rewinds. No renewal, replacement,
activation or automatic report execution is available for a recorded destination.

The existing plain-text review pane uses shared `.ui` controls. It preserves the
Chat/report tabs, drafts and displayed source while actions and status reads occur.
Reads are abortable, reject stale replies, and pause when hidden or unmounted.
Only bounded operation UUIDs are stored in session storage. A lost admission response
is resolved by reading that exact identity; the browser never reposts an unknown
write or invents a second UUID. Unavailable lookups retry with bounded backoff.
A completed admission rejection is remembered separately by UUID. Only a fresh,
authorized work-status read proving that no operation exists can restore the
current review for another explicit action; revocation or unknown outcomes
cannot clear that identity. Queued, checking, publishing, refused, expired,
cancelled and unconfirmed are distinct from verified **In repository · not live**.
Tests and visual captures use synthetic configured credentials, renderer and remote
transport evidence; they establish no live provider integration or runtime readiness.

## Existing native report replacement

Schema 4 reviews are separate from add-only Git publication. The current
full-studio developer imports exact current repository source into their own
private workspace, explicitly builds under an available qualified runtime, then
chooses **Prepare replacement review**. The durable adapter waits for the
existing native preview preparation and calls `prepare_replacement`; it never
admits a build, model request or query itself. Import/build/review freshness is
not renewed by opening or polling the view.

Review every exact file and confirm the unchecked repository disclosure box.
The separate **Use repository source for replacement** action approves the
current report replacement. It does not write Git or create a PublicationAttempt.
The existing Report identity, slug, audience and access remain unchanged. Lost
responses reconcile the exact durable operation; no browser mutation is replayed.
Changed source, access, receipt or expired evidence requires fresh deliberate
admission. Edited and snapshot-assisted replacement remain unsupported.
