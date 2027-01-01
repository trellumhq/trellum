"""Executor tests: the sacred spawn mechanics, env scrubbing, the timeout
ladder, stop requests, and failure handling. Subprocesses are stubbed —
the real end-to-end build runs in CI's compose e2e."""
from __future__ import annotations

import json
import os
import sys
import signal
import threading
from types import SimpleNamespace
from uuid import uuid4
from datetime import timedelta
from pathlib import Path

import pytest
import requests
from django.utils import timezone

from apps.runner import executor as executor_mod
from apps.reports.models import Report
from apps.runner.executor import Executor, RunningProc, child_env, portal_extensions
from apps.runner.models import Run

pytestmark = pytest.mark.django_db


# FakeProc / fake_popen / queued_run live in the repo-root conftest.py — the core
# overlay-seam suite spawns builds too.
from conftest import FakeProc  # noqa: E402,F401  (re-exported for tests below)


class TestChildEnv:
    def test_portal_secrets_are_scrubbed(self, studio_tree, monkeypatch):
        for key in (
            "DATABASE_URL",
            "SESSION_SECRET_KEY",
            "SECRET_ENCRYPTION_KEY",
            "ANTHROPIC_API_KEY",
            "LITELLM_API_KEY",
            "OPENAI_API_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "Authorization",
            "LITELLM_BASE_URL",
            "TRELLUM_AI_TOKEN",
            "TRELLUM_AI_SOCKET",
            "POSTGRES_PASSWORD",
            "EMAIL_URL",
        ):
            monkeypatch.setenv(key, "leaky-secret")
        env = child_env(studio_tree)
        for key in (
            "DATABASE_URL",
            "SESSION_SECRET_KEY",
            "SECRET_ENCRYPTION_KEY",
            "ANTHROPIC_API_KEY",
            "LITELLM_API_KEY",
            "OPENAI_API_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "Authorization",
            "LITELLM_BASE_URL",
            "TRELLUM_AI_TOKEN",
            "TRELLUM_AI_SOCKET",
            "POSTGRES_PASSWORD",
            "EMAIL_URL",
        ):
            assert key not in env, key
        assert "leaky-secret" not in json.dumps(env)

    def test_allowlisted_vars_survive(self, studio_tree, monkeypatch):
        monkeypatch.setenv("PATH", os.environ.get("PATH", "/usr/bin"))
        monkeypatch.setenv("LC_ALL", "C.UTF-8")
        env = child_env(studio_tree)
        assert "PATH" in env
        assert env["LC_ALL"] == "C.UTF-8"

    def test_fw_project_root_is_absolute(self, studio_tree):
        env = child_env(studio_tree)
        assert Path(env["FW_PROJECT_ROOT"]).is_absolute()
        assert env["FW_PROJECT_ROOT"] == str(Path(studio_tree.project_root).resolve())

    def test_builds_never_ask_the_releases_feed(self, studio_tree, monkeypatch):
        """The portal's own release check is opt-in and lives on /system; a
        build it spawns must not make the framework's once-a-day attempt."""
        monkeypatch.delenv("FW_UPDATE_CHECK", raising=False)
        assert child_env(studio_tree)["FW_UPDATE_CHECK"] == "0"

    def test_safe_source_override_is_the_only_trellum_setting_forwarded(
        self, studio_tree, settings
    ):
        settings.TRELLUM_SOURCE_URL = "https://code.example/fork/tree/abc123"
        settings.TRELLUM_PRIVATE_VALUE = "must-not-leak"
        env = child_env(studio_tree)
        assert env["TRELLUM_SOURCE_URL"] == settings.TRELLUM_SOURCE_URL
        assert "TRELLUM_PRIVATE_VALUE" not in env

    def test_empty_source_override_preserves_runner_image_default(
        self, studio_tree, settings
    ):
        settings.TRELLUM_SOURCE_URL = ""
        assert "TRELLUM_SOURCE_URL" not in child_env(studio_tree)

    def test_extensions_carry_backlink_and_widget(self, studio_tree):
        env = child_env(studio_tree)
        ext = json.loads(env["FW_EXTENSIONS_JSON"])
        assert f"/s/{studio_tree.org.slug}/{studio_tree.slug}/" in ext["nav_html"]
        assert "fw-back-link" in ext["nav_html"]
        assert ext["scripts"] == [
            "/api/reports/menu-widget.js",
            "/api/assistant/widget.js",
            "/api/reports/theme-widget.js",
            "/api/reports/delivery-widget.js",
            "/api/reports/share-widget.js",
            "/api/reports/views-widget.js",
            "/api/reports/metrics-widget.js",
        ]

    def test_storage_backend_pinned_local(self, studio_tree):
        # The framework's variable name, not the portal's: this one is read by
        # the framework's runner, and a --production build refuses to start
        # without it.
        env = child_env(studio_tree)
        assert env["BI_STORAGE_BACKEND"] == "local"
        assert "TRELLUM_STORAGE_BACKEND" not in env

    def test_extra_env_merged(self, studio_tree):
        env = child_env(studio_tree, {"TRELLUM_DS_1_USER": "u"})
        assert env["TRELLUM_DS_1_USER"] == "u"

    def test_extensions_shape_matches_legacy_contract(self, studio_tree):
        ext = portal_extensions(studio_tree)
        # the frozen extensions block + the live-query advertisement (M1)
        assert set(ext) == {"nav_html", "scripts", "live_query_url"}

    def test_extensions_advertise_live_query_url(self, studio_tree):
        # Per-studio dict, so the report slug travels as a literal "{slug}"
        # placeholder the framework substitutes at build time.
        ext = portal_extensions(studio_tree)
        org, studio = studio_tree.org.slug, studio_tree.slug
        assert ext["live_query_url"] == (
            f"/s/{org}/{studio}/api/reports/{{slug}}/live-query"
        )
        assert ext["live_query_url"].format(slug="r1") == (
            f"/s/{org}/{studio}/api/reports/r1/live-query"
        )


class TestSpawn:
    def test_spawn_mechanics(self, fake_popen, queued_run, studio_tree, write_report, settings):
        # A shared-helpers sibling must be copied into the sandbox too.
        shared = studio_tree.reports_dir / "_shared"
        shared.mkdir()
        (shared / "helpers.py").write_text("X = 1", encoding="utf-8")

        ex = Executor("w1", max_concurrent=3)
        assert ex.start_run(queued_run) is True

        proc = fake_popen["procs"][0]
        broker = ex._procs[queued_run.pk].ai_broker
        assert proc.kwargs["env"]["TRELLUM_AI_SOCKET"] == broker.path
        assert proc.kwargs["env"]["TRELLUM_AI_TOKEN"] == broker.child_env["TRELLUM_AI_TOKEN"]
        assert broker.child_env["TRELLUM_AI_TOKEN"] not in proc.kwargs["env"]["FW_EXTENSIONS_JSON"]
        # cwd = repo root, so the bundled source wins sys.path.
        assert proc.kwargs["cwd"] == str(settings.BASE_DIR)
        # python -m trellum.run <sandbox>/reports/<slug> --no-serve
        assert proc.cmd[1:3] == ["-m", "trellum.run"]
        assert proc.cmd[4] == "--no-serve"
        sandbox_report = Path(proc.cmd[3])
        assert sandbox_report.name == "player-overview"
        assert (sandbox_report / "report.yaml").is_file()
        assert (sandbox_report.parent / "_shared" / "helpers.py").is_file()
        # Sandbox lives under DATA_DIR/tmp, not the studio tree.
        assert str(sandbox_report).startswith(str(settings.DATA_DIR / "tmp"))

        env = proc.kwargs["env"]
        assert env["FW_PROJECT_ROOT"] == str(Path(studio_tree.project_root).resolve())
        assert "DATABASE_URL" not in env

    def test_project_root_build_files_reach_the_sandbox(
        self, fake_popen, queued_run, studio_tree, write_report, settings
    ):
        # metrics.yaml expands claims DURING the build and events.yaml drives
        # annotation overlays; both live at the project root, so an unstaged
        # one makes the sandbox build fail (metric-undefined) or silently drop
        # annotations. Regression guard: they must travel into the run copy.
        root = Path(studio_tree.project_root)
        (root / "metrics.yaml").write_text("version: 1\nmetrics: []\n", encoding="utf-8")
        (root / "events.yaml").write_text("events: []\n", encoding="utf-8")

        ex = Executor("w1", max_concurrent=3)
        assert ex.start_run(queued_run) is True

        proc = fake_popen["procs"][0]
        run_dir_base = Path(proc.cmd[3]).parent.parent  # <base>/reports/<slug>
        assert (run_dir_base / "metrics.yaml").is_file()
        assert (run_dir_base / "events.yaml").is_file()

    def test_absent_build_files_are_not_required(
        self, fake_popen, queued_run, studio_tree, write_report, settings
    ):
        # A project with no metrics.yaml/events.yaml must still build; staging
        # copies each only when present.
        ex = Executor("w1", max_concurrent=3)
        assert ex.start_run(queued_run) is True
        proc = fake_popen["procs"][0]
        run_dir_base = Path(proc.cmd[3]).parent.parent
        assert not (run_dir_base / "metrics.yaml").exists()

        run = Run.objects.get(pk=queued_run.pk)
        assert run.status == Run.RUNNING
        assert run.pid == 4242
        assert run.log_dir

    @pytest.mark.parametrize(
        "cache_mode,expected",
        [
            ("normal", []),
            ("fresh", ["--no-cache"]),
            ("force", ["--force-cache"]),
            ("debug", ["--debug"]),
            ("debug-fresh", ["--debug", "--no-cache"]),
        ],
    )
    def test_cache_mode_flags(self, fake_popen, report_row, cache_mode, expected):
        run = Run.objects.create(
            report=report_row,
            studio=report_row.studio,
            slug=report_row.slug,
            status=Run.STARTING,
            cache_mode=cache_mode,
        )
        Executor("w1").start_run(run)
        cmd = fake_popen["procs"][-1].cmd
        flags = [c for c in cmd if c.startswith("--") and c not in ("--no-serve", "--production", "--output")]
        assert flags == expected

    def test_production_flag_follows_debug_setting(self, fake_popen, queued_run, settings):
        settings.DEBUG = False
        Executor("w1").start_run(queued_run)
        assert "--production" in fake_popen["procs"][-1].cmd

    def test_spawn_failure_closes_ai_listener(self, fake_popen, queued_run, monkeypatch):
        from apps.runner.ai_broker import AIBroker

        brokers = []
        start = AIBroker.start

        def capture(broker):
            brokers.append(broker)
            return start(broker)

        def fail(*args, **kwargs):
            raise OSError("synthetic spawn failure")

        monkeypatch.setattr(AIBroker, "start", capture)
        monkeypatch.setattr(executor_mod.subprocess, "Popen", fail)
        assert not Executor("test-ai").start_run(queued_run)
        assert len(brokers) == 1
        assert not brokers[0]._thread.is_alive()
        assert not Path(brokers[0].path).exists()

    def test_missing_report_dir_fails_cleanly(self, fake_popen, report_row, studio_tree):
        import shutil

        shutil.rmtree(studio_tree.reports_dir / report_row.slug)
        run = Run.objects.create(
            report=report_row, studio=studio_tree, slug=report_row.slug, status=Run.STARTING
        )
        ex = Executor("w1")
        assert ex.start_run(run) is False
        run.refresh_from_db()
        assert run.status == Run.ERROR
        assert "start_failed" in run.stderr_tail
        assert ex.running_count == 0
        # The failure landed in _meta.json where the registry finds it.
        from trellum.meta import read_meta

        meta = read_meta(str(studio_tree.output_dir / report_row.slug))
        assert meta.get("last_status") == "error"


class TestPublishToRemoteStorage:
    """A build is not done when the process exits — the output still has to
    reach the store the web process reads from."""

    def _start(self, fake_popen, queued_run) -> tuple[Executor, FakeProc]:
        ex = Executor("w1")
        ex.start_run(queued_run)
        return ex, fake_popen["procs"][-1]

    def test_local_backend_publishes_nothing(self, fake_popen, queued_run, settings, monkeypatch):
        from apps.core import storage

        settings.TRELLUM_STORAGE_BACKEND = "local"
        calls = []
        monkeypatch.setattr(storage, "publish_build", lambda *a: calls.append(a))
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(0)
        ex.tick()
        assert calls == []
        assert Run.objects.get(pk=queued_run.pk).status == Run.SUCCESS

    def test_successful_build_is_published_under_its_tenant_prefix(
        self, fake_popen, queued_run, settings, monkeypatch
    ):
        from apps.core import storage

        settings.TRELLUM_STORAGE_BACKEND = "s3"
        calls = []
        def publish(*args, before_activate):
            before_activate()
            calls.append(args)

        monkeypatch.setattr(storage, "publish_build", publish)
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(0)
        ex.tick()
        assert len(calls) == 1
        studio, slug, _output_dir, run_id = calls[0]
        assert (studio.pk, slug) == (queued_run.studio.pk, queued_run.slug)
        assert run_id == queued_run.pk
        assert Run.objects.get(pk=queued_run.pk).status == Run.SUCCESS

    def test_a_failed_publish_fails_the_run(
        self, fake_popen, queued_run, settings, monkeypatch
    ):
        """Output that only exists on this runner's disk is output nobody can
        open. Recording that as success produces a green report that 404s."""
        from apps.core import storage

        settings.TRELLUM_STORAGE_BACKEND = "s3"

        def boom(*_args, **_kwargs):
            raise RuntimeError("AccessDenied")

        monkeypatch.setattr(storage, "publish_build", boom)
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(0)
        ex.tick()

        run = Run.objects.get(pk=queued_run.pk)
        assert run.status == Run.ERROR
        # The build itself exited cleanly; the reason must say what went wrong.
        assert run.exit_code == 0
        assert "AccessDenied" in run.stderr_tail

    def test_a_failed_build_publishes_its_status_but_never_its_output(
        self, fake_popen, queued_run, settings, monkeypatch
    ):
        """The output directory of a failed run holds old and half-written
        files — publishing it would overwrite good objects. But the *status*
        must travel: the registry reads it from the bucket, and an error that
        stays on this runner's disk shows every web node the previous outcome
        forever."""
        from apps.core import storage

        settings.TRELLUM_STORAGE_BACKEND = "s3"
        builds, metas = [], []
        monkeypatch.setattr(storage, "publish_build", lambda *a: builds.append(a))
        monkeypatch.setattr(storage, "publish_meta", lambda *a: metas.append(a))
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(1)
        ex.tick()
        assert builds == []
        assert len(metas) == 1
        studio, slug, _output_dir = metas[0]
        assert (studio.pk, slug) == (queued_run.studio.pk, queued_run.slug)
        assert Run.objects.get(pk=queued_run.pk).status == Run.ERROR

    def test_a_successful_build_stamps_the_retention_clock(
        self, fake_popen, queued_run, settings, monkeypatch
    ):
        from apps.core import storage

        settings.TRELLUM_STORAGE_BACKEND = "s3"
        monkeypatch.setattr(storage, "publish_build", lambda *a, before_activate: before_activate())
        # This report's output was expired by retention at some point.
        Report.objects.filter(pk=queued_run.report_id).update(
            data_expired_at=timezone.now() - timedelta(days=1)
        )
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(0)
        ex.tick()

        queued_run.report.refresh_from_db()
        assert queued_run.report.last_built_at is not None
        # A rebuild is the way back from an expired report.
        assert queued_run.report.data_expired_at is None

    def test_the_local_backend_stamps_the_clock_too(self, fake_popen, queued_run, settings):
        """The clock is about the build having succeeded, not about where its
        output went — the default single-VM shape publishes nothing at all."""
        settings.TRELLUM_STORAGE_BACKEND = "local"
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(0)
        ex.tick()

        queued_run.report.refresh_from_db()
        assert queued_run.report.last_built_at is not None

    def test_a_failed_build_leaves_the_retention_clock_alone(
        self, fake_popen, queued_run, monkeypatch
    ):
        """The whole reason Report.last_built_at exists rather than a reading
        of _meta.json: a report failing every night must age out on schedule,
        not look freshly built each morning."""
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(1)
        ex.tick()

        queued_run.report.refresh_from_db()
        assert queued_run.report.last_built_at is None

    def test_a_failed_publish_leaves_the_retention_clock_alone(
        self, fake_popen, queued_run, settings, monkeypatch
    ):
        """Output nobody can reach is not a build. The run is downgraded to
        ERROR above, and the clock has to agree with that."""
        from apps.core import storage

        settings.TRELLUM_STORAGE_BACKEND = "s3"

        def boom(*_args, **_kwargs):
            raise RuntimeError("AccessDenied")

        monkeypatch.setattr(storage, "publish_build", boom)
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(0)
        ex.tick()

        queued_run.report.refresh_from_db()
        assert queued_run.report.last_built_at is None

    def test_a_failed_status_publish_does_not_mask_the_run_failure(
        self, fake_popen, queued_run, settings, monkeypatch
    ):
        from apps.core import storage

        settings.TRELLUM_STORAGE_BACKEND = "s3"

        def boom(*_args):
            raise RuntimeError("store down too")

        monkeypatch.setattr(storage, "publish_meta", boom)
        ex, proc = self._start(fake_popen, queued_run)
        proc.finish(1)
        ex.tick()
        run = Run.objects.get(pk=queued_run.pk)
        assert run.status == Run.ERROR
        assert run.exit_code == 1


class TestCompletionAndTimeouts:
    def _start(self, fake_popen, queued_run) -> tuple[Executor, FakeProc]:
        ex = Executor("w1")
        ex.start_run(queued_run)
        return ex, fake_popen["procs"][-1]

    def test_success_completion(self, fake_popen, queued_run):
        ex, proc = self._start(fake_popen, queued_run)
        # Write into the live log files, then let the process "exit".
        run = Run.objects.get(pk=queued_run.pk)
        Path(run.log_dir, "stdout.log").write_text("built ok\n", encoding="utf-8")
        proc.finish(0)
        ex.tick()
        run.refresh_from_db()
        assert run.status == Run.SUCCESS
        assert run.exit_code == 0
        assert "built ok" in run.stdout_tail
        assert run.finished_at is not None
        assert ex.running_count == 0
        # Live log dir is gone once tails are persisted.
        assert not Path(run.log_dir).exists()

    @pytest.mark.parametrize("reason", ["completed", "stop", "timeout"])
    def test_replaced_ai_socket_does_not_block_other_tenants(
        self, fake_popen, queued_run, other_studio, reason
    ):
        ex, proc = self._start(fake_popen, queued_run)
        other_studio.ensure_dirs()
        other_dir = other_studio.reports_dir / "other"
        other_dir.mkdir()
        (other_dir / "report.yaml").write_text("name: Other\n")
        (other_dir / "generator.py").write_text("# test stub\n")
        other_report = Report.objects.create(studio=other_studio, slug="other", name="Other")
        other_run = Run.objects.create(
            report=other_report, studio=other_studio, slug="other", status=Run.STARTING
        )
        assert ex.start_run(other_run)
        fake_popen["procs"][-1].finish(0)

        running = ex._procs[queued_run.pk]
        socket_path = Path(running.ai_broker.path)
        socket_path.unlink()
        socket_path.mkdir()
        if reason == "completed":
            proc.finish(0)
        elif reason == "stop":
            Run.objects.filter(pk=queued_run.pk).update(stop_requested=True)
        else:
            running.timeout_seconds = 1
            running.started_at = timezone.now() - timedelta(seconds=60)

        ex.tick()
        other_run.refresh_from_db()
        assert other_run.status == Run.SUCCESS
        if reason != "completed":
            assert signal.SIGTERM in proc.signals
            proc.finish(-signal.SIGTERM if os.name != "nt" else 1)
            ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == {
            "completed": Run.SUCCESS, "stop": Run.STOPPED, "timeout": Run.TIMEOUT
        }[reason]
        assert ex.running_count == 0

    def test_broker_cleanup_exception_does_not_prevent_stop(
        self, fake_popen, queued_run, monkeypatch, caplog
    ):
        ex, proc = self._start(fake_popen, queued_run)
        broker = ex._procs[queued_run.pk].ai_broker
        close = broker.close

        def broken_close():
            close()
            raise OSError("synthetic-private-detail")

        with monkeypatch.context() as patch:
            patch.setattr(broker, "close", broken_close)
            Run.objects.filter(pk=queued_run.pk).update(stop_requested=True)
            ex.tick()
            assert signal.SIGTERM in proc.signals
            proc.finish(-signal.SIGTERM if os.name != "nt" else 1)
            ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.STOPPED
        assert ex.running_count == 0
        assert "synthetic-private-detail" not in caplog.text

    def test_error_completion_writes_meta(self, fake_popen, queued_run, studio_tree):
        ex, proc = self._start(fake_popen, queued_run)
        run = Run.objects.get(pk=queued_run.pk)
        Path(run.log_dir, "stderr.log").write_text("Boom: bad query\n", encoding="utf-8")
        proc.finish(3)
        ex.tick()
        run.refresh_from_db()
        assert run.status == Run.ERROR
        assert "Boom" in run.stderr_tail
        from trellum.meta import read_meta

        assert read_meta(str(studio_tree.output_dir / run.slug)).get("last_status") == "error"

    def test_timeout_ladder_sigterm_then_kill(self, fake_popen, queued_run, caplog):
        ex, proc = self._start(fake_popen, queued_run)
        rp = ex._procs[queued_run.pk]
        rp.timeout_seconds = 10
        rp.started_at = timezone.now() - timedelta(seconds=60)

        ex.tick()  # over budget -> SIGTERM
        assert rp.timed_out is True
        assert not Path(rp.ai_broker.path).exists()
        assert signal.SIGTERM in proc.signals
        assert not proc.killed

        rp.sigterm_at = rp.sigterm_at - timedelta(seconds=10)  # grace elapsed
        ex.tick()
        assert proc.killed

        proc.finish(-signal.SIGKILL if os.name != "nt" else 1)
        ex.tick()
        run = Run.objects.get(pk=queued_run.pk)
        assert run.status == Run.TIMEOUT  # our intent beats exit-code archaeology
        signals = [r for r in caplog.records if getattr(r, "signal", None)]
        assert [r.signal for r in signals] == ["SIGTERM", "SIGKILL"]
        assert all(r.run_id == str(run.pk) and r.worker_id == ex.worker_id for r in signals)
        completion = next(r for r in caplog.records if getattr(r, "status", None) == Run.TIMEOUT)
        assert completion.levelname == "ERROR"
        assert completion.memory_allocation_mb == rp.memory_limit_mb
        assert completion.memory_cap_mb == rp.memory_cap_mb

    def test_stop_request_marks_stopped(self, fake_popen, queued_run, caplog):
        ex, proc = self._start(fake_popen, queued_run)
        Run.objects.filter(pk=queued_run.pk).update(stop_requested=True)
        broker = ex._procs[queued_run.pk].ai_broker
        ex.tick()  # picks up the flag -> SIGTERM
        assert not Path(broker.path).exists()
        assert signal.SIGTERM in proc.signals
        stop = next(r for r in caplog.records if getattr(r, "signal", None) == "SIGTERM")
        assert stop.reason == "stop requested"
        assert stop.run_id == str(queued_run.pk)
        proc.finish(-signal.SIGTERM if os.name != "nt" else 1)
        ex.tick()
        assert Run.objects.get(pk=queued_run.pk).status == Run.STOPPED

class TestMemory:
    def test_every_run_gets_the_runner_default_and_records_it(
        self, fake_popen, queued_run, settings
    ):
        settings.TRELLUM_DEFAULT_JOB_MEMORY_MB = 777
        settings.TRELLUM_JOB_MEMORY_ENFORCE = os.name != "nt"
        settings.TRELLUM_JOB_MEMORY_HEADROOM = 1.5
        ex = Executor("w1")
        ex.start_run(queued_run)
        running = ex._procs[queued_run.pk]
        assert running.memory_limit_mb == 777
        if os.name != "nt":
            assert running.memory_cap_mb == int(777 * 1.5)
            assert running.memory_cap_kind == "address space (RLIMIT_AS)"
        else:
            assert running.memory_cap_mb is None
            assert running.memory_cap_kind == "none (Windows)"
        settings.TRELLUM_JOB_MEMORY_HEADROOM = 4.0
        settings.TRELLUM_JOB_MEMORY_ENFORCE = False
        assert running.memory_cap_mb == (None if os.name == "nt" else int(777 * 1.5))
        queued_run.refresh_from_db()
        # Recorded on the run so a later change to the setting cannot
        # retroactively change what this build was admitted against.
        assert queued_run.memory_limit_mb == 777

    def test_memory_diagnostic_is_persisted_with_allocation_cap_and_peak(
        self, fake_popen, queued_run, studio_tree, settings, monkeypatch
    ):
        settings.TRELLUM_DEFAULT_JOB_MEMORY_MB = 512
        settings.TRELLUM_JOB_MEMORY_ENFORCE = os.name != "nt"
        settings.TRELLUM_JOB_MEMORY_HEADROOM = 2.0
        ex = Executor("w1")
        ex.start_run(queued_run)
        rp = ex._procs[queued_run.pk]
        rp.peak_memory_mb = 401
        settings.TRELLUM_DEFAULT_JOB_MEMORY_MB = 9999
        run = Run.objects.get(pk=queued_run.pk)
        long_trace = (
            "Traceback...\n" + "intermediate frame\n" * 90
            + "MemoryError\nConcreteFinalException: allocation failed"
        )
        Path(run.log_dir, "stderr.log").write_text(long_trace, encoding="utf-8")
        threads = []
        monkeypatch.setattr(
            executor_mod.threading, "Thread", lambda **kwargs: threads.append(kwargs)
        )
        fake_popen["procs"][-1].finish(1)
        ex.tick()

        run.refresh_from_db()
        from trellum.meta import read_meta

        error = read_meta(str(studio_tree.output_dir / run.slug)).get("last_error") or ""
        assert "MEMORY ALLOCATION FAILED" in run.stderr_tail
        assert "operator allocation 512 MB" in run.stderr_tail
        assert "observed peak 401 MB" in run.stderr_tail
        assert long_trace in run.stderr_tail
        assert error.startswith("MEMORY ALLOCATION FAILED:")
        assert "MEMORY ALLOCATION FAILED" in error
        assert "operator allocation 512 MB" in error
        assert threads == []
        if os.name == "nt":
            assert "no enforced hard cap" in error
        else:
            assert "applied address space (RLIMIT_AS) cap 1024 MB" in error
        assert error.endswith("ConcreteFinalException: allocation failed")

    def test_137_without_docker_oom_flag_is_not_oom(
        self, fake_popen, queued_run, studio_tree, monkeypatch
    ):
        ex = Executor("w1")
        ex.start_run(queued_run)
        run = Run.objects.get(pk=queued_run.pk)
        Path(run.log_dir, "stderr.log").write_text("terminated", encoding="utf-8")
        threads = []
        monkeypatch.setattr(
            executor_mod.threading, "Thread", lambda **kwargs: threads.append(kwargs)
        )
        fake_popen["procs"][-1].finish(137)
        ex.tick()
        run.refresh_from_db()
        assert run.status == Run.ERROR
        assert "consistent with SIGKILL" in run.stderr_tail
        assert "cause unknown" in run.stderr_tail
        from trellum.meta import read_meta

        error = read_meta(str(studio_tree.output_dir / run.slug)).get("last_error") or ""
        assert "cause unknown" in error
        assert "OOM" not in error
        assert threads == []

    def test_vertica_connection_loss_does_not_claim_oom(self, fake_popen, queued_run, studio_tree):
        ex = Executor("w1")
        ex.start_run(queued_run)
        run = Run.objects.get(pk=queued_run.pk)
        Path(run.log_dir, "stderr.log").write_text(
            "Connection closed by Vertica", encoding="utf-8"
        )
        fake_popen["procs"][-1].finish(1)
        ex.tick()
        run.refresh_from_db()
        assert run.status == Run.ERROR
        assert "cause is unconfirmed" in run.stderr_tail
        assert "operator allocation" in run.stderr_tail
        assert "TRELLUM_DEFAULT_JOB_MEMORY_MB" in run.stderr_tail
        assert "observed peak unavailable" in run.stderr_tail
        assert "OOM" not in run.stderr_tail

    def test_memory_note_reports_no_cap_when_enforcement_is_disabled(self):
        proc = RunningProc(
            run_id="a", slug="s", studio_id=1, process=None,
            started_at=timezone.now(), stdout_path="", stderr_path="",
            run_dir="", output_dir="", memory_limit_mb=512,
            memory_cap_kind="none (enforcement disabled)",
        )
        note = executor_mod._memory_note(proc)
        assert "operator allocation 512 MB" in note
        assert "TRELLUM_DEFAULT_JOB_MEMORY_MB" in note
        assert "no enforced hard cap" in note
        assert "observed peak unavailable" in note

    @pytest.mark.skipif(os.name == "nt", reason="preexec_fn is POSIX-only")
    def test_rlimit_is_applied_with_headroom(
        self, fake_popen, queued_run, settings, monkeypatch
    ):
        settings.TRELLUM_DEFAULT_JOB_MEMORY_MB = 1000
        settings.TRELLUM_JOB_MEMORY_HEADROOM = 2.0
        settings.TRELLUM_JOB_MEMORY_ENFORCE = True
        Executor("w1").start_run(queued_run)

        preexec = fake_popen["procs"][-1].kwargs.get("preexec_fn")
        assert preexec is not None, "no memory cap was applied to the child"

        import resource

        applied: dict = {}
        monkeypatch.setattr(
            resource,
            "setrlimit",
            lambda which, limits: applied.update(which=which, limits=limits),
        )

        preexec()  # this is what the child runs between fork and exec

        assert applied["which"] == resource.RLIMIT_AS
        # 1000 MB declared x 2.0 headroom
        assert applied["limits"] == (2000 * 1024 * 1024, 2000 * 1024 * 1024)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX-only")
    def test_the_cap_actually_binds_a_real_child(self, queued_run, settings, tmp_path):
        """End-to-end proof the preexec_fn reaches a real process: a child
        given a tiny cap cannot allocate past it."""
        import subprocess as real_subprocess
        import sys

        cap_bytes = 64 * 1024 * 1024
        proc = real_subprocess.run(
            [sys.executable, "-c", "bytearray(256 * 1024 * 1024)"],
            preexec_fn=executor_mod._memory_limit_preexec(cap_bytes),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode != 0
        assert "MemoryError" in proc.stderr

    @pytest.mark.skipif(os.name == "nt", reason="preexec_fn is POSIX-only")
    def test_enforcement_can_be_switched_off(self, fake_popen, queued_run, settings):
        settings.TRELLUM_JOB_MEMORY_ENFORCE = False
        Executor("w1").start_run(queued_run)
        assert "preexec_fn" not in fake_popen["procs"][-1].kwargs

    def test_peak_memory_is_sampled_and_persisted(self, fake_popen, queued_run, monkeypatch):
        ex, = (Executor("w1"),)
        ex.start_run(queued_run)
        proc = fake_popen["procs"][-1]

        readings = iter([120, 640, 300])
        monkeypatch.setattr(
            executor_mod, "read_peak_rss_mb", lambda pid: next(readings, None)
        )

        ex.tick()
        ex.tick()
        ex.tick()
        proc.finish(0)
        ex.tick()

        queued_run.refresh_from_db()
        # The high-water mark survives, not the last reading.
        assert queued_run.peak_memory_mb == 640

    def test_memory_error_gets_an_actionable_message(
        self, fake_popen, queued_run, studio_tree, settings
    ):
        settings.TRELLUM_DEFAULT_JOB_MEMORY_MB = 512
        ex = Executor("w1")
        ex.start_run(queued_run)
        proc = fake_popen["procs"][-1]

        run = Run.objects.get(pk=queued_run.pk)
        Path(run.log_dir, "stderr.log").write_text(
            "Traceback...\nMemoryError\n", encoding="utf-8"
        )
        proc.finish(1)
        ex.tick()

        from trellum.meta import read_meta

        meta = read_meta(str(studio_tree.output_dir / run.slug))
        error = meta.get("last_error") or ""
        assert "MEMORY ALLOCATION FAILED" in error
        assert "512 MB" in error
        assert "TRELLUM_DEFAULT_JOB_MEMORY_MB" in error


class FakeSandboxProc:
    termination_confirmed = True
    """Popen-shaped stand-in for a sandbox container (mirrors SandboxProc)."""

    pid = None

    def __init__(self, container_id="cont-123"):
        self.container_id = container_id
        self._rc = None
        self._oom = False
        self.signals: list = []
        self.killed = False
        self.cleaned = False

    def poll(self):
        return self._rc

    def send_signal(self, sig):
        self.signals.append(sig)

    def kill(self):
        self.killed = True

    @property
    def oom_killed(self):
        return self._oom

    def peak_rss_mb(self):
        return 123

    def cleanup(self):
        self.cleaned = True

    def finish(self, code, oom=False):
        self._rc = code
        self._oom = oom


class FakeSandbox:
    def __init__(self, proc=None, error=None):
        self._proc = proc or FakeSandboxProc()
        self._error = error
        self.started = []

    def start(self, **kwargs):
        self.started.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._proc


@pytest.mark.django_db
class TestSandboxMode:
    """Docker-mode spawn: the Executor drives the container facade instead of
    Popen. The suite default is TRELLUM_SANDBOX=off, so this class opts in."""

    def _executor_with(self, sandbox):
        ex = Executor("w1")
        ex._get_sandbox = lambda: sandbox  # type: ignore[method-assign]
        return ex

    @pytest.fixture(autouse=True)
    def _docker_mode(self, settings):
        settings.TRELLUM_SANDBOX = "docker"
        settings.TRELLUM_SANDBOX_CPUS = 1.0

    @pytest.fixture(autouse=True, params=["report", "article", "presentation"])
    def _content_kind(self, request, report_row, studio_tree):
        """The same run lifecycle must cover reports and both analysis formats."""
        import yaml

        if request.param == "report":
            return
        directory = studio_tree.reports_dir / report_row.slug
        config = {**report_row.config, "kind": "analysis", "format": request.param}
        report_row.kind = Report.KIND_ANALYSIS
        report_row.config = config
        report_row.save(update_fields=["kind", "config"])
        (directory / "report.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        (directory / "generator.py").unlink()
        if request.param == "article":
            (directory / "content.md").write_text("## Findings\n\nEvidence.", encoding="utf-8")
        else:
            (directory / "slides.yaml").write_text(
                "version: 1\nslides:\n- id: findings\n  layout: text\n  title: Findings\n  text: Evidence.\n",
                encoding="utf-8",
            )
        (directory / "evidence").mkdir()
        (directory / "evidence" / "snapshot.png").write_bytes(b"copied evidence")

    def test_start_uses_sandbox_not_popen(self, fake_popen, queued_run):
        sandbox = FakeSandbox()
        ex = self._executor_with(sandbox)
        assert ex.start_run(queued_run) is True

        # No subprocess was spawned; the container carries the work.
        assert fake_popen.get("procs", []) == []
        assert sandbox.started, "sandbox.start was not called"
        # The flags the container runs are the shared build flags.
        assert "--no-serve" in sandbox.started[0]["cmd_flags"]
        assert "--production" in sandbox.started[0]["cmd_flags"]
        options = sandbox.started[0]
        assert options["env"]["BI_STORAGE_BACKEND"] == "local"
        assert options["output_dir"] == str(queued_run.studio.output_dir / f".build-{queued_run.pk}")
        assert options["cmd_flags"][-2:] == ["--output", options["output_dir"]]
        source = queued_run.studio.reports_dir / queued_run.slug
        copied = Path(options["run_report_dir"])
        for path in source.rglob("*"):
            if path.is_file():
                assert (copied / path.relative_to(source)).read_bytes() == path.read_bytes()

        run = Run.objects.get(pk=queued_run.pk)
        assert run.status == Run.RUNNING
        assert run.container_id == "cont-123"
        assert run.pid is None

    def test_oom_flag_maps_to_oom_killed(self, fake_popen, queued_run, studio_tree):
        proc = FakeSandboxProc()
        ex = self._executor_with(FakeSandbox(proc=proc))
        ex.start_run(queued_run)
        run = Run.objects.get(pk=queued_run.pk)
        long_trace = "MemoryError misleading diagnostic\n" + "frame\n" * 90 + "FinalContainerError: OOM"
        Path(run.log_dir, "stderr.log").write_text(long_trace, encoding="utf-8")
        proc.finish(137, oom=True)
        ex.tick()
        run.refresh_from_db()
        assert run.status == Run.OOM_KILLED
        assert "CONTAINER OOM" in run.stderr_tail
        assert "MEMORY ALLOCATION FAILED" not in run.stderr_tail
        assert long_trace in run.stderr_tail
        from trellum.meta import read_meta

        error = read_meta(str(studio_tree.output_dir / run.slug)).get("last_error") or ""
        assert error.startswith("CONTAINER OOM: Docker reported an out-of-memory kill.")
        assert "FinalContainerError: OOM" in error
        assert "exceeding its memory cap" not in error
        assert proc.cleaned is True  # container was removed

    def test_success_records_peak_and_cleans_up(self, fake_popen, queued_run):
        proc = FakeSandboxProc()
        ex = self._executor_with(FakeSandbox(proc=proc))
        ex.start_run(queued_run)
        run = Run.objects.get(pk=queued_run.pk)
        Path(run.log_dir, "stdout.log").write_text("ok\n", encoding="utf-8")
        # peak sampled off the facade while running
        ex.tick()
        proc.finish(0)
        ex.tick()
        run.refresh_from_db()
        assert run.status == Run.SUCCESS
        assert run.peak_memory_mb == 123
        assert proc.cleaned is True

    def test_inspection_outage_keeps_live_run_and_allows_stop(self, fake_popen, queued_run):
        from apps.runner.sandbox import SandboxProc

        class FlakyContainer:
            id = "cont-outage"
            attrs = {"State": {"Running": True}}
            failed = False
            removed = False
            killed = []

            def reload(self):
                if not self.failed:
                    self.failed = True
                    raise requests.exceptions.ReadTimeout("slow daemon")

            def stats(self, stream=False):
                return {"memory_stats": {"max_usage": 0}}

            def kill(self, signal=None):
                self.killed.append(signal or "SIGKILL")

            def remove(self, force=False):
                self.removed = True

        container = FlakyContainer()
        proc = SandboxProc(container, run_id=str(queued_run.pk))
        ex = self._executor_with(FakeSandbox(proc=proc))
        ex.start_run(queued_run)

        Run.objects.filter(pk=queued_run.pk).update(stop_requested=True)
        ex.tick()
        run = Run.objects.get(pk=queued_run.pk)
        assert queued_run.pk in ex._procs
        assert run.status == Run.RUNNING
        assert not container.removed
        assert container.killed == ["SIGTERM"]

        container.attrs["State"] = {"Running": False, "ExitCode": 143, "OOMKilled": False}
        ex.tick()
        run.refresh_from_db()
        assert queued_run.pk not in ex._procs
        assert run.status == Run.STOPPED
        assert container.removed

    def test_timeout_escalates_during_inspection_outage_until_terminal(
        self, fake_popen, queued_run
    ):
        from apps.runner.sandbox import SandboxProc

        class UnavailableContainer:
            id = "cont-timeout-outage"
            attrs = {"State": {"Running": True}}
            removed = False
            killed = []

            def reload(self):
                raise requests.exceptions.ConnectionError("daemon unavailable")

            def stats(self, stream=False):
                return {"memory_stats": {"max_usage": 0}}

            def kill(self, signal=None):
                self.killed.append(signal or "SIGKILL")

            def remove(self, force=False):
                self.removed = True

        container = UnavailableContainer()
        proc = SandboxProc(container, run_id=str(queued_run.pk))
        ex = self._executor_with(FakeSandbox(proc=proc))
        ex.start_run(queued_run)
        running = ex._procs[queued_run.pk]
        running.timeout_seconds = 10
        running.started_at = timezone.now() - timedelta(seconds=60)

        ex.tick()
        assert queued_run.pk in ex._procs
        assert container.killed == ["SIGTERM"]
        assert not container.removed
        run = Run.objects.get(pk=queued_run.pk)
        assert run.status == Run.RUNNING

        running.sigterm_at = timezone.now() - timedelta(seconds=10)
        ex.tick()
        assert queued_run.pk in ex._procs
        assert container.killed == ["SIGTERM", "SIGKILL"]
        assert not container.removed
        run.refresh_from_db()
        assert run.status == Run.RUNNING

        container.reload = lambda: None
        container.attrs["State"] = {"Running": False, "ExitCode": 137, "OOMKilled": False}
        ex.tick()
        run.refresh_from_db()
        assert queued_run.pk not in ex._procs
        assert run.status == Run.TIMEOUT
        assert container.removed

    def test_start_failure_frees_the_slot(self, fake_popen, queued_run):
        from apps.runner.sandbox import SandboxError

        ex = self._executor_with(FakeSandbox(error=SandboxError("daemon down")))
        assert ex.start_run(queued_run) is False
        run = Run.objects.get(pk=queued_run.pk)
        assert run.status == Run.ERROR
        assert ex.running_count == 0

    def test_timeout_ladder_drives_the_container(self, fake_popen, queued_run):
        proc = FakeSandboxProc()
        ex = self._executor_with(FakeSandbox(proc=proc))
        ex.start_run(queued_run)
        rp = ex._procs[queued_run.pk]
        rp.timeout_seconds = 10
        rp.started_at = timezone.now() - timedelta(seconds=60)
        ex.tick()
        assert signal.SIGTERM in proc.signals
        rp.sigterm_at = rp.sigterm_at - timedelta(seconds=10)
        ex.tick()
        assert proc.killed is True


class TestCapacity:
    def test_budget_accounting_reserves_declared_memory(self):
        ex = Executor("w1", max_concurrent=10, memory_budget_mb=1000)
        assert ex.can_admit(600) is True
        ex._procs["a"] = RunningProc(
            run_id="a", slug="s", studio_id=1, process=None,
            started_at=timezone.now(), stdout_path="", stderr_path="",
            run_dir="", output_dir="", memory_limit_mb=600,
        )
        assert ex.reserved_memory_mb == 600
        assert ex.can_admit(600) is False
        assert ex.can_admit(400) is True

    def test_count_ceiling_still_applies_under_a_budget(self):
        ex = Executor("w1", max_concurrent=1, memory_budget_mb=100_000)
        ex._procs["a"] = RunningProc(
            run_id="a", slug="s", studio_id=1, process=None,
            started_at=timezone.now(), stdout_path="", stderr_path="",
            run_dir="", output_dir="", memory_limit_mb=10,
        )
        assert ex.can_admit(10) is False

    def test_no_budget_means_count_only(self):
        ex = Executor("w1", max_concurrent=3, memory_budget_mb=0)
        assert ex.can_admit(999_999) is True
        assert ex.exceeds_budget(999_999) is False

    def test_exceeds_budget_detects_the_impossible_run(self):
        ex = Executor("w1", memory_budget_mb=1000)
        assert ex.exceeds_budget(1001) is True
        assert ex.exceeds_budget(1000) is False


class TestPeakRssReader:
    def test_returns_none_when_proc_is_unavailable(self):
        # PID 0 has no /proc entry on any platform we run on.
        assert executor_mod.read_peak_rss_mb(0) is None

    @pytest.mark.skipif(
        not os.path.isdir("/proc/self"), reason="requires Linux procfs"
    )
    def test_reads_our_own_high_water_mark_on_linux(self):
        mb = executor_mod.read_peak_rss_mb(os.getpid())
        assert mb is not None and mb > 0

    @pytest.mark.skipif(sys.platform != "win32", reason="requires Windows")
    def test_reads_our_own_peak_working_set_on_windows(self):
        mb = executor_mod.read_peak_rss_mb(os.getpid())
        assert mb is not None and mb > 0


class TestTimeouts:
    def test_every_run_gets_the_runner_default(self, fake_popen, queued_run):
        ex = Executor("w1", default_timeout=42)
        ex.start_run(queued_run)
        assert ex._procs[queued_run.pk].timeout_seconds == 42


@pytest.mark.django_db(transaction=True)  # the attribution thread has its own connection
class TestDataSourcePreflight:
    """A report whose sources cannot connect yet never spawns; a build that
    failed on a source says which one."""

    @pytest.fixture
    def blocked_report(self, report_row):
        from apps.datasources.models import RepoDataSource

        RepoDataSource.objects.create(
            studio=report_row.studio, name="warehouse", type="postgres",
            config={"host": "db.internal"}, source_file="data-sources/config.yaml",
        )
        report_row.config = {**report_row.config, "data_sources": ["warehouse", "ghost"]}
        report_row.save(update_fields=["config"])
        return report_row

    def test_blocked_report_never_spawns(self, fake_popen, blocked_report, studio_tree):
        from trellum.meta import read_meta

        run = Run.objects.create(
            report=blocked_report, studio=studio_tree, slug=blocked_report.slug,
            status=Run.STARTING,
        )
        ex = Executor("w1")
        assert ex.start_run(run) is False
        assert "procs" not in fake_popen
        assert ex.running_count == 0
        run.refresh_from_db()
        assert run.status == Run.ERROR
        assert run.finished_at is not None and run.exit_code is None
        assert run.stderr_tail.splitlines() == [
            "Waiting for data source 'warehouse': missing: user, password",
            "Waiting for data source 'ghost': not declared in the repository and not configured",
        ]
        meta = read_meta(str(studio_tree.output_dir / run.slug))
        assert meta["last_status"] == "error"
        assert meta["last_error"].startswith("Waiting for data source 'warehouse'")
        assert meta["blocked_by"] == ["warehouse", "ghost"]

    @pytest.fixture
    def bound_report(self, report_row):
        from apps.datasources.models import DataSource

        report_row.config = {**report_row.config, "data_sources": ["warehouse"]}
        report_row.save(update_fields=["config"])
        return DataSource.objects.create(
            studio=report_row.studio, name="warehouse", type="postgres",
            config={"host": "h"}, credentials={"user": "u", "password": "p"},
        )

    def _fail_with(self, fake_popen, queued_run, monkeypatch, outcome, check=None):
        import apps.datasources.testing as testing_mod

        monkeypatch.setattr(testing_mod, "test_datasource", check or (lambda ds: outcome))
        # The attribution thread is fire-and-forget; wrap it so tests can wait
        # for it to finish instead of polling or sleeping.
        self.attribution_done = threading.Event()
        original = Executor._attribute_failure

        def tracked(executor, run_id, output_dir):
            try:
                original(executor, run_id, output_dir)
            finally:
                self.attribution_done.set()

        monkeypatch.setattr(Executor, "_attribute_failure", tracked)
        ex = Executor("w1")
        ex.start_run(queued_run)
        run = Run.objects.get(pk=queued_run.pk)
        Path(run.log_dir, "stderr.log").write_text("Traceback: KeyError\n", encoding="utf-8")
        fake_popen["procs"][-1].finish(1)
        ex.tick()
        run.refresh_from_db()
        return run

    def _wait_for_attribution(self):
        assert self.attribution_done.wait(10), "attribution thread did not finish"

    @staticmethod
    def _gated_check(outcome):
        """A data source check that blocks until the test releases it."""
        entered, release = threading.Event(), threading.Event()

        def check(ds):
            entered.set()
            assert release.wait(10), "test never released the check"
            return outcome

        return check, entered, release

    def test_a_stale_failure_is_rechecked_before_blocking(
        self, fake_popen, queued_run, bound_report, monkeypatch
    ):
        import apps.datasources.testing as testing_mod

        bound_report.last_check_at = timezone.now()
        bound_report.last_check_ok = False
        bound_report.last_check_error = "refused"
        bound_report.save()
        monkeypatch.setattr(testing_mod, "test_datasource", lambda ds: (True, "Connected."))
        assert Executor("w1").start_run(queued_run) is True
        assert fake_popen["procs"]
        bound_report.refresh_from_db()
        assert bound_report.last_check_ok is True

        # Failing again, and still failing on re-check: held, with the fresh reason.
        bound_report.last_check_ok = False
        bound_report.save()
        monkeypatch.setattr(testing_mod, "test_datasource", lambda ds: (False, "still refused"))
        again = Run.objects.create(
            report=queued_run.report, studio=queued_run.studio, slug=queued_run.slug,
            status=Run.STARTING,
        )
        assert Executor("w1").start_run(again) is False
        again.refresh_from_db()
        assert again.stderr_tail == "Waiting for data source 'warehouse': still refused"

    def test_failing_followup_check_is_secondary_evidence(
        self, fake_popen, queued_run, bound_report, studio_tree, monkeypatch
    ):
        from trellum.meta import read_meta
        from apps.datasources.status import source_failure

        run = self._fail_with(fake_popen, queued_run, monkeypatch, (False, "refused"))
        assert run.status == Run.ERROR
        self._wait_for_attribution()
        run.refresh_from_db()
        assert run.stderr_tail.startswith("BUILD FAILED:")
        assert "Traceback: KeyError\n" in run.stderr_tail
        assert "Subsequent data source check for 'warehouse' failed: refused." in run.stderr_tail
        assert "This does not establish the cause of the build failure." in run.stderr_tail
        assert source_failure(run.stderr_tail) is None
        meta = read_meta(str(studio_tree.output_dir / run.slug))
        assert meta["last_error"].startswith("BUILD FAILED:")
        assert meta["last_error"].endswith("Traceback: KeyError\n")
        assert meta["blocked_by"] == []
        bound_report.refresh_from_db()
        assert bound_report.last_check_ok is False
        assert bound_report.last_check_error == "refused"

    def test_passing_check_leaves_the_error_alone(
        self, fake_popen, queued_run, bound_report, monkeypatch
    ):
        run = self._fail_with(fake_popen, queued_run, monkeypatch, (True, "Connected."))
        self._wait_for_attribution()  # the thread's last step is deciding NOT to rewrite
        run.refresh_from_db()
        assert run.stderr_tail.endswith("Traceback: KeyError\n")
        assert "Subsequent data source check" not in run.stderr_tail
        bound_report.refresh_from_db()
        assert bound_report.last_check_ok is True

    def test_the_tick_does_not_wait_on_a_slow_check(
        self, fake_popen, queued_run, bound_report, monkeypatch
    ):
        check, entered, release = self._gated_check((False, "slow refusal"))
        try:
            # The check blocks until released, so if the tick waited on it this
            # would hang to the gate's timeout and the check assertion would fail.
            run = self._fail_with(fake_popen, queued_run, monkeypatch, None, check=check)
            assert not self.attribution_done.is_set()
            assert run.status == Run.ERROR and run.stderr_tail.endswith("Traceback: KeyError\n")
            assert entered.wait(10), "the check never started in the background"
        finally:
            release.set()
        self._wait_for_attribution()
        assert (
            "Subsequent data source check for 'warehouse' failed: slow refusal"
            in Run.objects.get(pk=run.pk).stderr_tail
        )

    def test_a_newer_run_keeps_its_own_error(
        self, fake_popen, queued_run, bound_report, monkeypatch
    ):
        check, entered, release = self._gated_check((False, "slow refusal"))
        try:
            run = self._fail_with(fake_popen, queued_run, monkeypatch, None, check=check)
            assert entered.wait(10), "the check never started in the background"
            Run.objects.create(
                report=queued_run.report, studio=queued_run.studio, slug=queued_run.slug,
            )
        finally:
            release.set()
        self._wait_for_attribution()
        run.refresh_from_db()
        assert run.stderr_tail.endswith("Traceback: KeyError\n")
        assert "Subsequent data source check" not in run.stderr_tail


class TestMetaWriteIsAtomic:
    """The runner's attribution thread rewrites _meta.json while the portal
    reads it; a reader must never see a truncated or half-written file."""

    def test_a_concurrent_reader_never_sees_a_partial_file(self, tmp_path):
        from trellum.meta import read_meta, write_meta

        out = str(tmp_path)
        write_meta(out, {"last_error": "x"})
        done = threading.Event()
        failures: list[BaseException] = []
        reads = 0

        def reader():
            nonlocal reads
            try:
                while not done.is_set():
                    meta = read_meta(out)  # json.loads raises on a partial file
                    assert meta["schema_version"] and meta["last_error"]
                    reads += 1
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                failures.append(exc)

        thread = threading.Thread(target=reader)
        thread.start()
        try:
            for i in range(300):
                # Growing payloads make a truncate-then-write window wide.
                write_meta(out, {"last_error": "e" * (1 + i * 200), "n": i})
        finally:
            done.set()
            thread.join(30)
        assert not thread.is_alive()
        assert failures == []
        assert reads > 0
        final = read_meta(out)
        assert final["n"] == 299 and len(final["last_error"]) == 1 + 299 * 200

    def test_no_temporary_files_are_left_behind(self, tmp_path):
        from trellum.meta import write_meta

        write_meta(str(tmp_path), {"a": 1})
        write_meta(str(tmp_path), {"b": 2})
        assert [p.name for p in tmp_path.iterdir()] == ["_meta.json"]

    def test_the_file_stays_readable_by_other_users(self, tmp_path):
        # mkstemp creates 0600; the portal may read a sandboxed build's output
        # as a different user.
        from trellum.meta import write_meta

        meta = tmp_path / "_meta.json"
        write_meta(str(tmp_path), {"a": 1})
        assert meta.stat().st_mode & 0o777 == 0o644
        meta.chmod(0o664)
        write_meta(str(tmp_path), {"b": 2})
        assert meta.stat().st_mode & 0o777 == 0o664


class TestRecoveryIntegration:
    def _start(self, queued_run, fake_popen):
        ex = Executor("w1")
        assert ex.start_run(queued_run)
        return ex, ex._procs[queued_run.pk], fake_popen["procs"][-1]

    def test_sixty_minute_default_and_explicit_override(self, queued_run, fake_popen):
        ex, proc, child = self._start(queued_run, fake_popen)
        assert proc.timeout_seconds == 3600
        assert Executor("custom", default_timeout=1800).default_timeout == 1800
        assert child.kwargs["start_new_session"] is True

    def test_failed_build_preserves_successful_artifact(self, queued_run, fake_popen):
        destination = queued_run.studio.output_dir / queued_run.slug
        destination.mkdir(parents=True)
        (destination / "index.html").write_text("last success")
        ex, proc, child = self._start(queued_run, fake_popen)
        Path(proc.output_dir, "index.html").write_text("partial new build")
        child.finish(1)
        ex.tick()
        assert (destination / "index.html").read_text() == "last success"
        assert not Path(proc.output_dir).exists()

    @pytest.mark.parametrize("quarantine_busy", [False, True])
    def test_stop_after_worker_claim_finishes_before_spawn(
        self, queued_run, fake_popen, monkeypatch, quarantine_busy,
    ):
        from apps.orgs import quotas
        from apps.reports import quarantine
        from apps.runner.management.commands.runworker import Command
        from apps.runner.services import enqueue, request_stop

        queued_run.status = Run.QUEUED
        queued_run.save(update_fields=["status"])
        ex = Executor("claiming-worker")
        launch = ex.start_run
        safety = quarantine.admission_lock

        def busy(_studio_id):
            raise quarantine.QuarantineBusy

        def stop_after_claim(run):
            assert run.status == Run.STARTING
            assert request_stop(run.report)
            if quarantine_busy:
                monkeypatch.setattr(quarantine, "admission_lock", busy)
            return launch(run)

        monkeypatch.setattr(ex, "start_run", stop_after_claim)
        Command()._try_claim(ex, queued_run.pk, quotas)

        queued_run.refresh_from_db()
        assert queued_run.status == Run.STOPPED
        assert queued_run.termination_confirmed is True
        assert queued_run.finished_at is not None
        assert queued_run.diagnostics["recovery"]["reason"] == "cancelled"
        assert not fake_popen.get("procs")

        monkeypatch.setattr(quarantine, "admission_lock", safety)
        monkeypatch.setattr(ex, "start_run", launch)
        assert enqueue(queued_run.report) == "queued"
        next_run = Run.objects.get(report=queued_run.report, status=Run.QUEUED)
        assert Command()._try_claim(ex, next_run.pk, quotas)
        proc = ex._procs[next_run.pk]
        assert not Path(proc.output_dir, "index.html").exists()
        Path(proc.output_dir, "index.html").write_text("new report")
        fake_popen["procs"][-1].finish(0)
        ex.tick()
        next_run.refresh_from_db()
        assert next_run.status == Run.SUCCESS

    @pytest.mark.parametrize("change", ["different_owner", "different_slug", "fenced"])
    def test_stale_worker_claim_has_no_spawn_authority(self, queued_run, fake_popen, change):
        ex = Executor("original")
        queued_run.status = Run.STARTING
        queued_run.worker_id = ex.worker_id
        queued_run.save(update_fields=["status", "worker_id"])
        changes = {
            "different_owner": {"worker_id": "replacement"},
            "different_slug": {"slug": "replacement"},
            "fenced": {"diagnostics": {"cause": "worker_outcome_unconfirmed"}},
        }
        Run.objects.filter(pk=queued_run.pk).update(**changes[change])

        assert not ex.start_run(queued_run)
        assert not fake_popen.get("procs")
        queued_run.refresh_from_db()
        assert queued_run.status == Run.STARTING
        for key, value in changes[change].items():
            assert getattr(queued_run, key) == value

    def test_stop_during_setup_cleans_staging_without_spawning(self, queued_run, fake_popen, monkeypatch):
        from apps.datasources import materialize
        from apps.runner.services import request_stop

        prepare = materialize.materialize

        def stop_during_setup(*args, **kwargs):
            assert request_stop(queued_run.report)
            return prepare(*args, **kwargs)

        monkeypatch.setattr(materialize, "materialize", stop_during_setup)
        assert not Executor("setup-worker").start_run(queued_run)
        queued_run.refresh_from_db()
        assert queued_run.status == Run.STOPPED
        assert queued_run.termination_confirmed is True
        assert not fake_popen.get("procs")
        assert not executor_mod.live_log_dir(queued_run.pk).exists()
        assert not (queued_run.studio.output_dir / f".build-{queued_run.pk}").exists()

    @pytest.mark.parametrize("stop", ["database", "local"])
    def test_cancelled_clean_exit_keeps_previous_build(self, queued_run, fake_popen, stop):
        from apps.runner.services import enqueue, request_stop

        destination = queued_run.studio.output_dir / queued_run.slug
        destination.mkdir(parents=True)
        (destination / "index.html").write_text("last success")
        ex, proc, child = self._start(queued_run, fake_popen)
        Path(proc.output_dir, "index.html").write_text("cancelled output")
        if stop == "database":
            assert request_stop(queued_run.report)
        else:
            ex.stop_all()
        child.finish(0)
        ex.tick()

        queued_run.refresh_from_db()
        assert queued_run.status == Run.STOPPED
        assert queued_run.termination_confirmed is True
        assert (destination / "index.html").read_text() == "last success"
        assert not Path(proc.output_dir).exists()
        assert not Path(proc.run_dir).exists()

        assert enqueue(queued_run.report) == "queued"
        next_run = Run.objects.get(report=queued_run.report, status=Run.QUEUED)
        next_executor, next_proc, next_child = self._start(next_run, fake_popen)
        assert next_proc.output_dir != proc.output_dir
        assert not Path(next_proc.output_dir, "index.html").exists()
        Path(next_proc.output_dir, "index.html").write_text("next successful build")
        next_child.finish(0)
        next_executor.tick()

        next_run.refresh_from_db()
        assert next_run.status == Run.SUCCESS
        assert (destination / "index.html").read_text() == "next successful build"

    @pytest.mark.parametrize("lost", ["missing", "different_worker", "fenced", "newer_success"])
    def test_lost_attempt_does_not_replace_published_files(self, queued_run, fake_popen, lost):
        destination = queued_run.studio.output_dir / queued_run.slug
        destination.mkdir(parents=True)
        (destination / "index.html").write_text("last success")
        ex, proc, child = self._start(queued_run, fake_popen)
        Path(proc.output_dir, "index.html").write_text("old output")
        if lost == "missing":
            Run.objects.filter(pk=queued_run.pk).delete()
        elif lost == "different_worker":
            Run.objects.filter(pk=queued_run.pk).update(worker_id="replacement")
        elif lost == "fenced":
            from apps.runner.management.commands.runworker import Command

            Command()._recover_stale_runs(recover_sandboxes=False)
        elif lost == "newer_success":
            Run.objects.create(
                report=queued_run.report, studio=queued_run.studio, slug=queued_run.slug,
                status=Run.SUCCESS,
            )
        child.finish(0)
        ex.tick()

        assert (destination / "index.html").read_text() == "last success"
        assert not Path(proc.output_dir).exists()
        assert ex.running_count == 0
        if lost != "missing":
            queued_run.refresh_from_db()
            assert queued_run.status != Run.SUCCESS

    @pytest.mark.parametrize("interrupt", ["stop", "quarantine", "worker_loss", "missing"])
    def test_remote_upload_rechecks_before_changing_served_output(
        self, queued_run, fake_popen, monkeypatch, interrupt,
    ):
        from apps.core import storage
        from apps.reports.models import SourceQuarantine
        from apps.runner.management.commands.runworker import Command
        from apps.runner.services import request_stop

        ex, proc, child = self._start(queued_run, fake_popen)
        shared = {"metadata": "last success", "pointer": "last success"}
        uploads = []

        def upload(output, prefix):
            uploads.append(prefix)
            if interrupt == "stop":
                assert request_stop(queued_run.report)
            elif interrupt == "quarantine":
                SourceQuarantine.objects.create(
                    studio_identity=queued_run.studio_id, slug=queued_run.slug,
                    repository_identity="demo", configuration_generation=1,
                    source_path=f"reports/{queued_run.slug}", attempt_identity=uuid4(),
                )
            elif interrupt == "worker_loss":
                Command()._recover_stale_runs(recover_sandboxes=False)
            else:
                Run.objects.filter(pk=queued_run.pk).delete()

        monkeypatch.setattr(storage, "is_remote", lambda: True)
        monkeypatch.setattr(storage, "_s3", lambda: SimpleNamespace(publish=upload))
        monkeypatch.setattr(storage, "_publish_meta_file", lambda *args: shared.update(metadata="late"))
        monkeypatch.setattr(storage, "_put_pointer", lambda *args: shared.update(pointer="late"))
        monkeypatch.setattr(storage, "_prune_remote_builds", lambda *args, **kwargs: None)

        child.finish(0)
        ex.tick()

        assert len(uploads) == 1
        assert shared == {"metadata": "last success", "pointer": "last success"}
        assert not Path(proc.output_dir).exists()
        assert ex.running_count == 0
        if interrupt != "missing":
            queued_run.refresh_from_db()
            assert queued_run.status == (Run.ERROR if interrupt == "worker_loss" else Run.STOPPED)

    def test_committing_report_keeps_its_admission_fence_during_worker_loss(
        self, queued_run, fake_popen, monkeypatch,
    ):
        from apps.core import storage
        from apps.runner.management.commands.runworker import Command
        from apps.runner.services import enqueue, request_stop

        ex, proc, child = self._start(queued_run, fake_popen)
        checked = []

        def publish(*args, before_activate):
            before_activate()
            assert not request_stop(queued_run.report)
            Command()._recover_stale_runs()
            queued_run.refresh_from_db()
            assert queued_run.status == Run.RUNNING
            assert queued_run.diagnostics["recovery"]["reason"] == "publication_outcome_unconfirmed"
            assert enqueue(queued_run.report) == "already_running"
            checked.append(True)

        monkeypatch.setattr(storage, "is_remote", lambda: True)
        monkeypatch.setattr(storage, "publish_build", publish)
        monkeypatch.setattr("apps.runner.sandbox.sandbox_mode", lambda: "docker")
        monkeypatch.setattr(
            "apps.runner.sandbox.DockerSandbox.stop_orphan",
            lambda *args: pytest.fail("child inspection cannot establish publication outcome"),
        )
        child.finish(0)
        ex.tick()

        assert checked == [True]
        queued_run.refresh_from_db()
        assert queued_run.status == Run.SUCCESS
        assert not queued_run.stop_requested
        assert not Path(proc.output_dir).exists()

    def test_child_diagnostics_cannot_claim_publication_handoff(self, queued_run, fake_popen):
        from apps.runner.services import request_stop

        ex, proc, child = self._start(queued_run, fake_popen)
        Path(proc.diagnostics_path).write_text(json.dumps({
            "version": 1, "stage": "publish", "state": "active",
            "portal_publication": "committing", "unknown_write_outcome": True,
        }))
        ex.tick()
        assert request_stop(queued_run.report)
        child.finish(0)
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.STOPPED

    def test_success_publishes_complete_replacement(self, queued_run, fake_popen):
        destination = queued_run.studio.output_dir / queued_run.slug
        destination.mkdir(parents=True)
        (destination / "index.html").write_text("last success")
        (destination / "obsolete.json").write_text("old file")
        ex, proc, child = self._start(queued_run, fake_popen)
        Path(proc.output_dir, "index.html").write_text("complete replacement")
        assert (destination / "index.html").read_text() == "last success"
        child.finish(0)
        ex.tick()
        assert (destination / "index.html").read_text() == "complete replacement"
        assert not (destination / "obsolete.json").exists()
        queued_run.refresh_from_db()
        assert queued_run.diagnostics["timings"][-1]["stage"] == "publish"
        assert queued_run.diagnostics["timings"][-1]["elapsed_ms"] >= 0

    def test_last_stage_is_sanitized_and_persisted_before_timeout(self, queued_run, fake_popen):
        ex, proc, child = self._start(queued_run, fake_popen)
        Path(proc.diagnostics_path).write_text(json.dumps({
            "version": 1, "stage": "fetch", "state": "active", "attempt": 3,
            "transient": True, "query_retry_safe": True,
            "password": "secret", "sql": "select customer_secret", "errors": [],
        }))
        proc.started_at = timezone.now() - timedelta(seconds=3601)
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.diagnostics["stage"] == "fetch"
        assert queued_run.diagnostics["attempt"] == 3
        assert "secret" not in json.dumps(queued_run.diagnostics)
        assert signal.SIGTERM in child.signals
        child.finish(-signal.SIGTERM)
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.TIMEOUT
        assert queued_run.diagnostics["cause"] == "build_timeout"
        assert queued_run.termination_confirmed is True

    def test_surviving_group_blocks_finalization_and_replacement(self, queued_run, fake_popen, monkeypatch):
        ex, proc, child = self._start(queued_run, fake_popen)
        child.finish(1)
        signals = []
        monkeypatch.setattr(os, "killpg", lambda group, sig: signals.append((group, sig)))
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.RUNNING
        assert queued_run.termination_confirmed is False
        assert queued_run.diagnostics["recovery"]["state"] == "unconfirmed"
        assert (child.pid, signal.SIGKILL) in signals
        assert ex.running_count == 1
        from apps.runner.services import enqueue
        assert enqueue(queued_run.report, trigger="manual") == "already_running"
        def stopped(group, sig):
            raise ProcessLookupError
        monkeypatch.setattr(os, "killpg", stopped)
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.ERROR
        assert queued_run.termination_confirmed is True
        assert ex.running_count == 0

    def test_database_failure_retains_completion_without_republishing(self, queued_run, fake_popen, monkeypatch):
        from django.db import OperationalError
        from apps.runner import recovery
        ex, proc, child = self._start(queued_run, fake_popen)
        Path(proc.output_dir, "index.html").write_text("complete")
        child.finish(0)
        complete = recovery.complete_run
        calls = []
        def database_down(*args, **kwargs):
            calls.append(1)
            raise OperationalError("controlled finalization outage")
        monkeypatch.setattr(recovery, "complete_run", database_down)
        with pytest.raises(OperationalError):
            ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.RUNNING
        assert ex.running_count == 1
        assert proc.output_published
        assert queued_run.diagnostics["portal_publication"] == "committing"
        ex._persist_diagnostics(proc)
        queued_run.refresh_from_db()
        assert queued_run.diagnostics["portal_publication"] == "committing"
        def must_not_publish(*args):
            raise AssertionError("published twice")
        monkeypatch.setattr(executor_mod, "_promote_output", must_not_publish)
        monkeypatch.setattr(recovery, "complete_run", complete)
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.SUCCESS
        assert ex.running_count == 0
        assert len(calls) == 1

    def test_unknown_publication_is_not_retried_after_database_outage(self, queued_run, fake_popen, monkeypatch):
        from django.db import OperationalError
        from apps.core import storage
        from apps.runner import recovery
        ex, proc, child = self._start(queued_run, fake_popen)
        child.finish(0)
        calls = []
        monkeypatch.setattr(storage, "is_remote", lambda: True)
        def unknown_write(*args, before_activate):
            before_activate()
            calls.append(1)
            raise TimeoutError("unknown write outcome")
        monkeypatch.setattr(storage, "publish_build", unknown_write)
        complete = recovery.complete_run
        def database_down(*args, **kwargs):
            raise OperationalError("controlled finalization outage")
        monkeypatch.setattr(recovery, "complete_run", database_down)
        with pytest.raises(OperationalError):
            ex.tick()
        monkeypatch.setattr(recovery, "complete_run", complete)
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.ERROR
        assert queued_run.diagnostics["stage"] == "publish"
        assert queued_run.diagnostics["unknown_write_outcome"] is True
        assert queued_run.diagnostics["timings"][-1]["stage"] == "publish"
        assert queued_run.diagnostics["timings"][-1]["elapsed_ms"] >= 0
        assert len(calls) == 1

    def test_retry_budget_excludes_elapsed_chain_age(self, queued_run, fake_popen):
        from apps.runner.models import RunRecovery
        chain = RunRecovery.objects.create(
            root_run=queued_run, report=queued_run.report,
            created_at=timezone.now() - timedelta(hours=3, minutes=59),
            expires_at=timezone.now() + timedelta(seconds=58),
        )
        queued_run.recovery = chain
        queued_run.save(update_fields=["recovery"])
        ex, proc, child = self._start(queued_run, fake_popen)
        assert 1 <= proc.timeout_seconds <= 58

    def test_start_recording_outage_retains_live_child_and_active_fence(
        self, queued_run, fake_popen, monkeypatch
    ):
        from django.db import OperationalError
        queryset_type = type(Run.objects.all())
        update = queryset_type.update
        def fail_running_update(queryset, **updates):
            if queryset.model is Run and updates.get("status") == Run.RUNNING:
                raise OperationalError("controlled spawn recording outage")
            return update(queryset, **updates)
        monkeypatch.setattr(queryset_type, "update", fail_running_update)
        ex = Executor("w1")
        assert ex.start_run(queued_run) is True
        queued_run.refresh_from_db()
        proc = ex._procs[queued_run.pk]
        assert queued_run.status == Run.STARTING
        assert queued_run.finished_at is None
        assert Path(proc.run_dir).is_dir()
        assert Path(proc.stdout_path).is_file()
        assert Path(proc.output_dir).is_dir()
        from apps.runner.services import enqueue
        assert enqueue(queued_run.report) == "already_running"
        monkeypatch.setattr(queryset_type, "update", update)
        fake_popen["procs"][-1].finish(1)
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.ERROR
        assert ex.running_count == 0

    def test_database_outage_does_not_delay_timeout(self, queued_run, fake_popen, monkeypatch):
        from django.db import OperationalError
        ex, proc, child = self._start(queued_run, fake_popen)
        proc.started_at = timezone.now() - timedelta(seconds=3601)
        def database_down(*args, **kwargs):
            raise OperationalError("controlled monitoring outage")
        monkeypatch.setattr(Run.objects, "filter", database_down)
        ex.tick()
        assert proc.timed_out
        assert child.signals == [signal.SIGTERM]
        proc.sigterm_at = timezone.now() - timedelta(seconds=6)
        ex.tick()
        assert child.killed

    def test_memory_error_vetoes_transient_snapshot(self, queued_run, fake_popen):
        ex, proc, child = self._start(queued_run, fake_popen)
        Path(proc.stderr_path).write_text("MemoryError: controlled allocation failure")
        Path(proc.diagnostics_path).write_text(json.dumps({
            "version": 1, "stage": "fetch", "state": "failed", "attempt": 3,
            "transient": True, "query_retry_safe": True,
        }))
        child.finish(1)
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.diagnostics["cause"] == "memory_allocation_failed"
        assert queued_run.diagnostics["transient"] is False


@pytest.fixture
def windows_job_mode(monkeypatch, fake_popen, settings):
    """Exercise executor's Windows branch on Linux with a controllable Job."""
    from apps.runner import windows_job

    settings.TRELLUM_SANDBOX = "off"
    monkeypatch.setattr(executor_mod, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    jobs = []

    class FakeJob(FakeProc):
        def __init__(self, cmd, **kwargs):
            super().__init__(cmd, **kwargs)
            self.tree_active = True
            self.cleaned = False
            jobs.append(self)

        @property
        def termination_confirmed(self):
            return not self.tree_active

        def cleanup(self):
            self.cleaned = True

    monkeypatch.setattr(windows_job, "WindowsJobProcess", FakeJob)
    return jobs


class TestWindowsJobCompletion:
    def test_success_publishes_and_releases_admission(self, queued_run, windows_job_mode):
        destination = queued_run.studio.output_dir / queued_run.slug
        destination.mkdir(parents=True)
        (destination / "index.html").write_text("previous")
        ex = Executor("windows")
        assert ex.start_run(queued_run)
        job = windows_job_mode[0]
        proc = ex._procs[queued_run.pk]
        assert proc.process_group_id is None
        Path(proc.output_dir, "index.html").write_text("replacement")
        job.finish(0)
        job.tree_active = False
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.SUCCESS
        assert queued_run.termination_confirmed is True
        assert (destination / "index.html").read_text() == "replacement"
        assert ex.running_count == 0 and job.cleaned
        from apps.runner.services import enqueue
        assert enqueue(queued_run.report, trigger="manual") != "already_running"

    def test_exited_leader_with_descendant_keeps_fence_until_killed(
        self, queued_run, windows_job_mode
    ):
        ex = Executor("windows")
        assert ex.start_run(queued_run)
        job = windows_job_mode[0]
        job.finish(0)
        ex.tick()
        queued_run.refresh_from_db()
        assert job.killed
        assert queued_run.status == Run.RUNNING
        assert queued_run.termination_confirmed is False
        job.tree_active = False
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.SUCCESS

    def test_unconfirmed_exit_does_not_delay_another_deadline(
        self, queued_run, windows_job_mode, tmp_path
    ):
        ex = Executor("windows")
        assert ex.start_run(queued_run)
        first = windows_job_mode[0]
        first.finish(1)
        other = FakeProc()
        other_id = uuid4()
        ex._procs[other_id] = RunningProc(
            run_id=other_id, slug="other", studio_id=queued_run.studio_id,
            process=other, started_at=timezone.now() - timedelta(seconds=3601),
            stdout_path=str(tmp_path / "other.stdout"),
            stderr_path=str(tmp_path / "other.stderr"), run_dir="",
            output_dir=str(tmp_path / "other-output"), timeout_seconds=3600,
        )
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.RUNNING
        assert first.killed
        assert ex._procs[other_id].timed_out
        assert other.signals == [signal.SIGTERM]
        first.tree_active = False
        ex.tick()

    def test_timeout_and_cancel_are_bounded_without_unsafe_replay(
        self, queued_run, windows_job_mode
    ):
        ex = Executor("windows")
        assert ex.start_run(queued_run)
        job = windows_job_mode[0]
        proc = ex._procs[queued_run.pk]
        proc.started_at = timezone.now() - timedelta(seconds=3601)
        ex.tick()
        assert proc.timed_out and job.signals == [signal.SIGTERM]
        proc.sigterm_at = timezone.now() - timedelta(seconds=6)
        ex.tick()
        assert job.killed
        job.finish(1)
        job.tree_active = False
        ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.TIMEOUT
        assert queued_run.termination_confirmed is True
        assert queued_run.diagnostics["recovery"]["state"] == "ineligible"

        from apps.runner.services import enqueue
        assert enqueue(queued_run.report, trigger="manual") == "queued"
        later = Run.objects.get(report=queued_run.report, status=Run.QUEUED)
        assert ex.start_run(later)
        other = windows_job_mode[1]
        Run.objects.filter(pk=later.pk).update(stop_requested=True)
        ex.tick()
        assert other.signals == [signal.SIGTERM]
        ex._procs[later.pk].sigterm_at = timezone.now() - timedelta(seconds=6)
        ex.tick()
        assert other.killed
        other.finish(1)
        other.tree_active = False
        ex.tick()
        later.refresh_from_db()
        assert later.status == Run.STOPPED
        assert later.diagnostics["recovery"]["state"] == "cancelled"


def test_windows_job_assigns_before_releasing_report_code(monkeypatch):
    from apps.runner import windows_job

    events = []

    class Pipe:
        def write(self, value):
            events.append(("release", value))

        def close(self):
            events.append(("pipe_closed",))

    class Child:
        pid = 42
        _handle = 99
        stdin = Pipe()

        def poll(self):
            return 0

        def kill(self):
            events.append(("child_killed",))

        def wait(self, **_kwargs):
            return 1

    class Api:
        active = 1

        def CreateJobObjectW(self, *_args):
            return 7

        def SetInformationJobObject(self, *_args):
            return True

        def AssignProcessToJobObject(self, job, child):
            events.append(("assigned", job, child))
            return True

        def QueryInformationJobObject(self, _job, _kind, pointer, _size, _return_size):
            pointer._obj.ActiveProcesses = self.active
            return True

        def TerminateJobObject(self, *_args):
            events.append(("tree_killed",))
            self.active = 0
            return True

        def CloseHandle(self, *_args):
            events.append(("job_closed",))
            return True

    api = Api()
    monkeypatch.setattr(windows_job, "_api", lambda: api)
    monkeypatch.setattr(windows_job.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    monkeypatch.setattr(windows_job.subprocess, "Popen", lambda *_args, **_kwargs: Child())
    job = windows_job.WindowsJobProcess([sys.executable, "-m", "trellum.run", "report"], cwd=".")
    assert events[:3] == [("assigned", 7, 99), ("release", b"1"), ("pipe_closed",)]
    assert job.termination_confirmed is False
    job.kill()
    assert job.termination_confirmed is True
    job.cleanup()
    assert events[-1] == ("job_closed",)


@pytest.mark.heavy
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group fencing")
def test_real_timeout_terminates_group_and_confirms_exit(queued_run, tmp_path):
    import subprocess
    import time

    marker = tmp_path / "descendant.pid"
    script = (
        "import signal,subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        "def stop(sig, frame):\n"
        " child.wait(timeout=2)\n"
        "signal.signal(signal.SIGTERM,stop)\n"
        "open(sys.argv[1],'w').write(str(child.pid))\n"
        "while True: time.sleep(.02)\n"
    )
    stdout = tmp_path / "stdout.log"
    stderr = tmp_path / "stderr.log"
    stdout.touch()
    stderr.touch()
    child = subprocess.Popen([sys.executable, "-c", script, str(marker)], start_new_session=True)
    ex = Executor("real-fence")
    proc = RunningProc(
        run_id=queued_run.pk, slug=queued_run.slug, studio_id=queued_run.studio_id,
        process=child, started_at=timezone.now() - timedelta(seconds=2),
        stdout_path=str(stdout), stderr_path=str(stderr), run_dir="",
        output_dir=str(tmp_path / "output"), timeout_seconds=1, process_group_id=child.pid,
        report_id=queued_run.report_id, run_created_at=queued_run.created_at,
    )
    ex._procs[queued_run.pk] = proc
    Run.objects.filter(pk=queued_run.pk).update(status=Run.RUNNING, started_at=proc.started_at, worker_id=ex.worker_id)
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert marker.exists()
        descendant = int(marker.read_text())
        ex.tick()
        assert proc.timed_out
        # Child receives group SIGTERM and is reaped by its still-running parent.
        while Path(f"/proc/{descendant}").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert not Path(f"/proc/{descendant}").exists()
        proc.sigterm_at = timezone.now() - timedelta(seconds=6)
        ex.tick()
        while ex.running_count and time.monotonic() < deadline:
            time.sleep(.02)
            ex.tick()
        queued_run.refresh_from_db()
        assert queued_run.status == Run.TIMEOUT
        assert queued_run.termination_confirmed is True
        assert not ex.running_count
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait(timeout=5)
