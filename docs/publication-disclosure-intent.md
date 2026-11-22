# Single-action report publication

The cookie-session publication flow approves saving the exact reviewed report
files to the configured repository and activating its validated native output
for the exact portal audience. Opening source files is optional. The visible
notice, policy, source/output, destination, audience (including grants), actor,
current authority, chat and browser are signed together. It asserts no source
inspection. A changed notice or binding requires fresh approval.

The compact browser interface uses separate access, disclosure and combined-flow
HTTP contracts. It leaves publishing disabled when the required checks or
dispatch are unavailable. Existing Git-only history and source replacement
retain exact-file receipts and separate legacy consent.
See [Chat interactions](chat-interactions.md#keep-publication-and-recovery).

Within the studio/session assistant API:

- `GET reviews/<uuid>/disclosure` returns bounded disclosure metadata, signed
  approval, dispatch availability, a safe setup reason and the publish URL.
- `POST reviews/<uuid>/publish-report` accepts exactly `operation_id`,
  `approval_token`, Boolean `acknowledged: true` and the exact `policy`.
- `GET publication-flows/<uuid>` reads the owned outcome;
  `POST publication-flows/<uuid>/cancel` accepts an empty object.
- `GET work/<uuid>/publication-flow` discovers the newest owned combined flow
  as `operation`, or null. The database selects one row; per-chat operation
  admission is capped at 32. A missing result does not authorize a replacement
  UUID or another write after an uncertain request.

These routes require cookie authentication, current studio access, CSRF for
writes and an owned private conversation. They reject impersonation and never
accept actor/studio/browser authority from JSON. Before each write permit and
activation, services check the original authenticated session, current session
security and MFA policy, source/output, renderer, destination and current role
and action policy. Unsupported repository credentials or missing validated
renderer output fail closed. No runtime configuration is changed by publishing.
Audience grant IDs are decimal strings in HTTP responses so the browser retains
their full database identity. Immutable review, approval and publication records
keep their original representations and bindings.

The token expires after 15 minutes. The approval and Git intent expire within
five minutes or the original review deadline, whichever is earlier. Admission
holds the established installation, private mutation and repository locks and
commits approval, logical storage acknowledgement, quarantine, permanent
receipt and durable publisher queue together. A 202 response means a real
operation was admitted, never just an approval record. Repeating its exact UUID
and signed approval recovers that operation without a second admission or write.

The existing publication runner consumes the durable queue. The one-attempt
publisher retains its permit fencing, exact provider evidence, subprocess
bounds and storage reservations. Confirmed exact Git success and an indexed durable
continuation marker commit together: after restart the worker admits local native activation
without executing Git again. Activation revalidates the original combined
approval and all current authority. Its deadline never exceeds the original
approval or review deadline. Neither retries nor recovery renew authority.
Unknown writes use read-only reconciliation; they never repeat the mutation.

Statuses are `queued`, `checking`, `publishing`, `activating`, `succeeded`,
`saved`, `unconfirmed`, `refused`, `expired` or `cancelled`.
`repository_saved` requires exact confirmed successful Git evidence. `live`
requires an accessible actual native artifact; availability retains report
access, hidden, expiry and payload-removal facts. Confirmed save without live
activation is `saved`, not published. A fresh separate activation recovery token
is exposed only when the existing activation validator currently permits it;
recovery is not always available. Cancellation serializes with local permits
and activation. A write already accepted remotely can still be confirmed saved;
cancellation does not undo it or erase an activated studio report. Closing a
view does not cancel anything.

The immutable operation policy discriminates this flow from historical
publication. Existing encrypted intents with no combined approval keep the
legacy exact-file confirmation and separate activation semantics. Neither policy
manufactures `SourceDisclosureConfirmation` nor upgrades another consent.
Legacy regeneration/replacement continues independently and claims no new Git
save. Review/private-content erasure removes transient authority and payloads;
permanent Git receipts, quarantine and uncertain external reservations retain
cleanup and reconciliation facts. Activated studio artifacts survive removal of
the private review, subject to normal report access and retention.
