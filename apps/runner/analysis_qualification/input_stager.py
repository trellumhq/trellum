"""Trusted, byte-only input preparation. No sealing or execution authority.

Exclusive lifecycle-owner custody of a fresh private tmpfs directory is required.
Failures fence the attempt; this module never retries, removes files or releases
capacity. The fixed child executes installed helper code only, never input bytes.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import selectors
import stat
import struct
import subprocess
import sys

# Isolated script execution has no application import path. This is the fixed
# trusted installation containing this helper, never a supplied/staged path.
if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

from apps.runner.analysis_backend import InputFile, Limits
from apps.runner.analysis_artifacts import relative_path
from apps.runner.analysis_qualification import collector as io

DirectoryIdentity = io.DirectoryIdentity
_LIMITS = Limits()
_INODES = 512
_HEADER_BYTES = 32 * 1024
_REPLY_BYTES = 1 + 8 * _INODES
_MAGIC = b"TRINPUT1"


class StagingError(Exception):
    """A refused or fenced attempt, with explicit process reconciliation state."""

    def __init__(self, reason="input staging refused", *, possibly_mutated=False,
                 child=None, launch_uncertain=False):
        super().__init__(reason)
        self.possibly_mutated = possibly_mutated
        self.child = child
        self.launch_uncertain = launch_uncertain


@dataclass(frozen=True)
class EntryObservation:
    path: str
    identity: DirectoryIdentity
    mode: int
    size: int | None
    sha256: str


@dataclass(frozen=True)
class StagingObservation:
    root: DirectoryIdentity
    uid: int
    gid: int
    entries: tuple[EntryObservation, ...]
    payload_bytes: int
    inodes: int


@dataclass(frozen=True)
class _Plan:
    files: tuple[InputFile, ...]
    directories: tuple[str, ...]

    @property
    def paths(self):
        return (".", *self.directories, *(f.path for f in self.files))

    def children(self, path):
        prefix = "" if path == "." else path + "/"
        return tuple(p[len(prefix):] for p in self.paths[1:]
                     if p.startswith(prefix) and "/" not in p[len(prefix):])


def _check(value):
    if not value:
        raise StagingError()


def _identity_contract(expected):
    _check(type(expected) is DirectoryIdentity)
    _check(all(type(v) is int and 0 <= v < 2**64 for v in
               (expected.device, expected.inode, expected.mount, expected.filesystem)))
    _check(expected.filesystem == io.TMPFS)
    _check(type(expected.filesystem_id) is bytes and len(expected.filesystem_id) == 8)


def _plan(files, deadline):
    io._remaining(deadline)
    _check(type(files) is tuple and len(files) <= _LIMITS.files)
    frozen, nodes, directories = [], {}, set()
    total = 0
    for f in files:
        io._remaining(deadline)
        _check(type(f) is InputFile and type(f.path) is str
               and type(f.sha256) is str and type(f.data) is bytes)
        _check(len(f.data) <= _LIMITS.file_bytes)
        total += len(f.data)
        _check(total <= _LIMITS.total_bytes)
        # Revalidate frozen objects too: construction alone is not a hash check
        # at this boundary. The child independently repeats the entire preflight.
        copy = InputFile(f.path, f.sha256, f.data)
        relative_path(copy.path, _LIMITS)
        parts = copy.path.split("/")
        for index in range(1, len(parts) + 1):
            path = "/".join(parts[:index])
            directory = index < len(parts)
            old = nodes.get(path.casefold())
            if old is not None:
                _check(directory and old == (path, True))
            else:
                nodes[path.casefold()] = (path, directory)
                _check(len(nodes) + 1 <= _INODES)
            if directory:
                directories.add(path)
        frozen.append(copy)
    io._remaining(deadline)
    return _Plan(tuple(frozen), tuple(sorted(directories, key=lambda p: (p.count("/"), p))))


def _state(fd):
    s = os.fstat(fd)
    return io._metadata(fd), s.st_uid, s.st_gid


def _node(fd, expected, uid, gid, *, directory, links, size=None):
    state = _state(fd)
    (identity, mode, found_links, found_size, _, _), owner, group = state
    _check((owner, group) == (uid, gid) and found_links == links)
    _check(stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode))
    _check(stat.S_IMODE(mode) == (0o700 if directory else 0o600))
    _check((identity.device, identity.mount, identity.filesystem, identity.filesystem_id)
           == (expected.device, expected.mount, expected.filesystem, expected.filesystem_id))
    if size is not None:
        _check(found_size == size)
    return state


def _observation(plan, expected, uid, gid, inodes):
    _check(len(inodes) == len(plan.paths) and inodes[0] == expected.inode)
    _check(all(type(i) is int and 0 < i < 2**64 for i in inodes)
           and len(set(inodes)) == len(inodes))
    by_path = {f.path: f for f in plan.files}
    entries = []
    for path, inode in zip(plan.paths[1:], inodes[1:]):
        f = by_path.get(path)
        identity = DirectoryIdentity(expected.device, inode, expected.mount,
                                     expected.filesystem, expected.filesystem_id)
        entries.append(EntryObservation(path, identity, 0o600 if f else 0o700,
                                        len(f.data) if f else None, f.sha256 if f else ""))
    return StagingObservation(expected, uid, gid, tuple(entries),
                              sum(len(f.data) for f in plan.files), len(inodes))


def _verify(root, expected, plan, created, uid, gid, deadline):
    states = {}
    # Enumerate each admitted directory before resolving its admitted children.
    # An unknown name is never opened or recursively traversed.
    for path in (".", *plan.directories):
        io._remaining(deadline)
        fd = io._open(root, path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            children = plan.children(path)
            links = 2 + sum(p in plan.directories for p in
                            ((name if path == "." else path + "/" + name) for name in children))
            state = _node(fd, expected, uid, gid, directory=True, links=links)
            _check(state[0][0] == created[path])
            io._entries(fd, children)
            _check(_state(fd) == state)
            states[path] = state
        finally:
            os.close(fd)
    proc = os.open("/proc/self/fd", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _check(io._fs(proc)[0] == io.PROCFS)
        for f in plan.files:
            io._remaining(deadline)
            pin = io._open(root, f.path, os.O_PATH)
            try:
                before = _node(pin, expected, uid, gid, directory=False, links=1, size=len(f.data))
                _check(before[0][0] == created[f.path])
                data = io._read_pinned(proc, pin, before[0], deadline)
                _check(hashlib.sha256(data).hexdigest() == f.sha256 and _state(pin) == before)
                states[f.path] = before
            finally:
                os.close(pin)
    finally:
        os.close(proc)
    for path in plan.paths:
        io._remaining(deadline)
        pin = io._open(root, path, os.O_PATH)
        try:
            _check(_state(pin) == states[path])
        finally:
            os.close(pin)
    _check(io._identity(root) == expected)
    io._remaining(deadline)
    return _observation(plan, expected, uid, gid, tuple(states[p][0][0].inode for p in plan.paths))


def _write_all(fd, data, deadline):
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        io._remaining(deadline)
        count = os.write(fd, view[offset:offset + 65536])
        _check(type(count) is int and 0 < count <= min(65536, len(view) - offset))
        offset += count


def _stage(directory_fd, expected, files, deadline):
    """Helper implementation; no caller-supplied functions or syscall policy."""
    mutated = False
    root = None
    try:
        _identity_contract(expected)
        plan = _plan(files, deadline)
        uid, gid = os.geteuid(), os.getegid()
        # Check the supplied pin and the readable duplicate independently.
        _node(directory_fd, expected, uid, gid, directory=True, links=2)
        _check(io._identity(directory_fd) == expected)
        root = io._open(directory_fd, ".", os.O_RDONLY | os.O_DIRECTORY)
        _node(root, expected, uid, gid, directory=True, links=2)
        _check(io._identity(root) == expected)
        io._entries(root, ())
        created = {".": expected}
        for path in plan.directories:
            io._remaining(deadline)
            parent, _, name = path.rpartition("/")
            parent_fd = io._open(root, parent or ".", os.O_RDONLY | os.O_DIRECTORY)
            try:
                _check(io._identity(parent_fd) == created[parent or "."])
                mutated = True  # syscall errors can still follow a mutation
                os.mkdir(name, 0o700, dir_fd=parent_fd)
                fd = io._open(parent_fd, name, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fchmod(fd, 0o700)
                    created[path] = _node(fd, expected, uid, gid, directory=True, links=2)[0][0]
                finally:
                    os.close(fd)
            finally:
                os.close(parent_fd)
        for f in plan.files:
            io._remaining(deadline)
            mutated = True
            fd = io._open(root, f.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.fchmod(fd, 0o600)
                created[f.path] = _node(fd, expected, uid, gid, directory=False, links=1, size=0)[0][0]
                _write_all(fd, f.data, deadline)
                os.fsync(fd)
                io._remaining(deadline)
                _node(fd, expected, uid, gid, directory=False, links=1, size=len(f.data))
                _check(io._identity(fd) == created[f.path])
            finally:
                os.close(fd)
        for path in (*reversed(plan.directories), "."):
            io._remaining(deadline)
            fd = io._open(root, path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                _check(io._identity(fd) == created[path])
                os.fsync(fd)
            finally:
                os.close(fd)
        return _verify(root, expected, plan, created, uid, gid, deadline)
    except BaseException:
        raise StagingError(possibly_mutated=mutated) from None
    finally:
        if root is not None:
            try:
                os.close(root)
            except BaseException:
                raise StagingError("input directory close uncertain", possibly_mutated=mutated) from None


def _encode(plan):
    header = json.dumps([(f.path, f.sha256, len(f.data)) for f in plan.files],
                        separators=(",", ":"), ensure_ascii=True).encode("ascii")
    _check(len(header) <= _HEADER_BYTES)
    return _MAGIC + struct.pack("!I", len(header)) + header + b"".join(f.data for f in plan.files)


def _read_exact(fd, size, deadline):
    data = bytearray()
    while len(data) < size:
        io._remaining(deadline)
        chunk = os.read(fd, min(65536, size - len(data)))
        _check(chunk)
        data.extend(chunk)
    return bytes(data)


def _incoming(fd, deadline):
    _check(_read_exact(fd, 8, deadline) == _MAGIC)
    size, = struct.unpack("!I", _read_exact(fd, 4, deadline))
    _check(size <= _HEADER_BYTES)
    specs = json.loads(_read_exact(fd, size, deadline))
    _check(type(specs) is list and len(specs) <= _LIMITS.files)
    total = 0
    for spec in specs:
        _check(type(spec) is list and len(spec) == 3)
        path, sha256, size = spec
        _check(type(path) is str and type(sha256) is str and type(size) is int
               and 0 <= size <= _LIMITS.file_bytes)
        relative_path(path, _LIMITS)
        total += size
        _check(total <= _LIMITS.total_bytes)
    files = tuple(InputFile(path, sha256, _read_exact(fd, size, deadline)) for path, sha256, size in specs)
    io._remaining(deadline)
    _check(not os.read(fd, 1))  # reject surplus transport before any write
    return _plan(files, deadline).files


def _exchange(child, payload, deadline):
    raw, offset = bytearray(), 0
    os.set_blocking(child.stdin.fileno(), False)
    os.set_blocking(child.stdout.fileno(), False)
    with selectors.DefaultSelector() as ready:
        ready.register(child.stdin, selectors.EVENT_WRITE)
        ready.register(child.stdout, selectors.EVENT_READ)
        receiving = True
        while receiving:
            events = ready.select(io._remaining(deadline))
            _check(events)
            for key, _ in events:
                io._remaining(deadline)
                if key.fileobj is child.stdin:
                    count = os.write(child.stdin.fileno(), memoryview(payload)[offset:offset + 65536])
                    _check(count > 0)
                    offset += count
                    if offset == len(payload):
                        ready.unregister(child.stdin)
                        child.stdin.close()
                else:
                    chunk = os.read(child.stdout.fileno(), min(65536, _REPLY_BYTES + 1 - len(raw)))
                    if not chunk:
                        receiving = False
                        break
                    raw.extend(chunk)
                    _check(len(raw) <= _REPLY_BYTES)
    _check(offset == len(payload) and child.wait(timeout=io._remaining(deadline)) == 0)
    io._remaining(deadline)
    return bytes(raw)


def _decode(raw, plan, expected, uid, gid):
    if raw == b"R":
        raise StagingError()
    if raw == b"F":
        raise StagingError(possibly_mutated=True)
    _check(raw[:1] == b"S" and len(raw) == 1 + 8 * len(plan.paths))
    inodes = struct.unpack("!" + "Q" * len(plan.paths), raw[1:])
    return _observation(plan, expected, uid, gid, inodes)


def stage(directory_fd: int, expected: DirectoryIdentity, files: tuple[InputFile, ...],
          deadline: float) -> StagingObservation:
    """Stage once under trusted custody, against the ORIGINAL monotonic deadline.

    Success means exact bytes synced/checked and the fixed helper reaped. Files
    remain owner-mutable. Linux x86_64 openat2/statx/fstatfs and trusted procfs
    are required. No read-only sealing, authorization or runtime is supplied.
    Stop/reap gets the collector's separate 250ms cleanup window; uncertainty
    retains the handle (or launch_uncertain) and the lifecycle reservation.
    """
    helper_fd = None
    try:
        io._remaining(deadline)
        _check(type(directory_fd) is int and directory_fd >= 0)
        _identity_contract(expected)
        plan = _plan(files, deadline)
        payload = _encode(plan)
        import fcntl
        helper_fd = fcntl.fcntl(directory_fd, fcntl.F_DUPFD_CLOEXEC, 3)
        io._remaining(deadline)
    except BaseException:
        if helper_fd is not None:
            try:
                os.close(helper_fd)
            except BaseException:
                # No child or filesystem write has started. Preserve that
                # classification even when descriptor cleanup is interrupted.
                raise StagingError("input directory duplicate close uncertain") from None
        raise StagingError() from None
    try:
        args = [sys.executable, "-I", "-S", os.path.abspath(__file__), str(helper_fd),
                *(str(v) for v in (expected.device, expected.inode, expected.mount, expected.filesystem)),
                expected.filesystem_id.hex(), str(deadline)]
        try:
            child = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env={"LC_ALL": "C"},
                                     close_fds=True, pass_fds=(helper_fd,), cwd="/", umask=0o077)
        except BaseException:
            raise StagingError("input staging launch uncertain", possibly_mutated=True,
                               launch_uncertain=True) from None
        raw = None
        try:
            raw = _exchange(child, payload, deadline)
            result = _decode(raw, plan, expected, os.geteuid(), os.getegid())
            io._remaining(deadline)
        except BaseException as error:
            try:
                io._stop(child)
            except io.CollectionError as stopped:
                raise StagingError("input staging stop/reap uncertain", possibly_mutated=True,
                                   child=stopped.child) from None
            if raw == b"R" and isinstance(error, StagingError) and not error.possibly_mutated:
                raise
            raise StagingError(possibly_mutated=True) from None
        finally:
            pending = sys.exception()
            failed = False
            for stream in (child.stdin, child.stdout):
                try:
                    stream.close()
                except BaseException:
                    failed = True
            if failed:
                if isinstance(pending, StagingError) and pending.child is not None:
                    raise pending
                raise StagingError("input helper stream close uncertain", possibly_mutated=True,
                                   child=child) from None
    finally:
        pending = sys.exception()
        try:
            os.close(helper_fd)
        except BaseException:
            if isinstance(pending, StagingError):
                raise pending
            raise StagingError("input directory duplicate close uncertain", possibly_mutated=True) from None
    try:
        io._remaining(deadline)
    except BaseException:
        raise StagingError(possibly_mutated=True) from None
    return result


def _child():
    entered = False
    try:
        _check(len(sys.argv) == 8)
        fd = int(sys.argv[1])
        _check(fd >= 3)
        expected = DirectoryIdentity(*(int(v) for v in sys.argv[2:6]), bytes.fromhex(sys.argv[6]))
        deadline = json.loads(sys.argv[7])  # preserve integers and float repr exactly
        files = _incoming(0, deadline)
        entered = True
        result = _stage(fd, expected, files, deadline)
        raw = b"S" + struct.pack("!" + "Q" * result.inodes,
                                  expected.inode, *(e.identity.inode for e in result.entries))
    except StagingError as error:
        raw = b"F" if error.possibly_mutated else b"R"
    except BaseException:
        raw = b"F" if entered else b"R"
    try:
        _write_all(1, raw, deadline)
        return 0
    except BaseException:
        return 1


if __name__ == "__main__":
    raise SystemExit(_child())
