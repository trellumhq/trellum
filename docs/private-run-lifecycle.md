# Private Chat run lifecycle

Private source execution uses `run_private_source(work_id, revision_id, kind)`.
It accepts only the latest immutable revision in the caller's own full-studio
conversation. Snapshot inputs come exclusively from that revision's retained
provenance; tool arguments cannot supply or replace input data.

`apps.assistant.private_runtime.get_runtime()` returns `None`. There is no
settings, request, provider, dynamic import or evidence-file activation path.
The internal admission and worker callables accept an explicitly injected
trusted controller for testing. `AnalysisController.prepare_revision` performs
bounded input preparation and availability verification before admission and
outside database transactions. It retains the existing conformance and
termination authorities. No qualified production runtime or worker is activated.

Admission atomically saves the run, independent capacity reservation, immutable
`PrivateInvocation` acknowledgement, `PrivateRunContinuation` origin binding,
and the conversation's closed provider batch. Every unexecuted call in that
batch receives an explicit deferred error result. Recovery uses the saved
assistant response, original provider fingerprint and private signed state;
it never repeats the provider request or any deferred write. The origin binds
the turn generation, server response nonce, exact tool call and normalized
arguments. Expiration recovery commits outside rejected admission savepoints.
A delayed request checkpoint preserves the admitted durable batch.

`private_runs.process_next(runtime=controller)` is one worker tick: it performs
one bounded controller cleanup/recovery batch and selects at most one accepted
Chat run. No request, tool or status read invokes it. It rechecks current
actor, studio, session, developer, action and source authority. Controller
leases, receipts and output commits recheck authority independently of the
short-lived originating web turn. Claiming is single use; uncertain starts
are never retried. Started capacity survives timeout, expired leases, lost
receipts and erasure until exact trusted termination confirmation. With no
runtime, the worker tick returns without dispatch or preparation.

## Session interfaces

All paths below are relative to `/s/<org>/<studio>/api/assistant/` and require
browser session authentication, the actor guard and full-studio own-chat scope.
Status/cancel additionally require developer and current action authority.
POSTs retain the ordinary CSRF boundary.

- Session GET includes `private_run_pending: {id, status_url}` or `null`.
- SSE emits `private_run_wait` with that same descriptor after admission.
- `GET sessions/<session_id>/private-runs/<run_uuid>` returns bounded run,
  work, revision, kind, state and cancellation metadata, with `202` for
  accepted/running and `200` otherwise. It performs no execution, preparation,
  candidate reads or expiry recovery.
- `POST` to that same path requests cancellation; repeating it reconciles the
  original run. Responses use `private, no-store`. Cancellation of accepted
  work releases unstarted capacity; started work becomes unconfirmed until
  trusted cleanup establishes termination.
- `POST sessions/<session_id>/message` accepts exactly one of `message`,
  `resume_source_query` or `resume_private_run`. New input cannot displace an
  outstanding private continuation. `resume_private_run` is the pending UUID;
  an active run returns `409`, stale/cross-chat input is rejected, and a
  terminal run replaces its exact saved tool response without a user message.

Run states remain `accepted → running → succeeded|failed`; cancellation before
start yields `cancelled`, and uncertain execution/stop yields `unconfirmed`.
Cleanup can resolve unconfirmed capacity without actor/source authority.
Only one resume consumes the continuation. It durably marks provider
continuation as started before making another provider request. A crash or
provider failure before a valid response checkpoint leaves an explicit
unconfirmed continuation fence; it cannot be replayed or silently replaced by
new input. A valid saved provider response clears that fence and uses the
existing provider protocol and tool-batch recovery rules.

## Candidate-reference boundary

A succeeded run must pass `candidate_access.read_candidate(content=False)`
under current authority. The intermediate metadata reference contains exact run, work,
revision, kind, candidate UUID, candidate binding and content SHA-256, with
`status=candidate_reference` and `validated=false`. It contains no guest bytes,
logs, credentials, receipts or provider-private state. Failed, cancelled and
unconfirmed outcomes remain distinct and have no candidate reference.

A terminal metadata reference alone is not answer evidence. Resume now performs
result integration before consuming the continuation:

- Analysis is normalized through `apps.assistant.analysis_results.read_result(candidate, *, studio, actor, session)`
  and compared with the exact candidate/run/work/revision/content binding. It
  accepts only completed, stopped, quarantined analysis candidates, authorizes
  the current owner/org/studio/originating chat and inherited source/report
  policies before decryption, freshly checks authority and binding after
  normalization, and raises a fixed `PermissionDenied` on any invalid or
  unavailable case. The saved tool result changes to
  `status=analysis_result, validated=true`, meaning typed document validation
  only. It does not validate calculations or semantics.
- For reports, installed-package identity is inspected before entering the
  resume transaction. The transaction admits native preview preparation with
  deterministic key `chat-run:<run UUID>` and saves its acknowledgement with
  continuation consumption. An unavailable installation produces a durable
  `preview_unavailable` result. No status read creates a preparation, and an
  unconfirmed preparation is not automatically replayed.
- The browser receives `private_result` SSE with a small descriptor, also saved
  on the exact originating tool entry for restoration. Analysis descriptors
  contain an authorized normalized-read URL; report descriptors contain only
  preparation/work/revision metadata. Native documents and source do not enter
  model evidence. Only validated native content delivery makes the pane ready.

## Typed result reads and bounded replay

`GET sessions/<session_id>/results/<candidate UUID>` is browser-session-only,
actor-guarded, full-studio own-chat scoped and `private, no-store`. It returns
only the normalized data document, never raw candidate bytes or model-provided
identity/provenance. It requires a result reference already disclosed in that
conversation and freshly checks the exact encrypted candidate and its lineage.
POST is unsupported. Existing CSRF gates on all mutations are unchanged.

The transcript and session retain small immutable references, not another copy
of table cells. At most 32 result references may be disclosed per conversation;
further run admission requires a new conversation. All reference dependencies
remain authorized even after results leave the current prompt or visible window.
History checks use bulk metadata and receipt queries, without candidate blobs.
Missing candidates, changed bindings or revoked inherited source authority
withhold the conversation, including dependent analytical answers.

Hydration rechecks the authorized encrypted candidate via the typed reader.
Its existing 64 KiB raw, four-table, 200-row/table, 32-column, 4096-cell and exact
finite numeric limits remain unchanged. Normalized browser envelopes include
JSON escaping and are capped at 400,000 bytes. The browser retains every disclosed
result's place in the transcript, with at most four hydrated analysis cards.
Scrolling back automatically reloads older tables under current authorization;
offscreen eviction preserves their space and never removes report actions.
Cells, labels and notes use text nodes and bounded inner scrolling.
Empty rows and NULL have distinct text. Analysis never opens the
report pane and has no Keep or report-source control.

Provider evidence is transient system data, never fabricated provider tool
messages or a durable raw-result store. It considers the latest four result
references with a 192,000-byte evidence budget including data-frame escaping
and conservative reference overhead; the existing evidence catalog
is separately capped at 32 references/48,000 bytes. Oversized table evidence
is withheld rather than truncated. Each exploratory table reference binds the
candidate, run, revision, content binding and ordinal, so duplicate labels and
reused provider call IDs cannot alias it. Claims still resolve exact scalar
cells through `submit_answer`; generated observations cannot establish a
complete total, canonical definition, calculation correctness or business,
period, filter, grain or unit semantics. Unknown checks remain unknown.

## Browser reconciliation

The existing source pending controller also handles `private_run_wait` and
`resume_private_run`, keeping one abortable bounded read per region. Hidden
and unmounted views pause reads; restored views reconcile saved session state.
A lost resume response triggers a session GET before any retry, with no replay
of the original message. Session GET additionally exposes
`private_continuation: {id,status_url,state: in_flight|unconfirmed}` while the
provider continuation fence exists. In-flight work is observed; unconfirmed
provider continuation is never resubmitted. Successful streamed delivery is
retained during reconciliation so table focus and local scrolling survive.
Stop requests run cancellation
while the run is pending; leaving a conversation only stops local observation.

New report descriptors open the existing native pane. Restored descriptors
provide an explicit Open report action without reopening a closed pane or
replacing a newer selection. Named tabs, exact-version Keep, mobile Chat/Report
controls and the fixed installed renderer/opaque frame/CSP boundary remain.
The runtime resolver still returns None. Synthetic application integration
and injected native-renderer tests do not qualify production execution.
