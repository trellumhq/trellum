"""Fake process IDs must never address a real host process group."""
import os
import signal
from types import SimpleNamespace

import pytest

from apps.runner.executor import Executor
from conftest import fake_popen as shared_fake_popen


def test_fake_process_groups_are_absent_without_hiding_real_groups(monkeypatch, request):
    calls = []

    def colliding_host_group(group, sig):
        calls.append((group, sig))
        return "real group"

    monkeypatch.setattr(os, "killpg", colliding_host_group, raising=False)
    request.getfixturevalue("fake_popen")
    assert os.killpg(4242, 0) == "real group"  # No fake has been created yet.
    from apps.runner import executor

    child = executor.subprocess.Popen(["fake build"])
    assert child.pid == 4242
    running = SimpleNamespace(process=child, process_group_id=child.pid)
    child.finish(0)
    assert Executor._termination_confirmed(running) is True
    Executor._signal_process_tree(running, signal.SIGTERM)
    Executor._signal_process_tree(running, getattr(signal, "SIGKILL", 9))
    assert child.signals == [signal.SIGTERM]
    assert child.killed
    assert os.killpg(4243, 0) == "real group"
    assert calls == [(4242, 0), (4243, 0)]

    # A test can still install its own process-group behavior after setup.
    monkeypatch.setattr(os, "killpg", colliding_host_group)
    assert Executor._termination_confirmed(running) is False
    assert calls[-2:] == [(4242, 0), (4242, getattr(signal, "SIGKILL", 9))]


def test_fake_process_fixture_restores_process_group_checks(monkeypatch):
    def original(group, sig):
        return "real group"

    monkeypatch.setattr(os, "killpg", original, raising=False)
    with pytest.MonkeyPatch.context() as patch:
        fixture = shared_fake_popen.__wrapped__(patch)
        next(fixture)
        assert os.killpg is not original
        fixture.close()
    assert os.killpg is original
