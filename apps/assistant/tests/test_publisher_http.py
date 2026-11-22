"""Synthetic sockets exercise actual stdlib HTTP and fixed GraphQL protocol."""
import copy
import json
import time
import uuid

import pytest

from apps.assistant import publisher_http as http
from apps.assistant.tests.test_publication_git import FILES, base
from apps.assistant.tests.test_remote_verify_http import Socket, wire

REQUEST = {'repository_node': 'R_12', 'repository_number': 12, 'qualified_ref': 'refs/heads/main',
           'expected_parent': 'a'*40, 'slug': 'fresh'}


def ref(head='a'*40):
    return {'id': 'REF_12_main', 'name': 'main', 'prefix': 'refs/heads/',
            'repository': {'id': 'R_12', 'databaseId': 12}, 'target': {'__typename': 'Commit', 'oid': head}}


def observe_values():
    root, reports = base()
    value = {'node': {'id': 'R_12', 'databaseId': 12, 'ref': ref(),
                     'object': {'oid': 'a'*40, 'tree': {'oid': root['sha']}}}}
    return [{'hash_algorithm': 'sha1'}, {'data': value}, root, reports, {'data': value}]


def plan():
    from apps.assistant.publication_git import resulting_tree
    tree, files = resulting_tree(*base(), FILES, 'fresh')
    return {k: v for k, v in REQUEST.items() if k != 'slug'} | {
        'expected_tree': tree, 'additions': files, 'ref_node': 'REF_12_main', 'marker': str(uuid.uuid4())}


def commit(request, sha='b'*40):
    return {'oid': sha, 'message': http.message(request['marker']), 'repository': {'id': 'R_12'},
            'tree': {'oid': request['expected_tree']},
            'parents': {'totalCount': 1, 'nodes': [{'oid': request['expected_parent']}]}}


def mutation_response(request):
    return {'data': {'createCommitOnBranch': {'clientMutationId': request['marker'],
        'commit': commit(request), 'ref': ref('b'*40)}}}


def history(request, *, advance=False, match=True, exhausted=False):
    nodes = [commit(request)] if match else []
    if advance or not match:
        other = commit(request, 'c'*40)
        other['message'] = 'Other commit'
        nodes.insert(0, other)
    reference = ref(nodes[0]['oid'])
    reference['target']['history'] = {'nodes': nodes, 'pageInfo': {'hasNextPage': exhausted}}
    return {'data': {'node': {'id': 'R_12', 'databaseId': 12, 'ref': reference}}}


@pytest.fixture
def transport(monkeypatch):
    sent, queue = [], []
    monkeypatch.setattr(http.r, 'addresses', lambda: ['140.82.112.6'])
    def connect(connection):
        assert connection.host == 'api.github.com' and connection.port == 443
        connection.sock = Socket(queue.pop(0), sent)
    monkeypatch.setattr(http.r.PinnedHTTPS, 'connect', connect)
    def run(mode, values, request):
        queue.extend(wire(v) if not isinstance(v, bytes) else v for v in values)
        return getattr(http, mode)(http.Client('synthetic-token', time.time()+20), request)
    return run, sent, queue


def test_fixed_observation_and_single_exact_mutation(transport, monkeypatch):
    run, sent, queue = transport
    monkeypatch.setenv('GITHUB_TOKEN', 'ambient-secret')
    monkeypatch.setenv('HTTPS_PROXY', 'http://ambient.invalid')
    proof = run('observe', observe_values(), REQUEST)
    assert proof['ref_node'] == 'REF_12_main' and proof['root'] == base()[0]
    request = plan()
    assert run('publish', [mutation_response(request)], request)['commit'] == 'b'*40
    requests = b''.join(sent)
    assert requests.count(b'POST /graphql ') == 3
    assert requests.count(b'mutation TrellumPublication(') == 1
    assert b'repositoryNameWithOwner' not in requests and b'deletions' not in requests
    assert b'updateRef' not in requests and b'ambient' not in requests
    body = json.loads(sent[-1])
    variables = body['variables']['input']
    assert variables['branch'] == {'id': 'REF_12_main'}
    assert variables['expectedHeadOid'] == 'a'*40
    assert variables['fileChanges'] == {'additions': request['additions']}
    assert 'author' not in variables and not queue


@pytest.mark.parametrize('change', ['repo', 'ref', 'head', 'echo', 'tree', 'parents', 'message', 'oid'])
def test_malformed_success_is_unconfirmed_boundary(transport, change):
    request = plan()
    value = mutation_response(request)
    result = value['data']['createCommitOnBranch']
    if change == 'repo': result['ref']['repository']['id'] = 'R_other'
    elif change == 'ref': result['ref']['id'] = 'REF_other'
    elif change == 'head': result['ref']['target']['oid'] = 'c'*40
    elif change == 'echo': result['clientMutationId'] = str(uuid.uuid4())
    elif change == 'tree': result['commit']['tree']['oid'] = 'c'*40
    elif change == 'parents': result['commit']['parents']['totalCount'] = 2
    elif change == 'message': result['commit']['message'] += '\nprivate data'
    else: result['commit']['oid'] = 'a'*64
    with pytest.raises(http.Refused): transport[0]('publish', [value], request)
    assert b''.join(transport[1]).count(b'mutation TrellumPublication(') == 1


@pytest.mark.parametrize('advance,match,exhausted', [(False,True,False),(True,True,False),
    (True,False,True),(False,False,False)])
def test_reconcile_bounded_reachable_history_only(transport, advance, match, exhausted):
    request = plan()
    value = history(request, advance=advance, match=match, exhausted=exhausted)
    result = transport[0]('reconcile', [value], request)
    assert result['commit'] == ('b'*40 if match else None)
    assert result['head'] == ('c'*40 if advance or not match else 'b'*40)
    sent = b''.join(transport[1])
    assert b'history(first:32)' in sent and b'mutation ' not in sent


def test_original_head_is_not_negative_evidence(transport):
    request = plan()
    value = history(request, match=False)
    value['data']['node']['ref']['target']['oid'] = 'a'*40
    value['data']['node']['ref']['target']['history']['nodes'][0]['oid'] = 'a'*40
    assert transport[0]('reconcile', [value], request) == {'commit': None, 'head': 'a'*40}


@pytest.mark.parametrize('change', ['truncated', 'wrong_repo', 'wrong_ref', 'sha256', 'collision'])
def test_preparation_refusals(transport, change):
    values = copy.deepcopy(observe_values())
    if change == 'truncated': values[2]['truncated'] = True
    elif change == 'wrong_repo': values[1]['data']['node']['id'] = 'R_other'
    elif change == 'wrong_ref': values[1]['data']['node']['ref']['prefix'] = 'refs/tags/'
    elif change == 'sha256': values[0]['hash_algorithm'] = 'sha256'
    else: values[3]['tree'][0]['path'] = 'fresh'
    with pytest.raises(http.Refused): transport[0]('observe', values, REQUEST)
    assert b'mutation ' not in b''.join(transport[1])


@pytest.mark.parametrize('response', [
    wire({}, status=302, headers={'Location':'http://localhost/secret'}),
    wire({}, status=503), wire({'errors':[{'message':'provider-secret'}]}),
    wire(b'{"data":{},"data":{}}'), wire(b'{' + b'"x":['*20 + b'0' + b']'*20 + b'}'),
    wire(b'{}', headers={'Content-Type':'text/html','Content-Length':'2'}),
    wire(b'{}', headers={'Content-Type':'application/json','Content-Encoding':'gzip','Content-Length':'2'}),
])
def test_bad_http_never_retries_or_follows_redirect(transport, response):
    with pytest.raises(http.Refused): transport[0]('publish', [response], plan())
    assert b''.join(transport[1]).count(b'mutation TrellumPublication(') == 1


def test_nonempty_token_required_before_dns(monkeypatch):
    monkeypatch.setattr(http.r, 'addresses', lambda: pytest.fail('DNS before auth validation'))
    with pytest.raises(http.Refused): http.Client('', time.time()+10)


@pytest.mark.parametrize('address', ['127.0.0.1','10.0.0.1','::1','::ffff:140.82.112.6','169.254.169.254'])
def test_mixed_dns_refuses_every_answer(monkeypatch, address):
    monkeypatch.setattr(http.r.socket, 'getaddrinfo', lambda *a, **k: [
        (2,1,6,'',('140.82.112.6',443)), (2,1,6,'',(address,443))])
    with pytest.raises(http.Refused): http.Client('synthetic', time.time()+10)


@pytest.mark.parametrize('bad', ['tree','parent','message_only','duplicate','too_long','inaccessible','wrong_branch'])
def test_reconcile_never_accepts_weak_history_evidence(transport, bad):
    request=plan()
    value=history(request)
    reference=value['data']['node']['ref']
    listing=reference['target']['history']
    matched=listing['nodes'][0]
    if bad=='tree': matched['tree']['oid']='0'*40
    elif bad=='parent': matched['parents']['nodes'][0]['oid']='0'*40
    elif bad=='message_only': matched.pop('repository')
    elif bad=='duplicate': listing['nodes']*=2
    elif bad=='too_long': listing['nodes']*=33
    elif bad=='inaccessible': value={'data':{'node':None}}
    else: reference['id']='REF_other'
    with pytest.raises(http.Refused): transport[0]('reconcile',[value],request)
    assert b'mutation ' not in b''.join(transport[1])


def test_client_mutation_echo_is_not_provider_idempotency(transport):
    # Direct protocol calls would issue two writes with the same echo. Durable
    # run_once fencing (tested separately) is what prevents a second dispatch.
    request=plan()
    transport[0]('publish',[mutation_response(request)],request)
    transport[0]('publish',[mutation_response(request)],request)
    assert b''.join(transport[1]).count(b'mutation TrellumPublication(')==2
