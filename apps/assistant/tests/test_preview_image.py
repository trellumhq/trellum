"""Opt-in tests of the actual built image under default namespace restrictions.

Set TRELLUM_PREVIEW_TEST_IMAGE to a locally built portal image. No daemon is
mounted into the disposable test container; only this host test uses Docker.
"""
import json
import os
import subprocess
import uuid

import pytest

from trellum_portal import __version__

pytestmark = pytest.mark.heavy
IMAGE = os.environ.get('TRELLUM_PREVIEW_TEST_IMAGE')


@pytest.fixture
def container():
    if not IMAGE:
        pytest.skip('Set TRELLUM_PREVIEW_TEST_IMAGE to the task-built portal image')
    def run(source):
        name = 'trellum-preview-307-test-' + uuid.uuid4().hex
        command = ['docker', 'run', '--rm', '--name', name,
                   '--label', 'trellum.task=trusted-preview-307', '--network', 'none',
                   '--memory', '768m', '--cpus', '1', '--pids-limit', '64',
                   '--read-only', '--tmpfs', '/tmp:rw,noexec,nosuid,size=32m',
                   '--entrypoint', '/usr/local/bin/python', IMAGE, '-B', '-c', source]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=50)
            assert result.returncode == 0, (result.stdout[:1000], result.stderr[:1000])
            return json.loads(result.stdout)
        finally:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=15)
    return run


def test_image_installed_wheel_identity_and_native_worker(container):
    result = container('''
import json, os, subprocess
from importlib.metadata import distributions
from pathlib import Path
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from apps.assistant import preview_process as p, preview_readiness as r
first = p.installation()
locked = {}
for path in ('/app/constraints.txt', '/app/trellum/requirements.txt'):
    for line in Path(path).read_text().splitlines():
        if line.startswith('#') or '==' not in line:
            continue
        requirement = Requirement(line)
        if requirement.marker is None or requirement.marker.evaluate():
            for spec in requirement.specifier:
                if spec.operator == '==':
                    locked[canonicalize_name(requirement.name)] = spec.version
mismatches = {
    dist.metadata['Name']: [dist.version, locked.get(canonicalize_name(dist.metadata['Name']))]
    for dist in distributions(path=[str(first.prefix / 'lib/python3.12/site-packages')])
    if canonicalize_name(dist.metadata['Name']) != 'trellum'
    and locked.get(canonicalize_name(dist.metadata['Name'])) != dist.version
}
os.environ['TRELLUM_RUNNER_ROLE'] = 'coordinator'
os.environ['PYTHONPATH'] = '/app'
os.environ['OPENAI_API_KEY'] = 'synthetic-not-inherited'
second = p.installation()
child = subprocess.run(['/opt/trellum-preview/bin/python', '-I', '-B', '-m', 'trellum.preview.worker'],
    input=r.PROBE, env={'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','LC_ALL':'C.UTF-8'}, cwd='/tmp', capture_output=True, timeout=30)
value = json.loads(child.stdout)
reject = subprocess.run(['/opt/trellum-preview/bin/python', '-I', '-B', '-m', 'trellum.preview.worker'],
    input=b'{"title":"synthetic-secret"}', env={'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','LC_ALL':'C.UTF-8'}, cwd='/tmp', capture_output=True, timeout=10)
print(json.dumps({'uid': os.getuid(), 'same_identity': first == second, 'fingerprint': first.fingerprint,
    'runtime': value['runtime'], 'title': value['title'], 'pin_mismatches': mismatches,
    'csp': 'connect-src &#x27;none&#x27;' in value['html'],
    'reject': json.loads(reject.stdout), 'has_libpython': (first.prefix / 'lib/libpython3.12.so.1.0').is_file(),
    'daemon_visible': os.path.exists('/var/run/docker.sock')}))
''')
    assert result['uid'] == 10001 and result['same_identity']
    assert result['runtime'] == __version__ and result['title'] == 'Trusted preview readiness'
    assert result['csp'] and result['has_libpython'] and not result['daemon_visible']
    assert result['pin_mismatches'] == {}
    assert result['reject'] == {'protocol': 1, 'error': 'invalid-preview'}


def test_image_actual_profile_probe_retains_unavailable_under_restrictions(container):
    result = container('''
import json, time
from apps.assistant.preview_readiness import check
start = time.monotonic()
result = check()
result['elapsed'] = round(time.monotonic() - start, 3)
print(json.dumps(result))
''')
    assert result['state'] in {'ready', 'profile-unavailable'}, result
    assert result['elapsed'] < 35
    assert len(result['fingerprint']) == 64
