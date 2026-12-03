"""Fixed trusted GitHub protocol. Standalone stdlib worker; never source imports.

POST is used for GraphQL queries too. Only publish() can issue a mutation, once.
No response-derived routes, retries, redirects, ambient credentials or proxies.
"""
import base64
import importlib.util
import json
import math
import re
import resource
import signal
import sys
import time
from pathlib import Path

# -I excludes the application from sys.path. Load only the fixed adjacent trusted
# stdlib reader, retaining its DNS, TLS, wire and JSON parsing restrictions.
if __package__:
    from . import remote_verify_http as r
else:
    _spec = importlib.util.spec_from_file_location('_trellum_fixed_reader', Path(__file__).with_name('remote_verify_http.py'))
    r = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(r)
Refused, require, oid = r.Refused, r.require, r.oid
MAX_INPUT = 4 * 1024 * 1024
MAX_PROOF = 512 * 1024
WORKER_SECONDS = 20
COMMIT_FIELDS = '''oid message repository { id } tree { oid }
 parents(first:2) { totalCount nodes { oid } }'''
REF_FIELDS = '''id name prefix repository { id databaseId }
 target { __typename oid }'''
OBSERVE = '''query TrellumPublicationBase($repo:ID!,$branch:String!,$base:GitObjectID!) {
 node(id:$repo) { ... on Repository { id databaseId
 ref(qualifiedName:$branch) { ''' + REF_FIELDS + ''' }
 object(oid:$base) { ... on Commit { oid tree { oid } } } } } }'''
MUTATION = '''mutation TrellumPublication($input:CreateCommitOnBranchInput!) {
 createCommitOnBranch(input:$input) { clientMutationId
 commit { ''' + COMMIT_FIELDS + ''' }
 ref { ''' + REF_FIELDS + ''' } } }'''
HISTORY = '''query TrellumPublicationHistory($repo:ID!,$branch:String!) {
 node(id:$repo) { ... on Repository { id databaseId
 ref(qualifiedName:$branch) { ''' + REF_FIELDS + '''
 target { ... on Commit { history(first:32) { pageInfo { hasNextPage }
 nodes { ''' + COMMIT_FIELDS + ''' } } } } } } } }'''


def message(marker):
    require(type(marker) is str and re.fullmatch('[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', marker))
    return 'Publish selected report source (' + marker + ')'


def node_id(value):
    require(type(value) is str and re.fullmatch('[A-Za-z0-9_=/+-]{1,200}', value))
    return value


class Client(r.Reader):
    def __init__(self, token, deadline):
        require(type(token) is str and bool(token), 'unsupported')
        super().__init__(token)
        self.deadline = deadline
        self.headers['User-Agent'] = 'Trellum-internal-publication'

    def graphql(self, query, variables):
        # No library retry, even on a partial send or HTTP 5xx.
        require(query in (OBSERVE, MUTATION, HISTORY))
        require(time.time() < self.deadline)
        payload = json.dumps({'query': query, 'variables': variables}, ensure_ascii=True,
                             allow_nan=False, separators=(',', ':')).encode()
        require(len(payload) <= MAX_INPUT)
        self.count += 1
        require(self.count <= 8)
        conn = r.PinnedHTTPS(self.address)
        counted = []
        class Response(r.http.client.HTTPResponse):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.fp = r.BoundedFile(self.fp, min(r.MAX_WIRE, r.MAX_TOTAL - self_total))
                counted.append(self.fp)
        self_total = self.total
        conn.response_class = Response
        try:
            conn.request('POST', '/graphql', body=payload, headers=self.headers | {'Content-Type': 'application/json'})
            response = conn.getresponse()
            require(response.status == 200)
            headers = response.getheaders()
            require(sum(len(k.encode()) + len(v.encode()) + 4 for k, v in headers) <= r.MAX_HEADERS)
            for name in ('content-length', 'content-encoding', 'content-type', 'transfer-encoding'):
                require(sum(k.lower() == name for k, _ in headers) <= 1)
            require(response.getheader('Content-Encoding', 'identity').lower() == 'identity')
            content_type = response.getheader('Content-Type', '').lower().replace(' ', '')
            require(content_type.split(';')[0] == 'application/json')
            require('charset=' not in content_type or content_type.endswith('charset=utf-8'))
            length, transfer = response.getheader('Content-Length'), response.getheader('Transfer-Encoding')
            require(transfer is None or transfer.lower() == 'chunked')
            require(transfer is None or length is None)
            require(length is None or (length.isascii() and length.isdigit() and int(length) <= r.MAX_RESPONSE))
            data = response.read(r.MAX_RESPONSE + 1)
            self.total += counted[0].used
            require(len(data) <= r.MAX_RESPONSE and self.total <= r.MAX_TOTAL)
            require(length is None or int(length) == len(data))
            value = r.document(data)
            require(set(value) <= {'data', 'errors', 'extensions'} and not value.get('errors'))
            require(type(value.get('data')) is dict)
            return value['data']
        finally:
            conn.close()

    def get(self, path):
        require(time.time() < self.deadline)
        return super().get(path)


def binding(request):
    node_id(request['repository_node'])
    require(type(request['repository_number']) is int and 0 < request['repository_number'] < 2**63)
    branch = request['qualified_ref']
    require(type(branch) is str and branch.startswith('refs/heads/'))
    r.configuration('https://github.com/owner/repository', branch.removeprefix('refs/heads/'))
    if 'ref_node' in request:
        node_id(request['ref_node'])


def reference(value, request):
    require(type(value) is dict)
    node_id(value.get('id'))
    repo = value.get('repository')
    require(type(repo) is dict and repo.get('id') == request['repository_node']
            and type(repo.get('databaseId')) is int and repo['databaseId'] == request['repository_number'])
    require(value.get('prefix') == 'refs/heads/' and value.get('name') == request['qualified_ref'][11:])
    if 'ref_node' in request:
        require(value['id'] == request['ref_node'])
    target = value.get('target')
    require(type(target) is dict and target.get('__typename') == 'Commit')
    return oid(target.get('oid'))


def repository(value, request):
    require(type(value) is dict and value.get('id') == request['repository_node']
            and type(value.get('databaseId')) is int and value['databaseId'] == request['repository_number'])
    return value


def exact_commit(value, request):
    require(type(value) is dict)
    commit = oid(value.get('oid'))
    require(value.get('repository') == {'id': request['repository_node']})
    require(value.get('tree') == {'oid': request['expected_tree']})
    require(value.get('message') == message(request['marker']))
    parents = value.get('parents')
    require(type(parents) is dict and type(parents.get('totalCount')) is int
            and parents['totalCount'] == 1 and parents.get('nodes') == [{'oid': request['expected_parent']}])
    return commit


def observe(client, request):
    binding(request)
    base = oid(request['expected_parent'])
    # Hash support is established before any source is supplied to the worker.
    require(client.get('/repositories/' + str(request['repository_number']) + '/hash-algorithm')
            == {'hash_algorithm': 'sha1'}, 'unsupported')
    variables = {'repo': request['repository_node'], 'branch': request['qualified_ref'], 'base': base}
    value = repository(client.graphql(OBSERVE, variables).get('node'), request)
    ref = value.get('ref')
    require(reference(ref, request) == base, 'stale')
    commit = value.get('object')
    require(type(commit) is dict and commit.get('oid') == base and type(commit.get('tree')) is dict)
    root_oid = oid(commit['tree'].get('oid'))
    prefix = '/repositories/' + str(request['repository_number']) + '/git/trees/'
    root = client.get(prefix + root_oid)
    entries = r.tree(root, root_oid)
    reports = entries.get('reports')
    require(not any(n.casefold() == 'reports' and n != 'reports' for n in entries))
    subtree = None
    if reports:
        require(reports[:2] == ('tree', '040000'))
        subtree = client.get(prefix + reports[2])
        children = r.tree(subtree, reports[2])
        require(not any(n.casefold() == request['slug'].casefold() for n in children), 'collision')
    again = repository(client.graphql(OBSERVE, variables).get('node'), request)
    require(again.get('ref') == ref and again.get('object') == commit, 'stale')
    return {'repository_node': value['id'], 'repository_number': value['databaseId'],
            'ref_node': ref['id'], 'qualified_ref': request['qualified_ref'],
            'expected_parent': base, 'root': root, 'reports': subtree}


def wire_request(request):
    binding(request)
    oid(request['expected_parent'])
    oid(request['expected_tree'])
    files = request['additions']
    require(type(files) is list and 2 <= len(files) <= 128)
    total, seen = 0, set()
    for f in files:
        require(type(f) is dict and set(f) == {'path', 'contents'})
        path = f['path']
        require(type(path) is str and len(path) <= 512
                and re.fullmatch(r'reports/[a-z0-9][a-z0-9-]{0,199}/[A-Za-z0-9_./-]+', path)
                and all(p not in ('', '.', '..') for p in path.split('/')) and path not in seen)
        seen.add(path)
        require(type(f['contents']) is str)
        data = base64.b64decode(f['contents'], validate=True)
        if re.fullmatch(r'reports/[a-z0-9][a-z0-9-]{0,199}/evidence/[A-Za-z0-9][A-Za-z0-9._-]{0,79}\.png', path):
            require(0 < len(data) <= 1024 * 1024 and data.startswith(b'\x89PNG\r\n\x1a\n'))
        else:
            data.decode('utf-8', errors='strict')
            require(len(data) <= 512 * 1024)
        total += len(data)
        require(total <= 2 * 1024 * 1024)
    return {'branch': {'id': request['ref_node']}, 'expectedHeadOid': request['expected_parent'],
            'message': {'headline': message(request['marker'])}, 'fileChanges': {'additions': files},
            'clientMutationId': request['marker']}


def publish(client, request):
    # This function has exactly one mutation call. The durable permit is owned
    # by the parent before the worker receives these bytes; echo is NOT a retry key.
    result = client.graphql(MUTATION, {'input': wire_request(request)}).get('createCommitOnBranch')
    require(type(result) is dict and result.get('clientMutationId') == request['marker'])
    commit = exact_commit(result.get('commit'), request)
    head = reference(result.get('ref'), request)
    require(head == commit)
    return {'commit': commit, 'head': head, 'repository_node': request['repository_node'],
            'ref_node': request['ref_node'], 'marker': request['marker'],
            'commit_evidence': result['commit'], 'ref_evidence': result['ref']}


def reconcile(client, request):
    binding(request)
    value = client.graphql(HISTORY, {'repo': request['repository_node'],
                         'branch': request['qualified_ref']}).get('node')
    return history_proof(value, request)


def history_proof(value, request):
    value = repository(value, request)
    ref = value.get('ref')
    head = reference(ref, request)
    target = ref['target']
    history = target.get('history')
    require(type(history) is dict and type(history.get('nodes')) is list
            and 1 <= len(history['nodes']) <= 32
            and type(history.get('pageInfo')) is dict
            and type(history['pageInfo'].get('hasNextPage')) is bool)
    nodes = history['nodes']
    require(type(nodes[0]) is dict and nodes[0].get('oid') == head)
    seen, matches = set(), []
    for commit in nodes:
        require(type(commit) is dict)
        sha = oid(commit.get('oid'))
        require(sha not in seen)
        seen.add(sha)
        if commit.get('message') == message(request['marker']):
            matches.append(exact_commit(commit, request))
    # A bounded reachable history connection is the reachability evidence. A
    # matching object outside it, changed files, or original head is insufficient.
    require(len(matches) <= 1)
    if len(matches) == 1:
        if request.get('observed_commit'):
            require(matches[0] == request['observed_commit'])
        return {'commit': matches[0], 'head': head, 'repository_node': request['repository_node'],
                'ref_node': request['ref_node'], 'marker': request['marker'],
                'commit_evidence': next(c for c in nodes if c['oid'] == matches[0]), 'ref_evidence': ref}
    return {'commit': None, 'head': head}


def main():
    signal.alarm(WORKER_SECONDS)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (WORKER_SECONDS, WORKER_SECONDS))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    try:
        # Parser's response bound remains unchanged for the read-only verifier.
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        require(len(raw) <= MAX_INPUT)
        r.MAX_RESPONSE = MAX_INPUT
        request = r.document(raw)
        r.MAX_RESPONSE = MAX_PROOF
        require(set(request) == {'mode', 'request', 'token', 'deadline'})
        deadline = request['deadline']
        require(type(deadline) in (int, float) and math.isfinite(deadline) and time.time() < deadline)
        signal.alarm(max(1, min(WORKER_SECONDS, math.ceil(deadline - time.time()))))
        mode = request['mode']
        require(mode in ('observe', 'publish', 'reconcile'))
        client = Client(request['token'], deadline)
        proof = {'observe': observe, 'publish': publish, 'reconcile': reconcile}[mode](client, request['request'])
        result = {'state': 'success', 'proof': proof}
    except BaseException:  # noqa: BLE001 - never disclose provider diagnostics
        result = {'state': 'failure'}
    encoded = json.dumps(result, allow_nan=False, separators=(',', ':')).encode()
    if len(encoded) > MAX_PROOF:
        encoded = b'{"state":"failure"}'
    sys.stdout.buffer.write(encoded)


if __name__ == '__main__':
    main()
