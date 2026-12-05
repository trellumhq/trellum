"""Real stdlib HTTP parsing over a deterministic socket boundary; no network."""
import copy
import io
import json
import time
from unittest.mock import patch

import pytest

from apps.assistant import remote_verify_http as http

SHA, ROOT, REPORTS = 'a' * 40, 'b' * 40, 'c' * 40
REPOSITORY_URL = 'https://github.com/owner/repository.git'
REPOSITORY = {'id': 12, 'node_id': 'R_12', 'name': 'repository', 'full_name': 'owner/repository',
              'owner': {'id': 3, 'login': 'owner'}, 'temp_clone_token': 'must-never-survive'}


def observation_request(**overrides):
    return {'url': REPOSITORY_URL, 'branch': 'feature/next', 'slug': 'fresh',
            'token': 'synthetic-token', 'deadline': time.time() + 60, **overrides}


def reference(sha=SHA):
    return {'ref': 'refs/heads/feature/next', 'object': {'type': 'commit', 'sha': sha}}


def entry(name, kind='tree', mode='040000', sha=REPORTS):
    return {'path': name, 'type': kind, 'mode': mode, 'sha': sha}


def listing(sha, entries):
    return {'sha': sha, 'truncated': False, 'tree': entries}


def responses(root_absent=False):
    values = [copy.deepcopy(REPOSITORY), {'hash_algorithm': 'sha1'}, reference(),
        {'sha': SHA, 'tree': {'sha': ROOT}}, listing(ROOT, [] if root_absent else [entry('reports')])]
    if not root_absent:
        values.append(listing(REPORTS, [entry('other')]))
    return values + [copy.deepcopy(REPOSITORY), reference()]


class Socket:
    def __init__(self, response, sent):
        self.response, self.sent = response, sent

    def sendall(self, data):
        self.sent.append(data)

    def makefile(self, *args):
        return io.BytesIO(self.response)

    def close(self):
        pass


def wire(value, *, status=200, headers=None):
    body = value if type(value) is bytes else json.dumps(value).encode()
    headers = headers or {'Content-Type': 'application/json; charset=utf-8', 'Content-Length': str(len(body))}
    return (f'HTTP/1.1 {status} Synthetic\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in headers.items()) + '\r\n').encode() + body


@pytest.fixture
def transport(monkeypatch):
    sent, queue = [], []
    monkeypatch.setattr(http, 'addresses', lambda: ['140.82.112.6'])
    def connect(connection):
        assert connection.host == http.HOST and connection.port == 443
        assert connection.address == '140.82.112.6'
        connection.sock = Socket(queue.pop(0), sent)
    monkeypatch.setattr(http.PinnedHTTPS, 'connect', connect)
    def run(values, request=None):
        queue.extend(wire(v) for v in values)
        return http.observe(observation_request() if request is None else request)
    return run, sent, queue


def test_full_immutable_observation_and_exact_routes(transport, monkeypatch):
    run, sent, queue = transport
    monkeypatch.setenv('HTTPS_PROXY', 'http://secret.invalid')
    monkeypatch.setenv('GITHUB_TOKEN', 'ambient-secret')
    proof = run(responses())
    assert proof['base'] == SHA and proof['reports_tree'] == REPORTS
    assert proof['absence'] == 'complete_reports_tree_without_target'
    assert not queue
    requests = b''.join(sent)
    assert requests.count(b'GET ') == 8
    assert b'/git/ref/heads/feature%2Fnext HTTP' in requests
    assert b'matching-refs' not in requests and b'recursive' not in requests and b'blobs' not in requests
    assert requests.count(b'Authorization: Bearer synthetic-token') == 8
    assert b'ambient-secret' not in requests and b'secret.invalid' not in requests
    assert 'must-never-survive' not in json.dumps(proof)


def test_complete_root_absence_and_public_no_auth(transport):
    run, sent, _ = transport
    proof = run(responses(True), observation_request(token=''))
    assert proof['absence'] == 'complete_root_without_reports' and proof['reports_tree'] is None
    assert len(sent) == 7 and b'Authorization' not in b''.join(sent)


@pytest.mark.parametrize('kind,mode', [('tree', '040000'), ('blob', '100644'), ('blob', '120000'), ('commit', '160000')])
def test_any_target_is_collision(transport, kind, mode):
    values = responses()
    values[5] = listing(REPORTS, [entry('fresh', kind, mode)])
    with pytest.raises(http.Refused, match='collision'):
        transport[0](values)


@pytest.mark.parametrize('mutation', ['ancestor_symlink', 'ancestor_submodule', 'truncated', 'oversize',
    'duplicate_name', 'invalid_name', 'wrong_tree', 'wrong_commit', 'ref_prefix', 'ref_array',
    'changed_head', 'changed_repo', 'unknown_hash', 'sha256'])
def test_refuse_ambiguous_or_changed_objects(transport, mutation):
    values = responses()
    if mutation.startswith('ancestor_'):
        values[4]['tree'] = [entry('reports', *({'ancestor_symlink': ('blob', '120000'), 'ancestor_submodule': ('commit', '160000')}[mutation]))]
    elif mutation == 'truncated':
        values[5]['truncated'] = True
    elif mutation == 'oversize':
        values[5]['tree'] = [entry(str(i)) for i in range(http.MAX_ENTRIES + 1)]
    elif mutation == 'duplicate_name':
        values[5]['tree'] = [entry('other'), entry('OTHER')]
    elif mutation == 'invalid_name':
        values[4]['tree'] = [entry('reports/elsewhere')]
    elif mutation == 'wrong_tree':
        values[4]['sha'] = 'd' * 40
    elif mutation == 'wrong_commit':
        values[3]['sha'] = 'd' * 40
    elif mutation == 'ref_prefix':
        values[2]['ref'] += '-extra'
    elif mutation == 'ref_array':
        values[2] = [reference()]
    elif mutation == 'changed_head':
        values[-1] = reference('d' * 40)
    elif mutation == 'changed_repo':
        values[-2]['id'] = 99
    elif mutation == 'unknown_hash':
        values[1]['hash_algorithm'] = 'sha256'
    else:
        values[2]['object']['sha'] = 'a' * 64
    with pytest.raises(http.Refused):
        transport[0](values)


@pytest.mark.parametrize('body', [b'{"id":1,"id":2}', b'{"value":NaN}', b'{"v":Infinity}',
    b'{"v":' + b'[' * 17 + b'0' + b']' * 17 + b'}', b'\xff', b'\xef\xbb\xbf{}', b'{} garbage',
    b' ' * (http.MAX_RESPONSE + 1)], ids=['duplicate', 'nan', 'infinity', 'deep', 'encoding', 'bom', 'trailing', 'oversized'])
def test_strict_bounded_json(transport, body):
    with pytest.raises(http.Refused):
        transport[0]([body])


@pytest.mark.parametrize('status', [301, 302, 307, 401, 403, 404, 429, 500])
def test_non_200_is_never_absence(transport, status):
    _, _, queue = transport
    queue.append(wire({}, status=status))
    with pytest.raises(http.Refused):
        http.observe(observation_request())


@pytest.mark.parametrize('headers', [
    {'Content-Encoding': 'gzip', 'Content-Type': 'application/json'},
    {'Content-Type': 'text/html'}, {'Content-Type': 'application/json; charset=latin1'},
    {'Content-Type': 'application/json', 'Transfer-Encoding': 'gzip'},
    {'Content-Type': 'application/json', 'Transfer-Encoding': 'chunked', 'Content-Length': '2'},
    {'Content-Type': 'application/json', 'Content-Length': str(http.MAX_RESPONSE + 1)}])
def test_encoding_and_header_bounds(transport, headers):
    transport[2].append(wire({}, headers=headers))
    with pytest.raises(http.Refused):
        http.observe(observation_request())


@pytest.mark.parametrize('url', ['https://user@github.com/a/b', 'https://github.com:443/a/b',
    'https://github.com/a/b?x=1', 'https://github.com/a/b#x', 'https://github.com/a%2fb/c',
    'https://github.com/a/b/', 'https://github.com/a/b/extra', 'git@github.com:a/b',
    'http://github.com/a/b', 'https://github.com.evil/a/b', 'https://github.com/a/b\n',
    'https://github.com/a/..', 'https://enterprise.invalid/a/b'])
def test_canonical_configuration(url):
    with pytest.raises(http.Refused, match='unsupported'):
        http.configuration(url, 'main')


@pytest.mark.parametrize('branch', ['../main', 'heads//main', '-main', 'main.lock', 'main?x=1',
    'main%2fextra', 'main#x', 'main\n', 'main@{1}', 'main/../other'])
def test_branch_cannot_change_route(branch):
    with pytest.raises(http.Refused):
        http.configuration(REPOSITORY_URL, branch)


def test_mixed_private_reserved_dns_is_rejected():
    for addresses in (['140.82.112.6', '127.0.0.1'], ['10.0.0.1'], ['192.0.2.1'], ['::ffff:8.8.8.8'], []):
        with (patch.object(http.socket, 'getaddrinfo', return_value=[(0, 0, 0, '', (ip, 443)) for ip in addresses]),
              pytest.raises(http.Refused)):
            http.addresses()


def test_tls_uses_fixed_hostname_and_certificate_validation(monkeypatch):
    class Context:
        def wrap_socket(self, raw, *, server_hostname):
            assert server_hostname == 'api.github.com'
            return 'verified'
    context = Context()
    with patch.object(http.ssl, 'create_default_context', return_value=context), patch.object(http.socket, 'create_connection') as connect:
        conn = http.PinnedHTTPS('140.82.112.6')
        conn.connect()
        assert conn.sock == 'verified'
        connect.assert_called_once_with(('140.82.112.6', 443), timeout=4)


def test_chunk_framing_trailers_and_header_bytes_are_bounded(transport, monkeypatch):
    # A tiny decoded body cannot hide unlimited chunk framing/trailers.
    transport[2].append(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n'
                        b'2\r\n{}\r\n0\r\n' + (b'X-Trailer: x\r\n' * 50000) + b'\r\n')
    with pytest.raises(http.Refused):
        http.Reader('').get('/repos/owner/repository')
    transport[2].append(wire({}, headers={'Content-Type': 'application/json', 'X-Long': 'x' * (http.MAX_HEADERS + 1)}))
    with pytest.raises(http.Refused):
        http.Reader('').get('/repos/owner/repository')
    monkeypatch.setattr(http, 'MAX_TOTAL', 10)
    transport[2].append(wire({}))
    with pytest.raises(http.Refused):
        http.Reader('').get('/repos/owner/repository')
