"""Heavy real process profile/termination checks, using test-only installation."""
import json
import os
from pathlib import Path
import time

import pytest

from apps.assistant import preview_process as process
from apps.assistant.tests.private_preview_fixtures import installed_package, trusted_install  # noqa: F401

pytestmark = pytest.mark.heavy


@pytest.mark.parametrize('error',[FileNotFoundError,PermissionError,BlockingIOError])
def test_known_spawn_failure_does_not_claim_a_live_process(trusted_install,monkeypatch,error):
    def fail(*args,**kwargs):raise error('Synthetic local launch failure')
    monkeypatch.setattr(process.subprocess,'Popen',fail)
    evidence=process.Supervision()
    with pytest.raises(process.PreviewUnavailable):
        process.render(b'{}',trusted_install,alive=lambda:True,supervision=evidence)
    assert not evidence.may_be_running


def test_unknown_spawn_failure_retains_possible_process(trusted_install,monkeypatch):
    def fail(*args,**kwargs):raise OSError('Synthetic uncertain launch failure')
    monkeypatch.setattr(process.subprocess,'Popen',fail)
    evidence=process.Supervision()
    with pytest.raises(OSError):
        process.render(b'{}',trusted_install,alive=lambda:True,supervision=evidence)
    assert evidence.may_be_running


def test_real_fixed_entrypoint_native_data_and_safe_rejection(trusted_install):
    value=process.render(b'{"version":1,"title":"Synthetic real package","subtitle":"","datasets":[],"sections":[]}',trusted_install,alive=lambda:True)
    assert value['title']=='Synthetic real package' and 'Content-Security-Policy' in value['html']
    assert 'connect-src &#x27;none&#x27;' in value['html']
    with pytest.raises(process.PreviewUnavailable,match='native preview format'):
        process.render(b'{"title":"SECRET ERROR BODY"}',trusted_install,alive=lambda:True)


@pytest.mark.parametrize('stderr,denied', [
    (b'bwrap: No permissions to create a new namespace, SECRET host details', True),
    (b'SECRET unrelated failure', False),
    (b'bwrap: No permissions to create a new namespace-like SECRET failure', False),
])
def test_launcher_diagnostic_preserves_sanitization_and_stop_evidence(monkeypatch, stderr, denied):
    import sys
    # Exercise real pipe handling and cleanup without changing any host policy.
    command = [sys.executable, '-I', '-c',
               'import sys; sys.stderr.buffer.write(' + repr(stderr) + '); sys.exit(1)']
    monkeypatch.setattr(process, '_command', lambda installed: command)
    evidence = process.Supervision()
    with pytest.raises(process.PreviewUnavailable) as caught:
        process.render(b'{}', None, alive=lambda: True, supervision=evidence)
    assert isinstance(caught.value, process.NamespaceCreationDenied) is denied
    assert str(caught.value) == 'The trusted preview renderer is unavailable.'
    assert not evidence.may_be_running


@pytest.fixture
def isolated_probe(installed_package):
    """Replace only this test's temporary installed fixed module, then restore.

    Exercises the actual Bubblewrap profile, without adding a production command
    selector or changing the shared venv. The probe output never reaches a UI.
    """
    prefix,site=installed_package
    module=site/'trellum/preview/worker.py'
    original=module.read_bytes()
    def install(source):
        module.write_text(source)
        return process._installation(prefix,site)
    yield install
    module.write_bytes(original)


def test_real_filesystem_network_environment_and_resource_profile(isolated_probe,monkeypatch,tmp_path):
    secret_file=tmp_path/'HOST-SOURCE-SECRET';secret_file.write_text('host private source')
    repo_root=str(Path(__file__).resolve().parents[3])
    monkeypatch.setenv('DATABASE_URL','postgresql://secret')
    monkeypatch.setenv('OPENAI_API_KEY','secret-provider')
    installed=isolated_probe('''
import json,os,resource,socket,sys
resource.setrlimit(resource.RLIMIT_NPROC,(16,16))
data=json.loads(sys.stdin.read())
observed={'env':dict(os.environ),'cwd':os.getcwd(),'source_visible':os.path.exists(data['host_path']),
          'home_visible':os.path.exists(data['repo_path']),
          'root_entries':os.listdir('/'),
          'limits':{k:resource.getrlimit(getattr(resource,k)) for k in ['RLIMIT_AS','RLIMIT_CPU','RLIMIT_NPROC','RLIMIT_NOFILE','RLIMIT_FSIZE']}}
try:
    s=socket.create_connection(('1.1.1.1',443),timeout=.2);s.close();observed['network']=True
except OSError: observed['network']=False
print(json.dumps({'protocol':1,'title':'Synthetic isolation probe','html':json.dumps(observed),'runtime':'test','source_url':'https://example.invalid','licence':'AGPL-3.0-only','licence_text':'Synthetic test licence metadata'}))
''')
    result=process.render(json.dumps({'host_path':str(secret_file),'repo_path':repo_root}).encode(),installed,alive=lambda:True)
    observed=json.loads(result['html'])
    assert not observed['source_visible'] and not observed['home_visible'] and not observed['network']
    assert observed['cwd']=='/tmp' and 'DATABASE_URL' not in observed['env'] and 'OPENAI_API_KEY' not in observed['env']
    assert set(observed['env']) <= {'PATH','LC_ALL','PWD','OPENBLAS_NUM_THREADS','OMP_NUM_THREADS'}
    assert observed['env'].get('PWD')=='/tmp'
    assert observed['limits']['RLIMIT_AS']==[1610612736]*2
    assert observed['limits']['RLIMIT_CPU']==[20]*2
    assert observed['limits']['RLIMIT_NPROC']==[16]*2
    assert observed['limits']['RLIMIT_NOFILE']==[64]*2
    assert observed['limits']['RLIMIT_FSIZE']==[0]*2


def test_real_timeout_kills_and_reaps_even_when_policy_check_stalls(isolated_probe,monkeypatch):
    installed=isolated_probe('import time; time.sleep(60)\n')
    original=process.subprocess.Popen
    seen=[]
    signals=[]
    original_kill=process.os.killpg
    def signal_group(pid,sig):
        signals.append(pid)
        return original_kill(pid,sig)
    def record(*args,**kwargs):
        child=original(*args,**kwargs);seen.append(child);return child
    monkeypatch.setattr(process.subprocess,'Popen',record)
    monkeypatch.setattr(process.os,'killpg',signal_group)
    monkeypatch.setattr(process,'TIMEOUT',.3)
    def stalled_policy():
        time.sleep(.7)
        assert seen[0].poll() is not None  # independent deadline killed/reaped it
        return True
    start=time.monotonic()
    with pytest.raises(process.PreviewUnavailable):
        process.render(b'{}',installed,alive=stalled_policy)
    assert time.monotonic()-start<2 and seen[0].returncode is not None
    assert not Path('/proc',str(seen[0].pid)).exists()
    assert signals==[seen[0].pid]  # never signal a reaped, potentially reused PID


def test_failed_termination_never_claims_reaped_evidence(isolated_probe,monkeypatch):
    installed=isolated_probe('import time;time.sleep(60)\n')
    original=process.subprocess.Popen
    original_kill=process.os.killpg
    seen=[]
    def record(*args,**kwargs):
        child=original(*args,**kwargs);seen.append(child);return child
    def cannot_signal(*args):raise PermissionError('Synthetic termination failure')
    monkeypatch.setattr(process.subprocess,'Popen',record)
    monkeypatch.setattr(process.os,'killpg',cannot_signal)
    evidence=process.Supervision()
    try:
        with pytest.raises(PermissionError):
            process.render(b'{}',installed,alive=lambda:False,supervision=evidence)
        assert evidence.may_be_running and seen[0].poll() is None
        assert all(pipe.closed for pipe in (seen[0].stdin,seen[0].stdout,seen[0].stderr))
    finally:
        if seen:
            try:original_kill(seen[0].pid,process.signal.SIGKILL)
            except ProcessLookupError:pass
            seen[0].wait(timeout=5)


def test_failed_watchdog_start_still_reaps_spawned_process(isolated_probe,monkeypatch):
    installed=isolated_probe('import time;time.sleep(60)\n')
    original=process.subprocess.Popen
    seen=[]
    def record(*args,**kwargs):
        child=original(*args,**kwargs);seen.append(child);return child
    class NoThread(process.threading.Timer):
        def start(self):raise RuntimeError('Synthetic thread capacity failure')
    monkeypatch.setattr(process.subprocess,'Popen',record)
    monkeypatch.setattr(process.threading,'Timer',NoThread)
    with pytest.raises(RuntimeError,match='Synthetic thread capacity'):
        process.render(b'{}',installed,alive=lambda:True)
    assert seen[0].returncode is not None and not Path('/proc',str(seen[0].pid)).exists()


@pytest.mark.parametrize('mode',['stdout','stderr','cancel','memory'])
def test_real_output_memory_and_cancel_bounds(isolated_probe,monkeypatch,mode):
    sources={'stdout':"import sys;sys.stdout.buffer.write(b'x'*200000);sys.stdout.flush()",
             'stderr':"import sys;sys.stderr.buffer.write(b'x'*200000);sys.stderr.flush()",
             'cancel':'import time;time.sleep(60)',
             'memory':'x=bytearray(2*1024*1024*1024)'}
    installed=isolated_probe(sources[mode])
    monkeypatch.setattr(process,'MAX_OUTPUT',1024)
    monkeypatch.setattr(process,'MAX_STDERR',1024)
    start=time.monotonic()
    with pytest.raises(process.PreviewUnavailable):
        process.render(b'{}',installed,alive=lambda:mode!='cancel')
    assert time.monotonic()-start<5


def test_readiness_total_deadline_kills_and_reaps_renderer(isolated_probe, monkeypatch, capsys):
    from apps.assistant import preview_readiness as readiness
    installed = isolated_probe('import time; time.sleep(60)\n')
    monkeypatch.setattr(process, 'installation', lambda: installed)
    monkeypatch.setattr(readiness, 'DEADLINE', .3)
    original = process.subprocess.Popen
    seen = []
    def record(*args, **kwargs):
        child = original(*args, **kwargs)
        seen.append(child)
        return child
    monkeypatch.setattr(process.subprocess, 'Popen', record)
    started = time.monotonic()
    assert readiness.main() == 1
    assert json.loads(capsys.readouterr().out) == {'state': 'check-timeout'}
    assert time.monotonic() - started < 2
    assert seen[0].returncode is not None
    assert not Path('/proc', str(seen[0].pid)).exists()


def test_readiness_success_requires_real_fixed_renderer(trusted_install):
    from apps.assistant import preview_readiness as readiness
    result = readiness.check()
    assert result == {'state': 'ready', 'fingerprint': trusted_install.fingerprint,
                      'profile': process.PROFILE, 'version': readiness.__version__}
