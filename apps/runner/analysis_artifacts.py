"""Bounded byte-only quarantine. Never extract, execute or render remote output.

No remote path is resolved on the host. Quarantine holds copied immutable bytes;
its hashes cover exactly those bytes, independent of subsequent guest mutations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re
from collections.abc import AsyncIterator

from .analysis_backend import AnalysisError, AnalysisRequest, Code, Limits, Operation, OutputFile, Receipt, require

INPUT_ROOT = "/analysis/input"
OUTPUT_ROOT = "/analysis/output"
_RESERVED = {".git", ".hg", ".svn", ".ssh", ".aws", ".azure", ".config", ".kube",
             ".netrc", ".npmrc", ".pypirc", ".gitconfig", ".git-credentials",
             "credentials", "credentials.json", "credentials.yaml", "id_rsa", "id_ed25519"}
_TYPES = {"application/json": ".json", "text/csv": ".csv", "text/plain": ".txt", "image/png": ".png"}


def relative_path(value: str, limits: Limits) -> str:
    require(type(value) is str and 0 < len(value) <= 240)
    # Reject aliases rather than silently normalize them. This also excludes
    # drives, NUL, backslashes, control characters and Unicode normalization twins.
    require(re.fullmatch(r"[A-Za-z0-9_. /-]+", value) is not None)
    parts = value.split("/")
    require(len(parts) <= limits.depth, Code.LIMIT)
    for part in parts:
        require(part not in {"", ".", ".."} and part == part.strip() and len(part) <= 100)
        lower = part.lower()
        require(lower not in _RESERVED and not lower.startswith((".env", "secrets.", "credentials.", "token.")))
        require(not lower.endswith((".pem", ".key", ".p12", ".pfx")))
    return value


def _paths(paths, limits: Limits) -> None:
    require(len(paths) <= limits.files, Code.LIMIT)
    seen = set()
    for path in paths:
        relative_path(path, limits)
        # Refuse case aliases as well as exact duplicates for portable imports.
        require(path.casefold() not in seen)
        seen.add(path.casefold())
    require(not any(a.startswith(b + "/") for a in seen for b in seen if a != b))


def validate_output(spec: OutputFile, limits: Limits) -> None:
    relative_path(spec.path, limits)
    require(spec.media_type in _TYPES and spec.path.endswith(_TYPES[spec.media_type]))


def validate_request(request: AnalysisRequest, limits: Limits) -> None:
    _paths([f.path for f in request.files], limits)
    _paths([f.path for f in request.outputs], limits)
    total = 0
    for f in request.files:
        require(len(f.data) <= limits.file_bytes, Code.LIMIT)
        total += len(f.data)
        require(total <= limits.total_bytes, Code.LIMIT)
    for spec in request.outputs:
        validate_output(spec, limits)
    if request.operation.value == "python":
        require("analysis.py" in {f.path for f in request.files})
    elif request.operation is Operation.TRELLUM_BUILD_LAYOUT_V1:
        root = relative_path(request.report_directory, limits)
        require(re.fullmatch(r"reports/[a-z0-9][a-z0-9-]{0,99}", root) is not None)
        from .analysis_layout import report_config
        paths = {f.path for f in request.files}
        require({root + "/generator.py", root + "/report.yaml"} <= paths)
        require(all(p.startswith(root + "/") or re.fullmatch(
            r"snapshots/[a-f0-9-]{36}\.json", p) for p in paths))
        from trellum.validation.private_preview import PRESENTATION_FILE
        require(all(p in {root + "/report.yaml", root + "/" + PRESENTATION_FILE} or p.endswith(".py")
                    for p in paths if p.startswith(root + "/")))
        manifest = next(f.data for f in request.files if f.path == root + "/report.yaml")
        try:
            config = report_config(manifest.decode('utf-8'))
        except UnicodeError:
            raise AnalysisError(Code.INVALID) from None
        require(config.get('slug') == root.split('/')[1])
        require(request.outputs == (OutputFile("result.json", "application/json"),))
    else:
        require({"reports/report/report.yaml", "reports/report/generator.py"} <= {f.path for f in request.files})
        require(request.outputs == (OutputFile("result.json", "application/json"),))


@dataclass(frozen=True)
class Artifact:
    path: str
    media_type: str
    sha256: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class Quarantine:
    request_sha256: str
    sandbox_id: str
    artifacts: tuple[Artifact, ...] = field(repr=False)

    @property
    def sha256(self) -> str:
        from .analysis_backend import digest
        return digest((self.request_sha256, self.sandbox_id,
                       [(a.path, a.media_type, a.sha256, len(a.data)) for a in self.artifacts]))

    # Deliberately no "publish", "import", filesystem path or committable flag.
    # The durable integration must obtain termination evidence and recheck its
    # current lease/authorization before copying these exact bytes to storage.


class QuarantineBuilder:
    """Single-use collector; never follows a remote or local filesystem link."""

    def __init__(self, receipt: Receipt, outputs: tuple[OutputFile, ...], limits: Limits):
        require(receipt.sandbox_id is not None)
        _paths([o.path for o in outputs], limits)
        for o in outputs:
            validate_output(o, limits)
        self._receipt, self._outputs, self._limits = receipt, outputs, limits
        self._artifacts: list[Artifact] = []
        self._total = 0
        self._failed = False

    async def add(self, spec: OutputFile, stream: AsyncIterator[bytes]) -> None:
        require(not self._failed and len(self._artifacts) < len(self._outputs), Code.CONFLICT)
        require(spec == self._outputs[len(self._artifacts)], Code.CONFLICT)
        size = 0
        content = bytearray()
        try:
            async for chunk in stream:
                require(type(chunk) is bytes)
                size += len(chunk)
                require(size <= self._limits.file_bytes and self._total + size <= self._limits.total_bytes, Code.LIMIT)
                content.extend(chunk)
            data = bytes(content)
            if spec.media_type.startswith("text/") or spec.media_type == "application/json":
                try:
                    data.decode("utf-8", errors="strict")
                except UnicodeError:
                    raise AnalysisError(Code.INVALID) from None
                require(b"\0" not in data)
            elif spec.media_type == "image/png":
                require(data.startswith(b"\x89PNG\r\n\x1a\n"))
            self._artifacts.append(Artifact(spec.path, spec.media_type, hashlib.sha256(data).hexdigest(), data))
            self._total += size
        except BaseException:
            self._failed = True
            self._artifacts.clear()
            raise

    def finish(self) -> Quarantine:
        require(not self._failed and len(self._artifacts) == len(self._outputs), Code.CONFLICT)
        self._failed = True
        return Quarantine(self._receipt.request_sha256, self._receipt.sandbox_id, tuple(self._artifacts))
