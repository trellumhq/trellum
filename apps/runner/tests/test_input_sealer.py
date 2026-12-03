"""Offline sequencing only. Every OS leaf is fake; no live controls qualified."""
from dataclasses import FrozenInstanceError, replace
from contextlib import contextmanager
import ctypes
import errno
import hashlib
import json
import os
import stat
import struct
from types import SimpleNamespace

import pytest

from apps.runner.analysis_backend import AnalysisRequest, InputFile
from apps.runner.analysis_qualification import input_sealer as s


# Block both mutation leaves and all observation/FD leaves. Tests explicitly
# replace only the boundaries they need. Raw libc remains blocked even if a
# future test forgets to replace a new privileged wrapper.
_LEAVES = ("_libc", "_chown", "_chmod", "_sync", "_fspick", "_set_ro", "_keep_noswap",
           "_reconfigure", "_mount_ro", "_capacity", "_dup", "_pin_flags", "_close",
           "_open", "_input_pin", "_reopen", "_proc", "_metadata", "_xattrs", "_read", "_scan",
           "_namespace", "_credentials", "_fixed_read", "_clock")
_REAL = {name: getattr(s, name) for name in _LEAVES}


@pytest.fixture(autouse=True)
def no_real_os(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("input sealer attempted a real OS leaf")
    for name in _LEAVES:
        monkeypatch.setattr(s, name, forbidden)
    # Defense against a future accidental direct mutation or launcher.
    for name in ("chown", "fchown", "lchown", "chmod", "fchmod", "fsync", "setuid", "seteuid",
                 "setgid", "setegid", "setgroups", "unshare", "setns", "system"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, forbidden)
    monkeypatch.setattr(ctypes, "CDLL", forbidden)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identity(inode=10, mount=2, device=None, filesystem=s.io.TMPFS):
    return s.DirectoryIdentity(os.makedev(0, mount) if device is None else device,
                               inode, mount, filesystem, b"12345678")


def context(files=None):
    files = files if files is not None else (("nested/a", b"a"), ("nested/deep/b", b"\x00\xff"), ("z", b""))
    parents = set()
    for path, data in files:
        parts = path.split("/")
        parents.update("/".join(parts[:i]) for i in range(1, len(parts)))
    parents = sorted(parents, key=lambda p: (p.count("/"), p))
    entries = []
    for path in parents:
        entries.append(s.EntryObservation(path, identity(11 + len(entries)), 0o700, None, ""))
    for path, data in files:
        entries.append(s.EntryObservation(path, identity(11 + len(entries)), 0o600, len(data), hashlib.sha256(data).hexdigest()))
    root = identity()
    b = s.Binding("attempt-1", "worker-1", "12345678-1234-1234-1234-123456789abc", 1,
                  digest([(e.path, e.sha256, e.size) for e in entries if e.size is not None]),
                  "b" * 64, "c" * 64, s.NamespaceIdentity(1, 20), s.NamespaceIdentity(1, 21),
                  identity(1, 1, filesystem=0xef53), 1, 300_000_000_001)
    return s.ObserveContext(b, 0, root, s.StagingObservation(root, 62081, 62081, tuple(entries),
                                                         sum(len(data) for _, data in files), len(entries) + 1),
                            1, 2, 3, identity(2, 1, filesystem=0xef53), s.InitialOptions(s._BYTES, 512, False))


def seal_context(c):
    p = s._plan(c, False)
    return s.SealContext(**c.__dict__, intent=s.SealIntent(p.binding_digest, p.digest, 1))


class FakeOS:
    """Mutable inodes/mount state and owner-only DAC; no whole-operation mock."""
    def __init__(self, c, monkeypatch, sealed=False):
        self.c = c
        self.plan = s._plan(c, type(c) is s.SealContext)
        self.nodes = {}
        self.payload = {}
        for e in self.plan.entries:
            directory = e.size is None
            mode = (0o555 if directory else 0o444) if sealed else e.mode
            uid = 0 if sealed else 62081
            links = 2 + sum(self.plan.entry(p if e.path == "." else e.path + "/" + p).size is None
                            for p in self.plan.children(e.path)) if directory else 1
            self.nodes[e.path] = [e.identity, (stat.S_IFDIR if directory else stat.S_IFREG) | mode,
                                  links, 0 if directory else e.size, uid, uid, 1, 1]
        self.fds = {0: ".", 1: "namespace", 2: "userns", 3: "parent"}
        self.nextfd = 10
        self.offset = {}
        self.events = []
        self.closed_ids = []
        self.mount_readonly = self.sb_ro = sealed
        self.user = 62080 if sealed else 0
        self.peak = 0
        self.unknown = []
        self.extra = {}
        self.now = 2
        self.read_sizes = []
        self.mount_extra = b""
        self.mount_optional = ""
        self.fail = None
        self.fail_at = 1
        self.hits = {}
        self.read_override = None
        self.close_error = False
        self.mount_override = None
        for name in _LEAVES:
            method = getattr(self, name[1:], None)
            if method:
                monkeypatch.setattr(s, name, method)

    def event(self, name, *values):
        self.events.append((name, *values))
        self.hits[name] = self.hits.get(name, 0) + 1
        if self.fail == name and self.hits[name] == self.fail_at:
            raise OSError(errno.EIO, "synthetic receipt lost")

    def alloc(self, path):
        fd = self.nextfd
        self.nextfd += 1
        self.fds[fd] = path
        self.peak = max(self.peak, len(self.fds) - 4)
        return fd

    def clock(self):
        return self.now

    def dup(self, fd):
        return self.alloc(self.fds[fd])

    def pin_flags(self, fd, directory):
        assert fd in (0, 3) and directory

    def close(self, fd):
        assert fd >= 10  # borrowed stdio slots and parent are never closed
        self.closed_ids.append(fd)
        self.event("close", self.fds[fd])
        del self.fds[fd]
        self.offset.pop(fd, None)
        if self.close_error:
            self.close_error = False
            self.now = 11_000_000_002  # later cleanup expiry must not erase unknown
            raise OSError(errno.EINTR, "unknown close")

    def proc(self):
        return self.alloc("proc")

    def metadata(self, fd):
        path = self.fds[fd]
        if path == "parent":
            return (self.c.parent, stat.S_IFDIR | 0o700, 2, 0, 0, 0, 1, 1)
        return tuple(self.nodes[path])

    def open(self, root, path):
        base = self.fds[root]
        self.event("open", base, path)
        if base == "parent":
            assert self.user == 0, "observer must never traverse root-only parent"
            assert path == "input"
            return self.alloc(".")
        assert base == "."
        assert self.nodes["."][4] == self.user or self.nodes["."][1] & 1, "root lookup before ownership"
        if path != ".":
            pieces = path.split("/")
            for n in range(len(pieces)):
                ancestor = "/".join(pieces[:n]) or "."
                mode, owner = self.nodes[ancestor][1], self.nodes[ancestor][4]
                assert owner == self.user or mode & 1, "no DAC capability allowed"
        assert path in self.nodes, "unknown entry must never be opened"
        return self.alloc(path)

    def input_pin(self, parent):
        return self.open(parent, "input")

    def reopen(self, proc, pin, directory):
        assert self.fds[proc] == "proc"
        path = self.fds[pin]
        mode, owner = self.nodes[path][1], self.nodes[path][4]
        assert owner == self.user or mode & 4, "owner-only file read before chown"
        assert stat.S_ISDIR(mode) == directory
        self.event("reopen", path)
        return self.alloc(path)

    def xattrs(self, pin):
        self.event("xattrs", self.fds[pin])

    @contextmanager
    def scan(self, fd):
        path = self.fds[fd]
        children = (*self.plan.children(path), *self.extra.get(path, ()))
        def entries():
            for name in children:
                self.event("entry", path, name)
                yield SimpleNamespace(name=name)
        yield entries()

    def chown(self, fd):
        path = self.fds[fd]
        self.event("chown", path)
        assert self.user == 0 and self.nodes[path][4:6] == [62081, 62081]
        self.nodes[path][4:6] = [0, 0]
        self.nodes[path][7] += 1

    def chmod(self, fd, directory):
        path = self.fds[fd]
        self.event("chmod", path)
        assert self.user == 0 and self.nodes[path][4:6] == [0, 0]
        self.nodes[path][1] = stat.S_IFMT(self.nodes[path][1]) | (0o555 if directory else 0o444)
        self.nodes[path][7] += 1

    def sync(self, fd):
        self.event("sync", self.fds[fd])

    def read(self, fd, size):
        path = self.fds[fd]
        self.event("read", path)
        self.read_sizes.append(size)
        assert size <= 65536
        offset = self.offset.get(fd, 0)
        if self.read_override:
            return self.read_override(path, size, offset)
        data = self.payload[path][offset:offset + size]
        self.offset[fd] = offset + len(data)
        return data

    def fspick(self, root):
        assert self.fds[root] == "."
        assert not any(p in self.nodes and fd in self.offset for fd, p in self.fds.items())
        self.event("fspick")
        return self.alloc("fscontext")

    def set_ro(self, fd):
        assert self.fds[fd] == "fscontext"
        self.event("set_ro")

    def keep_noswap(self, fd):
        assert self.c.initial_options.noswap
        self.event("noswap")

    def reconfigure(self, fd):
        self.event("reconfigure")
        self.sb_ro = True

    def mount_ro(self, fd):
        self.event("mount_ro")
        self.mount_readonly = True

    def capacity(self, fd):
        return s._BYTES, 512, int(self.mount_readonly or self.sb_ro)

    def namespace(self, namespace, userns, binding):
        assert self.fds[namespace] == "namespace" and self.fds[userns] == "userns"
        assert binding == self.c.binding
        self.event("namespace")

    def credentials(self, sealing, tick):
        assert sealing == (self.user == 0)
        tick()
        self.event("credentials")

    def fixed_read(self, path, limit, tick):
        tick()
        if path.endswith("boot_id"):
            return (self.c.binding.boot_id + "\n").encode()
        assert path == "/proc/self/mountinfo"
        flags = "ro" if self.mount_readonly else "rw"
        sb = "ro" if self.sb_ro else "rw"
        extra = ",noswap" if self.c.initial_options.noswap else ""
        raw = ("1 1 0:1 / / rw - ext4 root rw\n"
               f"2 1 0:2 / /private/attempt/input {flags},nosuid,nodev,noexec{self.mount_optional} - tmpfs tmpfs {sb}{extra}\n").encode()
        return self.mount_override or raw + self.mount_extra


def install_fake(c, monkeypatch, files=None, sealed=False):
    fake = FakeOS(c, monkeypatch, sealed)
    files = files if files is not None else (("nested/a", b"a"), ("nested/deep/b", b"\x00\xff"), ("z", b""))
    fake.payload = dict(files)
    return fake


def run(c):
    sealing = type(c) is s.SealContext
    entry_ns = s._clock()
    return s._operate(c, s._plan(c, sealing), sealing, entry_ns)


@pytest.mark.parametrize("files", [(), (("nested/a", b"a"), ("nested/deep/b", b"\x00\xff"), ("z", b""))])
def test_plan_and_manifest_are_metadata_only_and_stable(files):
    c = context(files)
    p = s._plan(c, False)
    raw_files = tuple(InputFile(path, hashlib.sha256(data).hexdigest(), data) for path, data in files)
    # Call the existing property without constructing an unrelated request.
    assert AnalysisRequest.manifest_hash.fget(SimpleNamespace(files=raw_files)) == c.binding.manifest_sha256
    assert p == s._plan(c, False)
    assert p.paths[0] == "."
    assert s._plan(seal_context(c), True).digest == p.digest
    with pytest.raises(FrozenInstanceError):
        c.binding.fence = 2


@pytest.mark.parametrize("sealing", [False, True])
def test_public_entries_refuse_missing_trusted_lifecycle_without_descriptor_calls(sealing, monkeypatch):
    monkeypatch.setattr(s, "_clock", lambda: 2)
    c = seal_context(context()) if sealing else context()
    with pytest.raises(s.SealError) as result:
        (s.seal_input if sealing else s.observe_input)(c)
    assert result.value.reason == s.Reason.LIFECYCLE
    assert result.value.operation_outcome == s.Outcome.REFUSED
    assert not result.value.possibly_mutated
    assert result.value.retained_binding_digest == s._plan(c, sealing).binding_digest


@pytest.mark.parametrize("files", [(), (("nested/a", b"a"), ("nested/deep/b", b"\x00\xff"), ("z", b""))])
@pytest.mark.parametrize("noswap", [False, True])
def test_full_private_engine_sequence_owner_dac_and_independent_observation(monkeypatch, files, noswap):
    original = replace(context(files), initial_options=s.InitialOptions(s._BYTES, 512, noswap))
    c = seal_context(original)
    fake = install_fake(c, monkeypatch, files)
    result = run(c)
    assert result.root == c.expected and result.manifest_digest == c.binding.manifest_sha256
    assert result.superblock_ro and result.statfs_effective_flags & 1
    chowns = [e[1] for e in fake.events if e[0] == "chown"]
    assert chowns == list(fake.plan.paths)
    dirs = [p for p in fake.plan.paths if fake.plan.entry(p).size is None]
    chmods = [e[1] for e in fake.events if e[0] == "chmod"]
    assert chmods == [p for p in fake.plan.paths if p not in dirs] + list(reversed(dirs))
    transitions = [e[0] for e in fake.events if e[0] in ("fspick", "set_ro", "noswap", "reconfigure", "mount_ro")]
    assert transitions == ["fspick", "set_ro", *(["noswap"] if noswap else []), "reconfigure", "mount_ro"]
    assert set(fake.fds) == {0, 1, 2, 3} and fake.peak <= 9
    fake.c = original
    fake.user = 62080
    fake.events.clear()
    observation = run(original)
    assert observation.entries_digest == result.entries_digest
    assert observation.helper_phase == s.Phase.OBSERVE
    assert not any(e[0] in ("chown", "chmod", "sync", "fspick", "set_ro", "reconfigure", "mount_ro") for e in fake.events)
    assert set(fake.fds) == {0, 1, 2, 3}


@pytest.mark.parametrize("change", [
    {"input_fd": True}, {"input_fd": -1}, {"input_fd": 2}, {"namespace_fd": None},
    {"parent": None}, {"initial_options": s.InitialOptions(True, 512, False)},
    {"initial_options": s.InitialOptions(s._BYTES, 513, False)},
    {"initial_options": s.InitialOptions(s._BYTES, 512, 1)},
])
def test_context_contract_rejections(change):
    with pytest.raises(s.SealError):
        s._plan(replace(context(), **change), False)


@pytest.mark.parametrize("field,value", [
    ("fence", True), ("fence", 0), ("boot_id", "bad"), ("helper_sha256", ""),
    ("manifest_sha256", "0" * 64), ("profile_sha256", "A" * 64),
    ("original_start_ns", float("nan")), ("original_deadline_ns", float("inf")),
    ("original_deadline_ns", True), ("original_deadline_ns", 300_000_000_002),
    ("namespace", s.NamespaceIdentity(1, 0)), ("initial_userns", None), ("root_view", None),
    ("worker_id", "x" * 129),
])
def test_binding_fields_rejected(field, value):
    c = context()
    with pytest.raises(s.SealError):
        s._plan(replace(c, binding=replace(c.binding, **{field: value})), False)


@pytest.mark.parametrize("field,value", [
    ("uid", 0), ("gid", True), ("root", identity(99)), ("entries", []),
    ("payload_bytes", True), ("payload_bytes", 99), ("inodes", 513),
])
def test_stage_metadata_rejected(field, value):
    c = context()
    with pytest.raises(s.SealError):
        s._plan(replace(c, staged=replace(c.staged, **{field: value})), False)


@pytest.mark.parametrize("path", ["../x", "a//b", "a/./b", "a/../b", "x\\y", "é", "a\x00b", ".env", "x/" , "x" * 101,
                                    "/".join(["a"] * 9), "/".join(["a" * 60] * 4)])
def test_path_refusals(path):
    c = context((("x", b""),))
    e = replace(c.staged.entries[0], path=path)
    with pytest.raises(s.SealError):
        s._plan(replace(c, staged=replace(c.staged, entries=(e,))), False)


@pytest.mark.parametrize("files", [(("A", b""), ("a", b"")), (("a", b""), ("a/b", b"")),
                                  (("A/x", b""), ("a/y", b""))])
def test_path_aliases_and_prefixes(files):
    with pytest.raises(s.SealError):
        s._plan(context(files), False)


@pytest.mark.parametrize("change", [{"identity": identity()}, {"identity": identity(11, mount=3)},
                                    {"mode": True}, {"size": True}, {"sha256": "?" * 64},
                                    {"size": 2 * 1024 * 1024 + 1}])
def test_entry_contract_rejections(change):
    c = context((("a", b""),))
    e = replace(c.staged.entries[0], **change)
    with pytest.raises(s.SealError):
        s._plan(replace(c, staged=replace(c.staged, entries=(e,))), False)


def test_missing_derived_parent_and_reordered_entries():
    c = context()
    for entries in (c.staged.entries[1:], tuple(reversed(c.staged.entries))):
        with pytest.raises(s.SealError):
            s._plan(replace(c, staged=replace(c.staged, entries=entries)), False)


@pytest.mark.parametrize("count,valid", [(64, True), (65, False)])
def test_file_count_bound(count, valid):
    c = context(tuple((f"f{i}", b"") for i in range(count)))
    if valid:
        assert len(s._plan(c, False).paths) == 65
    else:
        with pytest.raises(s.SealError):
            s._plan(c, False)


@pytest.mark.parametrize("path,valid", [("/".join(["a"] * 8), True), ("a" * 100, True),
                                       ("a" * 100 + "/" + "b" * 100 + "/" + "c" * 38, True)])
def test_exact_path_boundaries(path, valid):
    assert s._plan(context(((path, b""),)), False).paths[-1] == path


@pytest.mark.parametrize("offset,value", [(1, stat.S_IFREG | 0o600), (2, 99), (4, 0), (5, 0)])
def test_pre_chown_root_metadata_is_write_free(monkeypatch, offset, value):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    fake.nodes["."][offset] = value
    with pytest.raises(s.SealError) as result:
        run(c)
    assert not result.value.possibly_mutated
    assert not any(e[0] == "chown" for e in fake.events)
    assert set(fake.fds) == {0, 1, 2, 3}


@pytest.mark.parametrize("operation,at", [("chown", 1), ("chown", 2), ("chmod", 1), ("sync", 1),
                                        ("read", 1), ("close", 1), ("close", 2), ("fspick", 1), ("set_ro", 1),
                                        ("reconfigure", 1), ("mount_ro", 1)])
def test_lost_os_receipts_are_unknown_no_replay(monkeypatch, operation, at):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    fake.fail, fake.fail_at = operation, at
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.operation_outcome == s.Outcome.UNKNOWN
    if operation == "close":
        assert len(set(fake.closed_ids)) == len(fake.closed_ids)
    else:
        assert fake.hits[operation] == at
    assert result.value.retained_binding_digest == fake.plan.binding_digest
    assert result.value.possibly_mutated == (operation != "close" or at > 1)


def test_unknown_close_stays_unknown_through_later_deadline(monkeypatch):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    fake.close_error = True
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.operation_outcome == s.Outcome.UNKNOWN
    assert not result.value.possibly_mutated


@pytest.mark.parametrize("boundary", ["namespace", "fixed-read"])
@pytest.mark.parametrize("after_mutation", [False, True])
def test_internal_close_uncertainty_survives_deadline_cleanup(monkeypatch, boundary, after_mutation):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    fault_fd = None

    def close(fd):
        if fd == fault_fd:
            fake.close(fd)
            fake.now += 10_000_000_000
            raise OSError(errno.EINTR, "internal close receipt lost")
        fake.close(fd)

    monkeypatch.setattr(s, "_close", close)
    if boundary == "namespace":
        def namespace(fd, userfd, binding):
            nonlocal fault_fd
            if bool(fake.hits.get("chown")) != after_mutation:
                return fake.namespace(fd, userfd, binding)
            fault_fd = fake.alloc("namespace-owner")
            monkeypatch.setattr(s, "_ns_id", lambda handle: binding.namespace if handle == fd else binding.initial_userns)
            monkeypatch.setattr(s.fcntl, "ioctl", lambda handle, request: fault_fd if request == 0xb701 else
                                s._NEWNS if handle == fd else s._NEWUSER)
            return _REAL["_namespace"](fd, userfd, binding)
        monkeypatch.setattr(s, "_namespace", namespace)
    else:
        def fixed_read(path, limit, tick):
            nonlocal fault_fd
            if not path.endswith("boot_id") or bool(fake.hits.get("chown")) != after_mutation:
                return fake.fixed_read(path, limit, tick)
            fault_fd = fake.alloc("boot-observation")
            chunks = iter(((c.binding.boot_id + "\n").encode(), b""))
            monkeypatch.setattr(s, "os", SimpleNamespace(**{**vars(os), "open": lambda path, flags: fault_fd}))
            monkeypatch.setattr(s, "_read", lambda fd, n: next(chunks))
            return _REAL["_fixed_read"](path, limit, tick)
        monkeypatch.setattr(s, "_fixed_read", fixed_read)

    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.operation_outcome == s.Outcome.UNKNOWN
    assert result.value.possibly_mutated == after_mutation
    assert result.value.retained_binding_digest == fake.plan.binding_digest
    assert fake.closed_ids.count(fault_fd) == 1
    assert set(fake.fds) == {0, 1, 2, 3}


@pytest.mark.parametrize("extra", [("unknown",), ("unknown", "never-consumed")])
def test_expected_plus_one_enumeration_unknown_never_opened(monkeypatch, extra):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    fake.extra["."] = extra
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.possibly_mutated
    assert result.value.operation_outcome == s.Outcome.PARTIAL
    assert not any(e[0] == "open" and e[-1] in extra for e in fake.events)
    assert not any(e == ("entry", ".", "never-consumed") for e in fake.events)


@pytest.mark.parametrize("kind", ["short", "long", "changed", "oversized-return"])
def test_stream_hash_refuses_without_raw_copy(monkeypatch, kind):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    if kind == "short":
        fake.payload["nested/a"] = b""
    elif kind == "long":
        fake.payload["nested/a"] = b"aa"
    elif kind == "changed":
        fake.payload["nested/a"] = b"b"
    else:
        fake.read_override = lambda path, size, offset: b"x" * (size + 1)
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.reason == s.Reason.HASH and result.value.possibly_mutated
    assert max(fake.read_sizes) <= 65536
    assert not fake.hits.get("fspick")


@pytest.mark.parametrize("mount_ro,sb_ro", [(True, False), (False, True), (False, False)])
def test_both_readonly_halves_required_even_with_statfs_effective_ro(monkeypatch, mount_ro, sb_ro):
    c = context()
    fake = install_fake(c, monkeypatch, sealed=True)
    fake.mount_readonly, fake.sb_ro = mount_ro, sb_ro
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.reason == s.Reason.MOUNT
    assert not result.value.possibly_mutated


@pytest.mark.parametrize("extra", [
    b"3 2 0:3 / /elsewhere rw - tmpfs tmpfs rw\n",  # hidden descendant ancestry
    b"3 1 0:3 / /private/attempt/input/hidden rw - tmpfs tmpfs rw\n",
    b"3 1 0:2 / /alias rw - tmpfs tmpfs rw\n",
    b"3 9 0:3 / /hidden rw - tmpfs tmpfs rw\n",  # hidden parent
])
def test_descendants_aliases_and_hidden_ancestry(monkeypatch, extra):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    fake.mount_extra = extra
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.reason == s.Reason.MOUNT and not result.value.possibly_mutated


@pytest.mark.parametrize("optional", [" shared:1", " master:2", " idmapped", " unknown:1"])
def test_unrecognized_propagation_and_idmap_fields_refuse(monkeypatch, optional):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    fake.mount_optional = optional
    with pytest.raises(s.SealError):
        run(c)
    assert not fake.hits.get("chown")


@pytest.mark.parametrize("sealing", [True, False])
def test_idmapped_per_mount_option_is_rejected(monkeypatch, sealing):
    c = seal_context(context()) if sealing else context()
    fake = install_fake(c, monkeypatch, sealed=not sealing)
    fake.mount_optional = ",idmapped"
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.reason == s.Reason.MOUNT
    assert not result.value.possibly_mutated and not fake.hits.get("chown")
    assert set(fake.fds) == {0, 1, 2, 3}


@pytest.mark.parametrize("wrong_target", [False, True])
def test_only_fixed_input_lookup_crosses_mount_and_checks_identity(monkeypatch, wrong_target):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    calls = []

    def openat2(number, parent, path, how, size):
        assert number == 437 and size == 24
        flags, mode, resolve = struct.unpack("=QQQ", how)
        assert mode == 0 and flags & os.O_PATH and flags & os.O_CLOEXEC
        is_mount_crossing = fake.fds[parent] == "parent"
        calls.append((path, is_mount_crossing, resolve))
        if is_mount_crossing:
            assert path == b"input" and flags & os.O_DIRECTORY
            if resolve & 1:  # Kernel RESOLVE_NO_XDEV also rejects bind mounts.
                raise OSError(errno.EXDEV, "mount crossing refused")
            assert resolve == 0x0e  # beneath, no symlinks or magic links
            fd = fake.open(parent, "input")
            if wrong_target:
                fake.fds[fd] = "nested"
            return fd
        assert resolve == 0x0f  # Every in-input lookup retains NO_XDEV.
        return fake.open(parent, path.decode("ascii"))

    libc = SimpleNamespace(syscall=openat2)
    monkeypatch.setattr(s, "_libc", lambda: libc)
    monkeypatch.setattr(s.io, "_libc", lambda: libc)
    monkeypatch.setattr(s, "_input_pin", _REAL["_input_pin"])
    monkeypatch.setattr(s, "_open", _REAL["_open"])
    if wrong_target:
        with pytest.raises(s.SealError) as result:
            run(c)
        assert result.value.reason == s.Reason.BINDING
        assert not result.value.possibly_mutated and not fake.hits.get("chown")
    else:
        assert run(c).superblock_ro
        assert any(not crossed for _, crossed, _ in calls)
    assert calls[0] == (b"input", True, 0x0e)
    assert set(fake.fds) == {0, 1, 2, 3}


@pytest.mark.parametrize("raw", [b"", b"1 1 0:1 / / rw - tmpfs tmpfs rw", b"x" * (256 * 1024 + 1),
                                 b"1 1 0:1 / / rw - tmpfs tmpfs rw\n" * 257,
                                 b"1 1 0:1 / / rw - tmpfs tmpfs rw\n" * 2,
                                 b"1 1 0:1 / /bad\\999 rw - tmpfs tmpfs rw\n",
                                 b"999999999999999999999 1 0:1 / / rw - tmpfs tmpfs rw\n",
                                 b"1 1 0:1 / / rw,rw - tmpfs tmpfs rw\n",
                                 b"1 1 0:1 / / ro,rw - tmpfs tmpfs rw\n"])
def test_mountinfo_parser_bounds_and_malformed(raw):
    with pytest.raises(s.SealError):
        s._mountinfo(raw)


def test_mountinfo_escapes_and_256_rows():
    raw = b"1 1 0:1 / / rw - ext4 root rw\n" + b"".join(
        f"{n} 1 0:{n} / /a\\040b{n} rw - tmpfs tmpfs rw\n".encode() for n in range(2, 257))
    rows = s._mountinfo(raw)
    assert len(rows) == 256 and rows[1].point == "/a b2"


@pytest.mark.parametrize("now", [0, 300_000_000_001])
def test_original_deadline_not_reset(monkeypatch, now):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    fake.now = now
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.reason == s.Reason.DEADLINE and not result.value.possibly_mutated


def test_deadline_after_mutation_is_partial_and_closes_pins(monkeypatch):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    original = fake.chown
    def expire(fd):
        original(fd)
        fake.now += 10_000_000_000
    monkeypatch.setattr(s, "_chown", expire)
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.reason == s.Reason.DEADLINE
    assert result.value.operation_outcome == s.Outcome.PARTIAL and result.value.possibly_mutated
    assert set(fake.fds) == {0, 1, 2, 3}


class Libc:
    def __init__(self):
        self.calls = []
    def syscall(self, *args):
        self.calls.append(args)
        return 30 if args[0] == 433 else 0
    def fchownat(self, *args):
        self.calls.append(("fchownat", *args))
        return 0


def test_fixed_privileged_wrapper_arguments_against_fake_libc(monkeypatch):
    libc = Libc()
    monkeypatch.setattr(s, "_libc", lambda: libc)
    for name, args in (("_chown", (20,)), ("_fspick", (20,)), ("_set_ro", (30,)),
                       ("_keep_noswap", (30,)), ("_reconfigure", (30,)), ("_mount_ro", (20,))):
        _REAL[name](*args)
    assert libc.calls == [("fchownat", 20, b"", 0, 0, 0x1100), (433, 20, b"", 0x0d),
                          (431, 30, 0, b"ro", None, 0), (431, 30, 0, b"noswap", None, 0),
                          (431, 30, 7, None, None, 0),
                          (442, 20, b"", 0x1800, struct.pack("=QQQQ", 15, 0, 0, 0), 32)]


@pytest.mark.parametrize("error", [errno.EBUSY, errno.EPERM, errno.ENOSYS])
def test_syscall_errors_have_no_fallback(monkeypatch, error):
    libc = SimpleNamespace(syscall=lambda *args: -1)
    monkeypatch.setattr(s, "_libc", lambda: libc)
    monkeypatch.setattr(ctypes, "get_errno", lambda: error)
    with pytest.raises(OSError) as result:
        _REAL["_reconfigure"](30)
    assert result.value.errno == error


@pytest.mark.parametrize("blocks,inodes,flags,valid", [(2048, 512, 15, True), (2**64 - 1, 512, 1, False)])
def test_statfs_decoder_and_overflow(monkeypatch, blocks, inodes, flags, valid):
    def fstatfs(fd, buf):
        raw = bytearray(120)
        struct.pack_into("=qqQ", raw, 0, s.io.TMPFS, 4096, blocks)
        struct.pack_into("=Q", raw, 40, inodes)
        struct.pack_into("=Q", raw, 80, flags)
        ctypes.memmove(buf, bytes(raw), len(raw))
        return 0
    monkeypatch.setattr(s, "_libc", lambda: SimpleNamespace(fstatfs=fstatfs))
    if valid:
        assert _REAL["_capacity"](20) == (s._BYTES, inodes, flags)
    else:
        with pytest.raises(s.SealError):
            _REAL["_capacity"](20)


@pytest.mark.parametrize("returned", [0, 1, -1])
def test_xattr_read_is_fixed_size_and_unknown_metadata_refuses(monkeypatch, returned):
    calls = []
    def listxattr(path, buf, size):
        calls.append((path, size))
        return returned
    monkeypatch.setattr(s, "_libc", lambda: SimpleNamespace(listxattr=listxattr))
    if returned == 0:
        _REAL["_xattrs"](20)
    else:
        with pytest.raises((s.SealError, OSError)):
            _REAL["_xattrs"](20)
    assert calls == [(b"/proc/self/fd/20", 4096)]


@pytest.mark.parametrize("shared,valid", [(True, True), (False, False)])
def test_512_including_root_and_513_node_boundary(shared, valid):
    files = []
    for n in range(64):
        first = "d62" if shared and n == 63 else f"d{n}"
        files.append(("/".join([first, *[f"d{n}_{i}" for i in range(6)], "f"]), b""))
    c = context(tuple(files))
    assert c.staged.inodes == (512 if shared else 513)
    if valid:
        assert len(s._plan(c, False).paths) == 512
    else:
        with pytest.raises(s.SealError):
            s._plan(c, False)


@pytest.mark.parametrize("extra,valid", [(0, True), (1, False)])
def test_eight_mib_metadata_payload_boundary(extra, valid):
    c = context(tuple((f"f{n}", b"") for n in range(4 + bool(extra))))
    entries = tuple(replace(e, size=2 * 1024 * 1024 if n < 4 else extra)
                    for n, e in enumerate(c.staged.entries))
    b = replace(c.binding, manifest_sha256=digest([(e.path, e.sha256, e.size) for e in entries]))
    c = replace(c, binding=b, staged=replace(c.staged, entries=entries, payload_bytes=s._BYTES + extra))
    if valid:
        assert s._plan(c, False).payload_bytes == s._BYTES
    else:
        with pytest.raises(s.SealError):
            s._plan(c, False)


@pytest.mark.heavy
def test_eight_mib_streaming_hash_bound_and_constant_fd_peak(monkeypatch):
    files = tuple((f"f{n}", bytes([n]) * (2 * 1024 * 1024)) for n in range(4))
    c = seal_context(context(files))
    fake = install_fake(c, monkeypatch, files)
    result = run(c)
    assert result.payload_bytes == s._BYTES
    assert max(fake.read_sizes) == 65536 and min(fake.read_sizes) == 1
    # Initial hash, final metadata verification before mount, final sealed hash.
    assert fake.hits["read"] == 3 * 4 * (32 + 1)
    assert fake.peak <= 9 and set(fake.fds) == {0, 1, 2, 3}


@pytest.mark.parametrize("change", ["wrong-inode", "symlink", "mount", "fsid", "size", "nlink", "xattr", "hash-metadata"])
def test_file_changes_after_prior_chown_fence_partial(monkeypatch, change):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    node = fake.nodes["nested/a"]
    if change == "wrong-inode":
        node[0] = replace(node[0], inode=999)
    elif change == "symlink":
        node[1] = stat.S_IFLNK | 0o600
    elif change == "mount":
        node[0] = replace(node[0], mount=3)
    elif change == "fsid":
        node[0] = replace(node[0], filesystem_id=b"87654321")
    elif change == "size":
        node[3] += 1
    elif change == "nlink":
        node[2] += 1
    elif change == "xattr":
        def xattr(fd):
            if fake.fds[fd] == "nested/a":
                raise s.SealError(s.Reason.METADATA)
        monkeypatch.setattr(s, "_xattrs", xattr)
    else:
        original = fake.read
        def changed(fd, size):
            data = original(fd, size)
            fake.nodes[fake.fds[fd]][7] += 1
            return data
        monkeypatch.setattr(s, "_read", changed)
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.possibly_mutated and result.value.operation_outcome == s.Outcome.PARTIAL
    assert not fake.hits.get("fspick")


@pytest.mark.parametrize("kind", ["boot", "namespace", "capacity", "noswap", "view-root", "mount-device", "missing-root"])
def test_local_binding_failures_before_mutation(monkeypatch, kind):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    if kind == "boot":
        original = fake.fixed_read
        monkeypatch.setattr(s, "_fixed_read", lambda p, n, tick: b"wrong" if p.endswith("boot_id") else original(p, n, tick))
    elif kind == "namespace":
        def wrong(*args):
            raise s.SealError(s.Reason.BINDING)
        monkeypatch.setattr(s, "_namespace", wrong)
    elif kind == "capacity":
        monkeypatch.setattr(s, "_capacity", lambda fd: (s._BYTES + 1, 512, 0))
    else:
        raw = fake.fixed_read("/proc/self/mountinfo", s._METADATA, lambda: None)
        if kind == "noswap":
            raw = raw.replace(b"tmpfs rw", b"tmpfs rw,noswap")
        elif kind == "view-root":
            raw = raw.replace(b"0:2 / ", b"0:2 /subdir ")
        elif kind == "mount-device":
            raw = raw.replace(b"0:2", b"0:3")
        else:
            raw = raw.splitlines(keepends=True)[0]
        fake.mount_override = raw
    with pytest.raises(s.SealError) as result:
        run(c)
    assert not result.value.possibly_mutated


@pytest.mark.parametrize("sealing", [True, False])
@pytest.mark.parametrize("change", [None, "capability", "fsuid", "groups", "nnp", "threads", "securebits", "duplicate"])
def test_fixed_credential_observation_parser(monkeypatch, sealing, change):
    uid = "0" if sealing else "62080"
    caps = f"{s._CAPS:016x}" if sealing else "0" * 16
    raw = (f"Uid:\t{uid} {uid} {uid} {uid}\nGid:\t{uid} {uid} {uid} {uid}\nGroups:\n"
           f"CapEff:\t{caps}\nCapPrm:\t{caps}\nCapBnd:\t{caps}\nCapAmb:\t{'0' * 16}\n"
           f"CapInh:\t{'0' * 16}\nNoNewPrivs:\t1\nThreads:\t1\n").encode()
    if change == "capability":
        raw = raw.replace(b"CapAmb:\t0000000000000000", b"CapAmb:\t0000000000000001")
    elif change == "fsuid":
        raw = raw.replace(f"Uid:\t{uid} {uid} {uid} {uid}".encode(), f"Uid:\t{uid} {uid} {uid} 123".encode())
    elif change == "groups":
        raw = raw.replace(b"Groups:\n", b"Groups:\t123\n")
    elif change == "nnp":
        raw = raw.replace(b"NoNewPrivs:\t1", b"NoNewPrivs:\t0")
    elif change == "threads":
        raw = raw.replace(b"Threads:\t1", b"Threads:\t2")
    elif change == "duplicate":
        raw += b"Threads:\t1\n"
    calls = []
    monkeypatch.setattr(s, "_fixed_read", lambda p, n, tick: raw)
    monkeypatch.setattr(s, "_libc", lambda: SimpleNamespace(prctl=lambda *args: calls.append(args) or (0 if change == "securebits" else 15)))
    if change is None:
        _REAL["_credentials"](sealing, lambda: None)
        assert calls == [(27, 0, 0, 0, 0)]
    else:
        with pytest.raises(s.SealError):
            _REAL["_credentials"](sealing, lambda: None)


@pytest.mark.parametrize("wrong", [None, "current", "owner", "kind", "root"])
def test_fixed_namespace_root_and_owner_measurement(monkeypatch, wrong):
    b = context().binding
    descriptors = {20: b.namespace, 21: b.initial_userns, 22: b.initial_userns,
                   23: b.namespace, 24: b.initial_userns}
    paths = {"/proc/self/ns/mnt": 23, "/proc/self/ns/user": 24, "/": 25}
    if wrong == "current":
        descriptors[23] = s.NamespaceIdentity(1, 99)
    elif wrong == "owner":
        descriptors[22] = s.NamespaceIdentity(1, 99)
    closed = []
    monkeypatch.setattr(
        s,
        "os",
        SimpleNamespace(
            **{
                **vars(os),
                "open": lambda path, flags: paths[path],
                "fstat": lambda fd: SimpleNamespace(
                    st_dev=descriptors[fd].device,
                    st_ino=descriptors[fd].inode,
                ),
            }
        ),
    )
    monkeypatch.setattr(s.io, "_fs", lambda fd: (s._NSFS, b"12345678"))
    monkeypatch.setattr(s.io, "_identity", lambda fd: identity(99) if wrong == "root" else b.root_view)
    monkeypatch.setattr(s.fcntl, "ioctl", lambda fd, request: 22 if request == 0xb701 else
                        (s._NEWNS if fd == 20 else s._NEWUSER) if wrong != "kind" else 0)
    monkeypatch.setattr(s, "_close", lambda fd: closed.append(fd))
    if wrong is None:
        _REAL["_namespace"](20, 21, b)
        assert closed == [22, 23, 24, 25]
    else:
        with pytest.raises(s.SealError):
            _REAL["_namespace"](20, 21, b)


@pytest.mark.parametrize("overflow", [False, True])
def test_fixed_read_caps_before_further_read(monkeypatch, overflow):
    limit = 10
    chunks = iter([b"x" * (limit + int(overflow)), b""])
    sizes, closed = [], []
    monkeypatch.setattr(s, "os", SimpleNamespace(**{**vars(os), "open": lambda path, flags: 10}))
    monkeypatch.setattr(s, "_read", lambda fd, n: sizes.append(n) or next(chunks))
    monkeypatch.setattr(s, "_close", lambda fd: closed.append(fd))
    if overflow:
        with pytest.raises(s.SealError):
            _REAL["_fixed_read"]("/proc/self/status", limit, lambda: None)
        assert len(sizes) == 1
    else:
        assert _REAL["_fixed_read"]("/proc/self/status", limit, lambda: None) == b"x" * 10
        assert sizes == [11, 1]
    assert closed == [10]


def test_dup_uses_cloexec_above_stdio_and_borrowed_flags_checked(monkeypatch):
    calls = []
    def fcntl(fd, command, *args):
        calls.append((fd, command, *args))
        return {s.fcntl.F_DUPFD_CLOEXEC: 10, s.fcntl.F_GETFL: os.O_PATH | os.O_DIRECTORY,
                s.fcntl.F_GETFD: s.fcntl.FD_CLOEXEC}[command]
    monkeypatch.setattr(s.fcntl, "fcntl", fcntl)
    assert _REAL["_dup"](0) == 10
    _REAL["_pin_flags"](0, True)
    assert calls == [(0, s.fcntl.F_DUPFD_CLOEXEC, 3), (0, s.fcntl.F_GETFL), (0, s.fcntl.F_GETFD)]


@pytest.mark.parametrize("fd", [0, 1, 2, 4])
def test_new_closed_stdio_slots_are_cleaned_borrowed_handles_preserved(monkeypatch, fd):
    c = replace(context(), input_fd=4, namespace_fd=5, initial_userns_fd=6, parent_fd=7)
    monkeypatch.setattr(s, "_clock", lambda: 2)
    closed = []
    monkeypatch.setattr(s, "_close", closed.append)
    operation = s._Run(c, s._plan(c, False), 2)
    if fd == 4:
        with pytest.raises(s.SealError):
            with operation.owned(fd):
                pytest.fail("borrowed descriptor accepted as owned")
        assert closed == []
    else:
        with operation.owned(fd):
            assert operation.fds == {fd}
        assert closed == [fd]
    assert not operation.fds


@pytest.mark.parametrize("platform,machine", [("darwin", "x86_64"), ("linux", "aarch64")])
def test_abi_refusal_before_libc(monkeypatch, platform, machine):
    monkeypatch.setattr(s.sys, "platform", platform)
    monkeypatch.setattr(s.platform, "machine", lambda: machine)
    with pytest.raises(s.SealError):
        _REAL["_libc"]()


@pytest.mark.parametrize("point", [b"/a\rb", b"/a\tb", b"/a//b", b"/a/"])
def test_mountinfo_rejects_unescaped_controls_and_empty_components(point):
    with pytest.raises(s.SealError):
        s._mountinfo(b"1 1 0:1 / " + point + b" rw - ext4 root rw\n")


def test_fixed_chmod_and_sync_leaves_use_only_final_modes(monkeypatch):
    calls = []
    monkeypatch.setattr(
        s,
        "os",
        SimpleNamespace(
            **{
                **vars(os),
                "fchmod": lambda *args: calls.append(("chmod", *args)),
                "fsync": lambda *args: calls.append(("fsync", *args)),
            }
        ),
    )
    _REAL["_chmod"](20, False)
    _REAL["_chmod"](21, True)
    _REAL["_sync"](20)
    assert calls == [("chmod", 20, 0o444), ("chmod", 21, 0o555), ("fsync", 20)]


def test_successful_chown_with_incomplete_owner_change_is_partial(monkeypatch):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    original = fake.chown
    def incomplete(fd):
        original(fd)
        fake.nodes[fake.fds[fd]][5] = 62081
    monkeypatch.setattr(s, "_chown", incomplete)
    with pytest.raises(s.SealError) as result:
        run(c)
    assert result.value.operation_outcome == s.Outcome.PARTIAL
    assert result.value.possibly_mutated and fake.hits["chown"] == 1
    assert not fake.hits.get("read")


def test_plan_time_counts_against_original_entry_end(monkeypatch):
    c = seal_context(context())
    fake = install_fake(c, monkeypatch)
    p = s._plan(c, True)
    entry = fake.now
    fake.now += 10_000_000_000
    with pytest.raises(s.SealError) as result:
        s._operate(c, p, True, entry)
    assert result.value.reason == s.Reason.DEADLINE
    assert not result.value.possibly_mutated and not fake.events
