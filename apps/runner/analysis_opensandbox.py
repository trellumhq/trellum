"""Narrow OpenSandbox 1.2.1 adapter; no runtime/controller or activation evidence.

Each instance handles one fenced attempt. The caller durably saves every receipt
before dispatch and never resubmits a mutation after crash/disconnect. Restoring
a saved receipt permits reads/cleanup, never repeating a submitted write.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import importlib.metadata
import json
import logging
import re
import time
from urllib.parse import urlsplit

from .analysis_artifacts import INPUT_ROOT, OUTPUT_ROOT, Quarantine, QuarantineBuilder, validate_request
from .analysis_backend import (
    AnalysisError, AnalysisRequest, Code, ConformanceAuthority, LogCursor,
    Operation, Phase, Profile, Receipt, Status, TerminationAuthority,
    TerminationEvidence, digest, identifier, is_hash, require, timestamp,
)

SDK_VERSION = "1.2.1"
_CALL_DEADLINE = ContextVar("trellum_analysis_call_deadline", default=None)
_SDK_ACTIVE = ContextVar("trellum_analysis_sdk_active", default=False)


class _QuietSDK(logging.Filter):
    def filter(self, record):
        # Upstream can log error bodies, SSE text and validation exceptions.
        # Suppress only this adapter's context, including HTTP URL diagnostics.
        return not _SDK_ACTIVE.get()


_QUIET = _QuietSDK()


def _install_log_filters():
    names = ["opensandbox.sandbox", "opensandbox.manager", "opensandbox.services.isolated",
             "opensandbox.internal.lifecycle_metrics", "httpx", "httpcore.connection",
             "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks"]
    names += ["opensandbox.adapters." + n + "_adapter" for n in
              ("command", "filesystem", "sandboxes", "health", "metrics", "egress", "diagnostics",
               "isolated", "isolated_filesystem", "network_policy")]
    names += ["opensandbox.adapters.converter." + n for n in
              ("command_execution", "exception_converter", "response_handler")]
    for name in names:
        logger = logging.getLogger(name)
        if _QUIET not in logger.filters:
            logger.addFilter(_QUIET)


@dataclass(frozen=True)
class BackendConfig:
    profile: Profile
    endpoint: str = field(repr=False)
    api_key: str = field(repr=False)

    def __post_init__(self):
        require(type(self.profile) is Profile)
        require(type(self.endpoint) is str and 0 < len(self.endpoint) <= 2048)
        try:
            url = urlsplit(self.endpoint)
        except ValueError:
            raise AnalysisError(Code.INVALID) from None
        require(self.endpoint.isascii() and not any(c.isspace() for c in self.endpoint))
        require(url.scheme == "https" and url.hostname is not None and url.username is None
                and url.password is None and url.path in {"", "/"} and not url.query and not url.fragment)
        require(self.profile.endpoint_sha256 == digest(self.endpoint.rstrip("/")))
        require(type(self.api_key) is str and 0 < len(self.api_key) <= 4096
                and self.api_key.isascii() and not any(c.isspace() or ord(c) < 33 for c in self.api_key))
        try:
            require(url.port is None or 0 < url.port <= 65535)
        except ValueError:
            raise AnalysisError(Code.INVALID) from None


def _guarded_transport(config: BackendConfig, inner, sandbox_id: str | None = None, record_delete=None):
    """Cap wire bytes before SDK buffering; pin every credentialed destination.

    Deliberately supports only the upstream server-proxy route. Arbitrary returned
    hosts, routing headers, redirects and compressed bodies are rejected. Effective
    proxy auth stripping/guest network isolation still require conformance proof.
    """
    import httpx
    endpoint = httpx.URL(config.endpoint)
    limits = config.profile.limits

    class CappedStream(httpx.AsyncByteStream):
        def __init__(self, stream, cap):
            self.stream, self.cap = stream, cap

        async def __aiter__(self):
            count = 0
            try:
                async with asyncio.timeout_at(_CALL_DEADLINE.get()):
                    async for chunk in self.stream:
                        count += len(chunk)
                        require(count <= self.cap, Code.LIMIT)
                        yield chunk
            finally:
                await self.stream.aclose()

        async def aclose(self):
            await self.stream.aclose()

    class GuardedTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self.sandbox_id = sandbox_id
            self.deletion_sent = False

        async def handle_async_request(self, request):
            url = request.url
            require((url.scheme, url.host, url.port) == (endpoint.scheme, endpoint.host, endpoint.port)
                    and not url.userinfo and not url.fragment, Code.UNCONFIRMED)
            path = url.path
            require(b"%" not in url.raw_path.split(b"?")[0] and "//" not in path, Code.UNCONFIRMED)
            # All destinations are operator-configured; SDK-returned endpoints
            # must also use the exact sandbox proxy prefix verified below.
            management = re.fullmatch(r"/v1/sandboxes(?:/([A-Za-z0-9_.-]{1,128})(?:/endpoints/(44772|18080))?)?", path)
            prefix = f"/v1/sandboxes/{self.sandbox_id}/proxy/44772"
            proxy = path.startswith(prefix + "/") and path[len(prefix):] in {"/ping", "/command", "/files/info", "/files/upload", "/files/download"}
            proxy = proxy or bool(re.fullmatch(re.escape(prefix) + r"/command/(?:status/[A-Za-z0-9_.-]{1,128}|[A-Za-z0-9_.-]{1,128}/logs)", path))
            require(management is not None or proxy, Code.UNCONFIRMED)
            if management and management.group(1):
                require(self.sandbox_id == management.group(1), Code.UNCONFIRMED)
            # Never allow backend-returned headers to replace trusted credentials.
            request.headers["OPEN-SANDBOX-API-KEY"] = config.api_key
            request.headers["Accept-Encoding"] = "identity"
            request.headers.pop("OPEN-SANDBOX-CLIENT-IP", None)
            call_deadline = _CALL_DEADLINE.get()
            require(call_deadline is not None and time.monotonic() < call_deadline, Code.STALE)
            async with asyncio.timeout_at(call_deadline):
                if management and management.group(1) and request.method == "DELETE":
                    require(not self.deletion_sent, Code.CONFLICT)
                    self.deletion_sent = True
                    if record_delete is not None:
                        await record_delete(self.sandbox_id)
                response = await inner.handle_async_request(request)
            try:
                require(sum(len(k) + len(v) for k, v in response.headers.raw) <= 16384, Code.LIMIT)
                require(200 <= response.status_code < 300, Code.UNCONFIRMED)
                require(response.headers.get("content-encoding", "identity").lower() == "identity", Code.LIMIT)
                cap = limits.file_bytes if path.endswith("/files/download") else limits.response_bytes
                if path.endswith("/logs"):
                    cap = limits.log_bytes
                length = response.headers.get("content-length")
                require(length is None or (length.isdecimal() and int(length) <= cap), Code.LIMIT)
                response.stream = CappedStream(response.stream, cap)
                if management and ((path == "/v1/sandboxes" and request.method == "POST") or management.group(2)):
                    # Endpoint JSON must be checked before the SDK attaches auth
                    # and instantiates its data-plane clients.
                    body = b"".join([chunk async for chunk in response.stream])
                    parsed = json.loads(body)
                    if request.method == "POST":
                        self.sandbox_id = identifier(parsed["id"])
                    else:
                        expected = f"{endpoint.netloc.decode()}/v1/sandboxes/{self.sandbox_id}/proxy/{management.group(2)}"
                        require(parsed.get("endpoint") == expected and not parsed.get("headers"), Code.UNCONFIRMED)
                    response.stream = httpx.ByteStream(body)
                return response
            except BaseException:
                await response.aclose()
                raise

        async def aclose(self):
            await inner.aclose()

    return GuardedTransport()


class _SDK:
    """Lazy optional dependency and actual published SDK API mapping."""

    def __init__(self, config: BackendConfig, *, transport=None, sandbox_id=None, record_delete=None):
        try:
            require(importlib.metadata.version("opensandbox") == SDK_VERSION, Code.UNAVAILABLE)
            import httpx
            from opensandbox.config import ConnectionConfig
            from opensandbox.sandbox import Sandbox
            from opensandbox.manager import SandboxManager
            from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts
            from opensandbox.models.filesystem import WriteEntry
            from opensandbox.models.sandboxes import SandboxFilter
            from opensandbox.transport import RetryPolicy
        except (ImportError, importlib.metadata.PackageNotFoundError):
            raise AnalysisError(Code.UNAVAILABLE) from None
        _install_log_filters()
        url = urlsplit(config.endpoint)
        self.transport = _guarded_transport(config, transport or httpx.AsyncHTTPTransport(retries=0, trust_env=False), sandbox_id, record_delete)
        token = _SDK_ACTIVE.set(True)
        try:
            self.connection = ConnectionConfig(
                domain=url.netloc, protocol="https", api_key=config.api_key,
                request_timeout=timedelta(seconds=config.profile.limits.call_seconds),
                transport=self.transport, retry_policy=RetryPolicy.disabled(),
                use_server_proxy=True, follow_redirects=False, disable_metrics=True,
                enable_tracing=False, endpoint_cache_disabled=True, debug=False,
            )
            self.connection.headers.clear()  # SDK auto-detects a client-IP header.
        finally:
            _SDK_ACTIVE.reset(token)
        self.Sandbox, self.Manager = Sandbox, SandboxManager
        self.Handlers, self.Opts = ExecutionHandlers, RunCommandOpts
        self.WriteEntry, self.Filter = WriteEntry, SandboxFilter
        self.sandbox = None
        self.manager = None

    async def create(self, profile, receipt, remaining):
        self.sandbox = await self.Sandbox.create(
            profile.image, timeout=timedelta(seconds=remaining),
            ready_timeout=timedelta(seconds=profile.limits.call_seconds),
            connection_config=self.connection, metadata=receipt.metadata,
            resource={"cpu": str(profile.cpu), "memory": f"{profile.memory_mib}Mi", "disk": f"{profile.disk_mib}Mi"},
            # Fixed upstream idle entrypoint. Nothing from source is shell text.
            entrypoint=["tail", "-f", "/dev/null"],
        )
        return identifier(self.sandbox.id)

    async def connect(self, receipt, image):
        if self.sandbox is None:
            manager = await self.get_manager()
            info = await manager.get_sandbox_info(receipt.sandbox_id)
            require(info.id == receipt.sandbox_id and info.metadata == receipt.metadata
                    and info.image is not None and info.image.image == image, Code.STALE)
            self.sandbox = await self.Sandbox.connect(
                receipt.sandbox_id, connection_config=self.connection,
                connect_timeout=self.connection.request_timeout,
            )
        require(self.sandbox.id == receipt.sandbox_id, Code.STALE)

    async def get_manager(self):
        if self.manager is None:
            self.manager = await self.Manager.create(connection_config=self.connection)
        return self.manager

    async def upload(self, request):
        await self.sandbox.files.write_files([
            self.WriteEntry(path=INPUT_ROOT + "/" + f.path, data=f.data, mode=444, owner="root", group="root")
            for f in request.files
        ])

    async def execute(self, request, profile, remaining):
        # The image must provide these fixed interpreter/package paths. Python
        # source is a file; report builds use the ordinary Trellum build module.
        validate_request(request, profile.limits)
        directory = (request.report_directory if request.operation is Operation.TRELLUM_BUILD_LAYOUT_V1
                     else "reports/report")
        argv = (["/opt/trellum/bin/python", "-I", INPUT_ROOT + "/analysis.py"] if request.operation is Operation.PYTHON
                else ["/opt/trellum/bin/python", "-I", "-m", "trellum.preview.build", INPUT_ROOT + "/" + directory, "--output", OUTPUT_ROOT + "/result.json"])
        execution = await self.sandbox.commands.run(
            argv, opts=self.Opts(background=True, working_directory=OUTPUT_ROOT,
                                 timeout=timedelta(seconds=remaining), uid=profile.guest_uid, gid=profile.guest_gid),
            handlers=self.Handlers(skip_accumulation=True),
        )
        require(execution.id is not None, Code.UNCONFIRMED)
        return identifier(execution.id)

    async def close(self):
        # This only closes clients. Remote destruction is always explicit.
        try:
            if self.sandbox is not None:
                await self.sandbox.close()
            if self.manager is not None:
                await self.manager.close()
        finally:
            await self.transport.aclose()


class OpenSandboxCleanup:
    """Cleanup only, with no executable request or source bytes.

    Trusted config must describe the original exact deployment/profile, even
    when execution conformance or user permissions have since been revoked.
    This surface can discover, destroy once and verify; it cannot launch work.
    """

    def __init__(self, saved: Receipt, config: BackendConfig, *,
                 persist: Callable[[Receipt], Awaitable[None]],
                 termination: TerminationAuthority | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 _transport=None):
        require(type(saved) is Receipt and type(config) is BackendConfig, Code.STALE)
        require(saved.profile_sha256 == config.profile.sha256
                and saved.deployment_id == config.profile.deployment_id, Code.STALE)
        self.config, self._receipt = config, saved
        self._persist, self._termination = persist, termination
        self._clock, self._transport = clock, _transport
        self._sdk = None
        self._lock = asyncio.Lock()
        self._termination_evidence = None
        self._closed = False

    @property
    def receipt(self) -> Receipt | None:
        return self._receipt

    @property
    def termination_evidence(self) -> TerminationEvidence | None:
        return self._termination_evidence

    async def _save(self, **changes):
        self._receipt = replace(self._receipt, **changes)
        try:
            await self._persist(self._receipt)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise AnalysisError(Code.UNCONFIRMED) from None

    async def _call(self, factory, *, cleanup=False):
        require(not self._closed, Code.STALE)
        p = self.config.profile
        seconds = p.limits.call_seconds if cleanup else min(self._remaining(), p.limits.call_seconds)
        token = _SDK_ACTIVE.set(True)
        deadline_token = _CALL_DEADLINE.set(time.monotonic() + seconds)
        try:
            async with asyncio.timeout(seconds):
                return await factory()
        except asyncio.CancelledError:
            raise
        except Exception:
            raise AnalysisError(Code.UNCONFIRMED) from None
        finally:
            _CALL_DEADLINE.reset(deadline_token)
            _SDK_ACTIVE.reset(token)

    def _client(self):
        if self._sdk is None:
            self._sdk = _SDK(self.config, transport=self._transport,
                             sandbox_id=self._receipt.sandbox_id if self._receipt else None,
                             record_delete=self._record_sdk_delete)
        return self._sdk

    async def _record_sdk_delete(self, sandbox_id):
        # Sandbox.create performs its own cleanup if readiness fails. Record
        # that submission too, so later recovery cannot repeat an unknown stop.
        if "destroy" not in self._receipt.mutations:
            await self._save(sandbox_id=sandbox_id, stop_requested_at=self._clock(),
                             mutations=self._receipt.mutations + ("destroy",), phase=Phase.STOP_REQUESTED)

    async def _begin(self, name, phase, allowed, *, cleanup=False):
        require(self._receipt is not None and self._receipt.phase in allowed
                and name not in self._receipt.mutations, Code.CONFLICT)
        if not cleanup:
            self._evidence()
            self._remaining()
        # Save submission *before* dispatch, including cancellation/destroy.
        changes = {"stop_requested_at": self._clock()} if name == "destroy" else {}
        await self._save(phase=phase, mutations=self._receipt.mutations + (name,), **changes)

    async def _mutation(self, name, phase, allowed, operation, final, *, cleanup=False):
        await self._begin(name, phase, allowed, cleanup=cleanup)
        try:
            result = await self._call(operation, cleanup=cleanup)
            await self._save(phase=final, **(result or {}))
            return self._receipt
        except BaseException:
            # Cancellation is propagated, but the factual outcome stays unknown.
            # No automatic replay or reservation release is authorized.
            self._receipt = replace(self._receipt, phase=Phase.UNCONFIRMED)
            try:
                await self._save()
            except (Exception, asyncio.CancelledError):
                pass
            raise

    async def destroy(self) -> Receipt:
        """Explicit deletion, including recovery after client disconnect.

        A restored attempt can destroy by saved sandbox ID without reconnecting
        to an unresponsive guest. Unknown destroy is never retried automatically.
        """
        async with self._lock:
            require(self._receipt is not None and self._receipt.sandbox_id is not None, Code.UNCONFIRMED)
            require('destroy' not in self._receipt.mutations
                    and self._receipt.phase is not Phase.TERMINATED, Code.CONFLICT)
            sdk = self._client()
            manager = None
            if sdk.sandbox is None:
                # A failed read has no mutation outcome to reconcile. Verify
                # identity before reserving the one-shot DELETE; the persisted
                # version fence still runs immediately before its dispatch.
                async def verify_identity():
                    manager = await sdk.get_manager()
                    info = await manager.get_sandbox_info(self._receipt.sandbox_id)
                    require(info.id == self._receipt.sandbox_id
                            and info.metadata == self._receipt.metadata
                            and info.image is not None
                            and info.image.image == self.config.profile.image, Code.STALE)
                    return manager
                manager = await self._call(verify_identity, cleanup=True)
            async def operation():
                if sdk.sandbox is not None:
                    await sdk.sandbox.destroy()
                else:
                    await manager.kill_sandbox(self._receipt.sandbox_id)
            return await self._mutation("destroy", Phase.STOP_REQUESTED,
                                        set(Phase) - {Phase.TERMINATED}, operation,
                                        Phase.DESTROY_ACCEPTED, cleanup=True)

    async def confirm_termination(self, *, require_destroy=True) -> TerminationEvidence:
        """Accept independent exact proof, including externally stopped sandboxes.

        Output completion requires our destroy intent by default. Cleanup may
        observe a stop without one; a failed lookup is never itself evidence.
        """
        async with self._lock:
            require(self._receipt is not None and self._receipt.sandbox_id is not None
                    and (not require_destroy or "destroy" in self._receipt.mutations)
                    and self._termination is not None, Code.UNCONFIRMED)
            async def operation():
                return await self._termination.observe(self._receipt)
            evidence = await self._call(operation, cleanup=True)
            require(type(evidence) is TerminationEvidence, Code.UNCONFIRMED)
            require(evidence.identity == self._receipt.identity and evidence.request_sha256 == self._receipt.request_sha256
                    and evidence.sandbox_id == self._receipt.sandbox_id
                    and evidence.profile_sha256 == self._receipt.profile_sha256
                    and is_hash(evidence.report_sha256), Code.UNCONFIRMED)
            timestamp(evidence.observed_at)
            observed_after = self._receipt.stop_requested_at or self._receipt.issued_at
            require((not require_destroy or self._receipt.stop_requested_at is not None)
                    and observed_after <= evidence.observed_at <= self._clock(), Code.UNCONFIRMED)
            await self._save(phase=Phase.TERMINATED)
            self._termination_evidence = evidence
            return evidence

    async def reconcile(self) -> Receipt:
        """Exact metadata discovery only; never infers nonexistence/termination.

        No command lookup by caller name and no execution replay. Duplicate,
        truncated, inconsistent or absent matches remain unconfirmed.
        """
        async with self._lock:
            require(self._receipt is not None, Code.CONFLICT)
            async def operation():
                sdk = self._client()
                manager = await sdk.get_manager()
                found = []
                complete = False
                totals = None
                for page in range(1, self.config.profile.limits.recovery_pages + 1):
                    response = await manager.list_sandbox_infos(sdk.Filter(metadata=self._receipt.metadata, page=page, page_size=25))
                    require(len(response.sandbox_infos) <= 25 and response.pagination.page == page, Code.UNCONFIRMED)
                    pagination = response.pagination
                    require(pagination.page_size == 25 and 0 <= pagination.total_items <= 100
                            and 1 <= pagination.total_pages <= self.config.profile.limits.recovery_pages, Code.UNCONFIRMED)
                    current_totals = (pagination.total_items, pagination.total_pages)
                    require(totals is None or totals == current_totals, Code.UNCONFIRMED)
                    totals = current_totals
                    require(pagination.has_next_page == (page < pagination.total_pages), Code.UNCONFIRMED)
                    for info in response.sandbox_infos:
                        require(info.metadata == self._receipt.metadata and info.image is not None
                                and info.image.image == self.config.profile.image, Code.UNCONFIRMED)
                        found.append(identifier(info.id))
                        require(len(found) <= 1, Code.UNCONFIRMED)
                    if not response.pagination.has_next_page:
                        complete = True
                        break
                require(complete and len(found) == 1 and totals[0] == len(found), Code.UNCONFIRMED)
                require(self._receipt.sandbox_id is None or self._receipt.sandbox_id == found[0], Code.STALE)
                sdk.transport.sandbox_id = found[0]
                return found[0]
            sid = await self._call(operation, cleanup=True)
            await self._save(sandbox_id=sid, phase=Phase.UNCONFIRMED)
            return self._receipt

    async def close(self):
        """Release local clients only; never claim remote termination."""
        async with self._lock:
            if self._sdk is not None and not self._closed:
                await self._call(self._sdk.close, cleanup=True)
            self._closed = True


class OpenSandboxAttempt(OpenSandboxCleanup):
    """One disposable attempt, with persisted mutation intents and no write retry.

    `persist` MUST compare the current durable lease/fence before saving. It must
    atomically reject stale owners; it is called before each remote mutation.
    Restore only the saved receipt: never manufacture a PREPARED retry receipt.
    Neither this object nor SDK metadata provides distributed admission/locking.
    """

    def __init__(self, request: AnalysisRequest, config: BackendConfig | None, *,
                 persist: Callable[[Receipt], Awaitable[None]],
                 conformance: ConformanceAuthority | None = None,
                 termination: TerminationAuthority | None = None,
                 deadline: datetime, saved: Receipt | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 _transport=None):
        self.request, self.config = request, config
        self._persist, self._conformance, self._termination = persist, conformance, termination
        self._clock, self._transport = clock, _transport
        self._sdk = None
        self._lock = asyncio.Lock()
        self._quarantine: Quarantine | None = None
        self._exit_code: int | None = saved.exit_code if saved else None
        self._termination_evidence: TerminationEvidence | None = None
        self._cursor = saved.log_cursor if saved else LogCursor()
        self._closed = False
        timestamp(deadline)
        self._deadline = deadline
        self._hard_deadline = time.monotonic() + max(0, (deadline - clock()).total_seconds())
        self._receipt = saved
        if saved is not None:
            require(saved.identity == request.identity and saved.request_sha256 == request.sha256
                    and saved.input_revision == request.input_revision and saved.content_hash == request.content_hash
                    and saved.deadline == deadline and saved.backend == "opensandbox"
                    and saved.execution_contract == (request.operation.value if request.operation is
                        Operation.TRELLUM_BUILD_LAYOUT_V1 else ""), Code.STALE)
            require(config is not None and saved.profile_sha256 == config.profile.sha256
                    and saved.deployment_id == config.profile.deployment_id, Code.STALE)
            if saved.sandbox_id is not None:
                identifier(saved.sandbox_id)
            if saved.command_id is not None:
                identifier(saved.command_id)


    @property
    def quarantine(self) -> Quarantine | None:
        return self._quarantine


    def _remaining(self):
        now = self._clock()
        timestamp(now)
        remaining = min((self._deadline - now).total_seconds(), self._hard_deadline - time.monotonic())
        require(remaining > 0, Code.STALE)
        return remaining

    def _evidence(self):
        try:
            return self._validated_evidence()
        except AnalysisError:
            raise
        except Exception:
            raise AnalysisError(Code.UNAVAILABLE) from None

    def _validated_evidence(self):
        require(self.config is not None and self._conformance is not None, Code.UNAVAILABLE)
        p = self.config.profile
        # This adapter supports explicit runsc only. A VM profile needs its own
        # separately reviewed integration rather than accepting an arbitrary name.
        require(p.runtime == "runsc" and p.network == "isolated-worker-deny-all", Code.UNAVAILABLE)
        from trellum import __version__
        require(p.trellum_version == __version__ and self.request.image == p.image
                and self.request.profile_id == p.profile_id, Code.UNAVAILABLE)
        validate_request(self.request, p.limits)
        evidence = self._conformance.resolve(p)
        require(evidence is not None, Code.UNAVAILABLE)
        evidence.validate(p, self._clock())
        if self._receipt:
            require(evidence.report_sha256 == self._receipt.conformance_sha256, Code.STALE)
        return evidence

    async def availability(self) -> Code | None:
        try:
            self._evidence()
            self._client()
            return None
        except Exception:
            return Code.UNAVAILABLE





    async def prepare(self) -> Receipt:
        async with self._lock:
            require(self._receipt is None, Code.CONFLICT)
            evidence = self._evidence()
            require(0 < self._remaining() <= self.config.profile.limits.total_seconds, Code.INVALID)
            self._client()  # Missing SDK is unavailable before any remote work.
            p = self.config.profile
            self._receipt = Receipt(self.request.identity, self.request.sha256, self.request.input_revision,
                                    self.request.content_hash, "opensandbox", p.deployment_id, p.sha256,
                                    evidence.report_sha256, self._deadline, self._clock(),
                                    execution_contract=(self.request.operation.value if self.request.operation is
                                        Operation.TRELLUM_BUILD_LAYOUT_V1 else ""))
            await self._save()
            return self._receipt



    async def create(self) -> Receipt:
        async with self._lock:
            async def operation():
                sid = await self._client().create(self.config.profile, self._receipt, self._remaining())
                return {"sandbox_id": sid}
            return await self._mutation("create", Phase.CREATING, {Phase.PREPARED}, operation, Phase.CREATED)

    async def _connect(self):
        require(self._receipt is not None and self._receipt.sandbox_id is not None, Code.UNCONFIRMED)
        await self._client().connect(self._receipt, self.request.image)

    async def upload(self) -> Receipt:
        async with self._lock:
            async def operation():
                await self._connect()
                await self._sdk.upload(self.request)
            return await self._mutation("upload", Phase.UPLOADING, {Phase.CREATED}, operation, Phase.UPLOADED)

    async def execute(self) -> Receipt:
        async with self._lock:
            async def operation():
                await self._connect()
                command = await self._sdk.execute(self.request, self.config.profile, self._remaining())
                return {"command_id": command}
            return await self._mutation("execute", Phase.EXECUTING, {Phase.UPLOADED}, operation, Phase.RUNNING)

    async def poll(self, cursor: LogCursor | None = None) -> Status:
        async with self._lock:
            require(self._receipt is not None and self._receipt.command_id is not None
                    and self._receipt.phase in {Phase.RUNNING, Phase.COMMAND_COMPLETE}, Code.CONFLICT)
            self._evidence()
            require(cursor is None or cursor == self._cursor, Code.STALE)
            async def read_status():
                await self._connect()
                status = await self._sdk.sandbox.commands.get_command_status(self._receipt.command_id)
                require(status.id == self._receipt.command_id and type(status.running) is bool, Code.UNCONFIRMED)
                if status.exit_code is not None:
                    require(type(status.exit_code) is int and -2**31 <= status.exit_code < 2**31, Code.UNCONFIRMED)
                return status
            async def read_logs():
                logs = await self._sdk.sandbox.commands.get_background_command_logs(self._receipt.command_id, cursor=self._cursor.offset)
                log = logs.content.encode("utf-8")
                require(len(log) + self._cursor.received_bytes <= self.config.profile.limits.log_bytes, Code.LIMIT)
                require(logs.cursor is not None and logs.cursor >= self._cursor.offset
                        and (not log or logs.cursor > self._cursor.offset), Code.UNCONFIRMED)
                return log, LogCursor(logs.cursor, self._cursor.received_bytes + len(log))
            try:
                status = await self._call(read_status)
                log = b""
                if not self._cursor.incomplete:
                    if self._cursor.received_bytes < self.config.profile.limits.log_bytes:
                        try:
                            log, self._cursor = await self._call(read_logs)
                        except AnalysisError:
                            # Diagnostic output cannot veto independently read
                            # command completion. Stop capture durably rather
                            # than repeatedly fetching the same rejected page.
                            self._cursor = replace(self._cursor, incomplete=True)
                    else:
                        self._cursor = replace(self._cursor, incomplete=True)
                if not status.running:
                    self._exit_code = status.exit_code
                    await self._save(phase=Phase.COMMAND_COMPLETE, log_cursor=self._cursor, exit_code=status.exit_code)
                else:
                    await self._save(log_cursor=self._cursor)
                return Status(self._receipt, status.running, status.exit_code, self._cursor, log)
            except AnalysisError:
                return Status(self._receipt, cursor=self._cursor, code=Code.UNCONFIRMED)

    async def collect(self) -> Quarantine:
        async with self._lock:
            require(self._receipt is not None and self._receipt.phase is Phase.COMMAND_COMPLETE
                    and self._exit_code == 0 and self._quarantine is None, Code.CONFLICT)
            self._evidence()
            async def operation():
                await self._connect()
                builder = QuarantineBuilder(self._receipt, self.request.outputs, self.config.profile.limits)
                for spec in self.request.outputs:
                    path = OUTPUT_ROOT + "/" + spec.path
                    infos = await self._sdk.sandbox.files.get_file_info([path])
                    require(set(infos) == {path}, Code.INVALID)
                    info = infos[path]
                    # Advisory remote metadata; bytes never create host links.
                    require(info.path == path and info.entry_type == "file" and 0 <= info.size <= self.config.profile.limits.file_bytes, Code.INVALID)
                    response = await self._sdk.sandbox.files.read_bytes_stream_detailed(path, chunk_size=16384)
                    async with response.body as stream:
                        require(response.status_code == 200 and not response.is_partial, Code.INVALID)
                        await builder.add(spec, stream)
                return builder.finish()
            self._quarantine = await self._call(operation)
            return self._quarantine

    async def cancel(self) -> Receipt:
        """Interrupt once; this is never evidence that descendants stopped."""
        async with self._lock:
            require(self._receipt is not None and self._receipt.command_id is not None, Code.UNCONFIRMED)
            async def operation():
                await self._connect()
                await self._sdk.sandbox.commands.interrupt(self._receipt.command_id)
            return await self._mutation("interrupt", Phase.STOP_REQUESTED,
                                        {Phase.RUNNING, Phase.UNCONFIRMED}, operation,
                                        Phase.STOP_REQUESTED, cleanup=True)
