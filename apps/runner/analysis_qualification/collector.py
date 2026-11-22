"""Linux stopped-output byte observations; no runtime or evidence authority.

Only a trusted lifecycle owner may call collect after independently stopping all
writers and retaining the directory identity. This module cannot prove that stop.
The fixed helper is also executable by its parent, never a runtime launcher.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import hashlib
import math
import os
import platform
import selectors
import stat
import struct
import subprocess
import sys
import time

FILE_BYTES = 1024 * 1024
TOTAL_BYTES = 2 * FILE_BYTES
TMPFS = 0x01021994
PROCFS = 0x9FA0
_SETS = {"result": ("result.json",), "trial": ("inventory.json", "preview.json")}
_PROTOCOL_BYTES = TOTAL_BYTES + 8
_CLEANUP_SECONDS = 0.25


class CollectionError(Exception):
    """No partial result; uncertain launches/children require reconciliation."""

    def __init__(self, reason, child=None, *, launch_uncertain=False):
        super().__init__(reason)
        self.child = child
        self.launch_uncertain = launch_uncertain


@dataclass(frozen=True)
class DirectoryIdentity:
    device: int
    inode: int
    mount: int
    filesystem: int
    filesystem_id: bytes


@dataclass(frozen=True)
class Observation:
    # Deliberately not analysis_artifacts.Quarantine: no request, sandbox or
    # admission binding. Artifact's digest/immutable-byte contract is reused.
    artifacts: tuple = field(repr=False)


def _check(value):
    if not value:
        raise CollectionError("collection rejected")


def _remaining(deadline):
    _check(type(deadline) in (int, float))
    try:
        _check(math.isfinite(deadline))
        remaining = deadline - time.monotonic()
    except (OverflowError, TypeError):
        raise CollectionError("invalid deadline") from None
    _check(remaining > 0)
    return remaining


def _libc():
    _check(sys.platform == "linux" and platform.machine() == "x86_64")
    return ctypes.CDLL(None, use_errno=True)


def _fs(fd):
    # Linux x86_64 statfs ABI: type at 0, fsid at 56. Oversized destination.
    buf = ctypes.create_string_buffer(256)
    _check(_libc().fstatfs(fd, buf) == 0)
    return struct.unpack_from("=q", buf.raw)[0], buf.raw[56:64]


def _mount(fd):
    buf = ctypes.create_string_buffer(256)
    # statx(AT_EMPTY_PATH|AT_SYMLINK_NOFOLLOW), require STATX_MNT_ID.
    _check(_libc().statx(fd, b"", 0x1100, 0x1000, buf) == 0)
    _check(struct.unpack_from("=I", buf.raw)[0] & 0x1000)
    return struct.unpack_from("=Q", buf.raw, 144)[0]


def _identity(fd):
    s = os.fstat(fd)
    kind, fsid = _fs(fd)
    return DirectoryIdentity(s.st_dev, s.st_ino, _mount(fd), kind, fsid)


def _open(directory, name, flags, mode=0):
    # openat2 x86_64: BENEATH|NO_SYMLINKS|NO_MAGICLINKS|NO_XDEV.
    how = struct.pack("=QQQ", flags | os.O_CLOEXEC, mode, 0x0F)
    fd = _libc().syscall(437, directory, name.encode("ascii"), how, len(how))
    _check(fd >= 0)
    return fd


def _metadata(fd):
    s = os.fstat(fd)
    return (_identity(fd), s.st_mode, s.st_nlink, s.st_size,
            s.st_mtime_ns, s.st_ctime_ns)


def _entries(fd, names):
    enum = _open(fd, ".", os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.scandir(enum) as entries:
            found = []
            for entry in entries:
                found.append(entry.name)
                _check(len(found) <= len(names))  # consumes at most expected+1
            _check(set(found) == set(names) and len(found) == len(names))
    finally:
        os.close(enum)


def _read_pinned(proc, pin, before, deadline):
    """Read only an already type/size-checked regular-file pin via trusted procfs."""
    size = before[3]
    data_fd = os.open(str(pin), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=proc)
    try:
        _check(_metadata(data_fd) == before)
        data = bytearray()
        while len(data) <= size:
            _remaining(deadline)
            chunk = os.read(data_fd, min(65536, size + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        _check(len(data) == size and _metadata(data_fd) == before)
        return bytes(data)
    finally:
        os.close(data_fd)


def _read_set(fd, expected, selector, deadline):
    _remaining(deadline)
    _check(selector in _SETS and expected.filesystem == TMPFS)
    _check(stat.S_ISDIR(os.fstat(fd).st_mode) and _identity(fd) == expected)
    directory_before = _metadata(fd)
    names = _SETS[selector]
    _entries(fd, names)
    pins = []
    result = []
    proc = None
    try:
        # Narrow exception: fixed trusted procfs FD directory, never a supplied
        # proc path. Only decimal descriptors pinned below are dereferenced.
        proc = os.open("/proc/self/fd", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        _check(_fs(proc)[0] == PROCFS)
        for name in names:
            _remaining(deadline)
            pin = _open(fd, name, os.O_PATH)
            try:
                before = _metadata(pin)
            except BaseException:
                os.close(pin)
                raise
            pins.append((name, pin, before))
            identity, mode, links, size, _, _ = before
            _check(stat.S_ISREG(mode) and links == 1 and 0 <= size <= FILE_BYTES)
            _check(identity.mount == expected.mount and identity.device == expected.device
                   and identity.filesystem == TMPFS and identity.filesystem_id == expected.filesystem_id)
            data = _read_pinned(proc, pin, before, deadline)
            result.append(data)
            _check(sum(map(len, result)) <= TOTAL_BYTES)
        _entries(fd, names)
        for name, pin, before in pins:
            _check(_metadata(pin) == before)
            again = _open(fd, name, os.O_PATH)
            try:
                _check(_metadata(again) == before)
            finally:
                os.close(again)
        _check(_metadata(fd) == directory_before and _identity(fd) == expected)
        _remaining(deadline)
        return tuple(result)
    finally:
        for _, pin, _ in pins:
            os.close(pin)
        if proc is not None:
            os.close(proc)


def _decode(raw, selector):
    _check(len(raw) <= _PROTOCOL_BYTES)
    data = []
    offset = 0
    for _ in _SETS[selector]:
        _check(offset + 4 <= len(raw))
        size = struct.unpack_from("!I", raw, offset)[0]
        offset += 4
        _check(size <= FILE_BYTES and offset + size <= len(raw))
        data.append(bytes(raw[offset:offset + size]))
        offset += size
    _check(offset == len(raw) and sum(map(len, data)) <= TOTAL_BYTES)
    return tuple(data)


def _stop(child):
    try:
        if child.poll() is None:
            child.kill()  # only our unreaped direct child; no process-group IDs
        child.wait(timeout=_CLEANUP_SECONDS)
    except BaseException:
        raise CollectionError("collector stop/reap uncertain", child) from None


def _receive(child, deadline):
    raw = bytearray()
    with selectors.DefaultSelector() as ready:
        ready.register(child.stdout, selectors.EVENT_READ)
        while True:
            _check(ready.select(_remaining(deadline)))
            chunk = os.read(child.stdout.fileno(), min(65536, _PROTOCOL_BYTES + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
            _check(len(raw) <= _PROTOCOL_BYTES)
    _check(child.wait(timeout=_remaining(deadline)) == 0)
    _remaining(deadline)
    return raw


def collect(directory_fd: int, expected: DirectoryIdentity, output_set: str,
            deadline: float) -> Observation:
    """Collect fixed bytes after independent stop; original monotonic deadline.

    Linux x86_64 + openat2/statx mount IDs + tmpfs + trusted procfs required.
    Cleanup has a separate 250ms reap window; expiry never proves termination.
    CollectionError.child retains the Popen handle if cleanup is uncertain.
    Interrupted construction may not return a handle; launch_uncertain then
    requires the external lifecycle owner to reconcile its reserved scope.
    """
    _remaining(deadline)
    _check(type(directory_fd) is int and directory_fd >= 0)
    _check(type(expected) is DirectoryIdentity and type(output_set) is str and output_set in _SETS)
    _check(all(type(v) is int and 0 <= v < 2**64 for v in
               (expected.device, expected.inode, expected.mount, expected.filesystem)))
    _check(type(expected.filesystem_id) is bytes and len(expected.filesystem_id) == 8)
    try:
        import fcntl
        # The caller may supply 0, 1 or 2. Popen redirects those slots, so pass
        # an owned duplicate above them without changing the caller's handle.
        helper_fd = fcntl.fcntl(directory_fd, fcntl.F_DUPFD_CLOEXEC, 3)
    except (ImportError, OSError, ValueError, OverflowError):
        raise CollectionError("collector directory unavailable") from None
    try:
        args = [sys.executable, "-I", "-S", os.path.abspath(__file__), str(helper_fd),
                *(str(v) for v in (expected.device, expected.inode, expected.mount, expected.filesystem)),
                expected.filesystem_id.hex(), output_set, str(deadline)]
        try:
            child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env={"LC_ALL": "C"},
                                     close_fds=True, pass_fds=(helper_fd,), cwd="/")
        except BaseException:
            # Popen can be interrupted after creating the child but before returning
            # its handle. Never interpret that exception as proof that nothing ran.
            raise CollectionError("collector launch uncertain", launch_uncertain=True) from None
        try:
            raw = _receive(child, deadline)
            values = _decode(raw, output_set)
            from apps.runner.analysis_artifacts import Artifact
            observation = Observation(tuple(Artifact(name, "application/json", hashlib.sha256(data).hexdigest(), data)
                                            for name, data in zip(_SETS[output_set], values)))
            _remaining(deadline)
            return observation
        except BaseException:
            _stop(child)
            raise
        finally:
            child.stdout.close()
    finally:
        os.close(helper_fd)


def _child():
    try:
        fd = int(sys.argv[1])
        expected = DirectoryIdentity(*(int(v) for v in sys.argv[2:6]), bytes.fromhex(sys.argv[6]))
        values = _read_set(fd, expected, sys.argv[7], float(sys.argv[8]))
        for data in values:
            sys.stdout.buffer.write(struct.pack("!I", len(data)))
            sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(_child())
