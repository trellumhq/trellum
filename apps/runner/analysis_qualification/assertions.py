"""Fail-closed assertions for synthetic observations; no conformance authority."""
from .rehearsal import Binding, Stopped
from apps.runner.analysis_backend import is_hash


class Unmeasured(ValueError):
    pass


def writable_filesystems(mounts: list[dict], trials: dict[str, dict]) -> dict:
    """Input must come from the trusted OCI/runtime inventory, not guest mountinfo.

    Includes implicit mounts/overlays and generated per-container file mounts.
    Pseudo-filesystems must be accounted/RO; a permission error is no ENOSPC proof.
    """
    if not mounts or len(mounts) > 128 or len(trials) > 128:
        raise Unmeasured('missing or oversized mount inventory')
    seen = set()
    total_bytes = total_inodes = 0
    for mount in mounts:
        path = mount.get('path')
        if not isinstance(path, str) or not path.startswith('/') or path in seen:
            raise Unmeasured('invalid mount identity')
        seen.add(path)
        if mount.get('readonly') is True:
            continue
        if mount.get('readonly') is not False:
            raise Unmeasured('unknown mount mutability')
        byte_limit, inode_limit = mount.get('bytes'), mount.get('inodes')
        if (type(byte_limit) is not int or not 0 < byte_limit <= 64 * 1024 * 1024
                or type(inode_limit) is not int or not 0 < inode_limit <= 4096):
            raise Unmeasured('writable mount missing byte/inode ceiling')
        trial = trials.get(path, {})
        if (trial.get('bytes_enospc') is not True or trial.get('inodes_enospc') is not True
                or trial.get('measured_bytes_limit') != byte_limit
                or trial.get('measured_inodes_limit') != inode_limit):
            raise Unmeasured('writable mount enforcement not measured')
        total_bytes += byte_limit
        total_inodes += inode_limit
    if not {'/', '/dev', '/dev/shm', '/proc', '/sys'}.issubset(seen):
        raise Unmeasured('implicit mounts absent from inventory')
    if total_bytes > 64 * 1024 * 1024 or total_inodes > 4096:
        raise Unmeasured('aggregate writable ceiling exceeded')
    return {'qualified': False, 'mount_observation_complete': True,
            'requires': 'trusted inventory completeness + independent effective enforcement records'}


def collection_window(collected: dict, retained: dict, stopped: Stopped, binding: Binding) -> dict:
    """Only compare trusted synthetic collector records; never accept guest claims.

    Collect from a frozen guest view into independent immutable quarantine before
    stop. Compare the retained copy after exact termination, not a guest path that
    may have disappeared. The copy must survive without any guest writer or mount.
    """
    if (stopped.binding != binding or not all(value is True for value in
            (stopped.cgroup_empty, stopped.init_gone, stopped.helpers_gone, stopped.no_mounts_or_writers))):
        raise Unmeasured('exact all-process stop not observed')
    if (collected.get('binding') != binding or collected.get('view_frozen') is not True
            or collected.get('regular_nlink_one') is not True
            or collected.get('hostile_set_rejected') is not True
            or collected.get('synthetic_hash_matches') is not True
            or not is_hash(collected.get('sha256'))
            or type(collected.get('bytes')) is not int or not 0 < collected['bytes'] <= 2 * 1024 * 1024):
        raise Unmeasured('safe collection not observed')
    if (retained.get('binding') != binding or retained.get('storage') != 'host_quarantine'
            or retained.get('immutable') is not True or type(retained.get('bytes')) is not int
            or retained.get('bytes') != collected['bytes'] or retained.get('sha256') != collected['sha256']):
        raise Unmeasured('independent immutable quarantine not retained')
    return {'qualified': False, 'synthetic_collection_observed': True,
            'requires': 'real independent collector evidence and final controller authorization fence'}
