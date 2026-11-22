"""Task-owned synthetic tmpfs fixtures; no runtime or containment proof."""
from dataclasses import FrozenInstanceError, replace
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import stat
import struct
import subprocess
import sys
import tempfile
import time

import pytest

from apps.runner.analysis_backend import InputFile
from apps.runner.analysis_qualification import input_stager as s


def file(path="source/data.bin", data=b"\xff\0opaque"):
    return InputFile(path, hashlib.sha256(data).hexdigest(), data)


def deadline():
    return time.monotonic() + 5


@pytest.fixture
def directory():
    if sys.platform != "linux" or platform.machine() != "x86_64" or not Path("/dev/shm").is_dir():
        pytest.skip("requires Linux x86_64 and existing tmpfs")
    with tempfile.TemporaryDirectory(prefix="trellum-input-stager-sol-", dir="/dev/shm") as name:
        root = Path(name)
        fd = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            identity = s.io._identity(fd)
            assert identity.filesystem == s.io.TMPFS
            yield root, fd, identity
        finally:
            os.close(fd)


def stage_local(directory, files=None):
    return s._stage(directory[1], directory[2], files if files is not None else (file(),), deadline())


def test_exact_bytes_layout_modes_and_immutable_observations(directory, monkeypatch):
    root, fd, identity = directory
    files = (file(), file("source/nested/empty", b""), file("analysis.py", b"raise RuntimeError('never executed')"))
    synced = []
    original_sync = os.fsync
    def sync(target):
        synced.append((stat.S_ISDIR(os.fstat(target).st_mode), s.io._identity(target).inode))
        original_sync(target)
    monkeypatch.setattr(os, "fsync", sync)
    result = stage_local(directory, files)
    assert result.root == identity == s.io._identity(fd)
    assert (result.uid, result.gid) == (os.geteuid(), os.getegid())
    assert result.inodes == 6 and result.payload_bytes == sum(len(f.data) for f in files)
    assert len(synced) == result.inodes and sum(isdir for isdir, _ in synced) == 3
    for entry in result.entries:
        target = root / entry.path
        assert stat.S_IMODE(target.stat().st_mode) == entry.mode
        pin = os.open(target, os.O_PATH)
        try:
            assert s.io._identity(pin) == entry.identity
        finally:
            os.close(pin)
        if entry.size is not None:
            assert target.read_bytes() == next(f.data for f in files if f.path == entry.path)
            assert entry.sha256 == hashlib.sha256(target.read_bytes()).hexdigest()
            assert target.stat().st_nlink == 1
    with pytest.raises(FrozenInstanceError):
        result.payload_bytes = 0
    assert not hasattr(result, "sealed") and not hasattr(result, "authorized")
    # Success deliberately leaves bytes owner-mutable; sealing is a future step.
    (root / files[0].path).write_bytes(b"owner mutation")
    assert result.entries[-3].sha256 == files[0].sha256


@pytest.mark.parametrize("path", ["/absolute", "../escape", "a/../b", "a//b", "./a", "a\\b", "a\0b",
                                  " space", "a/space ", "a/\u00e9", ".git/config", "a/.ENVx", "credentials.json",
                                  "a/token.txt", "a/private.key", "a/" * 8 + "leaf"])
def test_path_refusal_before_any_write(directory, path, monkeypatch):
    monkeypatch.setattr(os, "mkdir", lambda *a, **k: pytest.fail("mkdir before preflight"))
    original_open = s.io._open
    def opening(fd, name, flags, mode=0):
        assert not flags & os.O_CREAT
        return original_open(fd, name, flags, mode)
    monkeypatch.setattr(s.io, "_open", opening)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory, (file(path),))
    assert not error.value.possibly_mutated and not list(directory[0].iterdir())


@pytest.mark.parametrize("paths", [("a", "a"), ("a", "A"), ("a", "a/b"), ("a/b", "a"),
                                   ("A/x", "a/y"), ("a/B/x", "a/b/y"), ("a/x", "A")])
def test_all_file_and_directory_alias_conflicts(directory, paths):
    with pytest.raises(s.StagingError) as error:
        stage_local(directory, tuple(file(p) for p in paths))
    assert not error.value.possibly_mutated and not list(directory[0].iterdir())


@pytest.mark.parametrize("field,value", [("sha256", "0" * 64), ("sha256", True), ("data", bytearray(b"x")),
                                         ("path", 1), ("data", b"different")])
def test_frozen_metadata_revalidated(directory, field, value):
    corrupt = file()
    object.__setattr__(corrupt, field, value)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory, (corrupt,))
    assert not error.value.possibly_mutated and not list(directory[0].iterdir())


@pytest.mark.parametrize("files", [[], (object(),), tuple(file(str(i)) for i in range(65)),
                                   (file("big", b"x" * (2 * 1024**2 + 1)),),
                                   tuple(file(str(i), b"x" * (2 * 1024**2)) for i in range(5))])
def test_manifest_fixed_bounds(directory, files):
    with pytest.raises(s.StagingError) as error:
        stage_local(directory, files)
    assert not error.value.possibly_mutated and not list(directory[0].iterdir())


def inode_manifest(shared):
    paths = [f"d{i}/b/c/d/e/f/g/x" for i in range(64)]
    if shared:
        paths[-1] = "d0/z/c/d/e/f/g/x"
    return tuple(file(p, b"") for p in paths)


def test_inode_preflight_includes_root_and_every_unique_directory(directory):
    assert len(s._plan(inode_manifest(True), deadline()).paths) == 512
    assert len(s._plan(tuple(file(str(i), b"") for i in range(64)), deadline()).paths) == 65
    with pytest.raises(s.StagingError) as error:
        stage_local(directory, inode_manifest(False))  # 448 dirs + 64 files + root
    assert not error.value.possibly_mutated and not list(directory[0].iterdir())


@pytest.mark.parametrize("field", ["device", "inode", "mount", "filesystem", "filesystem_id"])
def test_expected_identity_mismatch_is_write_free(directory, field):
    identity = directory[2]
    value = b"mismatch" if field == "filesystem_id" else getattr(identity, field) + 1
    with pytest.raises(s.StagingError) as error:
        s._stage(directory[1], replace(identity, **{field: value}), (file(),), deadline())
    assert not error.value.possibly_mutated and not list(directory[0].iterdir())


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o777, 0o1700, 0o2700])
def test_root_owner_only_exact_mode_required(directory, mode):
    directory[0].chmod(mode)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert not error.value.possibly_mutated


@pytest.mark.parametrize("owner", ["uid", "gid"])
def test_injected_root_owner_mismatch(directory, monkeypatch, owner):
    original = s._state
    def state(fd):
        metadata, uid, gid = original(fd)
        return metadata, uid + (owner == "uid"), gid + (owner == "gid")
    monkeypatch.setattr(s, "_state", state)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert not error.value.possibly_mutated and not list(directory[0].iterdir())


@pytest.mark.parametrize("kind", ["file", "directory", "symlink", "fifo", "hardlink", "many"])
def test_nonempty_root_rejected_without_traversal(directory, kind, monkeypatch):
    root = directory[0]
    if kind == "directory":
        (root / "unexpected").mkdir()
        (root / "unexpected" / "deep").touch()
    elif kind == "symlink":
        (root / "unexpected").symlink_to("/proc/self/fd")
    elif kind == "fifo":
        os.mkfifo(root / "unexpected")
    else:
        (root / "unexpected").write_bytes(b"keep")
        if kind == "hardlink":
            os.link(root / "unexpected", root / "alias")
        elif kind == "many":
            for i in range(50):
                (root / str(i)).touch()
    original = s.io._open
    def opening(fd, name, flags, mode=0):
        assert name == ".", "traversed unexpected tree"
        return original(fd, name, flags, mode)
    monkeypatch.setattr(s.io, "_open", opening)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert not error.value.possibly_mutated and not (root / "source").exists()


@pytest.mark.parametrize("failure", ["enospc", "zero-write", "fsync", "identity"])
def test_injected_failures_fence_partial_tree_and_close_writers(directory, monkeypatch, failure):
    original_write, original_sync, original_identity = os.write, os.fsync, s.io._identity
    writable = []
    original_open = s.io._open
    def opening(fd, name, flags, mode=0):
        result = original_open(fd, name, flags, mode)
        if flags & os.O_WRONLY:
            writable.append(result)
        return result
    def writing(fd, data):
        if failure == "enospc":
            original_write(fd, data[:1])
            raise OSError(errno.ENOSPC, "injected")
        if failure == "zero-write":
            return 0
        return original_write(fd, data)
    def syncing(fd):
        if failure == "fsync":
            raise OSError(errno.EIO, "injected")
        return original_sync(fd)
    def identity(fd):
        found = original_identity(fd)
        return replace(found, mount=found.mount + 1) if failure == "identity" and fd in writable else found
    monkeypatch.setattr(s.io, "_open", opening)
    monkeypatch.setattr(os, "write", writing)
    monkeypatch.setattr(os, "fsync", syncing)
    monkeypatch.setattr(s.io, "_identity", identity)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert error.value.possibly_mutated and (directory[0] / "source/data.bin").exists()
    assert len(writable) == 1
    with pytest.raises(OSError):
        os.fstat(writable[0])
    assert s.io._identity(directory[1]) == directory[2]


def test_short_writes_complete_exactly_without_replaying_bytes(directory, monkeypatch):
    original = os.write
    count = 0
    def writing(fd, data):
        nonlocal count
        count += 1
        return original(fd, data[:3])
    monkeypatch.setattr(os, "write", writing)
    result = stage_local(directory, (file("data", b"0123456789"),))
    assert result.payload_bytes == 10 and count == 4
    assert (directory[0] / "data").read_bytes() == b"0123456789"


def test_directory_fsync_failure_is_not_success_and_does_not_roll_back(directory, monkeypatch):
    original = os.fsync
    calls = []
    def syncing(fd):
        is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        calls.append(is_directory)
        if is_directory:
            raise OSError(errno.ENOSPC, "injected directory sync")
        original(fd)
    monkeypatch.setattr(os, "fsync", syncing)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert error.value.possibly_mutated and calls == [False, True]
    assert (directory[0] / "source/data.bin").read_bytes() == file().data


def test_mkdir_failure_is_conservatively_fenced_without_retry(directory, monkeypatch):
    calls = []
    def mkdir(*args, **kwargs):
        calls.append((args, kwargs))
        raise OSError(errno.ENOSPC, "injected mkdir")
    monkeypatch.setattr(os, "mkdir", mkdir)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert error.value.possibly_mutated and len(calls) == 1
    assert not list(directory[0].iterdir())


def test_success_closes_every_owned_descriptor(directory, monkeypatch):
    original_open, original_close = s.io._open, os.close
    owned = set()
    def opening(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        owned.add(fd)
        return fd
    def closing(fd):
        original_close(fd)
        owned.discard(fd)
    monkeypatch.setattr(s.io, "_open", opening)
    monkeypatch.setattr(os, "close", closing)
    stage_local(directory)
    assert not owned and s.io._identity(directory[1]) == directory[2]


def test_enumeration_consumes_only_admitted_plus_one(directory, monkeypatch):
    original = os.scandir
    counts = []
    class Entries:
        def __init__(self, fd):
            self.iterator = original(fd)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.iterator.close()
        def __iter__(self):
            for entry in self.iterator:
                counts[-1] += 1
                yield entry
    def scanning(fd):
        counts.append(0)
        return Entries(fd)
    for i in range(50):
        (directory[0] / str(i)).touch()
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scanning)
        with pytest.raises(s.StagingError) as error:
            stage_local(directory)
    assert not error.value.possibly_mutated and counts == [1]


def test_injected_untrusted_procfs_fails_and_closes_pin(directory, monkeypatch):
    original_fs, original_open = s.io._fs, os.open
    proc_fds = []
    def opening(path, *args, **kwargs):
        fd = original_open(path, *args, **kwargs)
        if path == "/proc/self/fd":
            proc_fds.append(fd)
        return fd
    def filesystem(fd):
        kind, fsid = original_fs(fd)
        return (0, fsid) if kind == s.io.PROCFS else (kind, fsid)
    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(s.io, "_fs", filesystem)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert error.value.possibly_mutated and len(proc_fds) == 1
    with pytest.raises(OSError):
        os.fstat(proc_fds[0])


@pytest.mark.parametrize("mutation", ["symlink", "fifo", "hardlink", "directory", "length", "hash", "replacement", "extra"])
def test_injected_final_tree_failures_leave_attempt_fenced(directory, monkeypatch, mutation):
    original = s._verify
    def verify(*args):
        path = directory[0] / "source/data.bin"
        if mutation in {"symlink", "fifo", "directory", "replacement"}:
            path.unlink()
            if mutation == "symlink":
                path.symlink_to("/proc/self/fd/0")
            elif mutation == "fifo":
                os.mkfifo(path)
            elif mutation == "directory":
                path.mkdir()
            else:
                path.write_bytes(b"\xff\0opaque")
        elif mutation == "hardlink":
            os.link(path, directory[0] / "alias")
        elif mutation == "extra":
            (directory[0] / "source/unexpected").mkdir()
            (directory[0] / "source/unexpected/deep").touch()
        else:
            path.write_bytes(b"x" if mutation == "length" else b"x" * len(b"\xff\0opaque"))
        return original(*args)
    monkeypatch.setattr(s, "_verify", verify)
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert error.value.possibly_mutated and (directory[0] / "source").is_dir()


@pytest.mark.parametrize("primitive", ["openat2", "statx", "fstatfs"])
def test_unsupported_descriptor_primitives_fail_closed(directory, monkeypatch, primitive):
    original = s.io._libc
    class Failed:
        def __getattr__(self, name):
            return (lambda *a: -1) if name == {"openat2": "syscall"}.get(primitive, primitive) else getattr(original(), name)
    monkeypatch.setattr(s.io, "_libc", lambda: Failed())
    with pytest.raises(s.StagingError) as error:
        stage_local(directory)
    assert not error.value.possibly_mutated


@pytest.mark.parametrize("value", [None, True, float("nan"), float("inf"), 0, -1, 10**400])
def test_invalid_deadline_never_launches(directory, monkeypatch, value):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(s.StagingError) as error:
        s.stage(directory[1], directory[2], (file(),), value)
    assert not error.value.possibly_mutated


def test_deadline_not_renewed_after_writes(directory, monkeypatch):
    original = s._verify
    end = deadline()
    def expired(*args):
        monkeypatch.setattr(s.io.time, "monotonic", lambda: end + 1)
        return original(*args)
    monkeypatch.setattr(s, "_verify", expired)
    with pytest.raises(s.StagingError) as error:
        s._stage(directory[1], directory[2], (file(),), end)
    assert error.value.possibly_mutated


def test_incoming_bounded_protocol_and_hashes(monkeypatch):
    files = (file(),)
    payload = s._encode(s._plan(files, deadline()))
    stream = io.BytesIO(payload)
    monkeypatch.setattr(os, "read", lambda fd, size: stream.read(size))
    assert s._incoming(0, deadline()) == files


@pytest.mark.parametrize("raw", [b"", b"badmagic", s._MAGIC + struct.pack("!I", s._HEADER_BYTES + 1),
                                  s._MAGIC + struct.pack("!I", 2) + b"{}",
                                  s._MAGIC + struct.pack("!I", 2) + b"[[",
                                  s._MAGIC + struct.pack("!I", 2) + b"[]extra"])
def test_bad_incoming_frames_before_stage(monkeypatch, raw):
    stream = io.BytesIO(raw)
    monkeypatch.setattr(os, "read", lambda fd, size: stream.read(size))
    with pytest.raises(Exception):
        s._incoming(0, deadline())


@pytest.mark.parametrize("mutation", ["digest", "truncated", "surplus", "total"])
def test_incoming_rejects_invalid_payload_before_any_mutation(monkeypatch, mutation):
    payload = s._encode(s._plan((file(),), deadline()))
    if mutation == "digest":
        payload = payload[:-1] + b"X"
    elif mutation == "truncated":
        payload = payload[:-1]
    elif mutation == "surplus":
        payload += b"X"
    else:
        header = json.dumps([[str(i), "0" * 64, s._LIMITS.file_bytes] for i in range(5)]).encode()
        payload = s._MAGIC + struct.pack("!I", len(header)) + header
    stream = io.BytesIO(payload)
    monkeypatch.setattr(os, "read", lambda fd, size: stream.read(size))
    monkeypatch.setattr(s, "_stage", lambda *a: pytest.fail("mutated"))
    with pytest.raises(Exception):
        s._incoming(0, deadline())


@pytest.mark.parametrize("spec", [[["a", "0" * 64, True]], [["a", "0" * 64, -1]],
                                   [["a", "0" * 64, s._LIMITS.file_bytes + 1]],
                                   [["a", "0" * 64, 0]] * 65, [["a"]], [["../x", "0" * 64, 0]]])
def test_incoming_metadata_bounds(monkeypatch, spec):
    header = json.dumps(spec).encode()
    stream = io.BytesIO(s._MAGIC + struct.pack("!I", len(header)) + header)
    monkeypatch.setattr(os, "read", lambda fd, size: stream.read(size))
    with pytest.raises(Exception):
        s._incoming(0, deadline())


def test_child_launch_allowlist_and_uncertainty(directory, monkeypatch):
    launches = []
    monkeypatch.setenv("SYNTHETIC_CREDENTIAL", "must-not-inherit")
    end = deadline()
    def launch(args, **kwargs):
        launches.append((args, kwargs, s.io._identity(int(args[4]))))
        raise KeyboardInterrupt
    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(s.StagingError) as error:
        s.stage(directory[1], directory[2], (file(),), end)
    assert error.value.possibly_mutated and error.value.launch_uncertain and error.value.child is None
    args, kwargs, identity = launches[0]
    passed = int(args[4])
    assert passed >= 3 and passed != directory[1] and identity == directory[2]
    with pytest.raises(OSError):
        os.fstat(passed)
    assert args[:4] == [sys.executable, "-I", "-S", str(Path(s.__file__).absolute())]
    assert args[-1] == str(end)
    assert kwargs == dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={"LC_ALL": "C"}, close_fds=True, pass_fds=(passed,), cwd="/", umask=0o077)
    assert s.io._identity(directory[1]) == directory[2]


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_prelaunch_close_error_preserves_write_free_refusal(directory, monkeypatch, failure):
    import fcntl

    original_duplicate, original_close = fcntl.fcntl, os.close
    original_remaining = s.io._remaining
    duplicates, closes = [], []

    def duplicate(*args):
        fd = original_duplicate(*args)
        duplicates.append(fd)
        return fd

    def remaining(end):
        if duplicates:
            raise s.io.CollectionError("injected expiry after duplication")
        return original_remaining(end)

    def close(fd):
        original_close(fd)
        if fd in duplicates:
            closes.append(fd)
            raise failure("injected duplicate close failure")

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "fcntl", duplicate)
        patch.setattr(s.io, "_remaining", remaining)
        patch.setattr(os, "close", close)
        patch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("launched"))
        with pytest.raises(s.StagingError) as error:
            s.stage(directory[1], directory[2], (file(),), deadline())
    assert not error.value.possibly_mutated
    assert error.value.child is None and not error.value.launch_uncertain
    assert len(duplicates) == 1 and closes == duplicates
    with pytest.raises(OSError):
        os.fstat(duplicates[0])
    assert s.io._identity(directory[1]) == directory[2]
    assert not list(directory[0].iterdir())


@pytest.mark.parametrize("phase", ["poll", "kill", "wait"])
def test_uncertain_cleanup_retains_handle_and_fences(directory, monkeypatch, phase):
    class Child:
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        def poll(self):
            if phase == "poll":
                raise KeyboardInterrupt
            return None
        def kill(self):
            if phase == "kill":
                raise KeyboardInterrupt
        def wait(self, timeout):
            raise subprocess.TimeoutExpired("synthetic", timeout)
    child = Child()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(s, "_exchange", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(s.StagingError) as error:
        s.stage(directory[1], directory[2], (file(),), deadline())
    assert error.value.child is child and error.value.possibly_mutated


@pytest.mark.parametrize("raw,mutated", [(b"R", False), (b"F", True), (b"", True),
                                       (b"Rtrailing", True), (b"S" + b"\0" * 24, True)])
def test_only_complete_stopped_helper_refusal_is_write_free(directory, monkeypatch, raw, mutated):
    class Child:
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        def poll(self):
            return 0
        def wait(self, timeout):
            return 0
    launches = []
    def spawn(*args, **kwargs):
        launches.append(1)
        return Child()
    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(s, "_exchange", lambda *a: raw)
    with pytest.raises(s.StagingError) as error:
        s.stage(directory[1], directory[2], (file(),), deadline())
    assert error.value.possibly_mutated is mutated and launches == [1]


def test_stream_close_error_preserves_uncertain_process_handle(directory, monkeypatch):
    class Stream:
        def close(self):
            raise KeyboardInterrupt
    class Child:
        stdin = Stream()
        stdout = Stream()
        def poll(self):
            raise KeyboardInterrupt
    child = Child()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(s, "_exchange", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(s.StagingError) as error:
        s.stage(directory[1], directory[2], (file(),), deadline())
    assert error.value.child is child and error.value.possibly_mutated


def test_original_deadline_rechecked_after_parent_descriptor_cleanup(directory, monkeypatch):
    end = deadline()
    class Stream:
        def close(self):
            monkeypatch.setattr(s.io.time, "monotonic", lambda: end + 1)
    class Child:
        stdin = Stream()
        stdout = Stream()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: Child())
    monkeypatch.setattr(s, "_exchange", lambda *a: b"S" + struct.pack("!Q", directory[2].inode))
    with pytest.raises(s.StagingError) as error:
        s.stage(directory[1], directory[2], (), end)
    assert error.value.possibly_mutated


@pytest.mark.heavy
@pytest.mark.parametrize("files", [(file(),), (), tuple(file(str(i), b"x" * (2 * 1024**2)) for i in range(4))],
                         ids=["opaque", "empty", "8MiB-ceiling"])
def test_real_fixed_helper(directory, files):
    result = s.stage(directory[1], directory[2], files, deadline())
    assert result.payload_bytes == sum(len(f.data) for f in files)
    for f in files:
        assert (directory[0] / f.path).read_bytes() == f.data
    assert s.io._identity(directory[1]) == directory[2]


@pytest.mark.heavy
def test_real_helper_refusal_then_no_merge_or_overwrite(directory):
    (directory[0] / "keep").write_bytes(b"original")
    with pytest.raises(s.StagingError) as error:
        s.stage(directory[1], directory[2], (file("keep", b"overwrite"),), deadline())
    assert not error.value.possibly_mutated and (directory[0] / "keep").read_bytes() == b"original"


@pytest.mark.heavy
def test_real_helper_at_512_inode_ceiling(directory):
    result = s.stage(directory[1], directory[2], inode_manifest(True), deadline())
    assert result.inodes == 512 and len(result.entries) == 511 and result.payload_bytes == 0


@pytest.mark.heavy
@pytest.mark.skipif(os.geteuid() == 0, reason="requires a non-root caller")
@pytest.mark.parametrize("mask", [0o400, 0o777])
def test_nonroot_restrictive_umask_stages_nested_files_without_changing_caller(directory, mask):
    driver = """
import hashlib, os, sys, time
from pathlib import Path
from apps.runner.analysis_backend import InputFile
from apps.runner.analysis_qualification import input_stager as s
def current_mask():
    return next(line for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('Umask:'))
fd, mask = map(int, sys.argv[1:])
assert os.geteuid() != 0
before = current_mask()
assert int(before.split()[1], 8) == mask
expected = s.io._identity(fd)
data = b'fixed nested input'
result = s.stage(fd, expected, (InputFile('source/nested/data.bin', hashlib.sha256(data).hexdigest(), data),), time.monotonic() + 5)
assert result.payload_bytes == len(data) and result.inodes == 4
assert current_mask() == before and s.io._identity(fd) == expected
os.write(1, b'ok')
"""
    result = subprocess.run([sys.executable, "-c", driver, str(directory[1]), str(mask)],
                            pass_fds=(directory[1],), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=8, umask=mask,
                            env={"LC_ALL": "C", "PYTHONPATH": str(Path(s.__file__).resolve().parents[3])})
    assert result.returncode == 0 and result.stdout == b"ok", result.stderr
    assert (directory[0] / "source/nested/data.bin").read_bytes() == b"fixed nested input"
    assert stat.S_IMODE((directory[0] / "source").stat().st_mode) == 0o700
    assert stat.S_IMODE((directory[0] / "source/nested").stat().st_mode) == 0o700
    assert stat.S_IMODE((directory[0] / "source/nested/data.bin").stat().st_mode) == 0o600


@pytest.mark.heavy
def test_real_helper_revalidates_transport_before_writes(directory, monkeypatch):
    original = s._encode
    monkeypatch.setattr(s, "_encode", lambda plan: original(plan)[:-1] + b"X")
    with pytest.raises(s.StagingError) as error:
        s.stage(directory[1], directory[2], (file(),), deadline())
    assert not error.value.possibly_mutated and not list(directory[0].iterdir())


@pytest.mark.heavy
@pytest.mark.parametrize("standard_fd", [0, 1, 2])
def test_real_directory_fd_in_stdio_slot(directory, standard_fd):
    driver = """
import hashlib, os, sys, time
from apps.runner.analysis_backend import InputFile
from apps.runner.analysis_qualification import input_stager as s
source, target = map(int, sys.argv[1:])
expected = s.io._identity(source)
response = os.dup(1)
os.dup2(source, target)
try:
    data = b'fixed synthetic bytes'
    result = s.stage(target, expected, (InputFile('data', hashlib.sha256(data).hexdigest(), data),), time.monotonic() + 5)
    assert result.payload_bytes == len(data) and s.io._identity(target) == expected
    os.write(response, b'ok')
finally:
    os.close(response)
"""
    result = subprocess.run([sys.executable, "-c", driver, str(directory[1]), str(standard_fd)],
                            pass_fds=(directory[1],), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=8, env={"LC_ALL": "C", "PYTHONPATH": str(Path(s.__file__).resolve().parents[3])})
    assert result.returncode == 0 and result.stdout == b"ok", result.stderr


@pytest.mark.heavy
@pytest.mark.parametrize("failure", ["timeout", "interrupt", "oversized", "early-eof"])
def test_real_fixed_synthetic_child_stopped_and_reaped(directory, monkeypatch, failure):
    original = subprocess.Popen
    children = []
    def spawn(*args, **kwargs):
        code = {"oversized": "import os,time; os.write(1,b'x'*8192); time.sleep(10)",
                "early-eof": "pass"}.get(failure, "import time; time.sleep(10)")
        child = original([sys.executable, "-I", "-S", "-c", code], **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(subprocess, "Popen", spawn)
    if failure == "interrupt":
        monkeypatch.setattr(s, "_exchange", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        with pytest.raises(s.StagingError) as error:
            s.stage(directory[1], directory[2], (file(),), time.monotonic() + 0.2)
        assert error.value.possibly_mutated
        assert len(children) == 1 and children[0].poll() is not None
        with pytest.raises(ChildProcessError):
            os.waitpid(children[0].pid, os.WNOHANG)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=1)


def test_stager_stays_disconnected_from_production():
    root = Path(__file__).resolve().parents[3]
    for path in (root / "apps").rglob("*.py"):
        if "tests" not in path.parts and "analysis_qualification" not in path.parts:
            assert "input_stager" not in path.read_text()
