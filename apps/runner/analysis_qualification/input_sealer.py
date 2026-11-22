"""Disconnected input sealing and observation; never execution authority.

The public entries currently refuse: trusted lifecycle admission is unavailable.
The private engine has no launcher, retries, recovery or caller-supplied executor.
Importing this module observes and mutates nothing.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import asdict, dataclass
from enum import Enum
import fcntl
import hashlib
import json
import os
import platform
import re
import stat
import struct
import sys
import time
from uuid import UUID

from apps.runner.analysis_artifacts import relative_path
from apps.runner.analysis_backend import AnalysisError, Limits
from . import collector as io
from .input_stager import EntryObservation, StagingObservation

DirectoryIdentity = io.DirectoryIdentity
_BYTES = 8 * 1024 * 1024
_METADATA = 256 * 1024
_NODES = 512
_STAGE = 62081
_OBSERVER = 62080
_NSFS = 0x6e736673
_NEWNS = 0x20000
_NEWUSER = 0x10000000
_CAPS = (1 << 0) | (1 << 21)  # CHOWN, SYS_ADMIN only


class Reason(str, Enum):
    CONTRACT = "invalid-contract"
    BINDING = "binding-mismatch"
    METADATA = "metadata-mismatch"
    MOUNT = "mount-view-mismatch"
    HASH = "content-mismatch"
    DEADLINE = "deadline-expired"
    OS = "os-operation-failed"
    RECEIPT = "receipt-unknown"
    LIFECYCLE = "trusted-lifecycle-unavailable"


class Phase(str, Enum):
    PLAN = "plan"
    PREFLIGHT = "preflight"
    OWNERSHIP = "ownership"
    FILES = "files"
    DIRECTORIES = "directories"
    SUPERBLOCK = "superblock"
    MOUNT = "mount"
    VERIFY = "verify"
    OBSERVE = "observe"


class Outcome(str, Enum):
    REFUSED = "refused"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class SealError(Exception):
    def __init__(self, reason, phase=Phase.PLAN, *, possibly_mutated=False,
                 operation_outcome=Outcome.REFUSED, retained_binding_digest=""):
        super().__init__(reason.value)
        self.reason = reason
        self.phase = phase
        self.possibly_mutated = possibly_mutated
        self.operation_outcome = operation_outcome
        self.retained_binding_digest = retained_binding_digest


@dataclass(frozen=True)
class NamespaceIdentity:
    device: int
    inode: int


@dataclass(frozen=True)
class Binding:
    attempt_id: str
    worker_id: str
    boot_id: str
    fence: int
    manifest_sha256: str
    profile_sha256: str
    helper_sha256: str
    namespace: NamespaceIdentity
    initial_userns: NamespaceIdentity
    root_view: DirectoryIdentity
    original_start_ns: int
    original_deadline_ns: int


@dataclass(frozen=True)
class InitialOptions:
    input_bytes: int
    input_inodes: int
    noswap: bool


@dataclass(frozen=True)
class SealIntent:
    binding_digest: str
    plan_digest: str
    sequence: int


@dataclass(frozen=True)
class ObserveContext:
    binding: Binding
    input_fd: int
    expected: DirectoryIdentity
    staged: StagingObservation
    namespace_fd: int
    initial_userns_fd: int
    parent_fd: int
    parent: DirectoryIdentity
    initial_options: InitialOptions


@dataclass(frozen=True)
class SealContext(ObserveContext):
    intent: SealIntent


@dataclass(frozen=True)
class SealObservation:
    binding_digest: str
    plan_digest: str
    namespace_identity: NamespaceIdentity
    root: DirectoryIdentity
    manifest_digest: str
    observed_at_monotonic_ns: int
    entries_digest: str
    payload_bytes: int
    inodes: int
    mount_row_digest: str
    per_mount_flags: tuple[str, ...]
    superblock_ro: bool
    statfs_effective_flags: int
    input_capacity_bytes: int
    input_capacity_inodes: int
    helper_phase: Phase


def _check(value, reason=Reason.CONTRACT):
    if not value:
        raise SealError(reason)


def _uint(value, *, positive=False):
    _check(type(value) is int and (1 if positive else 0) <= value < 2**64)


def _hash(value):
    _check(type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None)


def _identity(value, *, tmpfs=True):
    _check(type(value) is DirectoryIdentity)
    for name in ("device", "inode", "mount", "filesystem"):
        _uint(getattr(value, name), positive=name in ("inode", "mount"))
    _check(type(value.filesystem_id) is bytes and len(value.filesystem_id) == 8)
    _check(not tmpfs or value.filesystem == io.TMPFS)


def _namespace_identity(value):
    _check(type(value) is NamespaceIdentity)
    _uint(value.device)
    _uint(value.inode, positive=True)


def _json(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    _check(len(raw) <= _METADATA)
    return raw


def _digest(value):
    return hashlib.sha256(_json(value)).hexdigest()


def _record(value):
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {k: _record(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_record(v) for v in value]
    return value


@dataclass(frozen=True)
class _Plan:
    paths: tuple[str, ...]
    entries: tuple[EntryObservation, ...]
    binding_digest: str
    digest: str
    payload_bytes: int

    def children(self, path):
        prefix = "" if path == "." else path + "/"
        return tuple(p[len(prefix):] for p in self.paths[1:]
                     if p.startswith(prefix) and "/" not in p[len(prefix):])

    def entry(self, path):
        return self.entries[self.paths.index(path)]


def _plan(context, sealing):
    _check(type(context) is (SealContext if sealing else ObserveContext))
    c, b = context, context.binding
    _check(type(b) is Binding)
    for value in (b.attempt_id, b.worker_id):
        _check(type(value) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) is not None)
    _check(type(b.boot_id) is str and len(b.boot_id) == 36)
    try:
        _check(str(UUID(b.boot_id)) == b.boot_id)
    except ValueError:
        raise SealError(Reason.CONTRACT) from None
    _uint(b.fence, positive=True)
    for value in (b.manifest_sha256, b.profile_sha256, b.helper_sha256):
        _hash(value)
    _namespace_identity(b.namespace)
    _namespace_identity(b.initial_userns)
    _identity(b.root_view, tmpfs=False)
    _uint(b.original_start_ns)
    _uint(b.original_deadline_ns, positive=True)
    _check(0 < b.original_deadline_ns - b.original_start_ns <= 300_000_000_000)
    for fd in (c.input_fd, c.namespace_fd, c.initial_userns_fd, c.parent_fd):
        _check(type(fd) is int and 0 <= fd <= 2**31 - 1)
    _check(len({c.input_fd, c.namespace_fd, c.initial_userns_fd, c.parent_fd}) == 4)
    _identity(c.expected)
    _identity(c.parent, tmpfs=False)
    _check(c.parent.mount != c.expected.mount and c.parent.device != c.expected.device)
    o = c.initial_options
    _check(type(o) is InitialOptions and type(o.input_bytes) is int and o.input_bytes == _BYTES
           and type(o.input_inodes) is int and o.input_inodes == _NODES and type(o.noswap) is bool)
    s = c.staged
    _check(type(s) is StagingObservation and s.root == c.expected)
    _identity(s.root)
    _check(type(s.uid) is int and type(s.gid) is int and s.uid == s.gid == _STAGE)
    _check(type(s.entries) is tuple and len(s.entries) < _NODES)
    _check(type(s.payload_bytes) is int and type(s.inodes) is int)
    directories, files, parents, names, inodes = [], [], set(), {}, {c.expected.inode}
    total = 0
    for e in s.entries:
        _check(type(e) is EntryObservation and type(e.path) is str)
        try:
            relative_path(e.path, Limits())
        except AnalysisError:
            raise SealError(Reason.CONTRACT) from None
        _identity(e.identity)
        i = e.identity
        _check((i.device, i.mount, i.filesystem, i.filesystem_id) ==
               (c.expected.device, c.expected.mount, c.expected.filesystem, c.expected.filesystem_id))
        _check(i.inode not in inodes)
        inodes.add(i.inode)
        _check(e.path.casefold() not in names)
        _check(type(e.mode) is int and type(e.sha256) is str)
        if e.size is None:
            _check(e.mode == 0o700 and e.sha256 == "")
            directories.append(e.path)
        else:
            _check(type(e.size) is int and 0 <= e.size <= 2 * 1024 * 1024 and e.mode == 0o600)
            _hash(e.sha256)
            files.append(e)
            _check(len(files) <= 64)
            total += e.size
            _check(total <= _BYTES)
            parts = e.path.split("/")
            parents.update("/".join(parts[:n]) for n in range(1, len(parts)))
        names[e.path.casefold()] = e.path
    ordered = sorted(parents, key=lambda p: (p.count("/"), p))
    _check(directories == ordered and len(directories) + len(files) == len(s.entries))
    _check(tuple(e.path for e in s.entries) == (*directories, *(e.path for e in files)))
    _check(not any(p.casefold() in {f.path.casefold() for f in files} for p in parents))
    _check(total == s.payload_bytes and s.inodes == len(s.entries) + 1 <= _NODES)
    # Exactly AnalysisRequest.manifest_hash: original file order, no raw bytes.
    manifest = _digest([(e.path, e.sha256, e.size) for e in files])
    _check(manifest == b.manifest_sha256, Reason.BINDING)
    binding = _digest(_record(asdict(b)))
    entries = (EntryObservation(".", c.expected, 0o700, None, ""), *s.entries)
    rows = [{**_record(asdict(e)), "uid": 0, "gid": 0,
             "mode": 0o555 if e.size is None else 0o444} for e in entries]
    digest = _digest({"version": 1, "binding": binding, "manifest": manifest,
                      "parent": _record(asdict(c.parent)), "options": asdict(o), "entries": rows})
    if sealing:
        _check(type(c.intent) is SealIntent)
        _hash(c.intent.binding_digest)
        _hash(c.intent.plan_digest)
        _uint(c.intent.sequence, positive=True)
        _check((c.intent.binding_digest, c.intent.plan_digest) == (binding, digest), Reason.BINDING)
    return _Plan(tuple(e.path for e in entries), entries, binding, digest, total)


@dataclass(frozen=True)
class _MountRow:
    mount: int
    parent: int
    device: int
    root: str
    point: str
    flags: tuple[str, ...]
    filesystem: str
    super_flags: tuple[str, ...]


def _number(value):
    _check(re.fullmatch(r"[0-9]{1,20}", value) is not None, Reason.MOUNT)
    result = int(value)
    _check(result < 2**64, Reason.MOUNT)
    return result


def _unescape(value):
    _check(re.search(r"\\(?!040|011|012|134)", value) is None, Reason.MOUNT)
    value = re.sub(r"\\(040|011|012|134)", lambda m: chr(int(m[1], 8)), value)
    _check(value.startswith("/") and "\0" not in value, Reason.MOUNT)
    _check(value == "/" or all(value.split("/")[1:]), Reason.MOUNT)
    _check(all(p not in (".", "..") for p in value.split("/")), Reason.MOUNT)
    return value


def _options(value):
    values = value.split(",")
    _check(all(values) and len(set(values)) == len(values), Reason.MOUNT)
    _check(("ro" in values) != ("rw" in values), Reason.MOUNT)
    return tuple(sorted(values))


def _mountinfo(raw):
    _check(type(raw) is bytes and 0 < len(raw) <= _METADATA and raw.endswith(b"\n"), Reason.MOUNT)
    _check(raw.count(b"\n") <= 256 and all(c == 10 or 32 <= c <= 126 for c in raw), Reason.MOUNT)
    try:
        lines = raw.decode("ascii").splitlines()
    except UnicodeError:
        raise SealError(Reason.MOUNT) from None
    rows = []
    for line in lines:
        halves = line.split(" - ")
        _check(len(halves) == 2, Reason.MOUNT)
        left, right = halves[0].split(" "), halves[1].split(" ")
        _check(len(left) == 6 and len(right) == 3 and all(left + right), Reason.MOUNT)
        # No optional fields are admitted: shared/master/unbindable/idmapped or
        # an unknown future required field cannot silently become private.
        mount, parent = _number(left[0]), _number(left[1])
        _check(mount > 0 and parent > 0 and mount not in {r.mount for r in rows}, Reason.MOUNT)
        dev = left[2].split(":")
        _check(len(dev) == 2, Reason.MOUNT)
        major, minor = map(_number, dev)
        _check(major <= 0xfff and minor <= 0xfffff, Reason.MOUNT)
        rows.append(_MountRow(mount, parent, os.makedev(major, minor), _unescape(left[3]),
                              _unescape(left[4]), _options(left[5]), right[0], _options(right[2])))
    return tuple(rows)


# Fixed Linux x86_64 leaves. UAPI mount.h/nsfs.h/statfs.h and
# arch/x86/entry/syscalls/syscall_64.tbl define these layouts/numbers.
def _libc():
    _check(sys.platform == "linux" and platform.machine() == "x86_64"
           and struct.calcsize("P") == 8, Reason.OS)
    return ctypes.CDLL(None, use_errno=True)


def _result(value):
    if value < 0:
        raise OSError(ctypes.get_errno(), "fixed input sealing operation")
    return value


def _chown(fd):
    _result(_libc().fchownat(fd, b"", 0, 0, 0x1100))


def _chmod(fd, directory):
    os.fchmod(fd, 0o555 if directory else 0o444)


def _sync(fd):
    os.fsync(fd)


def _fspick(fd):
    return _result(_libc().syscall(433, fd, b"", 0x0d))


def _set_ro(fsfd):
    _result(_libc().syscall(431, fsfd, 0, b"ro", None, 0))


def _keep_noswap(fsfd):
    _result(_libc().syscall(431, fsfd, 0, b"noswap", None, 0))


def _reconfigure(fsfd):
    _result(_libc().syscall(431, fsfd, 7, None, None, 0))


def _mount_ro(fd):
    attributes = struct.pack("=QQQQ", 0x0f, 0, 0, 0)
    _result(_libc().syscall(442, fd, b"", 0x1800, attributes, 32))


def _capacity(fd):
    buf = ctypes.create_string_buffer(120)
    _result(_libc().fstatfs(fd, buf))
    kind, block, blocks = struct.unpack_from("=qqQ", buf.raw)
    inodes = struct.unpack_from("=Q", buf.raw, 40)[0]
    flags = struct.unpack_from("=Q", buf.raw, 80)[0]
    _check(kind == io.TMPFS and 0 < block <= _BYTES and blocks <= (2**64 - 1) // block,
           Reason.MOUNT)
    return blocks * block, inodes, flags


def _dup(fd):
    return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)


def _pin_flags(fd, directory):
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    _check(flags & os.O_PATH and (not directory or flags & os.O_DIRECTORY), Reason.BINDING)
    _check(fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC, Reason.BINDING)


def _close(fd):
    os.close(fd)


def _open(root, path):
    return io._open(root, path, os.O_PATH | (os.O_DIRECTORY if path == "." else 0))


def _input_pin(parent):
    # Only this fixed child may cross the admitted input mount boundary. The
    # caller immediately compares its full identity with the retained input pin.
    # Ordinary paths inside input keep the collector's NO_XDEV restriction.
    how = struct.pack("=QQQ", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC, 0, 0x0e)
    return _result(_libc().syscall(437, parent, b"input", how, len(how)))


def _reopen(proc, pin, directory):
    return os.open(str(pin), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC |
                   (os.O_DIRECTORY if directory else 0), dir_fd=proc)


def _proc():
    fd = os.open("/proc/self/fd", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _check(io._fs(fd)[0] == io.PROCFS, Reason.BINDING)
        return fd
    except BaseException:
        _close(fd)
        raise


def _metadata(fd):
    s = os.fstat(fd)
    return (io._identity(fd), s.st_mode, s.st_nlink, s.st_size, s.st_uid,
            s.st_gid, s.st_mtime_ns, s.st_ctime_ns)


def _xattrs(pin):
    # O_PATH cannot use flistxattr. Follow only our decimal pin through the
    # independently checked fixed procfs. Fixed buffer; never listxattr(size=0)
    # or Python's unbounded listxattr. Unknown labels/ACLs fail closed.
    buf = ctypes.create_string_buffer(4096)
    n = _result(_libc().listxattr(f"/proc/self/fd/{pin}".encode("ascii"), buf, len(buf)))
    _check(n == 0, Reason.METADATA)


def _read(fd, size):
    return os.read(fd, size)


def _scan(fd):
    return os.scandir(fd)


def _clock():
    return time.monotonic_ns()


def _fixed_read(path, limit, tick):
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        data = bytearray()
        while True:
            tick()
            chunk = _read(fd, min(65536, limit + 1 - len(data)))
            if not chunk:
                return bytes(data)
            data.extend(chunk)
            _check(len(data) <= limit, Reason.BINDING)
    finally:
        _close(fd)


def _ns_id(fd):
    s = os.fstat(fd)
    _check(io._fs(fd)[0] == _NSFS, Reason.BINDING)
    return NamespaceIdentity(s.st_dev, s.st_ino)


def _namespace(fd, userfd, binding):
    _check(_ns_id(fd) == binding.namespace and _ns_id(userfd) == binding.initial_userns, Reason.BINDING)
    _check(fcntl.ioctl(fd, 0xb703) == _NEWNS and fcntl.ioctl(userfd, 0xb703) == _NEWUSER, Reason.BINDING)
    owner = fcntl.ioctl(fd, 0xb701)
    try:
        _check(_ns_id(owner) == binding.initial_userns, Reason.BINDING)
    finally:
        _close(owner)
    for path, expected in (("/proc/self/ns/mnt", binding.namespace),
                           ("/proc/self/ns/user", binding.initial_userns)):
        current = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            _check(_ns_id(current) == expected, Reason.BINDING)
        finally:
            _close(current)
    view = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _check(io._identity(view) == binding.root_view, Reason.BINDING)
    finally:
        _close(view)


def _credentials(sealing, tick):
    raw = _fixed_read("/proc/self/status", 8192, tick)
    fields = {}
    for line in raw.splitlines():
        key, sep, value = line.partition(b":")
        _check(sep and key not in fields, Reason.BINDING)
        fields[key] = value.split()
    expected_id = b"0" if sealing else str(_OBSERVER).encode("ascii")
    for key in (b"Uid", b"Gid"):
        _check(fields.get(key) == [expected_id] * 4, Reason.BINDING)
    _check(fields.get(b"Groups") == [] and fields.get(b"NoNewPrivs") == [b"1"], Reason.BINDING)
    _check(fields.get(b"Threads") == [b"1"], Reason.BINDING)
    for key in (b"CapEff", b"CapPrm", b"CapBnd", b"CapAmb", b"CapInh"):
        value = fields.get(key)
        _check(value is not None and len(value) == 1 and re.fullmatch(b"[a-fA-F0-9]{16}", value[0]), Reason.BINDING)
        expected = _CAPS if sealing and key in (b"CapEff", b"CapPrm", b"CapBnd") else 0
        _check(int(value[0], 16) == expected, Reason.BINDING)
    # PR_GET_SECUREBITS is read-only. NOROOT + lock, no setuid fixups + lock.
    _check(_result(_libc().prctl(27, 0, 0, 0, 0)) == 0x0f, Reason.BINDING)


def _require_lifecycle():
    # No installed trusted producer can currently bind fresh-superblock history,
    # original intent mirroring, exclusive RO/O_PATH custody, initial-userns/
    # root-view admission, helper/LSM identity, quiescence and watchdog. Caller
    # hashes/flags cannot authenticate any of them. No configurable bypass.
    raise SealError(Reason.LIFECYCLE)


def seal_input(context: SealContext) -> SealObservation:
    entry_ns = _clock()
    plan = _plan(context, True)
    try:
        _require_lifecycle()
    except SealError as error:
        error.retained_binding_digest = plan.binding_digest
        raise
    return _operate(context, plan, True, entry_ns)


def observe_input(context: ObserveContext) -> SealObservation:
    entry_ns = _clock()
    plan = _plan(context, False)
    try:
        _require_lifecycle()
    except SealError as error:
        error.retained_binding_digest = plan.binding_digest
        raise
    return _operate(context, plan, False, entry_ns)


class _Run:
    def __init__(self, context, plan, entry_ns):
        self.context, self.plan = context, plan
        self.phase = Phase.PREFLIGHT
        self.mutated = False
        self.dispatched = False
        self.uncertain = False
        self.fds = set()
        now = _clock()
        self.end = min(context.binding.original_deadline_ns, entry_ns + 10_000_000_000)
        _check(now >= entry_ns >= context.binding.original_start_ns, Reason.DEADLINE)
        self.tick()

    def tick(self):
        _check(_clock() < self.end, Reason.DEADLINE)

    def mutate(self, function, *args):
        self.tick()
        self.mutated = self.dispatched = True
        try:
            function(*args)
        except BaseException:
            self.uncertain = True
            raise
        self.dispatched = False
        self.tick()

    @contextmanager
    def owned(self, fd):
        borrowed = (self.context.input_fd, self.context.namespace_fd,
                    self.context.initial_userns_fd, self.context.parent_fd)
        # A new open may use a closed stdio slot. Own and close that descriptor
        # too, while never accepting an existing borrowed pin as a new handle.
        _check(type(fd) is int and fd >= 0 and fd not in borrowed
               and fd not in self.fds and len(self.fds) < 32, Reason.BINDING)
        self.fds.add(fd)
        try:
            self.tick()
            yield fd
        except BaseException as error:
            # Internal observation leaves also close handles. Preserve their
            # uncertain receipts before cleanup can replace the exception with
            # a deadline error; no later unwind may downgrade UNKNOWN.
            if not isinstance(error, SealError) or error.reason == Reason.RECEIPT:
                self.uncertain = True
            raise
        finally:
            self.fds.remove(fd)
            try:
                _close(fd)  # never retry close: the descriptor may be reused
            except BaseException:
                self.uncertain = True
                raise SealError(Reason.RECEIPT) from None
            self.tick()

    @contextmanager
    def pin(self, root, path):
        # The stage-owned 0700 root cannot be searched before ownership handoff.
        # Use the retained exact pin itself, including for the first chown.
        if path == ".":
            yield root
        else:
            with self.owned(_open(root, path)) as fd:
                yield fd

    def node(self, fd, path, final=False, owned=False):
        self.tick()
        e = self.plan.entry(path)
        m = _metadata(fd)
        _check(m[0] == e.identity, Reason.METADATA)
        directory = e.size is None
        _check((stat.S_ISDIR(m[1]) if directory else stat.S_ISREG(m[1])), Reason.METADATA)
        mode = (0o555 if directory else 0o444) if final else (0o700 if directory else 0o600)
        uid = 0 if final or owned else _STAGE
        links = 2 + sum(self.plan.entry(p if path == "." else path + "/" + p).size is None
                        for p in self.plan.children(path)) if directory else 1
        _check(m[2] == links and stat.S_IMODE(m[1]) == mode and m[4:6] == (uid, uid), Reason.METADATA)
        _check(directory or m[3] == e.size, Reason.METADATA)
        _xattrs(fd)
        _check(_metadata(fd) == m, Reason.METADATA)
        return m

    def enumerate(self, fd, path):
        expected = self.plan.children(path)
        with _scan(fd) as entries:
            found = []
            for entry in entries:
                self.tick()
                found.append(entry.name)
                _check(len(found) <= len(expected), Reason.METADATA)
            _check(len(found) == len(expected) and set(found) == set(expected), Reason.METADATA)

    def hash(self, fd, path, before, total):
        count, digest = 0, hashlib.sha256()
        size = self.plan.entry(path).size
        while count <= size:
            self.tick()
            chunk = _read(fd, min(65536, size + 1 - count))
            _check(type(chunk) is bytes and len(chunk) <= min(65536, size + 1 - count), Reason.HASH)
            count += len(chunk)
            _check(count <= size and total + count <= _BYTES, Reason.HASH)
            if not chunk:
                break
            digest.update(chunk)
        _check(count == size and digest.hexdigest() == self.plan.entry(path).sha256, Reason.HASH)
        _check(_metadata(fd) == before, Reason.METADATA)
        return total + count

    def view(self, root, namespace, userns, parent, sealing, final=False):
        c = self.context
        self.tick()
        _namespace(namespace, userns, c.binding)
        _credentials(sealing, self.tick)
        boot = _fixed_read("/proc/sys/kernel/random/boot_id", 37, self.tick)
        _check(boot == (c.binding.boot_id + "\n").encode("ascii"), Reason.BINDING)
        p = _metadata(parent)
        _check(p[0] == c.parent and stat.S_ISDIR(p[1]) and stat.S_IMODE(p[1]) == 0o700
               and p[4:6] == (0, 0), Reason.BINDING)
        # Observer checks the handed-off parent pin, never traverses 0700 parent.
        if sealing:
            with self.owned(_input_pin(parent)) as relative:
                _check(_metadata(relative)[0] == c.expected, Reason.BINDING)
        _check(_metadata(root)[0] == c.expected, Reason.BINDING)
        raw = _fixed_read("/proc/self/mountinfo", _METADATA, self.tick)
        rows = _mountinfo(raw)
        by_id = {r.mount: r for r in rows}
        row = by_id.get(c.expected.mount)
        _check(row is not None and row.root == "/" and row.filesystem == "tmpfs"
               and row.device == c.expected.device and "idmapped" not in row.flags, Reason.MOUNT)
        root_row = by_id.get(c.binding.root_view.mount)
        _check(root_row is not None and root_row.point == root_row.root == "/"
               and root_row.device == c.binding.root_view.device, Reason.MOUNT)
        parent_row = by_id.get(c.parent.mount)
        _check(parent_row is not None and row.parent == parent_row.mount, Reason.MOUNT)
        # Bind the exact parent/input relationship without requiring observer
        # traversal. Original mount birth/parent path authority stays external.
        _check(row.point.endswith("/input") and row.point != "/input", Reason.MOUNT)
        _check(parent_row.point == "/" or row.point.startswith(parent_row.point.rstrip("/") + "/"), Reason.MOUNT)
        for other in rows:
            self.tick()
            _check(other.mount == row.mount or other.device != row.device, Reason.MOUNT)
            _check(other.mount == row.mount or not other.point.startswith(row.point + "/"), Reason.MOUNT)
            seen, cursor = set(), other
            while cursor.parent in by_id and cursor.parent != cursor.mount:
                _check(cursor.mount not in seen and cursor.parent != row.mount, Reason.MOUNT)
                seen.add(cursor.mount)
                cursor = by_id[cursor.parent]
            # Every visible non-root must lead to the real view root.
            _check(cursor.mount == root_row.mount and cursor.point == "/" and cursor.root == "/", Reason.MOUNT)
        required = {"nosuid", "nodev", "noexec"} | ({"ro"} if final else set())
        _check(required <= set(row.flags), Reason.MOUNT)
        _check(("noswap" in row.super_flags) == c.initial_options.noswap, Reason.MOUNT)
        capacity, inodes, flags = _capacity(root)
        _check((capacity, inodes) == (_BYTES, _NODES), Reason.MOUNT)
        if final:
            _check("ro" in row.super_flags and flags & 1, Reason.MOUNT)
        else:
            _check("rw" in row.flags and "rw" in row.super_flags and not flags & 1, Reason.MOUNT)
        return hashlib.sha256(raw).hexdigest(), row.flags, "ro" in row.super_flags, flags, capacity, inodes

    def verify(self, root, proc):
        total, rows = 0, []
        for path in self.plan.paths:
            with self.pin(root, path) as pin:
                before = self.node(pin, path, final=True)
                directory = self.plan.entry(path).size is None
                with self.owned(_reopen(proc, pin, directory)) as fd:
                    _check(_metadata(fd) == before, Reason.METADATA)
                    if directory:
                        self.enumerate(fd, path)
                    else:
                        total = self.hash(fd, path, before, total)
                    _check(_metadata(fd) == before, Reason.METADATA)
                _check(_metadata(pin) == before, Reason.METADATA)
                rows.append([path, _record(asdict(before[0])), *before[1:]])
        _check(total == self.plan.payload_bytes, Reason.HASH)
        return _digest(rows)


def _operate(context, plan, sealing, entry_ns):
    """Private sequencing engine; public entry cannot bypass lifecycle refusal.

    Tests exercise this engine over stateful fake OS leaves, not live storage.
    """
    run = None
    try:
        run = _Run(context, plan, entry_ns)
        for fd in (context.input_fd, context.parent_fd):
            _pin_flags(fd, True)
        with run.owned(_dup(context.input_fd)) as root, \
                run.owned(_dup(context.namespace_fd)) as namespace, \
                run.owned(_dup(context.initial_userns_fd)) as userns, \
                run.owned(_dup(context.parent_fd)) as parent, run.owned(_proc()) as proc:
            run.view(root, namespace, userns, parent, sealing, final=not sealing)
            if sealing:
                run.phase = Phase.OWNERSHIP
                for path in (p for p in plan.paths if plan.entry(p).size is None):
                    with run.pin(root, path) as pin:
                        run.node(pin, path)
                        run.mutate(_chown, pin)
                        run.node(pin, path, owned=True)
                        with run.owned(_reopen(proc, pin, True)) as fd:
                            run.node(fd, path, owned=True)
                            run.enumerate(fd, path)
                run.phase = Phase.FILES
                total = 0
                for path in (p for p in plan.paths if plan.entry(p).size is not None):
                    with run.pin(root, path) as pin:
                        run.node(pin, path)
                        run.mutate(_chown, pin)
                        run.node(pin, path, owned=True)
                        with run.owned(_reopen(proc, pin, False)) as fd:
                            run.node(fd, path, owned=True)
                            run.mutate(_chmod, fd, False)
                            before = run.node(fd, path, final=True)
                            total = run.hash(fd, path, before, total)
                            run.mutate(_sync, fd)
                            _check(_metadata(fd) == before, Reason.METADATA)
                        run.node(pin, path, final=True)
                run.phase = Phase.DIRECTORIES
                for path in reversed(tuple(p for p in plan.paths if plan.entry(p).size is None)):
                    with run.pin(root, path) as pin:
                        run.node(pin, path, owned=True)
                        with run.owned(_reopen(proc, pin, True)) as fd:
                            run.node(fd, path, owned=True)
                            run.mutate(_chmod, fd, True)
                            run.mutate(_sync, fd)
                            run.node(fd, path, final=True)
                run.phase = Phase.VERIFY
                run.verify(root, proc)
                run.view(root, namespace, userns, parent, True)
                run.phase = Phase.SUPERBLOCK
                # fspick itself allocates a reconfiguration context, so even a
                # lost fspick receipt is unknown; no replay or fallback.
                run.tick()
                run.mutated = run.dispatched = True
                fsfd = _fspick(root)
                run.dispatched = False
                with run.owned(fsfd):
                    run.mutate(_set_ro, fsfd)
                    if context.initial_options.noswap:
                        run.mutate(_keep_noswap, fsfd)
                    run.mutate(_reconfigure, fsfd)
                run.phase = Phase.MOUNT
                run.mutate(_mount_ro, root)
            run.phase = Phase.VERIFY if sealing else Phase.OBSERVE
            view = run.view(root, namespace, userns, parent, sealing, final=True)
            entries = run.verify(root, proc)
            # Recheck namespace/capacity/RO after hashes as well as before them.
            _check(run.view(root, namespace, userns, parent, sealing, final=True) == view, Reason.MOUNT)
            result = SealObservation(plan.binding_digest, plan.digest, context.binding.namespace,
                                     context.expected, context.binding.manifest_sha256, _clock(), entries,
                                     plan.payload_bytes, len(plan.paths), *view, run.phase)
        run.tick()  # all owned closes must succeed before any result is returned
        _json(_record(asdict(result)))
        run.tick()
        return result
    except BaseException as error:
        mutated = run.mutated if run else False
        unknown = ((run.dispatched or run.uncertain) if run else False) or not isinstance(error, SealError) or (
            isinstance(error, SealError) and error.reason == Reason.RECEIPT)
        reason = error.reason if isinstance(error, SealError) else Reason.OS
        outcome = Outcome.UNKNOWN if unknown else Outcome.PARTIAL if mutated else Outcome.REFUSED
        raise SealError(reason, run.phase if run else Phase.PREFLIGHT, possibly_mutated=mutated,
                        operation_outcome=outcome, retained_binding_digest=plan.binding_digest) from None
