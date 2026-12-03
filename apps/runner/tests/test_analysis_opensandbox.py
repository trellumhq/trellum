"""Published SDK over fake HTTP only. These tests do not prove containment."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import json
from uuid import uuid4

import pytest
import httpx

pytest.importorskip("opensandbox", reason="optional published SDK not installed")

from apps.runner.analysis_backend import (
    AnalysisError, Code, LogCursor, Operation, Phase, TerminationEvidence,
)
from apps.runner.analysis_opensandbox import BackendConfig, OpenSandboxAttempt
from .test_analysis_backend import ENDPOINT, IMAGE, NOW, FixtureAuthority, evidence, profile, request


class Body(httpx.AsyncByteStream):
    def __init__(self, parts):
        self.parts = parts
        self.consumed = 0
        self.closed = False

    async def __aiter__(self):
        for part in self.parts:
            self.consumed += 1
            yield part

    async def aclose(self):
        self.closed = True


def response(value=None, *, status=200, raw=None, headers=None, stream=None):
    headers = headers or {}
    if raw is None and stream is None:
        raw = json.dumps(value).encode()
        headers = {"content-type": "application/json", **headers}
    return httpx.Response(status, headers=headers, stream=stream or Body([raw]))


class Wire:
    def __init__(self):
        self.calls = []
        self.overrides = {}
        self.metadata = {}
        self.output = b'{"result":42}'
        self.file_type = "file"
        self.running = False
        self.next_pages = False
        self.matches = 1
        self.body = None

    def info(self):
        return {"id": "sbx-1", "status": {"state": "Running"}, "createdAt": NOW.isoformat(),
                "entrypoint": ["tail", "-f", "/dev/null"], "image": {"uri": IMAGE}, "metadata": self.metadata}

    async def __call__(self, req):
        raw = await req.aread()
        key = (req.method, req.url.path)
        self.calls.append((key, dict(req.url.params), raw, dict(req.headers)))
        if key in self.overrides:
            item = self.overrides[key]
            if isinstance(item, BaseException):
                raise item
            return item(req) if callable(item) else item
        path = req.url.path
        if key == ("POST", "/v1/sandboxes"):
            self.metadata = json.loads(raw)["metadata"]
            return response(self.info(), status=202)
        if path.endswith("/endpoints/44772") or path.endswith("/endpoints/18080"):
            port = path.rsplit("/", 1)[-1]
            return response({"endpoint": f"sandbox.test/v1/sandboxes/sbx-1/proxy/{port}"})
        if key == ("GET", "/v1/sandboxes/sbx-1"):
            return response(self.info())
        if path.endswith("/ping"):
            return response(None)
        if path.endswith("/files/upload"):
            return response(None)
        if key == ("POST", "/v1/sandboxes/sbx-1/proxy/44772/command"):
            return response(raw=b'data: {"type":"init","text":"cmd-1","timestamp":1}\n\ndata: {"type":"execution_complete","timestamp":2}\n\n',
                            headers={"content-type": "text/event-stream"})
        if path.endswith("/command/status/cmd-1"):
            return response({"id": "cmd-1", "running": self.running, "exit_code": None if self.running else 0,
                             "error": "hostile error body", "content": "hostile source"})
        if path.endswith("/command/cmd-1/logs"):
            return response(raw=b"safe test log\n", headers={"EXECD-COMMANDS-TAIL-CURSOR": "14"})
        if path.endswith("/files/info"):
            guest = "/analysis/output/result.json"
            return response({guest: {"path": guest, "type": self.file_type, "size": len(self.output),
                                    "owner": "guest", "group": "guest", "mode": 644,
                                    "created_at": NOW.isoformat(), "modified_at": NOW.isoformat()}})
        if path.endswith("/files/download"):
            self.body = Body([self.output])
            return response(stream=self.body, headers={"content-type": "application/octet-stream"})
        if key == ("GET", "/v1/sandboxes"):
            page = int(req.url.params["page"])
            return response({"items": [self.info()] * self.matches,
                             "pagination": {"page": page, "pageSize": 25, "totalItems": self.matches,
                                            "totalPages": 1, "hasNextPage": self.next_pages}})
        if req.method == "DELETE":
            return response(None, status=204 if path == "/v1/sandboxes/sbx-1" else 200)
        pytest.fail(f"Unexpected SDK route: {key}")


def make_attempt(wire, *, p=None, r=None, saved=None, persist=None, termination=None):
    p = p or profile()
    r = r or request(p)
    records = []
    async def save(receipt):
        records.append(receipt)
        if persist:
            await persist(receipt)
    a = OpenSandboxAttempt(r, BackendConfig(p, ENDPOINT, "test-backend-secret"), persist=save,
                           conformance=FixtureAuthority(evidence(p)), termination=termination,
                           deadline=NOW + timedelta(minutes=2), saved=saved, clock=lambda: NOW,
                           _transport=httpx.MockTransport(wire))
    return a, records


async def start(a):
    await a.prepare()
    await a.create()
    await a.upload()
    await a.execute()


def test_actual_sdk_flow_fixed_arguments_scoped_bytes_explicit_destroy(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Analysis must not execute or dial on the worker host")
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("os.system", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setenv("DATABASE_URL", "host-db-credential")
    monkeypatch.setenv("OPEN_SANDBOX_API_KEY", "wrong-environment-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "host-provider-secret")
    wire = Wire()
    a, records = make_attempt(wire)
    async def run():
        await start(a)
        assert a.receipt.command_id == "cmd-1"
        status = await a.poll()
        assert status.receipt.phase is Phase.COMMAND_COMPLETE and status.exit_code == 0
        assert status.log == b"safe test log\n"
        assert "hostile" not in repr(status)
        q = await a.collect()
        assert q.artifacts[0].data == wire.output
        wire.output = b"changed after collection"
        assert q.artifacts[0].data == b'{"result":42}'
        await a.destroy()
        assert a.receipt.phase is Phase.DESTROY_ACCEPTED
        assert a.termination_evidence is None
        with pytest.raises(AnalysisError, match="analysis_unconfirmed"):
            await a.confirm_termination()
        await a.close()
    asyncio.run(run())
    create = next(c for c in wire.calls if c[0] == ("POST", "/v1/sandboxes"))
    payload = json.loads(create[2])
    assert payload["image"] == {"uri": IMAGE}
    assert payload.get("env", {}) == {} and not payload.get("volumes") and not payload.get("networkPolicy")
    assert not payload.get("extensions") and not payload.get("credentialProxy")
    command = json.loads(next(c[2] for c in wire.calls if c[0] == ("POST", "/v1/sandboxes/sbx-1/proxy/44772/command")))
    assert command["argv"] == ["/opt/trellum/bin/python", "-I", "/analysis/input/analysis.py"]
    assert "command" not in command and "envs" not in command
    assert command["uid"] == 10001 and command["background"] is True and command["timeout"] > 0
    upload = next(c[2] for c in wire.calls if c[0][1].endswith("/files/upload"))
    assert b"/analysis/input/analysis.py" in upload and a.request.files[0].data in upload
    assert b'"mode": 444' in upload and b'"owner": "root"' in upload
    all_bytes = b"".join(c[2] for c in wire.calls)
    for secret in (b"test-backend-secret", b"host-db-credential", b"host-provider-secret", b"wrong-environment-key"):
        assert secret not in all_bytes
    assert [r.phase for r in records][:3] == [Phase.PREPARED, Phase.CREATING, Phase.CREATED]
    assert sum(c[0] == ("DELETE", "/v1/sandboxes/sbx-1") for c in wire.calls) == 1
    assert wire.body.closed


@pytest.mark.parametrize("step,key", [
    ("create", ("POST", "/v1/sandboxes")),
    ("upload", ("POST", "/v1/sandboxes/sbx-1/proxy/44772/files/upload")),
    ("execute", ("POST", "/v1/sandboxes/sbx-1/proxy/44772/command")),
    ("destroy", ("DELETE", "/v1/sandboxes/sbx-1")),
])
def test_unknown_mutations_are_saved_unconfirmed_and_never_repeated(step, key):
    wire = Wire()
    wire.overrides[key] = httpx.ReadError("secret https://credential@host/source data")
    a, records = make_attempt(wire)
    async def run():
        await a.prepare()
        for method in ("create", "upload", "execute", "destroy"):
            if method == step:
                with pytest.raises(AnalysisError, match="analysis_unconfirmed") as error:
                    await getattr(a, method)()
                assert "secret" not in str(error.value)
                assert a.receipt.phase is Phase.UNCONFIRMED
                assert {"create": "create", "upload": "upload", "execute": "execute", "destroy": "destroy"}[step] in a.receipt.mutations
                with pytest.raises(AnalysisError):
                    await getattr(a, method)()
                break
            await getattr(a, method)()
        await a.close()
    asyncio.run(run())
    assert sum(c[0] == key for c in wire.calls) == 1
    assert records[-1].phase is Phase.UNCONFIRMED


def test_cancellation_is_saved_and_interrupt_is_not_termination():
    wire = Wire()
    wire.overrides[("POST", "/v1/sandboxes/sbx-1/proxy/44772/command")] = asyncio.CancelledError()
    a, _ = make_attempt(wire)
    async def run():
        await a.prepare(); await a.create(); await a.upload()
        with pytest.raises(asyncio.CancelledError):
            await a.execute()
        assert a.receipt.phase is Phase.UNCONFIRMED and "execute" in a.receipt.mutations
        await a.destroy()
        assert a.receipt.phase is Phase.DESTROY_ACCEPTED and a.termination_evidence is None
        await a.close()
    asyncio.run(run())
    wire = Wire()
    a, _ = make_attempt(wire)
    async def interrupt():
        await start(a)
        await a.cancel()
        assert a.receipt.phase is Phase.STOP_REQUESTED and a.termination_evidence is None
        with pytest.raises(AnalysisError):
            await a.cancel()
        await a.destroy(); await a.close()
    asyncio.run(interrupt())


def test_closed_client_does_not_destroy_and_recovery_can_destroy_without_guest_connect():
    wire = Wire()
    a, _ = make_attempt(wire)
    async def run():
        await start(a)
        saved = a.receipt
        await a.close()
        assert not any(c[0][0] == "DELETE" for c in wire.calls)
        b, _ = make_attempt(wire, r=a.request, saved=saved)
        await b.destroy(); await b.close()
    asyncio.run(run())
    assert sum(c[0] == ("DELETE", "/v1/sandboxes/sbx-1") for c in wire.calls) == 1
    assert sum(c[0][1].endswith("/ping") for c in wire.calls) == 1


@pytest.mark.parametrize("endpoint", ["169.254.169.254/credentials", "sandbox.test/v1/sandboxes/other/proxy/44772",
                                      "sandbox.test/v1/sandboxes/sbx-1/proxy/44772/../../secret",
                                      "evil.test/v1/sandboxes/sbx-1/proxy/44772"])
def test_remote_endpoint_cannot_receive_backend_auth(endpoint, caplog):
    wire = Wire()
    wire.overrides[("GET", "/v1/sandboxes/sbx-1/endpoints/44772")] = response({"endpoint": endpoint})
    a, _ = make_attempt(wire)
    async def run():
        await a.prepare()
        with pytest.raises(AnalysisError):
            await a.create()
        await a.close()
    asyncio.run(run())
    assert not any("/proxy/" in c[0][1] for c in wire.calls)
    assert endpoint not in caplog.text and "test-backend-secret" not in caplog.text


@pytest.mark.parametrize("kind", ["redirect", "compression", "oversize", "hostile_error", "malformed_sse"])
def test_hostile_transport_responses_are_bounded_and_never_logged(kind, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    wire = Wire()
    command_key = ("POST", "/v1/sandboxes/sbx-1/proxy/44772/command")
    secret = "sensitive-output-https://user:secret@backend/"
    body = Body([b"x" * 200000, b"y" * 200000, secret.encode()])
    if kind == "redirect":
        result = response(raw=secret.encode(), status=307, headers={"location": "https://evil.test"})
    elif kind == "compression":
        result = response(raw=secret.encode(), headers={"content-encoding": "gzip"})
    elif kind == "oversize":
        result = response(stream=body, headers={"content-type": "text/event-stream"})
    elif kind == "hostile_error":
        result = response(raw=secret.encode(), status=500)
    else:
        result = response(raw=("data: " + secret + "\n\n").encode(), headers={"content-type": "text/event-stream"})
    wire.overrides[command_key] = result
    a, _ = make_attempt(wire)
    async def run():
        await a.prepare(); await a.create(); await a.upload()
        with pytest.raises(AnalysisError):
            await a.execute()
        assert a.receipt.phase is Phase.UNCONFIRMED
        await a.destroy(); await a.close()
    asyncio.run(run())
    assert secret not in caplog.text and "test-backend-secret" not in caplog.text
    if kind == "oversize":
        assert body.consumed == 2 and body.closed


@pytest.mark.parametrize("file_type", ["symlink", "directory", "other"])
def test_remote_special_entries_never_downloaded(file_type):
    wire = Wire(); wire.file_type = file_type
    a, _ = make_attempt(wire)
    async def run():
        await start(a); await a.poll()
        with pytest.raises(AnalysisError):
            await a.collect()
        assert a.quarantine is None
        await a.destroy(); await a.close()
    asyncio.run(run())
    assert not any(c[0][1].endswith("/files/download") for c in wire.calls)


def test_download_bound_applies_before_buffering_even_if_remote_size_lies():
    wire = Wire()
    body = Body([b"a"*2000000, b"b"*2000000, b"never consumed"])
    wire.overrides[("GET", "/v1/sandboxes/sbx-1/proxy/44772/files/download")] = response(stream=body)
    a, _ = make_attempt(wire)
    async def run():
        await start(a); await a.poll()
        with pytest.raises(AnalysisError):
            await a.collect()
        assert a.quarantine is None
        await a.destroy(); await a.close()
    asyncio.run(run())
    assert body.consumed == 2 and body.closed


def test_logs_are_byte_bounded_cursor_cannot_rewind_and_fields_are_sanitized():
    wire = Wire()
    a, _ = make_attempt(wire)
    async def run():
        await start(a)
        status = await a.poll()
        with pytest.raises(AnalysisError):
            await a.poll(LogCursor())
        wire.overrides[("GET", "/v1/sandboxes/sbx-1/proxy/44772/command/cmd-1/logs")] = response(raw=b"x"*65537)
        status = await a.poll(status.cursor)
        assert status.code is None and status.log == b"" and status.cursor.incomplete
        assert status.running is False and status.receipt.phase is Phase.COMMAND_COMPLETE
        await a.destroy(); await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["wire_limit", "remaining_limit", "disconnect"])
def test_incomplete_logs_do_not_block_completion_or_reappear_after_recovery(failure):
    wire = Wire()
    wire.running = True
    a, _ = make_attempt(wire)
    log_key = ("GET", "/v1/sandboxes/sbx-1/proxy/44772/command/cmd-1/logs")
    async def run():
        await start(a)
        initial = await a.poll()
        if failure == "disconnect":
            wire.overrides[log_key] = httpx.ReadError("sensitive backend diagnostic")
        else:
            wire.overrides[log_key] = response(raw=b"x" * (65537 if failure == "wire_limit" else 65530))
        status = await a.poll(initial.cursor)
        assert status.running is True and status.code is None
        assert status.log == b"" and status.cursor.incomplete
        assert status.cursor.received_bytes == initial.cursor.received_bytes
        saved = a.receipt
        await a.close()
        recovered, _ = make_attempt(wire, r=a.request, saved=saved)
        wire.running = False
        finished = await recovered.poll()
        assert finished.receipt.phase is Phase.COMMAND_COMPLETE and finished.exit_code == 0
        assert finished.cursor.incomplete and finished.log == b""
        assert (await recovered.collect()).artifacts[0].data == wire.output
        await recovered.destroy(); await recovered.close()
    asyncio.run(run())
    assert sum(c[0] == log_key for c in wire.calls) == 2


@pytest.mark.parametrize("matches,pages", [(0, False), (2, False), (0, True)])
def test_bounded_exact_reconciliation_never_replays_ambiguous_start(matches, pages):
    wire = Wire()
    wire.overrides[("POST", "/v1/sandboxes")] = httpx.ReadError("disconnected")
    a, _ = make_attempt(wire)
    async def run():
        await a.prepare()
        wire.metadata = a.receipt.metadata
        with pytest.raises(AnalysisError):
            await a.create()
        wire.matches, wire.next_pages = matches, pages
        with pytest.raises(AnalysisError):
            await a.reconcile()
        with pytest.raises(AnalysisError):
            await a.create()
        await a.close()
    asyncio.run(run())
    assert sum(c[0] == ("GET", "/v1/sandboxes") for c in wire.calls) <= profile().limits.recovery_pages
    assert sum(c[0] == ("POST", "/v1/sandboxes") for c in wire.calls) == 1


def test_reconciliation_uses_saved_metadata_not_names_and_finds_only_cleanup_identity():
    wire = Wire()
    wire.overrides[("POST", "/v1/sandboxes")] = httpx.ReadError("disconnected")
    a, _ = make_attempt(wire)
    async def run():
        await a.prepare(); wire.metadata = a.receipt.metadata
        with pytest.raises(AnalysisError):
            await a.create()
        receipt = await a.reconcile()
        assert receipt.sandbox_id == "sbx-1" and receipt.phase is Phase.UNCONFIRMED
        with pytest.raises(AnalysisError):
            await a.execute()
        await a.destroy(); await a.close()
    asyncio.run(run())
    listing = next(c for c in wire.calls if c[0] == ("GET", "/v1/sandboxes"))
    assert "name" not in listing[1] and str(a.request.identity.execution_id) in str(listing[1])


def test_stale_restored_identity_profile_and_changed_request_rejected():
    wire = Wire(); a, _ = make_attempt(wire)
    async def prepare():
        await a.prepare(); await a.close()
    asyncio.run(prepare())
    for r in (replace(a.request, input_revision=uuid4()), replace(a.request, identity=replace(a.request.identity, fence=2))):
        with pytest.raises(AnalysisError, match="analysis_stale"):
            make_attempt(wire, r=r, saved=a.receipt)
    with pytest.raises(AnalysisError, match="analysis_stale"):
        make_attempt(wire, p=profile(worker_config_sha256="f"*64), r=a.request, saved=a.receipt)
    with pytest.raises(AnalysisError, match="analysis_stale"):
        make_attempt(wire, r=a.request, saved=replace(a.receipt, execution_contract=Operation.TRELLUM_BUILD_LAYOUT_V1.value))


def test_revoked_conformance_and_lost_lease_prevent_remote_mutation():
    wire = Wire()
    async def reject(receipt):
        if receipt.phase is Phase.CREATING:
            raise RuntimeError("private DB lease detail")
    a, _ = make_attempt(wire, persist=reject)
    async def run():
        await a.prepare()
        with pytest.raises(AnalysisError, match="analysis_unconfirmed"):
            await a.create()
        assert not wire.calls
        with pytest.raises(AnalysisError):
            await a.create()
        await a.close()
    asyncio.run(run())


def test_only_separate_exact_fresh_termination_evidence_can_confirm():
    class Observer:
        wrong = True
        async def observe(self, receipt):
            return TerminationEvidence(receipt.identity, receipt.request_sha256,
                                       "other-sandbox" if self.wrong else receipt.sandbox_id,
                                       receipt.profile_sha256, "e"*64, NOW)
    observer = Observer(); wire = Wire()
    a, _ = make_attempt(wire, termination=observer)
    async def run():
        await start(a); await a.poll(); await a.collect()
        with pytest.raises(AnalysisError):
            await a.confirm_termination()
        await a.destroy()
        with pytest.raises(AnalysisError):
            await a.confirm_termination()
        assert a.termination_evidence is None
        observer.wrong = False
        fact = await a.confirm_termination()
        assert a.receipt.phase is Phase.TERMINATED and fact.sandbox_id == "sbx-1"
        assert not hasattr(a.quarantine, "committable")
        await a.close()
    asyncio.run(run())


def test_sdk_readiness_cleanup_is_persisted_and_unknown_delete_cannot_replay():
    wire = Wire()
    wire.overrides[("GET", "/v1/sandboxes/sbx-1/endpoints/44772")] = response({"endpoint": "evil.test/path"})
    wire.overrides[("DELETE", "/v1/sandboxes/sbx-1")] = httpx.ReadError("unknown cleanup")
    a, records = make_attempt(wire)
    async def run():
        await a.prepare()
        with pytest.raises(AnalysisError):
            await a.create()
        assert a.receipt.sandbox_id == "sbx-1"
        assert a.receipt.phase is Phase.UNCONFIRMED and "destroy" in a.receipt.mutations
        assert any(r.phase is Phase.STOP_REQUESTED and "destroy" in r.mutations for r in records)
        await a.close()
        recovered, _ = make_attempt(wire, r=a.request, saved=a.receipt)
        with pytest.raises(AnalysisError):
            await recovered.destroy()
        await recovered.close()
    asyncio.run(run())
    assert sum(c[0] == ("DELETE", "/v1/sandboxes/sbx-1") for c in wire.calls) == 1


def test_revoked_evidence_blocks_upload_but_keeps_cleanup_available():
    wire = Wire(); a, _ = make_attempt(wire)
    async def run():
        await a.prepare(); await a.create()
        a._conformance.value = None
        with pytest.raises(AnalysisError, match="analysis_unavailable"):
            await a.upload()
        assert not any(c[0][1].endswith("/files/upload") for c in wire.calls)
        await a.destroy(); await a.close()
    asyncio.run(run())


def test_finite_original_deadline_blocks_execution_but_not_destruction():
    wire = Wire(); a, _ = make_attempt(wire)
    async def run():
        await a.prepare(); await a.create(); await a.upload()
        a._clock = lambda: NOW + timedelta(minutes=3)
        with pytest.raises(AnalysisError, match="analysis_stale"):
            await a.execute()
        await a.destroy(); await a.close()
    asyncio.run(run())
    assert not any(c[0] == ("POST", "/v1/sandboxes/sbx-1/proxy/44772/command") for c in wire.calls)


def test_matching_version_framework_build_uses_existing_supported_cli_contract():
    from apps.runner.analysis_backend import InputFile, OutputFile, digest
    import hashlib
    data = b"name: Analysis\n"
    files = (InputFile("reports/report/report.yaml", hashlib.sha256(data).hexdigest(), data),
             InputFile("reports/report/generator.py", hashlib.sha256(b"pass").hexdigest(), b"pass"))
    r = request(operation=Operation.TRELLUM_BUILD, files=files,
                content_hash=digest([(f.path, f.sha256, len(f.data)) for f in files]),
                outputs=(OutputFile("result.json", "application/json"),))
    wire = Wire(); a, _ = make_attempt(wire, r=r)
    async def run():
        await start(a); await a.destroy(); await a.close()
    asyncio.run(run())
    command = json.loads(next(c[2] for c in wire.calls if c[0] == ("POST", "/v1/sandboxes/sbx-1/proxy/44772/command")))
    assert command["argv"] == ["/opt/trellum/bin/python", "-I", "-m", "trellum.preview.build", "/analysis/input/reports/report",
                                "--output", "/analysis/output/result.json"]


def test_restored_log_budget_and_completed_exit_are_preserved():
    wire = Wire(); a, _ = make_attempt(wire)
    async def run():
        await start(a)
        status = await a.poll()
        saved = a.receipt
        assert saved.log_cursor == status.cursor and saved.exit_code == 0
        await a.close()
        recovered, _ = make_attempt(wire, r=a.request, saved=saved)
        q = await recovered.collect()
        assert q.artifacts[0].data == wire.output
        await recovered.destroy(); await recovered.close()
    asyncio.run(run())


@pytest.mark.heavy
def test_deadline_cancels_in_flight_io_and_never_retries_start():
    class WaitingWire(Wire):
        cancelled = False
        async def __call__(self, req):
            if req.method == "POST" and req.url.path == "/v1/sandboxes":
                self.calls.append(((req.method, req.url.path), {}, b"", {}))
                try:
                    await asyncio.Event().wait()
                finally:
                    self.cancelled = True
            return await super().__call__(req)
    from apps.runner.analysis_backend import Limits
    wire = WaitingWire(); a, _ = make_attempt(wire, p=profile(limits=Limits(call_seconds=0.02)))
    async def run():
        await a.prepare()
        with pytest.raises(AnalysisError, match="analysis_unconfirmed"):
            await a.create()
        assert wire.cancelled and a.receipt.phase is Phase.UNCONFIRMED
        with pytest.raises(AnalysisError):
            await a.create()
        await a.close()
    asyncio.run(run())
    assert len(wire.calls) == 1
