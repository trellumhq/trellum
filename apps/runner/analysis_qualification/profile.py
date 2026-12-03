"""Strict operator proposal schema. This module does not import the Engine SDK."""
from __future__ import annotations

import json
import math
import os
import re
import stat
from pathlib import Path
from apps.runner.analysis_backend import digest

RELEASE = "release-20261109.0"
SOURCE = "a0e6be6fb5e03d8ebea13592f36a097c7e9a41b9"
# All tunable fields are identities, never arbitrary Engine configuration.
FIELDS = {"schema", "worker_id", "namespace", "endpoint", "engine_version", "api_version",
          "runtime", "runtime_release", "runtime_source", "runtime_sha256", "worker_config_sha256",
          "image", "policy_sha256", "call_seconds", "total_seconds"}


class InvalidProfile(ValueError):
    """Safe fixed-text validation failure."""


def check(ok: bool) -> None:
    if not ok:
        raise InvalidProfile("invalid qualification profile")


def validate(value: object) -> dict:
    check(type(value) is dict and set(value) == FIELDS)
    p = dict(value)
    check(p["schema"] == 1 and type(p["schema"]) is int)
    for key in ("worker_id", "namespace"):
        check(isinstance(p[key], str) and re.fullmatch(r"tq-[a-z0-9-]{8,48}", p[key]) is not None)
    check(p["endpoint"] == "unix:///run/trellum-qualification/docker.sock")
    check(isinstance(p["engine_version"], str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", p["engine_version"]) is not None)
    check(p["api_version"] == "1.45")
    check(p["runtime"] == "runsc-trellum-qualification" and p["runtime_release"] == RELEASE)
    check(p["runtime_source"] == SOURCE)
    for key in ("runtime_sha256", "worker_config_sha256", "policy_sha256"):
        check(isinstance(p[key], str) and re.fullmatch(r"[0-9a-f]{64}", p[key]) is not None
              and len(set(p[key])) > 1)
    check(isinstance(p["image"], str) and re.fullmatch(r"[a-z0-9][a-z0-9./_-]{0,180}@sha256:[a-f0-9]{64}", p["image"]) is not None)
    check(len(set(p["image"].split(":")[-1])) > 1)
    for key, maximum in (("call_seconds", 10), ("total_seconds", 300)):
        check(type(p[key]) in (int, float) and 0 < p[key] <= maximum and math.isfinite(p[key]))
    check(p["call_seconds"] <= p["total_seconds"])
    return p


def load(path: Path) -> dict:
    # Nonblocking open and descriptor checks exclude FIFOs/devices and file swaps.
    before = path.lstat()
    check(stat.S_ISREG(before.st_mode) and before.st_size <= 16384)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        check(stat.S_ISREG(info.st_mode) and info.st_size <= 16384
              and (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino))
        raw = source.read(16385)
    check(len(raw) <= 16384)
    def unique(pairs):
        result = {}
        for key, value in pairs:
            check(key not in result)
            result[key] = value
        return result
    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise InvalidProfile("invalid qualification profile") from exc
    return validate(value)


def engine_proposal(p: dict) -> dict:
    """API 1.45 create request proposal ONLY; incomplete storage/input gates block use."""
    p = validate(p)
    return {"Image": p["image"], "User": "10001:10001", "Env": [],
            "Entrypoint": ["/usr/local/bin/python3", "-I", "-B", "/probe/guest.py"],
            "Cmd": ["inventory"], "NetworkDisabled": True,
            "Labels": {"org.trellum.qualification": p["namespace"], "profile": digest(p)},
            "HostConfig": {"Runtime": p["runtime"], "NetworkMode": "none", "ReadonlyRootfs": True,
                           "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
                           "Privileged": False, "Memory": 536870912, "MemorySwap": 536870912,
                           "NanoCpus": 1000000000, "PidsLimit": 128,
                           "Ulimits": [{"Name": "nproc", "Soft": 64, "Hard": 64},
                                       {"Name": "nofile", "Soft": 64, "Hard": 64},
                                       {"Name": "core", "Soft": 0, "Hard": 0}],
                           "Tmpfs": {"/work": "rw,nosuid,nodev,noexec,size=50331648,nr_inodes=3072,uid=10001,gid=10001,mode=0700"},
                           "ShmSize": 8388608, "LogConfig": {"Type": "none"}}}
