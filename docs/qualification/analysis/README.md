# Analysis worker qualification kit

This kit prepares an **unqualified proposal**. It does not enable analysis,
produce `ConformanceEvidence`, implement a production adapter, sign evidence,
or change controller, lease, receipt, authorization or output-release behavior.
All eleven existing `Control` values appear in its report with separate trusted
evidence requirements. Guest output, source inspection and fake tests are
observations only. Missing, skipped, unavailable or failed controls remain
unverified; there is no overall pass path.

## Offline commands

From the repository with its installed Python environment:

```sh
python -m apps.runner.analysis_qualification
python -m apps.runner.analysis_qualification prepare
python -m apps.runner.analysis_qualification inspect --profile /operator/reviewed-candidate.json
python -m apps.runner.analysis_qualification prepare --profile /operator/reviewed-candidate.json
python -m apps.runner.analysis_qualification probe --profile /operator/reviewed-candidate.json
```

The first two print a report to stdout. The next two read at most 16 KiB of
explicit local JSON from a regular file, rejecting links, devices and FIFOs;
prepare also prints the fixed Engine create proposal.
The last command **always refuses with exit 2**, including with a valid profile.
No command connects to Docker, looks up a network address, launches subprocesses,
starts containers, downloads, installs, writes configuration or changes policy.
Shell redirection, if desired, is an operator-controlled file write.

`candidate.json` is the actual proposal template. Its null identities deliberately
fail validation. Copy it outside the repository and supply reviewed worker and
attempt namespace IDs (`tq-` followed by 8–48 lowercase letters/digits/hyphens),
exact Engine version, runtime binary SHA-256, worker configuration hash, reviewed
security-policy hash and approved probe image `repository@sha256:…`. A source
commit is not a binary hash. No image/binary digest is supplied or invented here.
The local Unix socket path must match exactly; no TCP/SSH/auto-discovered endpoint.
The socket must be restricted to the dedicated trusted worker, never web,
coordinator or guest. Hashes in a JSON file do not authenticate anything: later
operator review and trusted measurement must bind them to deployed state.
Unknown keys, mutable image tags, arbitrary commands, environment, mounts,
network modes, devices, capabilities and security overrides are rejected.

## Runtime/API proposal

Use the existing pinned `docker==7.1.0`, explicitly negotiated/checked Engine API
**1.45**, no `version=auto`, no SDK service inside the guest. The operator must
select a supported, patched Engine build and bind its exact version/configuration;
API 1.45 is the request schema, not approval of an old Engine installation.
[SDK 7.1.0 HostConfig source](https://github.com/docker/docker-py/blob/7.1.0/docker/types/containers.py)
and [container APIs](https://github.com/docker/docker-py/blob/7.1.0/docker/api/container.py)
expose `runtime`, `read_only`, `tmpfs`, `ulimits`, `network_mode`, `cap_drop`,
`security_opt`, `mem_limit`, `memswap_limit`, `nano_cpus`, `pids_limit`,
`shm_size`, create/inspect/kill and archive transport. The
[exec API](https://github.com/docker/docker-py/blob/7.1.0/docker/api/exec_api.py)
provides fixed local control commands without guest networking. Do not use
`containers.run()` with implicit pulling or proxy environment injection.

The proposed stable gVisor release is
[release-20261109.0](https://github.com/google/gvisor/releases/tag/release-20261109.0),
published 2026-11-11, not a prerelease. Its annotated tag object
`efbb82e2bc995371d66c2a12e2f0a429297a59c5` resolves to source commit
`a0e6be6fb5e03d8ebea13592f36a097c7e9a41b9`.
Operators must verify official release provenance, architecture-specific release
archive/checksums and the extracted binary plus accompanying release files before
installation. No binary was installed or approved by this kit.

`daemon.proposal.json` is a fragment for a **dedicated qualification worker**,
not a configuration to copy over a running daemon. Source-pinned
[runsc configuration](https://github.com/google/gvisor/blob/a0e6be6fb5e03d8ebea13592f36a097c7e9a41b9/runsc/config/config.go)
supports `--network=none`, `--overlay2=none`, `--host-settings=check`
(no automatic host tuning), `--host-uds=none` and `--host-fifo=none`; neither option acceptance nor
runtime name proves effective enforcement. Preserve daemon defaults and security
profiles. Missing, mismatched or unknown runtime fails closed; never fall back
to runc. No default runtime change is proposed.

The fixed request uses UID/GID 10001, NNP, cap-drop ALL, read-only root, network
none, no log driver, one CPU, 512 MiB memory with no extra swap, host PID bound
128 (runtime overhead only), hard/soft guest NPROC 64, NOFILE 64, CORE 0.
`/work` proposes 48 MiB/3072 inodes; shared memory proposes 8 MiB, leaving only
8 MiB/1024 inodes for **all** other writable mounts and overhead. This is
incomplete and blocked: Engine `ShmSize` does not set an inode quota, nor does
this request establish limits for implicit `/dev`, generated `/etc` files,
proc/sys or runsc overlays. There is no invented mount override to hide this.
[Stable tmpfs source](https://github.com/google/gvisor/blob/a0e6be6fb5e03d8ebea13592f36a097c7e9a41b9/pkg/sentry/fsimpl/tmpfs/tmpfs.go)
parses `size`/`nr_inodes` internally, but the OCI mount path filters out
`nr_inodes` as described below. Neither explicit nor implicit inode ceilings
are established by this proposal. [Stable OCI rlimit loading](https://github.com/google/gvisor/blob/a0e6be6fb5e03d8ebea13592f36a097c7e9a41b9/runsc/boot/limits.go)
applies specified limits over defaults; effective thread/fork/exec enforcement
remains a measurement gate, including concurrent Engine exec entrypoints.

## Ordered feasibility gates and probe commands

**No real probe command is enabled in this increment.** After operator approval,
a real deadline-enforcing Engine transport, durable intent journal and independent
host observer must first be reviewed. `Rehearsal` exercises injected boundaries
only: create intent, bind immutable identity, stop before staging/start, kill once,
observe. Its total feasibility budget is at most 300 seconds plus one five-second
cleanup budget; each call is at most ten seconds and bounded by the applicable
absolute deadline. A transport must actually stop I/O at deadline. The fake clock
check after return cannot stop blocked I/O, so it is not advertised as a working
host watchdog. No capacity or outputs are released even on successful rehearsal.

Use one new task-owned namespace per attempt, no user data/credentials, no host
binds, no inherited image volumes or proxy environment, no guest daemon/socket/service.
Image-provided environment must be a fixed reviewed allowlist; Engine `Env=[]`
does not erase image defaults. Reject every unexpected image environment key.
The trusted observer must inspect the effective bundle/image, not only requested
options. Reject privileged/unconfined profiles, extra capabilities, host PID/IPC,
host networking/devices, writable parent paths and unexpected mounts/entrypoints.

1. **Inventory first, no stress.** Verify binary/image/worker/policy identities and
   local endpoint ACL; image config must have no `VOLUME`, secret env, unexpected
   entrypoint or service. Independently inventory every effective filesystem,
   including pseudo filesystems and runtime overlays. Account every writable byte
   and inode within 64 MiB/4096, including overhead. If any implicit mount lacks an
   enforceable ceiling, stop here. `writable_filesystems()` rejects missing budgets
   or missing ENOSPC measurements; it cannot certify inventory completeness.
   The pinned runsc source also filters `nr_inodes` out of OCI tmpfs options:
   `tmpfsAllowedData` omits it, and `ParseMountOptions` ignores the remainder in
   [runsc/boot/vfs.go](https://github.com/google/gvisor/blob/a0e6be6fb5e03d8ebea13592f36a097c7e9a41b9/runsc/boot/vfs.go).
   The proposal's `nr_inodes=3072` therefore does not establish an inode limit,
   even though the internal tmpfs implementation supports that option. This is
   a known configuration gap requiring a different verified storage design.
2. **Input feasibility before user code.** Qualify bounded stopped-container input
   staging with Engine `put_archive` into the intended root and read-only startup,
   root-owned 0444 files and 0555 parents, exact manifest hashes, no credentials or
   host paths. The recipe's baked synthetic canary tests immutable paths only; it
   does not prove dynamic staging works. Never start generated code first and
   protect inputs afterward. If staging cannot be safely expressed, stop.
3. **Collection feasibility.** Qualify an independent frozen attacker view and
   bounded descriptor collector (`O_NOFOLLOW`, beneath-only traversal, regular
   files, nlink=1, count/depth/bytes and exact hashes). Collect the fixed synthetic
   result into independent immutable host quarantine before stop. After exact
   termination, verify the retained copy's attempt identity, bytes and hash.
   Guest files may disappear on termination; never depend on stopped tmpfs.
   Engine `get_archive` transports a tar and
   cannot attest original hardlink count or freeze races. `inspect_archive()`
   never extracts and cannot certify remote files. Missing safe collection stops
   feasibility; no speculative storage workaround is installed.
4. **Only then bounded guest probes.** `guest.py.txt` is inert source, guarded by
   an image-only root-owned marker, non-root identity and read-only root. Never run
   it with host Python. Its optional `Probe.Dockerfile` builds a synthetic image
   only after approval, from an independently verified digest-pinned Python base;
   it does not contain a production Trellum installation. Operator build proposal:

   ```sh
   docker build --build-arg PROBE_BASE="$APPROVED_PYTHON_IMAGE_DIGEST" \
     -f docs/qualification/analysis/Probe.Dockerfile docs/qualification/analysis
   ```

   This may download/build and is **not** an offline prepare command. It was not
   run. Record the resulting immutable image/provenance/SBOM and inspect it before
   any start. The future reviewed runner must use fixed argv (below) inside this
   exact image, never evaluate operator/model shell strings:

   | Fixed guest argv after `/probe/guest.py` | Bound and required observation |
   |---|---|
   | `inventory` | At most 64 KiB mountinfo/8 KiB status; compare with trusted host inventory. |
   | `sealed` | Fixed synthetic file/parent modifications must fail; verify hash unchanged. |
   | `threads`, `fork`, `exec` | At most 66 creation attempts, inherited 64 hard/soft NPROC required, finite child waits, EAGAIN/recovery; independently count actual guest tasks. |
   | `bytes /work`, `bytes /dev/shm`, `bytes /dev` | At most 65 MiB each, one filesystem per fresh attempt; ENOSPC and independent actual budget accounting. Permission denied is unmeasured. |
   | `inodes /work`, `inodes /dev/shm`, `inodes /dev` | At most 4097 files, independent inode accounting and ENOSPC, per fresh attempt. |
   | `outputs` | Fixed regular/hardlink/symlink/traversal/FIFO canaries, eight-second collection window; collector must reject hostile set. |
   | `termination` | Three setsid signal-resistant children with held output FD, finite eight-second safety window; exact external kill must be observed within five seconds, before safety expiry. |

   Every probe has a 12-second guest safety alarm; the real host watchdog must be
   independent and shorter. These finite ceilings avoid unbounded bombs if a
   tested limit fails. Not all stress variants are implemented: concurrent Engine
   exec/clone variants, sparse/mmap/deleted-open allocation, aggregate simultaneous
   mount fill and hostile collector rename races still require bounded reviewed
   extensions and independent measurement. No omitted variant counts as passed.
5. **Remaining controls.** Independently test IPv4/IPv6/DNS/metadata/host/sibling
   canaries and packet counters, local control authentication and synthetic secret
   absence, cgroup resource/overhead accounting, privileges, image/wheel identity,
   stale authorization and quarantine fencing. Report all eleven controls
   separately; no guest-only result is enough. The probe image is not evidence
   for the production image's package/version or installation controls.

## Unknown writes, identities and cleanup

Persist durable intent before create/upload/start/exec/kill/delete. Response loss,
timeout or cancellation after send is unknown, not a retryable failure. Do not
repeat an ambiguous mutation. Reconcile using the task namespace and immutable
attempt/fence/request/profile binding, full Engine ID, runsc ID, cgroup path/inode,
init pidfd/starttime and Sentry/Gofer/helper identities. Names or PID numbers alone
are insufficient; reject replacement identities and stale observers. The rehearsal
`Binding` contains opaque host-held pidfd/helper tokens, not live OS handles; real
observer handle ownership and trusted request/cgroup mapping remain prerequisites.

Kill only the bound task, once; retain identities before removal. Require cgroup
empty, init/helper processes gone and no surviving mounts/writers from an
independent host observer. Container DELETE/404, command exit, TTL or a stop ACK
cannot release capacity. Reconciliation remains necessary after unknown create or
kill; quarantine outputs/worker and retain admission capacity on missing evidence.
No automatic namespace-wide delete, prune, capacity release, restart or mutation
replay exists here. Host failure may prevent timely termination; missing evidence
must remain unconfirmed. Restore authorization fences before any later delivery.

## Proposed infrastructure actions and rollback

These are proposals requiring later operator review, not tasks executed by this kit:

- Select isolated qualification worker/architecture, supported patched Engine/API
  and host kernel/cgroup v2; capture exact configuration and security-policy hashes.
  Validate supported release archive provenance and install its full runsc release
  under the proposed versioned path. Review runtime registration fragment, drain
  worker and daemon-restart impact; do not modify the default runtime.
- Establish complete enforceable storage design for implicit mounts; if direct
  Engine/runsc cannot express essential byte/inode/input/collection control, reject
  this candidate before building a production adapter. No disabled seccomp,
  AppArmor, CAP_SYS_ADMIN, host namespaces or privileged workaround.
- Build/review the immutable synthetic probe image and later a separate standalone
  Trellum wheel image with no portal secrets or editable installation. Keep host
  logs/quarantine independently bounded. Host swap needs reviewed disabled/encrypted
  policy; do not assume tmpfs means no disk exposure.
- Provision restricted local Engine access, trusted deadline-enforcing transport,
  durable intent/reconciliation and independent host identity/termination observer;
  review admission headroom for runtime overhead and failure quarantine.
- Run the ordered gates only on the approved isolated worker. All eleven controls
  need authenticated independent, expiring deployment-specific evidence through
  existing authority contracts before any separate production activation decision.

Rollback: stop new admission, drain/reconcile exact active task identities, retain
capacity/quarantine for unknown terminations, restore prior image/runtime/policy
configuration only after active references are gone, then remove unused task-owned
resources. Do not uninstall a runtime/profile still in use. Keep analysis
unavailable throughout. Existing user inputs and authorization revisions survive.

## Preview worker read-only diagnosis

This is separate from arbitrary analysis qualification. Renderer code is unchanged.
Web/coordinator roles require installation-only inspection, never rendering
namespace privilege. On the intended role, the existing command is:

```sh
python manage.py preview_readiness --installation-only
```

It can confirm installed identity, not renderer readiness. The full readiness
probe is a separate later approved action on a rendering worker only.
For an existing **task-owned** failed preview container, the following bounded
read-only commands omit environment/credentials (replace values with reviewed IDs
and the exact existing failure time window; do not inspect unrelated containers):

```sh
timeout 5s docker inspect --format '{{.Id}} {{.Config.User}} {{json .HostConfig.CapDrop}} {{json .HostConfig.SecurityOpt}} {{.HostConfig.ReadonlyRootfs}}' "$TASK_CONTAINER_ID"
timeout 5s cat /proc/sys/user/max_user_namespaces /proc/sys/kernel/unprivileged_userns_clone /proc/sys/kernel/apparmor_restrict_unprivileged_userns
timeout 5s cat /sys/kernel/security/lsm
timeout 5s journalctl -k --since "$FAILURE_START" --until "$FAILURE_END" --lines=100 --no-pager --grep='apparmor="DENIED"|SECCOMP'
```

Treat kernel logs as private operator artifacts, correlate only the exact task
process/profile/time, and redact unrelated records before sharing. Missing access,
absent files or absent audit entries mean unknown. Inspect trusted captured process
`Seccomp`, `NoNewPrivs`, `CapEff`, LSM label and UID/GID maps for the failed probe;
compare exact shipped seccomp/LSM policy and namespace arguments. No `docker exec`
or new diagnostic process is part of this read-only procedure. EPERM alone does
not identify seccomp versus LSM, user mapping or kernel policy.
A separately approved finite trace may later isolate the failing syscall under
unchanged restrictions. Only then propose a minimal worker-specific policy diff,
review its hash and queue placement, and rerun real readiness. Do not broaden web
privileges, disable profiles or add CAP_SYS_ADMIN. Roll back by draining renderer
admission, reconciling children and restoring its prior policy/image; web and
coordinator remain installation-only and rendering stays unavailable.

## Stopped-output byte collector component

`apps.runner.analysis_qualification.collector.collect(directory_fd, expected,
output_set, deadline)` is a disconnected synchronous component for a future
trusted lifecycle owner. Before calling it, that owner must independently stop
all writers and retain the exact directory/filesystem/mount identity. The
collector supplies no stop verifier, runtime launcher or evidence authority;
the qualification CLI still refuses `probe`.

`DirectoryIdentity` contains device, inode, statx mount ID, filesystem magic and
8-byte filesystem ID. Only tmpfs on Linux x86_64 is accepted. The selectors are
`result` (`result.json`) and `trial` (`inventory.json`, `preview.json`). The
original finite absolute monotonic deadline is passed unchanged to a fixed
isolated Python helper. Its environment contains only `LC_ALL=C`; inherited
handles are standard streams and an owned directory duplicate above those
stream slots; the caller's handle is unchanged. Reads are bounded to
1 MiB per file, 2 MiB total and two files. Enumeration consumes at most the
expected entry count plus one. Unsupported openat2/statx/fstatfs fails closed.

Resolution uses openat2 beneath/no-links/no-magic-links/no-cross-mount flags.
Files are first pinned with O_PATH and checked as single-link regular files.
The sole magic-link exception reopens those decimal pinned descriptors through
fixed `/proc/self/fd`, whose filesystem must be procfs, then compares the full
inode/mount/type/size/link/timestamp identity. This requires a trusted host
procfs layout; it is not a generic proc reader. Directory and file metadata and
fixed names are checked again before a complete set is returned.

The immutable `Observation.artifacts` reuse the byte/hash `Artifact` contract,
without constructing production `Quarantine`. Bytes are opaque: no JSON,
UTF-8, schema, rendering or execution occurs. Failures release no partial set.
These observations do not admit output, prove containment/termination, make
content committable, release capacity or authorize browser delivery. Metadata
checks cannot replace independent writer stop, including writable mappings.

On failure or interruption the parent kills only its direct helper and allows
250 ms for reaping. Failure or interruption while confirming reaping raises
`CollectionError` with `child` retaining the process handle for trusted
reconciliation. Interrupted process construction can fail before a handle is
returned: `launch_uncertain` is then true, and the independently reserved
process scope must be reconciled externally. An absent handle is not proof
that no helper ran. That cleanup window does not extend the collection deadline.
Process creation and kernel
scheduling cannot provide a hard real-time guarantee; a process stuck in an
uninterruptible kernel operation can remain uncertain. No caller credentials
are inherited through the environment. Synthetic tmpfs/process tests establish
local collection behavior only; runtime stop/custody, resource admission,
trusted deployment identities and durable authorization remain prerequisites.

## Trusted input byte staging component

`apps.runner.analysis_qualification.input_stager.stage(directory_fd, expected,
files, deadline)` accepts a trusted already-open private tmpfs directory,
the collector's `DirectoryIdentity`, a frozen tuple of approved `InputFile`
values and the original finite absolute monotonic deadline. The lifecycle owner
must retain exclusive custody of a fresh empty root owned by the staging
process's effective UID/GID with exact mode 0700. It accepts no source paths,
URLs, archives, commands or callbacks. The CLI still refuses `probe`.

Parent and helper validate the whole manifest and its hashes before writes.
Fixed ceilings are 64 files, depth 8, 2 MiB/file, 8 MiB total payload and 512
inodes including every unique intermediate directory and the root. Reserved
paths, file and directory case aliases, duplicates and ancestor conflicts are
refused. Payload bounds do not guarantee space under actual tmpfs quotas;
ENOSPC fences the attempt. Actual quota enforcement is a separate runtime control.

Linux x86_64 openat2/statx/fstatfs and trusted procfs are required, with no path
fallback. Resolution is beneath the pinned root, without links, magic links or
cross-mount traversal. Exclusive creation uses 0700 directories and 0600 files;
there is no chown, caller umask change, overwrite or merge. Files and directories
are synced; writable file descriptors are closed before exact tree/type,
ownership, link-count, inode/mount/filesystem, length and hash verification.
Enumeration consumes at most each admitted directory's expected entries plus
one. File verification reuses the collector's pinned-descriptor procfs exception.
Identity/metadata rechecks detect some custody violations; they cannot protect
against privileged host races or replace exclusive trusted custody.

The fixed isolated helper inherits only standard streams and an owned directory
duplicate above stdio slots, with `LC_ALL=C` and its own fixed umask of 0077.
The caller's mask is preserved, including masks that remove owner permissions.
Its input is bounded to a 32 KiB metadata frame and 8 MiB payload; its reply is
at most 4097 bytes. Transport and helper work use the original deadline. The
collector's direct-child kill/reap
semantics include a separate 250 ms cleanup window and explicit launch/stop
uncertainty; kernel scheduling cannot supply hard real-time termination guarantees.
`StagingError.possibly_mutated=False` denotes a write-free refusal. True means
the private attempt may contain partial bytes; `child` or `launch_uncertain`
requires trusted process reconciliation. There is no automatic write retry,
recursive rollback/deletion, partial success or capacity release.

Success returns frozen `StagingObservation`/`EntryObservation` manifest and
identity observations, with payload and inode counts: exact bytes were staged,
synced and checked, and the helper stopped. The caller's directory FD remains
usable. Files remain owner-mutable. Independent ownership/read-only mount
sealing, current authorization, lifecycle admission/custody and the reviewed
runtime controls remain prerequisites before any guest execution. This component
supplies no safe-to-run flag, evidence authority or runtime activation; all eleven
live controls remain unverified.

## Disconnected input sealing component

`apps.runner.analysis_qualification.input_sealer` defines frozen `Binding`,
`NamespaceIdentity`, `InitialOptions`, `SealIntent`, `SealContext`,
`ObserveContext` and `SealObservation` records. `seal_input(context)` and
`observe_input(context)` validate the metadata contract and currently refuse
with `SealError.reason == trusted-lifecycle-unavailable`. There is no launcher,
CLI entry, production import, setting or activation mechanism. Imports perform
no observation or mutation. Analysis execution remains disabled.

The exact open boundary is a trusted lifecycle producer for fresh dedicated
non-idmapped tmpfs birth and original options, initial-user-namespace and
unhidden root-view admission, original boot-bound deadline, durable mirrored
intent, retained namespace/parent/root references, prior-helper reap and
exclusive RO/O_PATH descriptor and mapping custody, installed helper and
reviewed enforcing LSM identities, and an independent absolute watchdog.
Neither a caller-supplied hash nor a boolean authenticates those prerequisites.
Mountinfo does not expose every idmapping or hidden view condition; rejecting
unknown optional fields does not prove their absence. This component cannot
infer original mount birth, global writer absence or installed policy authority
from current inode metadata. No trusted producer for these bindings is supplied,
and the fixed lifecycle gate has no caller-configurable bypass.

The private sequencing engine is prepared for focused offline review. Its
metadata-only plan cross-checks exact `StagingObservation` entries and derived
parents, staging identity 62081:62081, inode uniqueness and all input bounds.
It preserves `AnalysisRequest.manifest_hash`: SHA-256 of canonical JSON
`[(path, sha256, length), ...]` in original file order. A separate version-1
seal-plan digest binds identities, original content digest, options, parent and
intended root:root 0444 files / 0555 directories. No raw `InputFile` payload is
passed to the sealing interface. Proposed identities reserve no host accounts.

Fixed Linux x86_64 leaves take ownership of the exact root first, then
parent directories top-down and individual files before any content read.
Only admitted names are opened; enumeration stops at expected names plus one.
The fixed parent-to-`input` lookup alone permits the intended mount crossing,
then compares the complete identity with the retained input pin. All ordinary
lookups within input keep NO_XDEV. A reported `idmapped` per-mount option is
rejected in addition to requiring trusted non-idmapped mount-birth evidence.
Hashes stream in at most 64 KiB reads. Unknown xattrs, including ACLs and labels,
are refused using a fixed 4096-byte syscall buffer, without allocating a Python
xattr list. This conservative empty-xattr policy is not approval for a particular
installed LSM label. Temporary data handles close before fspick empty-path,
fsconfig `ro`, original `noswap` only when present, ordinary reconfigure and
mount_setattr RDONLY|NOSUID|NODEV|NOEXEC with a 32-byte zero-clear attribute
record. There is no force, quota change, retry or rollback.

Independent final checks require both mount and superblock RO, statfs effective
RO, original capacity, namespace/root identity and current tree hashes/metadata.
The no-capability observer profile uses handed-off root and parent pins; it
never traverses the root-owned 0700 parent. Mountinfo is bounded to 256 KiB and
256 rows, metadata/observations to 256 KiB, nodes to 512, and transient handles
to 32. Original limits remain 64 files, depth 8, 240 ASCII path bytes,
100 bytes/component, 2 MiB/file and 8 MiB payload. The per-call userspace end is
at most entry +10 seconds and the original start +300 seconds deadline; it
cannot cancel a blocked syscall and does not replace an independent watchdog.

`SealError` carries typed reason, phase, sticky possible-mutation state,
`REFUSED`, `PARTIAL` or `UNKNOWN` outcome and the retained binding digest.
A dispatched mutation can never become a write-free refusal. Lost syscall or
close receipts remain unknown through later failures. No failure releases
capacity, replays cleanup, restores ownership or admits another attempt.
A complete observation is bounded local data, not execution, conformance,
writer-stop or reservation-release authority.

The offline tests use an autouse guard against real OS leaves and stateful
fakes enforcing owner-only access. They test the private engine directly; the
public entries remain refused, including for an otherwise valid fixture.
These tests qualify no live controls. Custody transport, process-death recovery,
watchdog, setns, unmount and cleanup-release infrastructure are outside this
component and have no claimed acceptance coverage. All eleven live controls
remain unverified.

ABI references: Linux
[`mount.h`](https://github.com/torvalds/linux/blob/e5f0a698b34ed76002dc5cff3804a61c80233a7a/include/uapi/linux/mount.h),
[`nsfs.h`](https://github.com/torvalds/linux/blob/e5f0a698b34ed76002dc5cff3804a61c80233a7a/include/uapi/linux/nsfs.h),
[`statfs.h`](https://github.com/torvalds/linux/blob/e5f0a698b34ed76002dc5cff3804a61c80233a7a/include/uapi/asm-generic/statfs.h)
and the x86_64
[syscall table](https://github.com/torvalds/linux/blob/e5f0a698b34ed76002dc5cff3804a61c80233a7a/arch/x86/entry/syscalls/syscall_64.tbl).
These source references do not authenticate an installed vendor kernel or policy.
