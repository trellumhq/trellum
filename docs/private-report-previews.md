# Private report preparation and Chat delivery

Full-studio Chat shows a metadata-only overview of its private work. Ordinary
answers and ad hoc tables remain in the transcript. A prepared native report
opens beside Chat, with a named tab per work item. Phones use Chat and Report
navigation; switching does not submit or erase the conversation draft.

Keep pins the displayed immutable prepared output and its source revision in
the originating chat. Later source edits and preparation do not move that pin.
The overview identifies both the current source revision and the kept version,
and can reopen the latest preview or a different kept preview. Discard removes
the whole work lineage after explicit confirmation. Kept work retains the
existing conversation-deletion safeguard. None of these operations writes Git.

## Preparation boundary

`apps.assistant.private_preview.admit(candidate, idempotency_key=..., studio=...,
actor=..., session=...)` admits only an already stored, stopped-run candidate.
It does not enable analysis or supply a runtime/conformance authority.
`run_once()` is consumed by one dedicated thread per existing runner process;
coordinator-only workers do not render. No new execution API or assistant tool
is exposed. The portal image builds the matching standalone Trellum wheel from
the same source and installs its core dependencies under the shipped constraints
in `/opt/trellum-preview`. This separate Python 3.12 virtual environment is owned
by root and has no writable files or symlinks. Web admission/delivery and every
control-worker role resolve this same fixed installation, independently of
portal source imports. Package metadata and package version must agree with
the portal version. There is no executable, path or source fallback setting.
The separate report-build runner image and role dispatch remain separate.

Admission, claim, completion and delivery independently resolve the current
owner, full-studio role, private session and actual source-query policy pins.
Candidate source revision/hash, successful run, stopped receipt, request/input
manifest, quarantine and result-byte hashes must agree. Candidate JSON remains
`candidate_unservable`; no candidate-content route exists. Only the encrypted
prepared output has a browser delivery adapter.

The fixed command runs `python -I -B -m trellum.preview.worker` from the installed
package, inside Bubblewrap's separate user/PID/network namespaces. It mounts
the copied interpreter, required system library directories, base standard
library and installed virtual environment read-only. In `python:3.12-slim`,
the base standard library lives at `/usr/local/lib/python3.12`; the copied
interpreter needs `libpython3.12.so.1.0` beside its runtime libraries. The image
copies that library into the fixed venv. The base interpreter's site-packages
are hidden, and neither the whole `/usr/bin` nor `/usr` tree is mounted;
report/project/source paths and the host home are absent. It clears the
environment, disables user-site/PYTHONPATH influence, uses a temporary working
directory and has no generated imports, project discovery or plugin selection.
Only native package data validation/reconstruction runs there. The environment
contains fixed locale/PATH, temporary PWD and single-thread BLAS settings, not portal/provider,
Git or database credentials. These are local process-profile properties, not
qualification of an analysis execution runtime.

Ceilings are 8 MiB input, 16 MiB stdout/envelope, 16 KiB stderr, 1.5 GiB address
space, 20 CPU seconds, 64 descriptors, zero core/file-output bytes and a hard
25-second wall deadline. Namespace setup has a finite 4096-process UID ceiling;
the fixed entrypoint lowers it to 16 before reading candidate input. A separate
watchdog kills and reaps the process group even if the policy-checking thread
stalls. The private PID namespace also removes descendants. Errors crossing the
boundary use fixed messages; raw candidate, validator/error-body and stderr
bytes are never returned.

## Operator readiness

Inspect the fixed installation in the web environment, which does not execute
the renderer. Run the execution check in each control worker that renders:

```sh
# Web: installation identity only; returns installed, never ready.
python -B -m apps.assistant.preview_readiness --installation-only
# Rendering worker: actually exercise the fixed namespace profile.
python -B -m apps.assistant.preview_readiness
# Equivalent worker command when Django settings are configured:
python manage.py preview_readiness
```

For Compose, `docker compose run --rm --no-deps web python -B -m
apps.assistant.preview_readiness --installation-only` inspects a disposable
web-role container. The management command also accepts `--installation-only`.
Run the full check in the rendering worker's actual runtime policy. Web and
coordinator-only roles do not need permission to create renderer namespaces.
The command requires no
database connection, provider call, candidate report or new HTTP route. It
prints one bounded JSON object. The full check exits zero only for `ready`;
the explicit installation-only check exits zero for `installed`, which does
not establish execution readiness. Compare the
`fingerprint`, `profile` and `version` across roles. Metadata inspection alone
never returns ready: a fixed synthetic native document must traverse the real
namespace profile and installed worker, including its installed script manifest
and deny-network CSP. No arbitrary command or report import is accepted.

States distinguish `installation-missing`, `installation-incompatible`,
`installed`, `profile-unavailable`, and `ready`. `check-timeout` and `check-unavailable`
retain an explicit failed check. The CLI has a 35-second deadline including
installation inspection; rendering retains its independent 25-second watchdog,
bounded pipes and kill/reap cleanup. Output contains only state, reviewed
identity fields and an optional fixed diagnostic reason, never document content,
raw stderr or filesystem errors. A recognized Bubblewrap namespace denial adds
`"reason": "namespace-creation-denied"` to `profile-unavailable`. This identifies
the failing setup step; it does not attribute the denial to seccomp, AppArmor or
a particular kernel setting, and does not change the failed exit status.

The profile requires `/usr/bin/bwrap`, `/usr/bin/prlimit`, Linux unprivileged
user namespaces and permission to create nested mount, PID, network, IPC and UTS
namespaces under the active container runtime, seccomp and Linux security policy.
The image provisions Bubblewrap and util-linux, but does not grant capabilities
or change those host/runtime policies. Docker's default restrictions can reject
namespace creation with `No permissions to create a new namespace` or
`Operation not permitted`; that is `profile-unavailable` when no confined sibling
isolation boundary is available, even when the wheel itself renders correctly
outside the profile. On a standard Docker worker with Docker socket access and
the immutable `/opt/trellum-preview` installation, the renderer can fall back
to a throwaway sibling container of the worker's exact verified image digest
with `network_mode=none`, read-only rootfs, masked `/app` and base
`site-packages`, `cap_drop=ALL`, `no-new-privileges:true`, default Docker
seccomp and AppArmor, no mounted volumes, non-root UID 10001 and the same
resource/time ceilings. Do not disable seccomp/AppArmor or
use privileged mode to obtain a passing check. Until the actual probe passes,
trusted preview execution remains unavailable. This check does not qualify
OpenSandbox or the AnalysisController for arbitrary Python execution.

## Durable lifecycle and storage

Preparations carry a candidate-scoped idempotency key and exact binding hash.
Pending jobs expire after five minutes. Claim issues a one-use UUID lease for
35 seconds; expired or cancelled work is never silently replayed. The worker
checks cancellation, erasure and current source authority during rendering and
again before committing immutable output. Package/filesystem/process operations
occur outside service database transactions.

Independent reservations impose limits of two outstanding preparations per
chat, four per organization and sixteen across the instance. Worst-case output
bytes and a record are reserved transactionally against the existing private
work chat/org storage limits, including concurrent source/candidate writes.
Preparation history is bounded to 8192 records per organization. A started
reservation survives lease expiry and content/account erasure until its owning
supervisor has killed and reaped its process. A crashed worker leaves capacity
reserved and its lease becomes unconfirmed; time alone never releases it.
Such orphan reservations require operator reconciliation with independently
verified process termination. There is no automatic uncertain re-execution.

Prepared output uses the shared encryption field and rotation discovery. It
cascades with the candidate/work and follows existing temporary-work retention;
kept work retains its lineage until deliberate discard or account/studio/org
erasure. Personal-data erasure previews count preparations and prepared output.
Metadata lists use SQL pagination at 25 and correlated metadata subqueries.
Source-query and grant authority is rechecked in bulk for the page before any
title or preview identifier is returned; source, candidate, output and transcript
blobs are not decrypted. A revoked dependency blocks the private overview.

The renderer fingerprint includes the fixed profile/protocol, Python version,
copied interpreter/library and venv configuration, every installed Trellum
source/asset file and installed dependency RECORD identities. Compiled caches
are excluded so portal/worker import history cannot change identity. A package change, including a same-version rebuild, invalidates old prepared
output at delivery and Keep. A new preparation with a new request key is
required; a ready row is never automatically relabelled with a new fingerprint.

## HTTP and browser contract

The session-only `/api/assistant/sessions/<id>/work`, candidate preparation and
preview adapters retain CSRF, current request access and private-chat gates.
API keys and MCP cannot use these adapters. Preparation returns `202` with a
status URL; only a freshly authorized ready job supplies a JSON content envelope.
Responses are private/no-store/nosniff. There is no executable same-origin HTML,
data URL or browser route for raw candidate bytes.

The client places the envelope's HTML in an `iframe srcdoc` with exactly
`sandbox="allow-scripts"` and `referrerpolicy="no-referrer"`. It grants no
same-origin, popup, form, download or top-navigation permission. The document CSP
denies network, connect, object, base, form, frame, worker, font, media and image
destinations. Executable scripts are authorized by SHA-256 hashes of the fixed
installed asset set; style permission supports the reviewed native inline styles.
There are no host postMessage handlers or integration capabilities.

`trellum/preview/script-hashes.json` is the package-owned executable manifest.
The fixed worker verifies it against reconstructed scripts. The Chat response
adds only those installed hashes to its own script policy so native srcdoc can
work under an enforced inherited parent CSP. Global portal and report CSP
definitions stay unchanged. Changes to private renderer code/assets must update
the hash manifest and its tests together.

The native Source footer popup is blocked. Trusted surrounding UI exposes a
usable Source link and the installed AGPL licence text, independently of report
input. Frame content and licence payloads are released before chat/revision
switches, permission loss, hidden-tab suspension and page departure. Late reads
cannot remount an older identity's data. Report/work polling keeps one request
per region and stops when irrelevant/hidden. Rendered content is never stored
in localStorage or sessionStorage. Unknown write outcomes are explicit and
never automatically replayed.

Tests use synthetic candidates through trusted test setup. The Chromium journey
checks native filtering/KPI/table behavior, two report tabs, Keep/reload and
browser restrictions. Heavy tests additionally exercise mobile, delayed replies,
concurrent capacity/storage admission and the actual fixed installed process.
Temporary installed test packages do not alter the shared environment or
qualify an analysis runtime.

## Expired generated data and regeneration

An expired preview says “Generated data expired. Your source is saved.” Keep
continues to identify the original source revision and preview tombstone. An
owning developer can choose **Regenerate / Open in Chat** to attach authorized
retained work and append an unsent request to the existing composer. Existing
unsent text is preserved; nothing is sent automatically. Revoked inherited
source pins refuse the context instead of copying it into a new authority.

Regeneration uses current data. Fresh queries, revisions and runs require
ordinary explicit Chat authoring with new identities. Missing recipes, changed
schema or unavailable inputs need selection or source repair. The ordinary
execution runtime remains unavailable by default; retaining source does not
supply execution authority.

## Docker worker recovery

Workers sharing a Docker daemon identify their own private guests using the
configured database host, port and name, the data volume or bind path, and the
runtime deployment ID. Rotating database credentials preserves that identity.
Drain active executions before changing those identifiers. A worker can clean
up a pre-upgrade guest when its execution and attempt match a local reservation.
Unidentified pre-upgrade guests require operator inspection.
