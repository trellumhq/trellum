"""Docker-sandboxed execution runtime for private Chat reports and analyses.

Each private run executes inside a throwaway sibling Docker container with:
- network_mode="none" (zero network egress or database reachability)
- read_only=True root filesystem, tmpfs /tmp (noexec, nosuid)
- cap_drop=["ALL"], security_opt=["no-new-privileges:true"], non-root uid 10001
- bounded memory, CPU, PID count and wall-clock deadline
- only this attempt's staged input dir (RO) and output dir (RW) mounted
- isolated /opt/trellum-preview/bin/python -I -B (no portal app or secrets)
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from functools import cached_property
import hashlib
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import threading
import time
from types import SimpleNamespace
import uuid

from django.conf import settings
from django.db import close_old_connections, connections
from django.utils import timezone

from apps.assistant import agent_runs as runs, work
from apps.assistant.analysis_candidates import CandidateOutput, exact_termination
from apps.assistant.analysis_controller import AnalysisController, _mark_stop, _outside_transaction, _revision_request
from apps.assistant.analysis_models import AnalysisExecutionReceipt as Record
from apps.assistant.analysis_receipts import ReceiptWriter, decode
from apps.assistant.run_models import AgentRun
from .analysis_artifacts import Artifact, INPUT_ROOT, OUTPUT_ROOT, Quarantine
from .analysis_backend import (
    AnalysisError, Code, Identity, Limits, Operation, Phase, Profile, Receipt,
    TerminationEvidence, digest, require,
)

logger = logging.getLogger(__name__)

PRIVATE_SANDBOX_LABEL = "trellum.private-analysis"
PRIVATE_EXECUTION_LABEL = "trellum.execution"
PRIVATE_ATTEMPT_LABEL = "trellum.attempt"
PREVIEW_PYTHON = "/opt/trellum-preview/bin/python"
STAGING_ROOT_NAME = "_private_runs"


def _normalize_image_ref(configured: str, image_id: str) -> str:
    """Build a cryptographic repo@sha256:... reference matching AnalysisRequest."""
    base = configured.split("@", 1)[0]
    # Strip :tag if present (preserve registry port like host:5000/repo).
    last_slash = base.rfind("/")
    last_colon = base.rfind(":")
    if last_colon > last_slash:
        base = base[:last_colon]
    base = re.sub(r"[^a-zA-Z0-9./:_-]", "-", base) or "trellum-private-sandbox"
    if not base[0].isalnum():
        base = "t" + base
    digest_part = image_id if image_id.startswith("sha256:") else "sha256:" + image_id
    return f"{base[:240]}@{digest_part}"


def _read_regular_file(path: Path, max_bytes: int) -> bytes:
    """Open strictly without following symlinks and read bounded UTF-8 JSON bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode), Code.INVALID)
        require(0 < st.st_size <= max_bytes, Code.LIMIT if st.st_size > max_bytes else Code.INVALID)
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            require(total <= max_bytes, Code.LIMIT)
            chunks.append(chunk)
        data = b"".join(chunks)
        try:
            data.decode("utf-8", errors="strict")
        except UnicodeError:
            raise AnalysisError(Code.INVALID) from None
        require(b"\0" not in data, Code.INVALID)
        return data
    finally:
        os.close(fd)


_SAFE_EXCEPTION_RE = re.compile(
    r"^(?:[A-Za-z_][\w.]*\.)?"
    r"(PreviewError|TypeError|ValueError|KeyError|AttributeError|NameError|"
    r"SyntaxError|IndentationError|AssertionError|ImportError|ModuleNotFoundError|"
    r"IndexError|ZeroDivisionError|FileNotFoundError|PermissionError):\s*(.+)$"
)


def _safe_diagnostic(tail: str) -> str:
    """Extract a bounded, path-sanitized 1-line Python/Trellum exception summary."""
    if not tail:
        return ""
    for line in reversed(tail.splitlines()):
        stripped = line.strip()
        m = _SAFE_EXCEPTION_RE.match(stripped)
        if not m:
            continue
        exc_name, detail = m.group(1), m.group(2)
        detail = re.sub(r"/(?:analysis/(?:input|output)|opt/trellum-preview|usr/local)/[^\s'\"]*", "<path>", detail)
        detail = re.sub(r"\s+", " ", detail).strip()
        summary = f"{exc_name}: {detail}"
        return summary[:240]
    return ""


def _remove_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        try:
            os.chmod(dirpath, 0o700)
        except OSError:
            pass
        for name in filenames:
            try:
                os.chmod(os.path.join(dirpath, name), 0o600)
            except OSError:
                pass
    shutil.rmtree(root, ignore_errors=True)


class DockerAnalysisRuntime:
    """Trusted worker runtime executing private Chat work in throwaway Docker containers."""

    def __init__(
        self,
        *,
        image: str,
        memory_mb: int = 512,
        cpus: float = 1.0,
        timeout_s: int = 60,
        pids_limit: int = 64,
        deployment_id: str = "local-docker-sandbox",
        client=None,
    ):
        self.image = str(image).strip()
        self.memory_mb = max(128, min(int(memory_mb), 4096))
        self.cpus = max(0.25, min(float(cpus), 4.0))
        self.timeout_s = max(10, min(int(timeout_s), 300))
        self.pids_limit = max(16, min(int(pids_limit), 256))
        self.deployment_id = deployment_id
        self._client = client
        self.last_prepare_reason = None
        self.last_prepare_error = None

    def _docker(self):
        if self._client is not None:
            return self._client
        import docker
        self._client = docker.from_env(timeout=15)
        return self._client

    def _resolve_image(self):
        client = self._docker()
        img = client.images.get(self.image)
        return img.id, _normalize_image_ref(self.image, img.id)

    def _data_mount(self) -> tuple[str, str]:
        override = getattr(settings, "TRELLUM_DATA_VOLUME", "")
        if override:
            return ("volume", override)
        try:
            me = self._docker().containers.get(socket.gethostname())
            for m in me.attrs.get("Mounts", []):
                if m.get("Destination") == str(Path(settings.DATA_DIR)):
                    if m.get("Type") == "volume":
                        return ("volume", m["Name"])
                    if m.get("Type") == "bind":
                        return ("bind", m["Source"])
        except Exception:
            pass
        return ("bind", str(Path(settings.DATA_DIR).resolve()))

    @cached_property
    def _installation_label(self):
        # Docker labels are immutable. Old workers only discover the literal
        # value "1", so they cannot mistake a scoped guest for a local orphan.
        database = connections["default"].settings_dict
        return digest([
            str(database["HOST"]), str(database["PORT"]), str(database["NAME"]),
            self._data_mount(), self.deployment_id,
        ])

    def _mount_for(self, target: str, local_dir: Path, *, read_only: bool):
        from docker.types import Mount

        kind, source = self._data_mount()
        data_root = Path(settings.DATA_DIR).resolve()
        rel = local_dir.resolve().relative_to(data_root).as_posix()
        if kind == "volume":
            m = Mount(target=target, source=source, type="volume", read_only=read_only)
            opts = m.setdefault("VolumeOptions", {})
            opts["Subpath"] = rel
            # Prevent Docker copy-up from overwriting an empty subpath's uid/mode
            # with root:root 0755 when mounting /analysis/output into a non-root sandbox.
            opts["NoCopy"] = True
            return m
        host_path = str(Path(source) / rel)
        return Mount(target=target, source=host_path, type="bind", read_only=read_only)

    def _build_profile(self, pinned_image: str) -> Profile:
        from trellum import __version__

        cfg_hash = digest({
            "backend": "docker",
            "deployment_id": self.deployment_id,
            "image": pinned_image,
            "memory_mb": self.memory_mb,
            "cpus": self.cpus,
            "timeout_s": self.timeout_s,
            "pids_limit": self.pids_limit,
        })
        return Profile(
            profile_id="docker-private-v1",
            deployment_id=self.deployment_id,
            backend_revision="docker-sandbox-v1",
            image=pinned_image,
            trellum_version=__version__,
            runtime="docker-runc",
            network="none",
            worker_config_sha256=cfg_hash,
            endpoint_sha256=digest("unix:///var/run/docker.sock"),
            cpu=max(1, int(round(self.cpus))),
            memory_mib=self.memory_mb,
            disk_mib=64,
            writable_inodes=4096,
            guest_processes=self.pids_limit,
            guest_uid=10001,
            guest_gid=10001,
            limits=Limits(file_bytes=8 * 1024 * 1024, total_bytes=16 * 1024 * 1024, total_seconds=float(self.timeout_s)),
        )

    def preflight(self) -> tuple[bool, str]:
        """Verify the configured sandbox image is reachable on the local Docker daemon."""
        if not self.image:
            return False, "TRELLUM_PRIVATE_ANALYSIS_IMAGE is empty."
        try:
            self._resolve_image()
            return True, ""
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "Private analysis image preflight failed for %r: %s",
                self.image,
                detail,
            )
            return False, detail[:240]

    def prepare_revision(self, source, revision, kind, **context) -> bool:
        self.last_prepare_reason = None
        self.last_prepare_error = None
        if kind not in ("analysis", "report"):
            self.last_prepare_reason = "unsupported_kind"
            self.last_prepare_error = f"Unsupported private execution kind: {kind!r}."
            return False
        if not self.image:
            self.last_prepare_reason = "image_unconfigured"
            self.last_prepare_error = (
                "Private report execution is unavailable because TRELLUM_PRIVATE_ANALYSIS_IMAGE is not configured."
            )
            return False
        # Web admission may run without Docker socket access; verify image/daemon
        # when a Docker client is reachable, otherwise check live runner heartbeats.
        if self._client is not None or Path("/var/run/docker.sock").exists() or os.environ.get("DOCKER_HOST"):
            ok, detail = self.preflight()
            if not ok:
                self.last_prepare_reason = "image_unavailable"
                self.last_prepare_error = (
                    f"Private report execution image {self.image!r} could not be resolved on Docker ({detail[:120]})."
                )
                return False
        else:
            from apps.assistant import private_runtime

            mismatch = private_runtime.runner_mismatch()
            if mismatch is not None:
                self.last_prepare_reason, self.last_prepare_error = mismatch
                return False
        return True

    def _stage_inputs(self, staging_dir: Path, request) -> tuple[Path, Path]:
        in_dir = staging_dir / "in"
        out_dir = staging_dir / "out"
        in_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(staging_dir, 0o755)
        os.chmod(out_dir, 0o777)
        created_dirs = [in_dir]
        for f in request.files:
            rel = PurePosixPath(f.path)
            dest = in_dir.joinpath(*rel.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            cur = dest.parent
            while cur != in_dir and cur not in created_dirs:
                created_dirs.append(cur)
                cur = cur.parent
            dest.write_bytes(f.data)
            os.chmod(dest, 0o444)
        for d in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
            os.chmod(d, 0o555)
        return in_dir, out_dir

    def _command_for(self, request) -> tuple[list[str], str]:
        if request.operation is Operation.PYTHON:
            return [PREVIEW_PYTHON, "-I", "-B", f"{INPUT_ROOT}/analysis.py"], OUTPUT_ROOT
        directory = (
            request.report_directory
            if request.operation is Operation.TRELLUM_BUILD_LAYOUT_V1
            else "reports/report"
        )
        return (
            [
                PREVIEW_PYTHON,
                "-I",
                "-B",
                "-m",
                "trellum.preview.build",
                f"{INPUT_ROOT}/{directory}",
                "--output",
                f"{OUTPUT_ROOT}/result.json",
            ],
            INPUT_ROOT,
        )

    def _destroy_and_confirm(self, container_id: str, *, execution=None, attempt=None) -> None:
        import docker.errors

        client = self._docker()
        try:
            container = client.containers.get(container_id)
            labels = container.labels
            # A persisted reservation can recover its exact pre-upgrade guest.
            # Unscoped containers without that proof remain untouched.
            legacy = execution is not None and attempt is not None and labels.get(PRIVATE_SANDBOX_LABEL) == "1"
            require(labels.get(PRIVATE_SANDBOX_LABEL) == self._installation_label or legacy, Code.UNCONFIRMED)
            if execution is not None:
                require(labels.get(PRIVATE_EXECUTION_LABEL) == str(execution), Code.UNCONFIRMED)
            if attempt is not None:
                require(labels.get(PRIVATE_ATTEMPT_LABEL) == str(attempt), Code.UNCONFIRMED)
            container.remove(force=True)
        except docker.errors.NotFound:
            pass
        # Independently verify absence after removal.
        try:
            client.containers.get(container_id)
        except docker.errors.NotFound:
            return
        raise AnalysisError(Code.UNCONFIRMED)

    _guard = AnalysisController._guard

    def _sweep_execution(self, exec_id, attempt) -> None:
        target = str(exec_id)
        for c in self._docker().containers.list(
            all=True, filters={"label": f"{PRIVATE_EXECUTION_LABEL}={target}"}
        ):
            labels = getattr(c, "labels", None) or {}
            if labels.get(PRIVATE_EXECUTION_LABEL) != target:
                continue
            self._destroy_and_confirm(c.id, execution=exec_id, attempt=attempt)

    def run_once(self, run, **context):
        _outside_transaction()
        owner = uuid.uuid4()
        claimed = runs.claim_run(run, **context)
        if claimed is None:
            return None
        lease_token = claimed.lease_token

        staging_dir = Path(settings.DATA_DIR) / STAGING_ROOT_NAME / str(claimed.pk) / str(lease_token)
        container_id = None
        try:
            image_id, pinned_image = self._resolve_image()
            profile = self._build_profile(pinned_image)
            config = SimpleNamespace(profile=profile)
            identity = Identity(claimed.pk, lease_token, 1)
            fresh, current, user, conversation = runs._authorized(claimed, **context)
            revision = runs._input(fresh, current, user, conversation)
            _, request, pins = _revision_request(fresh, revision, identity, config, (), context)
            now = timezone.now()
            deadline = now + timedelta(seconds=self.timeout_s)
            conformance_sha = digest({"backend": "docker", "deployment": self.deployment_id, "profile": profile.sha256})
            execution_contract = (
                request.operation.value if request.operation is Operation.TRELLUM_BUILD_LAYOUT_V1 else ""
            )
            writer = ReceiptWriter(
                claimed.pk, lease_token, owner, claimed.input_hash,
                context=context, provenance=pins,
            )
            receipt = Receipt(
                identity=identity,
                request_sha256=request.sha256,
                input_revision=request.input_revision,
                content_hash=request.content_hash,
                backend="docker",
                deployment_id=self.deployment_id,
                profile_sha256=profile.sha256,
                conformance_sha256=conformance_sha,
                deadline=deadline,
                issued_at=now,
                phase=Phase.PREPARED,
                execution_contract=execution_contract,
            )
            writer.save(receipt)

            in_dir, out_dir = self._stage_inputs(staging_dir, request)
            cmd, working_dir = self._command_for(request)
            mounts = [
                self._mount_for(INPUT_ROOT, in_dir, read_only=True),
                self._mount_for(OUTPUT_ROOT, out_dir, read_only=False),
            ]
            if request.operation is Operation.PYTHON and (in_dir / "snapshots").is_dir():
                snap_mp = out_dir / "snapshots"
                snap_mp.mkdir(exist_ok=True)
                os.chmod(snap_mp, 0o555)
                mounts.append(self._mount_for(f"{OUTPUT_ROOT}/snapshots", in_dir / "snapshots", read_only=True))

            self._guard(claimed, pins, writer, deadline, context)
            container = self._docker().containers.create(
                image=image_id,
                entrypoint=[],
                command=cmd,
                working_dir=working_dir,
                environment={
                    "TRELLUM_INPUT_DIR": INPUT_ROOT,
                    "TRELLUM_SNAPSHOTS_DIR": f"{INPUT_ROOT}/snapshots",
                    "TRELLUM_OUTPUT_DIR": OUTPUT_ROOT,
                    "HOME": "/tmp",
                    "TMPDIR": "/tmp",
                    "MPLCONFIGDIR": "/tmp",
                    "OPENBLAS_NUM_THREADS": "1",
                    "OMP_NUM_THREADS": "1",
                    "LC_ALL": "C.UTF-8",
                },
                mounts=mounts,
                network_mode="none",
                read_only=True,
                tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                user="10001:10001",
                mem_limit=f"{self.memory_mb}m",
                nano_cpus=int(self.cpus * 1_000_000_000),
                pids_limit=self.pids_limit,
                labels={
                    PRIVATE_SANDBOX_LABEL: self._installation_label,
                    PRIVATE_EXECUTION_LABEL: str(claimed.pk),
                    PRIVATE_ATTEMPT_LABEL: str(lease_token),
                },
            )
            container_id = container.id[:64]
            receipt = replace(
                receipt,
                phase=Phase.CREATED,
                sandbox_id=container_id,
                mutations=("create",),
            )
            writer.save(receipt)

            self._guard(claimed, pins, writer, deadline, context)
            container.start()
            receipt = replace(
                receipt,
                phase=Phase.RUNNING,
                mutations=("create", "execute"),
            )
            writer.save(receipt)

            exit_code = None
            hard_deadline = time.monotonic() + self.timeout_s
            while True:
                container.reload()
                state_info = container.attrs.get("State") or {}
                if not state_info.get("Running", False):
                    exit_code = int(state_info.get("ExitCode", 1))
                    break
                if time.monotonic() >= hard_deadline:
                    break
                refreshed = AgentRun.objects.filter(pk=claimed.pk).values("cancel_requested").first()
                if not refreshed or refreshed["cancel_requested"]:
                    break
                self._guard(claimed, pins, writer, deadline, context)
                time.sleep(0.25)

            quarantine = None
            diagnostic = ""
            if exit_code == 0:
                result_path = out_dir / "result.json"
                try:
                    data = _read_regular_file(result_path, profile.limits.file_bytes)
                    artifact = Artifact(
                        "result.json",
                        "application/json",
                        hashlib.sha256(data).hexdigest(),
                        data,
                    )
                    quarantine = Quarantine(request.sha256, container_id, (artifact,))
                except (OSError, AnalysisError):
                    quarantine = None
            else:
                tail = ""
                logs_fn = getattr(container, "logs", None)
                if callable(logs_fn):
                    try:
                        raw_logs = logs_fn(stdout=True, stderr=True, tail=40)
                        if isinstance(raw_logs, (bytes, bytearray)):
                            tail = raw_logs.decode("utf-8", errors="replace")[-1500:].strip()
                    except Exception:
                        tail = ""
                diagnostic = _safe_diagnostic(tail)
                logger.warning(
                    "Private Docker analysis exited non-zero (execution=%s exit_code=%s)%s",
                    claimed.pk,
                    exit_code,
                    f":\n{tail}" if tail else "",
                    extra={"execution_id": str(claimed.pk), "exit_code": exit_code},
                )

            stop_at = timezone.now()
            receipt = replace(
                receipt,
                phase=Phase.STOP_REQUESTED,
                stop_requested_at=stop_at,
                exit_code=exit_code,
                diagnostic=diagnostic,
            )
            writer.save(receipt)

            self._destroy_and_confirm(container_id)
            observed_at = max(stop_at, timezone.now())
            receipt = replace(
                receipt,
                phase=Phase.TERMINATED,
                mutations=("create", "execute", "destroy"),
            )
            writer.save(receipt)
            container_id = None  # confirmed destroyed

            evidence = TerminationEvidence(
                identity=identity,
                request_sha256=request.sha256,
                sandbox_id=receipt.sandbox_id,
                profile_sha256=profile.sha256,
                report_sha256=digest({"container": receipt.sandbox_id, "removed": True, "at": observed_at.isoformat()}),
                observed_at=observed_at,
            )
            require(exact_termination(receipt, evidence), Code.UNCONFIRMED)

            candidate = CandidateOutput(quarantine, evidence, pins, request) if quarantine is not None else None
            completed = runs.finish_run(
                claimed,
                lease_token=lease_token,
                state=AgentRun.SUCCEEDED if candidate is not None else AgentRun.FAILED,
                verify_stopped=lambda execution: execution == evidence.identity.execution_id,
                candidate_output=candidate,
                **context,
            )
            return completed
        except Exception:
            logger.exception("Private Docker analysis attempt failed", extra={"execution_id": str(claimed.pk)})
            _mark_stop(claimed.pk, lease_token)
            try:
                if container_id is not None:
                    self._destroy_and_confirm(container_id)
                else:
                    self._sweep_execution(claimed.pk, lease_token)
                runs.reconcile_stopped(claimed.pk, verify_stopped=lambda execution: execution == claimed.pk)
            except Exception:
                pass
            return False
        finally:
            _remove_tree(staging_dir)

    def recover(self):
        _outside_transaction()
        runs.recover_expired()
        after = getattr(self, "_recovery_cursor", None)
        scanned = confirmed = 0
        for _ in range(4):
            rows = runs.pending_stops(after=after)
            if not rows and after is not None:
                after = None
                rows = runs.pending_stops()
            if not rows:
                after = None
                break
            scanned += len(rows)
            for item in rows:
                exec_id = item["id"]
                try:
                    row = Record.objects.filter(pk=exec_id).first()
                    saved = decode(row.receipt) if row is not None else None
                    if saved is not None and saved.sandbox_id:
                        self._destroy_and_confirm(saved.sandbox_id, execution=exec_id, attempt=item["lease_token"])
                    else:
                        self._sweep_execution(exec_id, item["lease_token"])
                    if runs.reconcile_stopped(exec_id, verify_stopped=lambda eid, target=exec_id: str(eid) == str(target)):
                        confirmed += 1
                except Exception:
                    pass
            after = rows[-1]["id"]
        self._recovery_cursor = after
        try:
            labeled = self._docker().containers.list(all=True, filters={"label": f"{PRIVATE_SANDBOX_LABEL}={self._installation_label}"})
            if labeled:
                from apps.assistant.run_models import AgentExecutionReservation
                by_exec = {}
                for c in labeled:
                    labels = getattr(c, "labels", None) or {}
                    if labels.get(PRIVATE_SANDBOX_LABEL) != self._installation_label:
                        continue
                    eid = labels.get(PRIVATE_EXECUTION_LABEL)
                    if eid:
                        by_exec.setdefault(str(eid), []).append(c)
                if by_exec:
                    valid_ids = []
                    for key in by_exec:
                        try:
                            valid_ids.append(uuid.UUID(key))
                        except ValueError:
                            pass
                    active = {
                        str(pk)
                        for pk in AgentExecutionReservation.objects.filter(pk__in=valid_ids).values_list("pk", flat=True)
                    }
                    for eid, orphans in by_exec.items():
                        if eid not in active:
                            for c in orphans:
                                self._destroy_and_confirm(c.id)
        except Exception:
            pass
        return {"scanned": scanned, "confirmed": confirmed}


class PrivateAnalysisThread:
    """Dedicated worker loop draining admitted private Chat execution runs."""

    def __init__(self, runtime: DockerAnalysisRuntime):
        self.runtime = runtime
        self.shutdown = threading.Event()
        self.thread = threading.Thread(target=self.run, name="assistant-private-analysis", daemon=True)

    def start(self):
        self.thread.start()

    def is_alive(self):
        return self.thread.is_alive()

    def stop(self):
        self.shutdown.set()
        self.thread.join(timeout=20)

    def run(self):
        from apps.assistant import private_runs

        try:
            while not self.shutdown.is_set():
                close_old_connections()
                try:
                    worked = private_runs.process_next(runtime=self.runtime) is not None
                except Exception:
                    logger.exception("Private analysis worker tick failed")
                    worked = False
                finally:
                    connections.close_all()
                if not worked:
                    self.shutdown.wait(0.5)
        finally:
            connections.close_all()


def worker_runtime(*, is_runner: bool):
    """Resolve private-analysis runtime and heartbeat mode for a worker process."""
    if not is_runner:
        return None, None
    from apps.assistant import private_runtime

    runtime = private_runtime.deployment_runtime()
    if runtime is None:
        return None, "off"
    ok, _ = runtime.preflight()
    return runtime, ("docker" if ok else "error")


def start_for_worker(*, is_runner: bool, runtime=None):
    if not is_runner:
        return None
    if runtime is None:
        from apps.assistant import private_runtime

        runtime = private_runtime.deployment_runtime()
    if runtime is None:
        return None
    thread = PrivateAnalysisThread(runtime)
    thread.start()
    return thread
