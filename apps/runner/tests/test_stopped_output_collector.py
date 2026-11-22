"""Synthetic file/process observations, never containment qualification."""
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
import tempfile
import time

import pytest

from apps.runner.analysis_qualification import collector as c


@pytest.fixture
def directory():
    # Only our random child of existing tmpfs is touched; no mount operations.
    if sys.platform != "linux" or platform.machine() != "x86_64":
        pytest.skip("collector requires Linux x86_64")
    if not Path("/dev/shm").is_dir():
        pytest.skip("collector descriptor fixtures require existing tmpfs")
    with tempfile.TemporaryDirectory(prefix="trellum-collector-4e5c6bcc-", dir="/dev/shm") as name:
        root = Path(name)
        fd = os.open(root, os.O_PATH | os.O_DIRECTORY)
        try:
            identity = c._identity(fd)
            assert identity.filesystem == c.TMPFS
            yield root, fd, identity
        finally:
            os.close(fd)


def read(directory, selector="result"):
    _, fd, identity = directory
    return c._read_set(fd, identity, selector, time.monotonic() + 3)


@pytest.mark.parametrize("selector,names", list(c._SETS.items()))
def test_exact_opaque_bytes(directory, selector, names):
    root, _, _ = directory
    for name in names:
        (root / name).write_bytes(b"\xff\0not-json")
    assert read(directory, selector) == (b"\xff\0not-json",) * len(names)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory", "missing", "extra", "many"])
def test_reject_entry_types_and_counts(directory, kind):
    root, _, _ = directory
    output = root / "result.json"
    if kind == "symlink":
        output.symlink_to("absent")
    elif kind == "hardlink":
        output.write_bytes(b"x")
        os.link(output, root / "alias")
        # Remove extra-entry explanation: external hardlink still rejected.
        (root / "alias").rename(root.parent / (root.name + "-alias"))
    elif kind == "fifo":
        os.mkfifo(output)
    elif kind == "directory":
        output.mkdir()
    elif kind in ("extra", "many"):
        output.write_bytes(b"x")
        for i in range(1 if kind == "extra" else 50):
            (root / f"extra{i}").touch()
    try:
        with pytest.raises(c.CollectionError):
            read(directory)
    finally:
        if kind == "hardlink":
            (root.parent / (root.name + "-alias")).unlink()


@pytest.mark.parametrize("field,value", [("inode", 1), ("mount", 0), ("device", 0),
                                         ("filesystem", 0), ("filesystem_id", b"bad-fsid")])
def test_identity_mismatch(directory, field, value):
    root, fd, identity = directory
    (root / "result.json").touch()
    with pytest.raises(c.CollectionError):
        c._read_set(fd, replace(identity, **{field: value}), "result", time.monotonic() + 3)


@pytest.mark.parametrize("size,accepted", [(0, True), (c.FILE_BYTES, True), (c.FILE_BYTES + 1, False)])
def test_file_bounds(directory, size, accepted):
    (directory[0] / "result.json").write_bytes(b"x" * size)
    if accepted:
        assert len(read(directory)[0]) == size
    else:
        with pytest.raises(c.CollectionError):
            read(directory)


def test_total_two_file_ceiling(directory):
    for name in c._SETS["trial"]:
        (directory[0] / name).write_bytes(b"x" * c.FILE_BYTES)
    assert sum(map(len, read(directory, "trial"))) == c.TOTAL_BYTES


@pytest.mark.parametrize("deadline", [None, True, float("nan"), float("inf"), 0, -1, 10**400])
def test_unknown_or_expired_deadline_no_process(monkeypatch, deadline):
    monkeypatch.setattr(c.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    with pytest.raises(c.CollectionError):
        c.collect(0, c.DirectoryIdentity(0, 0, 0, c.TMPFS, b"0" * 8), "result", deadline)


@pytest.mark.parametrize("selector", ["../result.json", "result.json", "", ("result.json",)])
def test_fixed_selectors_only(directory, selector):
    with pytest.raises(c.CollectionError):
        c.collect(directory[1], directory[2], selector, time.monotonic() + 3)


@pytest.mark.parametrize("raw", [b"", b"\0", struct.pack("!I", c.FILE_BYTES + 1),
                                  struct.pack("!I", 1), b"\0" * 5,
                                  b"x" * (c._PROTOCOL_BYTES + 1)],
                         ids=["empty", "short-header", "oversize-file", "short-data", "trailing", "oversize-frame"])
def test_strict_protocol(raw):
    with pytest.raises(c.CollectionError):
        c._decode(raw, "result")


def test_injected_unsupported_openat2(directory, monkeypatch):
    class Unsupported:
        def syscall(self, *args):
            return -1
    monkeypatch.setattr(c, "_libc", lambda: Unsupported())
    with pytest.raises(c.CollectionError):
        c._open(directory[1], "result.json", os.O_PATH)


def test_injected_submount(directory, monkeypatch):
    root, fd, identity = directory
    (root / "result.json").write_bytes(b"x")
    original = c._identity
    def changed(target):
        found = original(target)
        return replace(found, mount=found.mount + 1) if not os.path.isdir(f"/proc/self/fd/{target}") else found
    monkeypatch.setattr(c, "_identity", changed)
    with pytest.raises(c.CollectionError):
        read(directory)


@pytest.mark.parametrize("mutation", ["growth", "short", "link", "replacement"])
def test_injected_read_mutation(directory, monkeypatch, mutation):
    root, _, _ = directory
    path = root / "result.json"
    path.write_bytes(b"abc")
    original = os.read
    changed = False
    def reading(fd, size):
        nonlocal changed
        if not changed:
            changed = True
            if mutation == "growth":
                with path.open("ab") as stream:
                    stream.write(b"d")
            elif mutation == "short":
                path.write_bytes(b"")
            elif mutation == "link":
                os.link(path, root / "alias")
            else:
                path.unlink()
                path.write_bytes(b"abc")
        return original(fd, size)
    monkeypatch.setattr(os, "read", reading)
    with pytest.raises(c.CollectionError):
        read(directory)


@pytest.mark.parametrize("primitive", ["statx", "fstatfs"])
def test_injected_identity_primitive_failure(directory, monkeypatch, primitive):
    original = c._libc
    class Failed:
        def __getattr__(self, name):
            return (lambda *a: -1) if name == primitive else getattr(original(), name)
    monkeypatch.setattr(c, "_libc", lambda: Failed())
    with pytest.raises(c.CollectionError):
        c._identity(directory[1])


@pytest.mark.heavy
def test_real_helper_immutable_hashes(directory):
    root, fd, identity = directory
    (root / "result.json").write_bytes(b"\xff\0opaque")
    observation = c.collect(fd, identity, "result", time.monotonic() + 3)
    artifact, = observation.artifacts
    assert artifact.data == b"\xff\0opaque"
    assert artifact.sha256 == hashlib.sha256(artifact.data).hexdigest()
    (root / "result.json").write_bytes(b"changed")
    assert artifact.data == b"\xff\0opaque"
    assert not hasattr(observation, "sandbox_id")


@pytest.mark.heavy
def test_real_helper_trial_at_protocol_ceiling(directory):
    for name in c._SETS["trial"]:
        (directory[0] / name).write_bytes(b"x" * c.FILE_BYTES)
    result = c.collect(directory[1], directory[2], "trial", time.monotonic() + 3)
    assert sum(len(a.data) for a in result.artifacts) == c.TOTAL_BYTES


@pytest.mark.heavy
@pytest.mark.parametrize("standard_fd", [0, 1, 2])
def test_directory_descriptor_can_occupy_standard_stream(directory, standard_fd):
    # Replace streams only in a fixed synthetic driver, never in pytest.
    (directory[0] / "result.json").write_bytes(b"collected")
    driver = """
import os, sys, time
from apps.runner.analysis_qualification import collector
source, target = map(int, sys.argv[1:])
expected = collector._identity(source)
response = os.dup(1)
os.dup2(source, target)
try:
    result = collector.collect(target, expected, "result", time.monotonic() + 3)
    os.write(response, result.artifacts[0].data)
except BaseException:
    os.write(response, b"collection failed")
    raise SystemExit(1)
finally:
    os.close(response)
"""
    result = subprocess.run(
        [sys.executable, "-c", driver, str(directory[1]), str(standard_fd)],
        pass_fds=(directory[1],), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=6, env={"LC_ALL": "C", "PYTHONPATH": str(Path(c.__file__).resolve().parents[3])},
    )
    assert result.returncode == 0 and result.stdout == b"collected", result.stdout


@pytest.mark.heavy
@pytest.mark.parametrize("interruption", ["timeout", "interrupt", "oversized"])
def test_real_child_cleanup_injected_worker(directory, monkeypatch, interruption):
    # Fixed synthetic helper substituted at the process boundary, never output code.
    original = subprocess.Popen
    children = []
    def spawn(*args, **kwargs):
        source = ("import os,time; os.write(1,b'x'*65536); time.sleep(10)" if interruption == "oversized"
                  else "import time; time.sleep(10)")
        child = original([sys.executable, "-I", "-S", "-c", source], **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(c.subprocess, "Popen", spawn)
    if interruption == "interrupt":
        monkeypatch.setattr(c, "_receive", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    elif interruption == "oversized":
        monkeypatch.setattr(c, "_PROTOCOL_BYTES", 64)
    try:
        with pytest.raises((c.CollectionError, KeyboardInterrupt)):
            c.collect(directory[1], directory[2], "result", time.monotonic() + 0.15)
        assert len(children) == 1 and children[0].poll() is not None
        with pytest.raises(ChildProcessError):
            os.waitpid(children[0].pid, os.WNOHANG)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=1)


def test_injected_unreapable_child_reports_uncertainty():
    class Child:
        killed = False
        def poll(self):
            return None
        def kill(self):
            self.killed = True
        def wait(self, timeout):
            assert timeout == c._CLEANUP_SECONDS
            raise subprocess.TimeoutExpired("fixed helper", timeout)
    child = Child()
    with pytest.raises(c.CollectionError, match="uncertain") as exc:
        c._stop(child)
    assert exc.value.child is child and child.killed


@pytest.mark.parametrize("phase", ["poll", "kill", "wait"])
def test_interrupted_cleanup_retains_child(phase):
    class Child:
        def poll(self):
            if phase == "poll":
                raise KeyboardInterrupt
            return None

        def kill(self):
            if phase == "kill":
                raise KeyboardInterrupt

        def wait(self, timeout):
            raise KeyboardInterrupt

    child = Child()
    try:
        c._stop(child)
    except BaseException as error:
        assert isinstance(error, c.CollectionError), "interruption lost reconciliation state"
        assert error.child is child
    else:
        pytest.fail("interrupted cleanup claimed success")


def test_failed_pin_metadata_closes_descriptor(directory, monkeypatch):
    (directory[0] / "result.json").touch()
    original_open, original_metadata = c._open, c._metadata
    pinned = []

    def opening(fd, name, flags):
        result = original_open(fd, name, flags)
        if name == "result.json":
            pinned.append(result)
        return result

    def metadata(fd):
        if fd in pinned:
            raise c.CollectionError("injected metadata failure")
        return original_metadata(fd)

    monkeypatch.setattr(c, "_open", opening)
    monkeypatch.setattr(c, "_metadata", metadata)
    try:
        with pytest.raises(c.CollectionError):
            read(directory)
        assert len(pinned) == 1
        with pytest.raises(OSError):
            os.fstat(pinned[0])
    finally:
        for fd in pinned:
            try:
                os.close(fd)
            except OSError:
                pass


def test_disconnected_production_imports():
    root = Path(__file__).resolve().parents[3]
    imports = []
    for path in (root / "apps").rglob("*.py"):
        if "tests" not in path.parts and path.name != "collector.py":
            text = path.read_text()
            if "analysis_qualification.collector" in text or "from .collector import" in text:
                imports.append(path)
    assert imports == []


@pytest.mark.heavy
@pytest.mark.parametrize("kind", ["fifo", "symlink", "hardlink", "extra", "partial-trial"])
def test_real_helper_rejection_is_bounded_and_atomic(directory, kind):
    root, fd, identity = directory
    selector = "result"
    if kind == "fifo":
        os.mkfifo(root / "result.json")
    elif kind == "symlink":
        (root / "result.json").symlink_to("/etc/passwd")
    elif kind == "partial-trial":
        selector = "trial"
        (root / "inventory.json").write_bytes(b"first would succeed")
        os.mkfifo(root / "preview.json")
    else:
        (root / "result.json").write_bytes(b"x")
        if kind == "hardlink":
            # Link count is tested separately from extra-name rejection above.
            os.link(root / "result.json", root / "alias")
        else:
            (root / "extra").touch()
    with pytest.raises(c.CollectionError) as exc:
        c.collect(fd, identity, selector, time.monotonic() + 3)
    assert exc.value.child is None


def test_injected_special_type_never_opened_for_data(directory, monkeypatch):
    root, _, _ = directory
    (root / "result.json").touch()
    original_meta, original_open = c._metadata, os.open
    def metadata(fd):
        result = original_meta(fd)
        if not os.path.isdir(f"/proc/self/fd/{fd}"):
            return (result[0], 0o020600, *result[2:])  # injected character device
        return result
    def opening(path, *args, **kwargs):
        assert path == "/proc/self/fd", "must not reopen special object for data"
        return original_open(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(c, "_metadata", metadata)
        patch.setattr(os, "open", opening)
        with pytest.raises(c.CollectionError):
            read(directory)


def test_injected_procfs_rejection(directory, monkeypatch):
    (directory[0] / "result.json").touch()
    original = c._fs
    def filesystem(fd):
        kind, fsid = original(fd)
        return (0, fsid) if kind == c.PROCFS else (kind, fsid)
    monkeypatch.setattr(c, "_fs", filesystem)
    with pytest.raises(c.CollectionError):
        read(directory)


def test_expired_deadline_rechecked_in_helper(directory):
    with pytest.raises(c.CollectionError):
        c._read_set(directory[1], directory[2], "result", time.monotonic() - 1)


def test_child_launch_allowlist(directory, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_PORTAL_CREDENTIAL", "must-not-inherit")
    launches = []
    class LaunchObserved(Exception):
        pass
    def launch(args, **kwargs):
        launches.append((args, kwargs, c._identity(int(args[4]))))
        raise LaunchObserved
    monkeypatch.setattr(c.subprocess, "Popen", launch)
    with pytest.raises(c.CollectionError) as exc:
        c.collect(directory[1], directory[2], "result", time.monotonic() + 3)
    assert exc.value.launch_uncertain and exc.value.child is None
    assert len(launches) == 1
    args, kwargs, identity = launches[0]
    helper_fd = int(args[4])
    assert helper_fd >= 3 and helper_fd != directory[1]
    assert identity == directory[2] == c._identity(directory[1])
    with pytest.raises(OSError):
        os.fstat(helper_fd)
    assert args[:3] == [sys.executable, "-I", "-S"]
    assert args[3] == str(Path(c.__file__).absolute())
    assert kwargs == dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env={"LC_ALL": "C"}, close_fds=True,
                          pass_fds=(helper_fd,), cwd="/")


@pytest.mark.parametrize("failure", [KeyboardInterrupt, SystemExit, OSError])
def test_incomplete_launch_is_explicitly_uncertain(directory, monkeypatch, failure):
    def launch(*args, **kwargs):
        raise failure
    monkeypatch.setattr(c.subprocess, "Popen", launch)
    with pytest.raises(c.CollectionError) as exc:
        c.collect(directory[1], directory[2], "result", time.monotonic() + 3)
    assert exc.value.launch_uncertain and exc.value.child is None


@pytest.mark.heavy
def test_real_concurrent_writer_is_rejected(directory, monkeypatch):
    # Deliberately violate the caller's stop precondition. This checks a detected
    # mutation, not a general writer-stop proof or exhaustive race coverage.
    import threading
    path = directory[0] / "result.json"
    path.write_bytes(b"abc")
    entered, done = threading.Event(), threading.Event()
    def writer():
        if entered.wait(timeout=1):
            with path.open("ab") as stream:
                stream.write(b"changed")
            done.set()
    original = os.read
    def reading(fd, size):
        entered.set()
        assert done.wait(timeout=1)
        return original(fd, size)
    worker = threading.Thread(target=writer)
    worker.start()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "read", reading)
            with pytest.raises(c.CollectionError):
                read(directory)
    finally:
        entered.set()
        worker.join(timeout=1)
        assert not worker.is_alive()


def test_injected_reopened_identity_mismatch(directory, monkeypatch):
    (directory[0] / "result.json").write_bytes(b"abc")
    original_meta, original_open = c._metadata, os.open
    reopened = set()
    def opening(path, *args, **kwargs):
        fd = original_open(path, *args, **kwargs)
        if str(path).isdecimal():
            reopened.add(fd)
        return fd
    def metadata(fd):
        found = original_meta(fd)
        return (replace(found[0], mount=0), *found[1:]) if fd in reopened else found
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", opening)
        patch.setattr(c, "_metadata", metadata)
        with pytest.raises(c.CollectionError):
            read(directory)
