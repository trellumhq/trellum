"""Real trusted-process termination and pipe limits, without network."""
import os
import subprocess
import sys
import time

import pytest

from apps.assistant import remote_verify_process as process
from apps.assistant.remote_verify_http import Refused

pytestmark = pytest.mark.heavy


def test_deadline_kills_and_reaps_whole_process_group(monkeypatch):
    children = []
    real = subprocess.Popen
    def launch(*args, **kwargs):
        child = real(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(process.subprocess, 'Popen', launch)
    monkeypatch.setattr(process, 'TIMEOUT', .25)
    monkeypatch.setattr(process, 'command', lambda: [sys.executable, '-I', '-B', '-c', 'import time; time.sleep(60)'])
    started = time.monotonic()
    with pytest.raises(Refused):
        process.run({}, alive=lambda: True)
    assert time.monotonic() - started < 3
    assert len(children) == 1 and children[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(children[0].pid, 0)


@pytest.mark.parametrize('stream,limit', [('stdout', process.MAX_PROOF), ('stderr', process.MAX_STDERR)])
def test_output_limits_reap_before_return(monkeypatch, stream, limit):
    monkeypatch.setattr(process, 'command', lambda: [sys.executable, '-I', '-B', '-c',
        f'import sys,time; sys.{stream}.buffer.write(b"x"*{limit + 1}); sys.{stream}.flush(); time.sleep(60)'])
    started = time.monotonic()
    with pytest.raises(Refused):
        process.run({}, alive=lambda: True)
    assert time.monotonic() - started < 3


def test_cancellation_and_minimal_environment(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'private-proxy')
    monkeypatch.setenv('GITHUB_TOKEN', 'ambient-secret')
    monkeypatch.setattr(process, 'command', lambda: [sys.executable, '-I', '-B', '-c',
        ('import os,sys,json; assert not any(k in os.environ for k in ("HTTPS_PROXY","GITHUB_TOKEN","PYTHONPATH")); '
        'sys.stdin.buffer.read(); print(json.dumps({"state":"failure"}))')])
    assert process.run({}, alive=lambda: True) == {'state': 'failure'}
    with pytest.raises(Refused):
        process.run({}, alive=lambda: False)


def test_fixed_worker_refuses_without_network_and_sanitizes(monkeypatch):
    # Exercise the actual -I entrypoint, including stdin and resource setup.
    request = {'url': 'https://unsupported.invalid/owner/repo', 'branch': 'main',
               'slug': 'fresh', 'token': 'private-synthetic-token', 'deadline': time.time() + 10}
    assert process.run(request, alive=lambda: True) == {'state': 'unsupported'}
    request['deadline'] = time.time() - 1
    assert process.run(request, alive=lambda: True) == {'state': 'failure'}
