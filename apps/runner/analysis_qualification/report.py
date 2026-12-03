"""Observations deliberately cannot be promoted to production evidence."""
from apps.runner.analysis_backend import Control, digest

# Each requirement names an independent source, not a guest assertion.
REQUIREMENTS = {
    Control.RUNTIME: "Host binary/release provenance, effective OCI runtime and startup identity; reject absent runtime and fallback.",
    Control.NETWORK: "Host namespace/routes, runtime network=none and packet counters plus isolated IPv4/IPv6/DNS/metadata/sibling canaries; guest errors alone insufficient.",
    Control.SERVICE: "Local socket ACL/authentication negative tests; trusted FD/mount/env inventory with synthetic credentials only, no guest daemon exposure.",
    Control.RESOURCES: "Host cgroup CPU/memory/swap including Sentry/Gofer; external monotonic watchdog and measured kill-to-stop <=5 seconds.",
    Control.STORAGE: "Trusted full OCI/runtime mount inventory including /dev, /dev/shm, proc/sys, generated files and overlays; observed ENOSPC for bytes AND inodes per writable filesystem, aggregate <=64MiB/4096.",
    Control.PROCESSES: "Trusted guest task enumeration at inherited hard NPROC=64 across threads, forks, exec and concurrent Engine exec; EAGAIN plus recovery. Host Sentry PID count insufficient.",
    Control.PRIVILEGES: "Trusted process credentials/caps/NNP and exact reviewed seccomp/LSM; escalation/device/host-namespace negative tests.",
    Control.INPUTS: "Trusted authorized synthetic manifest/hashes and root-owned immutable files AND parents sealed before any user code; cross-attempt/FD canaries and final authorization fence.",
    Control.IMAGE: "Registry/build provenance, immutable image and standalone wheel/dependency hashes/version; fixed entrypoint, no implicit volumes, services or injected environment.",
    Control.FILES: "Trusted bounded descriptor collector over frozen attacker view; reject symlink/hardlink/special/traversal/duplicate/PAX/truncation/race; independent immutable quarantine hashes retained through stop. Never extract hostile tar.",
    Control.TERMINATION: "Independent host observer binds attempt/fence/profile, full container/runsc IDs, cgroup inode, init pidfd/starttime and all Sentry/Gofer/helpers; empty cgroup, no writers/mounts, identities absent before deletion.",
}
BLOCKERS = [
    "No approved worker, runtime binary, image, security policy, or independent observer identity.",
    "Pinned runsc OCI tmpfs option filtering omits nr_inodes; the proposed /work inode ceiling is not passed to its internal tmpfs implementation.",
    "Engine ShmSize bounds bytes only; no inode knob for implicit /dev/shm or /dev. Effective runsc mount/overlay accounting unresolved. Stop before stress until every writable mount is bounded.",
    "Stopped-container archive injection into read-only root and root-owned input-parent sealing not qualified; no user code may start before sealing.",
    "No qualified frozen-view collector and independent immutable quarantine copy retained through stop. Engine get_archive metadata does not establish link/race safety; guest files need not survive termination.",
    "Stable-release guest NPROC enforcement across threads/forks/all exec paths remains unmeasured.",
    "No real Engine transport or host observer is supplied; injected rehearsal boundaries are not containment proof.",
]


def inspect(profile=None, observations=None):
    """Always return an unqualified, non-authoritative report, even with all observations."""
    observations = observations or {}
    return {"schema": 1, "kind": "qualification_observations", "qualified": False,
            "activation_authority": False, "profile_sha256": digest(profile) if profile else None,
            "blockers": BLOCKERS,
            "controls": [{"control": c.value, "assessment": "unverified",
                          "guest_observations": observations.get(c.value, []),
                          "independent_evidence_required": REQUIREMENTS[c]} for c in Control]}
