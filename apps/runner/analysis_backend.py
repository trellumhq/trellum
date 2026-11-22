"""Model-independent contracts for disposable private analysis attempts.

No profile field is an activation switch. Conformance and termination authorities
are trusted worker dependencies, never request/model payloads. No authority is
provided by this module; ordinary installations therefore remain unavailable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import hashlib
import json
import math
import re
from typing import Protocol
from uuid import UUID


class Code(str, Enum):
    UNAVAILABLE = "analysis_unavailable"
    INVALID = "analysis_invalid"
    CONFLICT = "analysis_conflict"
    STALE = "analysis_stale"
    LIMIT = "analysis_limit"
    UNCONFIRMED = "analysis_unconfirmed"


class AnalysisError(Exception):
    """Safe for status/audit output: never include backend exception text."""

    def __init__(self, code: Code):
        self.code = code
        super().__init__(code.value)


def require(condition: bool, code: Code = Code.INVALID) -> None:
    if not condition:
        raise AnalysisError(code)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode()).hexdigest()


def is_hash(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def identifier(value: str) -> str:
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is not None)
    return value


def timestamp(value: datetime) -> None:
    require(isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None)


@dataclass(frozen=True)
class Limits:
    files: int = 64
    depth: int = 8
    file_bytes: int = 2 * 1024 * 1024
    total_bytes: int = 8 * 1024 * 1024
    log_bytes: int = 64 * 1024
    response_bytes: int = 256 * 1024
    call_seconds: float = 10
    total_seconds: float = 300
    recovery_pages: int = 4

    def __post_init__(self):
        for name, ceiling in (("files", 256), ("depth", 16), ("file_bytes", 8 * 1024 * 1024),
                              ("total_bytes", 32 * 1024 * 1024), ("log_bytes", 256 * 1024),
                              ("response_bytes", 1024 * 1024), ("recovery_pages", 8)):
            require(type(getattr(self, name)) is int and 0 < getattr(self, name) <= ceiling)
        require(self.file_bytes <= self.total_bytes)
        require(math.isfinite(self.call_seconds) and 0 < self.call_seconds <= 30)
        require(math.isfinite(self.total_seconds) and self.call_seconds <= self.total_seconds <= 900)


class Operation(str, Enum):
    PYTHON = "python"
    TRELLUM_BUILD = "trellum_build"
    TRELLUM_BUILD_LAYOUT_V1 = "trellum_build_layout_v1"


@dataclass(frozen=True)
class Identity:
    execution_id: UUID
    attempt_id: UUID
    fence: int

    def __post_init__(self):
        require(type(self.execution_id) is UUID and type(self.attempt_id) is UUID)
        require(type(self.fence) is int and 0 < self.fence < 2**63)


@dataclass(frozen=True)
class InputFile:
    path: str
    sha256: str
    data: bytes = field(repr=False)

    def __post_init__(self):
        require(type(self.path) is str and 0 < len(self.path) <= 240 and type(self.data) is bytes and len(self.data) <= 8 * 1024 * 1024
                and is_hash(self.sha256))
        require(hashlib.sha256(self.data).hexdigest() == self.sha256)


@dataclass(frozen=True)
class OutputFile:
    path: str
    media_type: str

    def __post_init__(self):
        require(type(self.path) is str and 0 < len(self.path) <= 240
                and type(self.media_type) is str and len(self.media_type) <= 64)


@dataclass(frozen=True)
class AnalysisRequest:
    identity: Identity
    input_revision: UUID
    content_hash: str
    image: str
    profile_id: str
    operation: Operation
    files: tuple[InputFile, ...] = field(repr=False)
    outputs: tuple[OutputFile, ...]
    report_directory: str = field(default="", repr=False)

    def __post_init__(self):
        require(type(self.identity) is Identity and type(self.input_revision) is UUID)
        require(type(self.operation) is Operation and type(self.files) is tuple and type(self.outputs) is tuple)
        require(len(self.files) <= 256 and len(self.outputs) <= 256, Code.LIMIT)
        require(all(type(f) is InputFile for f in self.files) and all(type(f) is OutputFile for f in self.outputs))
        require(sum(len(f.data) for f in self.files) <= 32 * 1024 * 1024, Code.LIMIT)
        require(type(self.report_directory) is str and len(self.report_directory) <= 240)
        require(self.operation is Operation.TRELLUM_BUILD_LAYOUT_V1 or self.report_directory == "")
        identifier(self.profile_id)
        require(is_hash(self.content_hash) and self.content_hash == self.manifest_hash)
        require(type(self.image) is str)
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:_-]{0,240}@sha256:[a-f0-9]{64}", self.image) is not None)

    @property
    def manifest_hash(self) -> str:
        return digest([(f.path, f.sha256, len(f.data)) for f in self.files])

    @property
    def sha256(self) -> str:
        value = {"execution": str(self.identity.execution_id), "attempt": str(self.identity.attempt_id),
                       "fence": self.identity.fence, "revision": str(self.input_revision),
                       "content": self.content_hash, "image": self.image, "profile": self.profile_id,
                       "operation": self.operation.value, "outputs": [(o.path, o.media_type) for o in self.outputs]}
        if self.operation is Operation.TRELLUM_BUILD_LAYOUT_V1:
            value["report_directory"] = self.report_directory
        return digest(value)


class Control(str, Enum):
    RUNTIME = "strong_runtime"
    NETWORK = "worker_network_deny_all"
    SERVICE = "authenticated_service_no_guest_credentials_or_egress"
    RESOURCES = "cpu_memory_wall_time"
    STORAGE = "all_writable_bytes_and_inodes"
    PROCESSES = "guest_process_bound"
    PRIVILEGES = "nonroot_cap_drop_no_new_privileges"
    INPUTS = "protected_scoped_inputs_no_mounts_or_secrets"
    IMAGE = "pinned_image_execd_matching_trellum"
    FILES = "regular_output_files_no_links"
    TERMINATION = "exact_all_process_termination"


class Assessment(str, Enum):
    UNVERIFIED = "unverified"
    PROVEN = "proven"


@dataclass(frozen=True)
class ControlEvidence:
    control: Control
    assessment: Assessment
    report_sha256: str

    def __post_init__(self):
        require(type(self.control) is Control and type(self.assessment) is Assessment)
        require(is_hash(self.report_sha256) or self.report_sha256 == "")


@dataclass(frozen=True)
class Profile:
    profile_id: str
    deployment_id: str
    backend_revision: str
    image: str
    trellum_version: str
    runtime: str
    network: str
    worker_config_sha256: str
    endpoint_sha256: str
    cpu: int = 1
    memory_mib: int = 512
    disk_mib: int = 64
    writable_inodes: int = 4096
    guest_processes: int = 64
    guest_uid: int = 10001
    guest_gid: int = 10001
    limits: Limits = Limits()

    def __post_init__(self):
        for v in (self.profile_id, self.deployment_id, self.backend_revision, self.trellum_version):
            identifier(v)
        require(type(self.image) is str and len(self.image) <= 320
                and type(self.runtime) is str and len(self.runtime) <= 64
                and type(self.network) is str and len(self.network) <= 128)
        require(is_hash(self.worker_config_sha256) and is_hash(self.endpoint_sha256))
        require(type(self.limits) is Limits)
        for v, high in ((self.cpu, 8), (self.memory_mib, 8192), (self.disk_mib, 1024),
                        (self.writable_inodes, 65536), (self.guest_processes, 256),
                        (self.guest_uid, 2**31-1), (self.guest_gid, 2**31-1)):
            require(type(v) is int and 0 < v <= high)

    @property
    def sha256(self) -> str:
        from dataclasses import asdict
        return digest(asdict(self))


@dataclass(frozen=True)
class ConformanceEvidence:
    """Only meaningful when resolved by a separately trusted evidence authority."""
    profile_sha256: str
    report_sha256: str
    observed_at: datetime
    expires_at: datetime
    controls: tuple[ControlEvidence, ...]

    def __post_init__(self):
        require(type(self.controls) is tuple and len(self.controls) <= len(Control)
                and all(type(c) is ControlEvidence for c in self.controls))

    def validate(self, profile: Profile, now: datetime):
        timestamp(now)
        timestamp(self.observed_at)
        timestamp(self.expires_at)
        require(self.profile_sha256 == profile.sha256 and is_hash(self.report_sha256), Code.UNAVAILABLE)
        require(self.observed_at <= now < self.expires_at, Code.UNAVAILABLE)
        require(type(self.controls) is tuple and len(self.controls) == len(Control), Code.UNAVAILABLE)
        require({c.control for c in self.controls} == set(Control), Code.UNAVAILABLE)
        require(all(type(c) is ControlEvidence and c.assessment is Assessment.PROVEN
                    and is_hash(c.report_sha256) for c in self.controls), Code.UNAVAILABLE)


class ConformanceAuthority(Protocol):
    def resolve(self, profile: Profile) -> ConformanceEvidence | None:
        """Authenticate external evidence for this exact effective deployment.

        Must verify trusted provenance, revocation and config/runtime drift. A
        caller's JSON, model flag or backend's self-report is not an authority.
        """
        ...


class Phase(str, Enum):
    PREPARED = "prepared"
    CREATING = "creating"
    CREATED = "created"
    UPLOADING = "uploading"
    UPLOADED = "uploaded"
    EXECUTING = "executing"
    RUNNING = "running"
    COMMAND_COMPLETE = "command_complete"
    STOP_REQUESTED = "stop_requested"
    DESTROY_ACCEPTED = "destroy_accepted"
    TERMINATED = "terminated"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class LogCursor:
    offset: int = 0
    received_bytes: int = 0
    incomplete: bool = False

    def __post_init__(self):
        require(type(self.offset) is int and 0 <= self.offset < 2**63)
        require(type(self.received_bytes) is int and 0 <= self.received_bytes <= 256 * 1024)
        require(type(self.incomplete) is bool)


@dataclass(frozen=True)
class Receipt:
    identity: Identity
    request_sha256: str
    input_revision: UUID
    content_hash: str
    backend: str
    deployment_id: str
    profile_sha256: str
    conformance_sha256: str
    deadline: datetime
    issued_at: datetime
    stop_requested_at: datetime | None = None
    phase: Phase = Phase.PREPARED
    sandbox_id: str | None = None
    command_id: str | None = None
    mutations: tuple[str, ...] = ()
    log_cursor: LogCursor = LogCursor()
    exit_code: int | None = None
    execution_contract: str = ""
    diagnostic: str = ""

    def __post_init__(self):
        require(self.execution_contract in ("", Operation.TRELLUM_BUILD_LAYOUT_V1.value), Code.STALE)
        require(type(self.diagnostic) is str and len(self.diagnostic) <= 240, Code.STALE)
        require(type(self.input_revision) is UUID and self.backend in ("opensandbox", "docker"), Code.STALE)
        identifier(self.deployment_id)
        require(self.exit_code is None or (type(self.exit_code) is int and -2**31 <= self.exit_code < 2**31))
        require(type(self.identity) is Identity and type(self.phase) is Phase
                and type(self.log_cursor) is LogCursor, Code.STALE)
        for value in (self.request_sha256, self.content_hash, self.profile_sha256, self.conformance_sha256):
            require(is_hash(value), Code.STALE)
        timestamp(self.deadline)
        timestamp(self.issued_at)
        require(self.issued_at < self.deadline, Code.STALE)
        if self.stop_requested_at is not None:
            timestamp(self.stop_requested_at)
            require(self.stop_requested_at >= self.issued_at, Code.STALE)
        require(type(self.mutations) is tuple and len(set(self.mutations)) == len(self.mutations)
                and set(self.mutations) <= {"create", "upload", "execute", "interrupt", "destroy"}, Code.STALE)
        for value in (self.sandbox_id, self.command_id):
            if value is not None:
                identifier(value)

    @property
    def metadata(self) -> dict[str, str]:
        return {"trellum.execution": str(self.identity.execution_id), "trellum.attempt": str(self.identity.attempt_id),
                "trellum.fence": str(self.identity.fence), "trellum.request": self.request_sha256,
                "trellum.profile": self.profile_sha256}


@dataclass(frozen=True)
class Status:
    receipt: Receipt
    running: bool | None = None
    exit_code: int | None = None
    cursor: LogCursor = LogCursor()
    log: bytes = field(default=b"", repr=False)
    code: Code | None = None


@dataclass(frozen=True)
class TerminationEvidence:
    """Factual trusted observation, separate from a deletion acknowledgement."""
    identity: Identity
    request_sha256: str
    sandbox_id: str
    profile_sha256: str
    report_sha256: str
    observed_at: datetime


class TerminationAuthority(Protocol):
    async def observe(self, receipt: Receipt) -> TerminationEvidence | None:
        """Verify all processes/storage stopped for this exact sandbox/attempt.

        HTTP 200/202, command completion, a 404 or an elapsed TTL alone cannot
        produce this evidence. No implementation is included with the adapter.
        """
        ...
