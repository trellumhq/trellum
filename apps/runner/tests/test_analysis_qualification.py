"""Offline qualification boundaries, never guest execution or daemon access."""
from dataclasses import replace
import io
import json
import socket
import subprocess
import tarfile
from unittest.mock import Mock

import pytest
from apps.runner.analysis_backend import Control, digest
from apps.runner.analysis_qualification.__main__ import main
from apps.runner.analysis_qualification.archive import inspect_archive
from apps.runner.analysis_qualification.profile import InvalidProfile, SOURCE, engine_proposal, load, validate
from apps.runner.analysis_qualification.report import inspect
from apps.runner.analysis_qualification.rehearsal import Binding, Rehearsal, Stopped


def profile():
    return {"schema": 1, "worker_id": "tq-worker-qualification", "namespace": "tq-attempt-12345678",
            "endpoint": "unix:///run/trellum-qualification/docker.sock", "engine_version": "26.1.5",
            "api_version": "1.45", "runtime": "runsc-trellum-qualification",
            "runtime_release": "release-20261109.0", "runtime_source": SOURCE,
            "runtime_sha256": "ab" * 32, "worker_config_sha256": "cd" * 32,
            "policy_sha256": "ef" * 32, "image": "example.invalid/probe@sha256:" + "ab" * 32,
            "call_seconds": 2, "total_seconds": 10}


def test_default_offline_no_external_effects(monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError('external side effect')
    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    monkeypatch.setattr('os.system', forbidden)
    monkeypatch.setattr('urllib.request.urlopen', forbidden)
    import builtins
    original = builtins.__import__
    def importing(name, *args, **kwargs):
        assert not name.startswith('docker')
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', importing)
    assert main([]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['qualified'] is False and report['activation_authority'] is False
    assert {c['control'] for c in report['controls']} == {c.value for c in Control}
    assert all(c['assessment'] == 'unverified' and c['independent_evidence_required'] for c in report['controls'])
    with pytest.raises(SystemExit) as exc:
        main(['probe'])
    assert exc.value.code == 2


@pytest.mark.parametrize('key,value', [
    ('runtime', ''), ('runtime', 'runc'), ('runtime', 'runsc'), ('runtime_source', 'a' * 40),
    ('image', 'example/probe:latest'), ('endpoint', 'tcp://localhost:2375'),
    ('call_seconds', float('nan')), ('total_seconds', float('inf')), ('call_seconds', True),
    ('total_seconds', 301), ('namespace', 'unrelated'), ('runtime_sha256', None),
    ('call_seconds', 10**400), ('total_seconds', 10**400),
    ('policy_sha256', '0' * 64), ('worker_id', '../host'), ('api_version', 'auto'),
])
def test_profile_denial(key, value):
    p = profile()
    p[key] = value
    with pytest.raises(InvalidProfile):
        validate(p)


@pytest.mark.parametrize('extra', ['env', 'command', 'mounts', 'privileged', 'network', 'devices', 'pid_mode', 'security_opt'])
def test_no_arbitrary_engine_overrides(extra):
    p = profile()
    p[extra] = []
    with pytest.raises(InvalidProfile):
        validate(p)


def test_malformed_bounded_profile(tmp_path):
    path = tmp_path / 'profile.json'
    for raw in (b'{}', b'null', b'[]', b'\xff', b'x' * 16385, b'{"schema":1,"schema":1}'):
        path.write_bytes(raw)
        with pytest.raises(InvalidProfile):
            load(path)


def test_profile_rejects_nonregular_files_before_open(tmp_path, monkeypatch):
    import os
    path = tmp_path / 'profile.json'
    path.write_text(json.dumps(profile()))
    link = tmp_path / 'link.json'
    link.symlink_to(path)
    fifo = tmp_path / 'fifo'
    os.mkfifo(fifo)
    monkeypatch.setattr(os, 'open', lambda *a, **k: pytest.fail('nonregular profile was opened'))
    for rejected in (link, fifo, tmp_path):
        with pytest.raises(InvalidProfile):
            load(rejected)


def test_large_timeout_cli_returns_fixed_error(tmp_path, capsys):
    value = profile()
    value['call_seconds'] = 10**400
    path = tmp_path / 'profile.json'
    path.write_text(json.dumps(value))
    with pytest.raises(SystemExit) as error:
        main(['inspect', '--profile', str(path)])
    assert error.value.code == 2
    assert capsys.readouterr().err == 'Invalid or unreadable operator profile. No action performed.\n'


def test_proposal_and_observations_do_not_qualify(capsys, tmp_path):
    p = profile()
    path = tmp_path / 'profile.json'
    path.write_text(json.dumps(p))
    assert main(['prepare', '--profile', str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    host = result['engine_create_proposal_only']['HostConfig']
    assert host['NetworkMode'] == 'none' and host['ReadonlyRootfs'] is True
    assert host['CapDrop'] == ['ALL'] and host['Runtime'] == p['runtime']
    assert not result['qualified'] and result['blockers']
    all_observed = inspect(p, {c.value: ['guest says yes'] for c in Control})
    assert all(c['assessment'] == 'unverified' for c in all_observed['controls'])
    assert not all_observed['qualified']


class Clock:
    value = 0
    def __call__(self):
        return self.value


def boundaries():
    p = profile()
    clock = Clock()
    binding = Binding(p['namespace'], digest(p), 'attempt-1', 4, 'ab' * 32,
                      'runsc-id-1', 31, 456, 'pidfd-1', ('sentry:9:42', 'gofer:10:43'),
                      'execution-1', 'cd' * 32, '/task/cgroup-1', p['worker_id'], 'boot-1')
    engine = Mock()
    observer = Mock()
    observer.bind.return_value = binding
    observer.stopped.return_value = Stopped(binding, True, True, True, True)
    journal = Mock()
    return p, clock, binding, engine, observer, journal


def test_finite_rehearsal_stops_before_user_code():
    p, clock, binding, engine, observer, journal = boundaries()
    run = Rehearsal(p, engine, observer, journal, clock)
    report = run.run()
    assert report['actions'] == ['create', 'kill']
    assert report['termination_observed']
    assert not report['qualified'] and not report['capacity_released'] and not report['outputs_deliverable']
    assert engine.mutate.call_args_list[1].args == ('kill', binding)
    with pytest.raises(ValueError):
        run.run()


def test_ambiguous_create_never_replayed_or_deleted():
    p, clock, _, engine, observer, journal = boundaries()
    engine.mutate.side_effect = TimeoutError
    report = Rehearsal(p, engine, observer, journal, clock).run()
    assert report['reconciliation_required'] and report['unknown_write_or_identity']
    assert report['actions'] == ['create']
    observer.bind.assert_not_called()
    observer.stopped.assert_not_called()
    assert [call.args[0] for call in journal.record.call_args_list] == ['intent', 'unknown']


@pytest.mark.parametrize('stale', ['namespace', 'profile', 'container', 'pid', 'helper', 'not_empty'])
def test_stale_identity_or_incomplete_stop_is_unconfirmed(stale):
    p, clock, binding, engine, observer, journal = boundaries()
    if stale in ('namespace', 'profile'):
        observer.bind.return_value = replace(binding, **{stale: 'stale'})
    else:
        changed = {'container': {'container_id': 'cd' * 32}, 'pid': {'init_starttime': 457},
                   'helper': {'helper_tokens': ('reused-pid',)}, 'not_empty': {}}[stale]
        observer.stopped.return_value = Stopped(replace(binding, **changed), stale != 'not_empty', True, True, True)
    report = Rehearsal(p, engine, observer, journal, clock).run()
    assert report['reconciliation_required'] and not report['termination_observed']
    assert not report['capacity_released']


def test_fake_clock_watchdog_and_cleanup_deadline():
    p, clock, _, engine, observer, journal = boundaries()
    def late(action, *args, deadline, **kwargs):
        clock.value = deadline + 0.01
    engine.mutate.side_effect = late
    report = Rehearsal(p, engine, observer, journal, clock).run()
    assert report['actions'] == ['create'] and report['unknown_write_or_identity']
    assert report['reconciliation_required']
    # A timeout during kill also must not release capacity or retry mutation.
    p, clock, _, engine, observer, journal = boundaries()
    def kill_late(action, *args, deadline, **kwargs):
        if action == 'kill':
            clock.value = deadline + 0.01
    engine.mutate.side_effect = kill_late
    report = Rehearsal(p, engine, observer, journal, clock).run()
    assert report['actions'] == ['create', 'kill'] and not report['termination_observed']
    observer.stopped.assert_not_called()


def test_cancel_and_journal_failure_prevent_create():
    p, clock, _, engine, observer, journal = boundaries()
    report = Rehearsal(p, engine, observer, journal, clock).run(cancelled=lambda: True)
    assert report['actions'] == [] and report['reconciliation_required']
    engine.mutate.assert_not_called()
    journal.record.side_effect = OSError
    report = Rehearsal(p, engine, observer, journal, clock).run()
    engine.mutate.assert_not_called()
    assert report['reconciliation_required']


def archive(names):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w') as target:
        for name, kind in names:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.size = 2 if kind == tarfile.REGTYPE else 0
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                member.linkname = '/input/canary'
            target.addfile(member, io.BytesIO(b'{}') if member.size else None)
    return data.getvalue()


@pytest.mark.parametrize('names', [
    [('../result.json', tarfile.REGTYPE)], [('/result.json', tarfile.REGTYPE)],
    [('result.json', tarfile.SYMTYPE)], [('result.json', tarfile.LNKTYPE)],
    [('result.json', tarfile.FIFOTYPE)], [('result.json', tarfile.CHRTYPE)],
    [('result.json', tarfile.REGTYPE), ('result.json', tarfile.REGTYPE)],
    [('result.json', tarfile.REGTYPE), ('unexpected', tarfile.REGTYPE)],
])
def test_hostile_archive_denied_without_extraction(names):
    with pytest.raises(ValueError):
        inspect_archive(archive(names))


def test_tar_observation_never_proves_remote_files():
    report = inspect_archive(archive([('result.json', tarfile.REGTYPE)]))
    assert report['bytes'] == 2 and not report['remote_regular_file_proven'] and not report['qualified']
    for data in (b'bad tar', b'x' * (8 * 1024 * 1024 + 1)):
        with pytest.raises(ValueError):
            inspect_archive(data)


def test_mounts_require_both_budgets_including_implicit_mounts():
    from apps.runner.analysis_qualification.assertions import Unmeasured, writable_filesystems
    mounts = [{'path': path, 'readonly': True} for path in ('/', '/dev', '/dev/shm', '/proc', '/sys')]
    mounts.append({'path': '/work', 'readonly': False, 'bytes': 50331648, 'inodes': 3072})
    trials = {'/work': {'bytes_enospc': True, 'inodes_enospc': True,
                       'measured_bytes_limit': 50331648, 'measured_inodes_limit': 3072}}
    assert writable_filesystems(mounts, trials)['qualified'] is False
    for invalid in (mounts[:-1] + [{'path': '/work', 'readonly': False, 'bytes': 50331648}],
                    mounts + [{'path': '/overlay', 'readonly': False}], mounts[1:]):
        with pytest.raises(Unmeasured):
            writable_filesystems(invalid, trials)
    with pytest.raises(Unmeasured):
        writable_filesystems(mounts, {})


def test_collection_retains_independent_bytes_after_guest_disappears():
    from apps.runner.analysis_qualification.assertions import Unmeasured, collection_window
    _, _, binding, _, observer, _ = boundaries()
    record = {'binding': binding, 'view_frozen': True, 'regular_nlink_one': True,
              'hostile_set_rejected': True, 'synthetic_hash_matches': True, 'sha256': 'ab' * 32, 'bytes': 17}
    retained = {'binding': binding, 'storage': 'host_quarantine', 'immutable': True,
                'sha256': record['sha256'], 'bytes': record['bytes']}
    assert not collection_window(record, retained, observer.stopped.return_value, binding)['qualified']
    for missing in record:
        incomplete = {key: value for key, value in record.items() if key != missing}
        with pytest.raises(Unmeasured):
            collection_window(incomplete, retained, observer.stopped.return_value, binding)
    for key, value in [('storage', 'guest'), ('immutable', False), ('sha256', 'cd' * 32),
                       ('bytes', 18), ('bytes', True), ('binding', replace(binding, fence=5))]:
        with pytest.raises(Unmeasured):
            collection_window(record, {**retained, key: value}, observer.stopped.return_value, binding)
    with pytest.raises(Unmeasured):
        collection_window(record, retained, replace(observer.stopped.return_value, helpers_gone=False), binding)


def test_guest_source_only_compiles_never_executes():
    from pathlib import Path
    source = Path('docs/qualification/analysis/guest.py.txt').read_text()
    compile(source, 'guest.py.txt', 'exec')
    assert 'guest-only probe refused' in source


def test_cleanup_journal_failure_is_unconfirmed_without_kill():
    p, clock, _, engine, observer, journal = boundaries()
    def record(event, action, binding):
        if action == 'kill':
            raise OSError('journal unavailable')
    journal.record.side_effect = record
    report = Rehearsal(p, engine, observer, journal, clock).run()
    assert report['actions'] == ['create']
    assert report['reconciliation_required'] and not report['capacity_released']
    assert engine.mutate.call_count == 1


def test_archive_rejects_appended_hidden_members_and_truncation():
    good = archive([('result.json', tarfile.REGTYPE)])
    hidden = archive([('../escape', tarfile.REGTYPE)])
    for data in (good + hidden, good[:1024], good[:512]):
        with pytest.raises(ValueError):
            inspect_archive(data)
