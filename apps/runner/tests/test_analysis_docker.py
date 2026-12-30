"""Tests for the Docker-sandboxed private analysis/report runtime."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import docker.errors
import pytest

from apps.assistant import build_evidence, private_runs, private_runtime, turns, work
from apps.assistant.analysis_models import AnalysisCandidate, AnalysisExecutionReceipt
from apps.assistant.models import AssistantSession
from apps.assistant.run_models import AgentExecutionReservation, AgentRun
from apps.assistant.tools import AssistantToolbox
from apps.orgs.models import OrgAssistantConfig
from apps.runner.analysis_backend import AnalysisError, Code
from apps.runner.analysis_docker import DockerAnalysisRuntime, _normalize_image_ref, _read_regular_file


class _FakeContainer:
    def __init__(self, cid, on_start, exit_code=0):
        self.id = cid
        self._on_start = on_start
        self._exit_code = exit_code
        self.removed = False
        self.attrs = {"State": {"Running": True, "ExitCode": 0}}

    def start(self):
        self._on_start()
        self.attrs = {"State": {"Running": False, "ExitCode": self._exit_code}}

    def reload(self):
        pass

    def remove(self, force=False):
        self.removed = True


class _FakeDockerClient:
    def __init__(self, *, exit_code=0, output_bytes=b'{"version":1,"kind":"report"}', create_symlink=False):
        self.exit_code = exit_code
        self.output_bytes = output_bytes
        self.create_symlink = create_symlink
        self.created_kwargs = None
        self.containers_by_id = {}
        self.images = MagicMock()
        self.images.get.return_value = SimpleNamespace(id="sha256:" + "a" * 64)
        self.containers = self

    def create(self, **kwargs):
        self.created_kwargs = kwargs
        cid = "c" * 64
        out_mount = next(m for m in kwargs["mounts"] if m["Target"] == "/analysis/output")
        out_dir = Path(out_mount["Source"])

        def _on_start():
            if self.create_symlink:
                target = out_dir / "elsewhere.json"
                target.write_bytes(self.output_bytes)
                (out_dir / "result.json").symlink_to(target)
            elif self.output_bytes is not None:
                (out_dir / "result.json").write_bytes(self.output_bytes)

        c = _FakeContainer(cid, _on_start, exit_code=self.exit_code)
        c.labels = kwargs["labels"]
        self.containers_by_id[cid] = c
        return c

    def get(self, cid):
        c = self.containers_by_id.get(cid)
        if c is None or c.removed:
            raise docker.errors.NotFound("gone")
        return c

    def list(self, **kwargs):
        return [c for c in self.containers_by_id.values() if not c.removed]


def test_private_runtime_disabled_by_default(settings):
    settings.TRELLUM_ANALYSIS_ENABLED = False
    assert private_runtime.get_runtime() is None


def test_private_runtime_returns_docker_when_enabled(settings):
    settings.TRELLUM_ANALYSIS_ENABLED = True
    settings.TRELLUM_ANALYSIS_BACKEND = "docker"
    settings.TRELLUM_PRIVATE_ANALYSIS_IMAGE = "trellum-runner:dev"
    rt = private_runtime.get_runtime()
    assert isinstance(rt, DockerAnalysisRuntime)
    assert rt.image == "trellum-runner:dev"


def test_normalize_image_ref():
    ref = _normalize_image_ref("trellum-chat315-live-review:dev", "sha256:" + "b" * 64)
    assert ref == "trellum-chat315-live-review@sha256:" + "b" * 64


def test_read_regular_file_rejects_symlink(tmp_path):
    real = tmp_path / "real.json"
    real.write_text('{"ok": true}')
    link = tmp_path / "result.json"
    link.symlink_to(real)
    with pytest.raises((OSError, AnalysisError)):
        _read_regular_file(link, 1024)


@pytest.fixture
def dev_user(make_user, org, studio, grant_studio):
    user = make_user("dev@demo.example", org=org)
    grant_studio(user, studio, "developer")
    return user


def _setup_workspace_session(studio, user):
    from apps.assistant.tests.repository_fixtures import ready_repo
    ready_repo(studio)
    OrgAssistantConfig.objects.update_or_create(
        org=studio.org,
        defaults={
            "enabled": True,
            "provider": "openai",
            "api_key": "test-key",
            "actions_enabled": True,
        },
    )
    session = AssistantSession.objects.create(
        org=studio.org,
        studio=studio,
        user=user,
        purpose="workspace",
        scope="full",
        authoring_context={"version": 1, "pins": [], "blocked": ""},
        state={
            "_provider": {"identity": "a" * 64, "messages": {}},
            "transcript": [
                {
                    "role": "assistant",
                    "_response_identity": "1" * 64,
                    "_generation": "00000000-0000-0000-0000-000000000001",
                    "content": [],
                }
            ],
        },
    )
    return session


@pytest.mark.django_db(transaction=True)
def test_docker_runtime_executes_report_and_stores_verified_candidate(studio, dev_user, settings, tmp_path):
    settings.DATA_DIR = tmp_path
    settings.TRELLUM_DATA_VOLUME = ""
    session = _setup_workspace_session(studio, dev_user)
    ctx = dict(studio=studio, actor=dev_user, session=session)

    files = [
        {"path": "reports/sales-demo/report.yaml", "content": "slug: sales-demo\nname: Sales Demo\ndescription: Test report\n"},
        {"path": "reports/sales-demo/generator.py", "content": "from trellum.report import BaseReport\nclass Report(BaseReport):\n    def generate(self, ctx):\n        pass\n"},
    ]
    source, revision = work.create_work(**ctx, files=files, dependencies=[], source_query_ids=[])

    # Claim a live turn and wire a valid assistant tool call for private_runs.admit
    assert turns.claim(session, 60) is True
    gen = str(session._turn_token)
    run_args = {"work_id": str(source.pk), "revision_id": str(revision.pk), "kind": "report"}
    session.state["transcript"] = [
        {
            "role": "assistant",
            "_response_identity": "1" * 64,
            "_generation": gen,
            "content": [{"type": "tool_use", "id": "call-1", "name": "run_private_source", "input": run_args}],
        }
    ]
    session.save(update_fields=["state"])

    box = AssistantToolbox(studio, actor=dev_user, role="developer", may_write=True, session=session)
    box.response_identity = "1" * 64
    box.call_identity = "call-1"

    fake_docker = _FakeDockerClient(exit_code=0, output_bytes=b'{"version":1,"title":"Sales Demo"}')
    runtime = DockerAnalysisRuntime(image="trellum-chat315-live-review:dev", client=fake_docker)

    ack = private_runs.admit(box, run_args, runtime=runtime)
    assert ack["accepted"] is True
    assert AgentRun.objects.count() == 1

    completed = private_runs.process_next(runtime=runtime)
    assert completed is True

    # Verify container hardening flags
    ck = fake_docker.created_kwargs
    assert ck["network_mode"] == "none"
    assert ck["read_only"] is True
    assert ck["cap_drop"] == ["ALL"]
    assert ck["security_opt"] == ["no-new-privileges:true"]
    assert ck["user"] == "10001:10001"
    assert ck["entrypoint"] == []
    assert ck["command"][:5] == ["/opt/trellum-preview/bin/python", "-I", "-B", "-m", "trellum.preview.build"]
    assert ck["working_dir"] == "/analysis/input"
    assert all(k not in ck["environment"] for k in ("DATABASE_URL", "SECRET_KEY", "OPENAI_API_KEY"))

    run = AgentRun.objects.get()
    assert run.state == AgentRun.SUCCEEDED
    assert not AgentExecutionReservation.objects.exists()
    receipt_row = AnalysisExecutionReceipt.objects.get(pk=run.pk)
    assert receipt_row.receipt["backend"] == "docker"
    assert receipt_row.receipt["phase"] == "terminated"

    candidate = AnalysisCandidate.objects.get(run=run)
    ev = build_evidence.candidate_evidence(candidate, revision, ctx)
    assert ev["layout"] == "preserved_report_directory_v1"
    assert ev["source_path"] == "reports/sales-demo"

    # Staging directory must be cleaned up
    assert not (tmp_path / "_private_runs" / str(run.pk) / str(receipt_row.lease_token)).exists()


@pytest.mark.django_db(transaction=True)
def test_docker_runtime_nonzero_exit_marks_failed_and_cleans_up(studio, dev_user, settings, tmp_path):
    settings.DATA_DIR = tmp_path
    settings.TRELLUM_DATA_VOLUME = ""
    session = _setup_workspace_session(studio, dev_user)
    ctx = dict(studio=studio, actor=dev_user, session=session)

    files = [
        {"path": "reports/bad/report.yaml", "content": "slug: bad\nname: Bad\ndescription: Broken\n"},
        {"path": "reports/bad/generator.py", "content": "raise RuntimeError('boom')\n"},
    ]
    source, revision = work.create_work(**ctx, files=files, dependencies=[], source_query_ids=[])
    assert turns.claim(session, 60) is True
    gen = str(session._turn_token)
    run_args = {"work_id": str(source.pk), "revision_id": str(revision.pk), "kind": "report"}
    session.state["transcript"] = [
        {
            "role": "assistant",
            "_response_identity": "2" * 64,
            "_generation": gen,
            "content": [{"type": "tool_use", "id": "call-2", "name": "run_private_source", "input": run_args}],
        }
    ]
    session.save(update_fields=["state"])

    box = AssistantToolbox(studio, actor=dev_user, role="developer", may_write=True, session=session)
    box.response_identity = "2" * 64
    box.call_identity = "call-2"

    fake_docker = _FakeDockerClient(exit_code=1, output_bytes=None)
    runtime = DockerAnalysisRuntime(image="trellum-chat315-live-review:dev", client=fake_docker)

    private_runs.admit(box, run_args, runtime=runtime)
    completed = private_runs.process_next(runtime=runtime)
    assert completed is True

    run = AgentRun.objects.get()
    assert run.state == AgentRun.FAILED
    assert not AnalysisCandidate.objects.exists()
    assert not AgentExecutionReservation.objects.exists()
    assert all(c.removed for c in fake_docker.containers_by_id.values())


def test_safe_diagnostic_extracts_known_exceptions_and_drops_raw_stdout():
    from apps.runner.analysis_docker import _safe_diagnostic

    tb = (
        "Traceback (most recent call last):\n"
        '  File "/analysis/input/reports/r/generator.py", line 47, in generate\n'
        "trellum.validation.private_preview.PreviewError: $.sections[0]: date_range requires a typed date column\n"
    )
    assert _safe_diagnostic(tb) == "PreviewError: $.sections[0]: date_range requires a typed date column"
    assert _safe_diagnostic("TypeError: KpiRow.__init__() got unexpected 'metrics' in /analysis/input/gen.py") == (
        "TypeError: KpiRow.__init__() got unexpected 'metrics' in <path>"
    )
    assert _safe_diagnostic("SECRET_CUSTOMER_ROW=alice@example.com\njust raw stdout") == ""


def test_read_regular_file_rejects_fifo_without_blocking(tmp_path):
    import os
    fifo = tmp_path / "result.json"
    os.mkfifo(fifo)
    with pytest.raises(AnalysisError) as exc:
        _read_regular_file(fifo, 1024)
    assert exc.value.code is Code.INVALID


@pytest.mark.django_db(transaction=True)
def test_docker_runtime_handles_large_2_to_8_mib_report_end_to_end(studio, dev_user, settings, tmp_path):
    from unittest.mock import patch
    from apps.assistant import preview_process
    from apps.assistant.tests.private_preview_fixtures import installed_package  # noqa: F401
    settings.DATA_DIR = tmp_path
    settings.TRELLUM_DATA_VOLUME = ""
    session = _setup_workspace_session(studio, dev_user)
    ctx = dict(studio=studio, actor=dev_user, session=session)

    files = [
        {"path": "reports/large-demo/report.yaml", "content": "slug: large-demo\nname: Large Demo\n"},
        {"path": "reports/large-demo/generator.py", "content": "from trellum.report import BaseReport\nclass Report(BaseReport):\n    def generate(self, ctx):\n        pass\n"},
    ]
    source, revision = work.create_work(**ctx, files=files, dependencies=[], source_query_ids=[])
    assert turns.claim(session, 60) is True
    gen = str(session._turn_token)
    run_args = {"work_id": str(source.pk), "revision_id": str(revision.pk), "kind": "report"}
    session.state["transcript"] = [
        {
            "role": "assistant",
            "_response_identity": "3" * 64,
            "_generation": gen,
            "content": [{"type": "tool_use", "id": "call-3", "name": "run_private_source", "input": run_args}],
        }
    ]
    session.save(update_fields=["state"])

    box = AssistantToolbox(studio, actor=dev_user, role="developer", may_write=True, session=session)
    box.response_identity = "3" * 64
    box.call_identity = "call-3"

    payload_bytes = json.dumps({"version": 1, "blob": "x" * (2_600_000)}).encode("utf-8")
    assert 2 * 1024 * 1024 < len(payload_bytes) < 8 * 1024 * 1024
    fake_docker = _FakeDockerClient(exit_code=0, output_bytes=payload_bytes)
    runtime = DockerAnalysisRuntime(image="trellum-chat315-live-review:dev", client=fake_docker)

    ack = private_runs.admit(box, run_args, runtime=runtime)
    assert private_runs.process_next(runtime=runtime) is True
    run = AgentRun.objects.get(pk=ack["run_id"])
    assert run.state == AgentRun.SUCCEEDED

    with patch.object(preview_process, "installation", return_value=SimpleNamespace(fingerprint="f" * 64)):
        resumed = private_runs.resume(session, actor=dev_user, studio=studio, run_uuid=run.pk, provider_identity="a" * 64)
    assert resumed is True
    entry = next(e for e in session.transcript if e.get("role") == "tool")
    assert json.loads(entry["result"].removeprefix('<data source="private-run">').removesuffix("</data>"))["status"] == "preview_preparing"


@pytest.mark.django_db(transaction=True)
def test_docker_recovery_sweeps_prepared_receipt_and_orphan_containers(studio, dev_user, settings, tmp_path):
    from datetime import timedelta
    import uuid
    from django.utils import timezone
    from apps.assistant.analysis_receipts import encode
    from apps.runner.analysis_backend import Identity, Phase, Receipt
    from apps.runner.analysis_docker import PRIVATE_ATTEMPT_LABEL, PRIVATE_EXECUTION_LABEL, PRIVATE_SANDBOX_LABEL

    settings.DATA_DIR = tmp_path
    settings.TRELLUM_DATA_VOLUME = ""
    session = _setup_workspace_session(studio, dev_user)
    ctx = dict(studio=studio, actor=dev_user, session=session)
    files = [
        {"path": "reports/recover-demo/report.yaml", "content": "slug: recover-demo\nname: Recover Demo\n"},
        {"path": "reports/recover-demo/generator.py", "content": "pass\n"},
    ]
    source, revision = work.create_work(**ctx, files=files, dependencies=[], source_query_ids=[])
    assert turns.claim(session, 60) is True
    gen = str(session._turn_token)
    run_args = {"work_id": str(source.pk), "revision_id": str(revision.pk), "kind": "report"}
    session.state["transcript"] = [
        {
            "role": "assistant",
            "_response_identity": "4" * 64,
            "_generation": gen,
            "content": [{"type": "tool_use", "id": "call-4", "name": "run_private_source", "input": run_args}],
        }
    ]
    session.save(update_fields=["state"])
    box = AssistantToolbox(studio, actor=dev_user, role="developer", may_write=True, session=session)
    box.response_identity = "4" * 64
    box.call_identity = "call-4"

    fake_docker = _FakeDockerClient()
    runtime = DockerAnalysisRuntime(image="trellum-chat315-live-review:dev", client=fake_docker)
    ack = private_runs.admit(box, run_args, runtime=runtime)
    run = AgentRun.objects.get(pk=ack["run_id"])
    lease = uuid.uuid4()
    AgentRun.objects.filter(pk=run.pk).update(state=AgentRun.RUNNING, lease_token=lease, cancel_requested=True)
    AgentExecutionReservation.objects.filter(pk=run.pk).update(started=True, stop_requested=True, lease_token=lease)

    now = timezone.now()
    rec = Receipt(
        identity=Identity(run.pk, lease, 1),
        request_sha256="a" * 64,
        input_revision=revision.pk,
        content_hash="b" * 64,
        backend="docker",
        deployment_id="local-docker-sandbox",
        profile_sha256="c" * 64,
        conformance_sha256="d" * 64,
        deadline=now + timedelta(seconds=60),
        issued_at=now,
        phase=Phase.PREPARED,
        sandbox_id=None,
    )
    AnalysisExecutionReceipt.objects.create(
        id=run.pk, lease_token=lease, owner=uuid.uuid4(), input_hash=revision.source_hash, receipt=encode(rec)
    )
    leaked = _FakeContainer("l" * 64, lambda: None)
    leaked.labels = {PRIVATE_SANDBOX_LABEL: "1", PRIVATE_EXECUTION_LABEL: str(run.pk), PRIVATE_ATTEMPT_LABEL: str(lease)}
    orphan = _FakeContainer("o" * 64, lambda: None)
    orphan.labels = {PRIVATE_SANDBOX_LABEL: runtime._installation_label, PRIVATE_EXECUTION_LABEL: str(uuid.uuid4())}
    other_data = tmp_path / "another-deployment"
    other_data.mkdir()
    from django.test import override_settings
    with override_settings(DATA_DIR=other_data):
        other = DockerAnalysisRuntime(image=runtime.image, client=fake_docker)._installation_label
    assert runtime._installation_label != other
    foreign = _FakeContainer("f" * 64, lambda: None)
    foreign.labels = {PRIVATE_SANDBOX_LABEL: other, PRIVATE_EXECUTION_LABEL: str(uuid.uuid4())}
    legacy_orphan = _FakeContainer("u" * 64, lambda: None)
    legacy_orphan.labels = {PRIVATE_SANDBOX_LABEL: "1", PRIVATE_EXECUTION_LABEL: str(uuid.uuid4())}
    fake_docker.containers_by_id[foreign.id] = foreign
    fake_docker.containers_by_id[legacy_orphan.id] = legacy_orphan
    fake_docker.containers_by_id[leaked.id] = leaked
    fake_docker.containers_by_id[orphan.id] = orphan

    result = runtime.recover()
    assert result["confirmed"] == 1
    assert leaked.removed is True
    assert orphan.removed is True
    assert not foreign.removed and not legacy_orphan.removed
    assert not AgentExecutionReservation.objects.filter(pk=run.pk).exists()


@pytest.mark.django_db
def test_private_runtime_availability_diagnostics_and_runner_mismatch(settings, monkeypatch, caplog):
    from apps.runner.analysis_docker import worker_runtime
    from apps.runner.models import WorkerHeartbeat

    settings.TRELLUM_ANALYSIS_ENABLED = False
    avail = private_runtime.availability()
    assert avail["available"] is False
    assert avail["reason"] == "disabled"
    assert "TRELLUM_ANALYSIS_ENABLED" in avail["message"]
    assert worker_runtime(is_runner=True) == (None, "off")
    assert worker_runtime(is_runner=False) == (None, None)

    settings.TRELLUM_ANALYSIS_ENABLED = True
    settings.TRELLUM_ANALYSIS_BACKEND = ""
    avail = private_runtime.availability()
    assert avail["available"] is False
    assert avail["reason"] == "backend_unconfigured"

    settings.TRELLUM_ANALYSIS_BACKEND = "docker"
    settings.TRELLUM_PRIVATE_ANALYSIS_IMAGE = "trellum:test"
    # Live runner explicitly reporting "off" surfaces a split-config mismatch.
    beat = WorkerHeartbeat.objects.create(
        worker_id="runner-1",
        role=WorkerHeartbeat.ROLE_RUNNER,
        max_concurrent=5,
        running_count=1,
        private_analysis_mode="off",
    )
    avail = private_runtime.availability()
    assert avail["available"] is False
    assert avail["reason"] == "runner_disabled"
    assert "worker/runner" in avail["message"]

    # On a web node without a Docker socket, prepare_revision catches the mismatch.
    rt = private_runtime.get_runtime()
    monkeypatch.setattr("apps.runner.analysis_docker.Path.exists", lambda self: False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    assert rt.prepare_revision(None, None, "report") is False
    assert rt.last_prepare_reason == "runner_disabled"

    # Runner reporting preflight error surfaces runner_error.
    beat.private_analysis_mode = "error"
    beat.save(update_fields=["private_analysis_mode"])
    avail = private_runtime.availability()
    assert avail["available"] is False
    assert avail["reason"] == "runner_error"

    # Runner reporting "docker" marks availability healthy.
    beat.private_analysis_mode = "docker"
    beat.save(update_fields=["private_analysis_mode"])
    assert private_runtime.availability() == {"available": True, "reason": "ok", "message": ""}
    assert rt.prepare_revision(None, None, "report") is True

    # Missing Docker image logs a warning and sets image_unavailable instead of silently failing.
    bad_docker = _FakeDockerClient()
    bad_docker.images.get.side_effect = docker.errors.ImageNotFound("missing")
    bad_rt = DockerAnalysisRuntime(image="trellum:missing", client=bad_docker)
    with caplog.at_level("WARNING"):
        assert bad_rt.prepare_revision(None, None, "report") is False
    assert bad_rt.last_prepare_reason == "image_unavailable"
    assert "trellum:missing" in bad_rt.last_prepare_error
    assert "Private analysis image preflight failed" in caplog.text
