"""Managed SSH and S3 clients use the ports Docker actually assigned."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def runner(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "itest" / "run.py"
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location("itest_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ensure_ssh_keypair", lambda: None)
    monkeypatch.setattr(module, "_check_docker_available", lambda: True)
    monkeypatch.setattr(sys, "argv", [str(path), "--engines", "postgres_ssh"])
    monkeypatch.delenv("ITEST_SSH_PORT", raising=False)
    monkeypatch.delenv("ITEST_MINIO_PORT", raising=False)
    monkeypatch.delenv("ITEST_MINIO_ENDPOINT", raising=False)
    return module


@pytest.mark.parametrize("configured", [None, "0", "52223"])
@pytest.mark.parametrize("engine,service,port_key", [
    ("postgres_ssh", "ssh", "ITEST_SSH_PORT"),
    ("s3", "minio", "ITEST_MINIO_PORT"),
])
def test_managed_service_uses_docker_port_in_test_client(runner, monkeypatch, configured, engine, service, port_key):
    monkeypatch.setattr(sys, "argv", ["run.py", "--engines", engine])
    if configured is not None:
        monkeypatch.setenv(port_key, configured)
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs["env"].copy()))
        if "port" in cmd:
            assert cmd[-2:] == [service, "2222" if service == "ssh" else "9000"]
            return subprocess.CompletedProcess(cmd, 0, "0.0.0.0:49173\n[::]:49173\n")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main() == 0
    assert calls[0][1][port_key] == (configured or "0")
    clients = [env for cmd, env in calls if "pytest" in cmd]
    assert len(clients) == 1
    assert clients[0][port_key] == "49173"
    if engine == "s3":
        assert clients[0]["ITEST_MINIO_ENDPOINT"] == "http://127.0.0.1:49173"
        assert calls[-1][0][-4:] == ["--profile", "s3", "down", "-v"]
    assert "down" in calls[-1][0]


@pytest.mark.parametrize("failure", ["empty", "invalid", "malformed", "command", "timeout"])
@pytest.mark.parametrize("engine", ["postgres_ssh", "s3"])
def test_missing_mapping_stops_tests_and_cleans_up(runner, monkeypatch, failure, engine):
    monkeypatch.setattr(sys, "argv", ["run.py", "--engines", engine])
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if "port" in cmd:
            assert kwargs["timeout"] == 30
            if failure == "command":
                raise subprocess.CalledProcessError(1, cmd)
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 30)
            outputs = {"empty": "", "invalid": "0.0.0.0:0\n", "malformed": "unpublished\n"}
            return subprocess.CompletedProcess(cmd, 0, outputs[failure])
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main() == 1
    assert not any("pytest" in cmd for cmd in calls)
    assert "down" in calls[-1]


@pytest.mark.parametrize("engine,port_key", [("postgres_ssh", "ITEST_SSH_PORT"), ("s3", "ITEST_MINIO_PORT")])
def test_no_docker_preserves_external_port(runner, monkeypatch, engine, port_key):
    monkeypatch.setattr(sys, "argv", ["run.py", "--no-docker", "--engines", engine])
    monkeypatch.setenv(port_key, "52223")
    monkeypatch.setenv("ITEST_MINIO_ENDPOINT", "http://127.0.0.1:52223")
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        assert "pytest" in cmd
        assert kwargs["env"][port_key] == "52223"
        assert kwargs["env"]["ITEST_MINIO_ENDPOINT"] == "http://127.0.0.1:52223"
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main() == 0
    assert len(calls) == 1


def test_ssh_and_s3_mappings_remain_distinct_and_endpoint_override_is_preserved(runner, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run.py", "--engines", "postgres_ssh,s3"])
    monkeypatch.setenv("ITEST_MINIO_ENDPOINT", "http://s3.test:9000")

    def run(cmd, **kwargs):
        if "port" in cmd:
            port = "49173" if cmd[-2] == "ssh" else "49174"
            return subprocess.CompletedProcess(cmd, 0, f"0.0.0.0:{port}\n")
        if "pytest" in cmd:
            assert kwargs["env"]["ITEST_SSH_PORT"] == "49173"
            assert kwargs["env"]["ITEST_MINIO_PORT"] == "49174"
            assert kwargs["env"]["ITEST_MINIO_ENDPOINT"] == "http://s3.test:9000"
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main() == 0


@pytest.mark.parametrize("keep", [False, True])
def test_failed_startup_cleans_up_selected_profile_unless_kept(runner, monkeypatch, keep):
    monkeypatch.setattr(sys, "argv", ["run.py", "--engines", "s3", *(["--keep"] if keep else [])])
    calls = []

    def compose(*args, **kwargs):
        calls.append(args)
        return 1 if "up" in args else 0

    monkeypatch.setattr(runner, "_compose", compose)
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: pytest.fail("Failed startup must not run tests"))
    assert runner.main() == 1
    assert calls[0] == ("--profile", "s3", "up", "-d", "--wait", "minio")
    assert calls[1:] == ([] if keep else [("--profile", "s3", "down", "-v")])
