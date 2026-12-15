"""The worker health check must distinguish the two roles: each half failing
is invisible in a different way — no runner means builds queue forever, no
coordinator means schedules silently never fire."""
import pytest

from apps.core.health import run_checks
from apps.runner.models import WorkerHeartbeat

pytestmark = pytest.mark.django_db


def _worker_check():
    return next(c for c in run_checks() if c["label"] == "worker")


class TestWorkerCheck:
    def test_no_workers_at_all_fails(self):
        result = _worker_check()
        assert result["ok"] is False
        assert "no live worker heartbeat" in result["detail"]

    def test_combined_worker_satisfies_both_roles(self):
        WorkerHeartbeat.objects.create(
            worker_id="w1", role=WorkerHeartbeat.ROLE_ALL, max_concurrent=3
        )
        result = _worker_check()
        assert result["ok"] is True
        assert "1 runner(s), 1 coordinator(s)" in result["detail"]

    def test_coordinator_without_runner_fails(self):
        WorkerHeartbeat.objects.create(
            worker_id="c1", role=WorkerHeartbeat.ROLE_COORDINATOR, max_concurrent=0
        )
        result = _worker_check()
        assert result["ok"] is False
        assert "no live runner" in result["detail"]

    def test_runner_without_coordinator_fails(self):
        WorkerHeartbeat.objects.create(
            worker_id="r1", role=WorkerHeartbeat.ROLE_RUNNER, max_concurrent=3
        )
        result = _worker_check()
        assert result["ok"] is False
        assert "no live coordinator" in result["detail"]

    def test_split_fleet_is_healthy_and_totals_capacity(self):
        WorkerHeartbeat.objects.create(
            worker_id="c1", role=WorkerHeartbeat.ROLE_COORDINATOR, max_concurrent=0
        )
        for i in range(3):
            WorkerHeartbeat.objects.create(
                worker_id=f"r{i}",
                role=WorkerHeartbeat.ROLE_RUNNER,
                max_concurrent=4,
                running_count=1,
            )
        result = _worker_check()
        assert result["ok"] is True
        assert "3 runner(s), 1 coordinator(s), 3/12 builds running" in result["detail"]


def _private_runtime_check():
    return next(c for c in run_checks() if c["label"] == "private report runtime")


class TestPrivateReportRuntimeCheck:
    def test_disabled_by_default_is_ok_and_explicit(self, settings):
        settings.TRELLUM_ANALYSIS_ENABLED = False
        WorkerHeartbeat.objects.create(
            worker_id="r1", role=WorkerHeartbeat.ROLE_RUNNER, max_concurrent=5, private_analysis_mode="off"
        )
        result = _private_runtime_check()
        assert result["ok"] is True
        assert "TRELLUM_ANALYSIS_ENABLED=false" in result["detail"]

    def test_enabled_on_runner_but_disabled_on_web_fails(self, settings):
        settings.TRELLUM_ANALYSIS_ENABLED = False
        WorkerHeartbeat.objects.create(
            worker_id="r1", role=WorkerHeartbeat.ROLE_RUNNER, max_concurrent=5, private_analysis_mode="docker"
        )
        result = _private_runtime_check()
        assert result["ok"] is False
        assert "TRELLUM_ANALYSIS_ENABLED=true on web" in result["detail"]

    def test_enabled_on_web_but_disabled_on_runner_fails(self, settings):
        settings.TRELLUM_ANALYSIS_ENABLED = True
        settings.TRELLUM_ANALYSIS_BACKEND = "docker"
        settings.TRELLUM_PRIVATE_ANALYSIS_IMAGE = "trellum:dev"
        WorkerHeartbeat.objects.create(
            worker_id="r1", role=WorkerHeartbeat.ROLE_RUNNER, max_concurrent=5, private_analysis_mode="off"
        )
        result = _private_runtime_check()
        assert result["ok"] is False
        assert "worker/runner" in result["detail"]

    def test_runner_preflight_error_fails(self, settings):
        settings.TRELLUM_ANALYSIS_ENABLED = True
        settings.TRELLUM_ANALYSIS_BACKEND = "docker"
        settings.TRELLUM_PRIVATE_ANALYSIS_IMAGE = "trellum:dev"
        WorkerHeartbeat.objects.create(
            worker_id="r1", role=WorkerHeartbeat.ROLE_RUNNER, max_concurrent=5, private_analysis_mode="error"
        )
        result = _private_runtime_check()
        assert result["ok"] is False
        assert "preflight" in result["detail"]

    def test_enabled_and_ready_runner_is_healthy(self, settings):
        settings.TRELLUM_ANALYSIS_ENABLED = True
        settings.TRELLUM_ANALYSIS_BACKEND = "docker"
        settings.TRELLUM_PRIVATE_ANALYSIS_IMAGE = "trellum:dev"
        WorkerHeartbeat.objects.create(
            worker_id="r1", role=WorkerHeartbeat.ROLE_RUNNER, max_concurrent=5, private_analysis_mode="docker"
        )
        result = _private_runtime_check()
        assert result["ok"] is True
        assert "docker on 1/1 runner(s)" in result["detail"]

    def test_disabled_in_instance_settings_is_ok_and_explicit(self, settings):
        from apps.core.models import InstanceConfig

        settings.TRELLUM_ANALYSIS_ENABLED = True
        settings.TRELLUM_ANALYSIS_BACKEND = "docker"
        settings.TRELLUM_PRIVATE_ANALYSIS_IMAGE = "trellum:dev"
        cfg = InstanceConfig.load()
        cfg.private_report_builds_enabled = False
        cfg.save(update_fields=["private_report_builds_enabled"])
        WorkerHeartbeat.objects.create(
            worker_id="r1", role=WorkerHeartbeat.ROLE_RUNNER, max_concurrent=5, private_analysis_mode="docker"
        )
        result = _private_runtime_check()
        assert result["ok"] is True
        assert "disabled in Instance settings" in result["detail"]
        assert "1/1 runner(s)" in result["detail"]
