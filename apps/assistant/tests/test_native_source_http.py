"""Finite fixed-host read protocol with synthetic Git objects only."""
import base64
import hashlib
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from apps.assistant import native_source_http as native, remote_verify_http as http


def objects():
    root, reports, directory = 'a' * 40, 'b' * 40, 'c' * 40
    data = b'slug: fresh\n'
    blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
    def tree(sha, entries):
        return {'sha': sha, 'truncated': False, 'tree': [
            {'path': name, 'mode': mode, 'type': kind, 'sha': oid} for name, mode, kind, oid in entries]}
    repository = {'id': 12, 'node_id': 'R_12', 'name': 'repo', 'full_name': 'owner/repo', 'owner': {'id': 3, 'login': 'owner'}}
    base = '/repos/owner/repo'
    values = {base: repository, base + '/hash-algorithm': {'hash_algorithm': 'sha1'},
        base + '/git/ref/heads/main': {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': 'd' * 40}},
        base + '/git/commits/' + 'd' * 40: {'sha': 'd' * 40, 'tree': {'sha': root}},
        base + '/git/trees/' + root: tree(root, [('reports', '040000', 'tree', reports)]),
        base + '/git/trees/' + reports: tree(reports, [('fresh', '040000', 'tree', directory)]),
        base + '/git/trees/' + directory: tree(directory, [('report.yaml', '100644', 'blob', blob)]),
        base + '/git/blobs/' + blob: {'sha': blob, 'encoding': 'base64', 'size': len(data), 'content': base64.b64encode(data).decode()}}
    return values, base, directory, blob


def request():
    return {'url': 'https://github.com/owner/repo', 'branch': 'main', 'slug': 'fresh',
            'token': '', 'deadline': time.time() + 10, 'mode': 'native_source_v1'}


def test_exact_existing_directory_reads_pinned_blobs():
    values, base, directory, blob = objects()
    calls = []
    class Reader:
        def __init__(self, token):
            assert token == ''
        def get(self, path):
            calls.append(path)
            return values[path]
    with patch.object(http, 'Reader', Reader):
        result = native.observe(request())
    assert result['files'] == [{'path': 'reports/fresh/report.yaml', 'content': 'slug: fresh\n'}]
    assert result['directory_tree'] == directory and result['manifest'][0]['oid'] == blob
    assert len(calls) == 10 and calls[-1] == base + '/git/ref/heads/main'
    assert not any('/contents/' in path for path in calls)


def test_fixed_worker_preserves_near_limit_unicode_source(monkeypatch):
    values, base, directory, _ = objects()
    content = '# ' + '測定😀' * 26_000 + '\n'
    data = content.encode('utf-8')
    assert len(data) + len(b'slug: fresh\n') < native.MAX_BYTES
    blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
    values[base + '/git/trees/' + directory]['tree'].append(
        {'path': 'generator.py', 'mode': '100644', 'type': 'blob', 'sha': blob})
    values[base + '/git/blobs/' + blob] = {
        'sha': blob, 'encoding': 'base64', 'size': len(data),
        'content': base64.b64encode(data).decode('ascii')}

    class Reader:
        def __init__(self, token):
            assert token == ''

        def get(self, path):
            return values[path]

    output = io.BytesIO()
    with monkeypatch.context() as boundary:
        boundary.setattr(http, 'Reader', Reader)
        boundary.setattr(http.signal, 'alarm', lambda *_: None)
        boundary.setattr(http.resource, 'setrlimit', lambda *_: None)
        boundary.setattr(http.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(request()).encode())))
        boundary.setattr(http.sys, 'stdout', SimpleNamespace(buffer=output))
        boundary.setitem(http.sys.modules, 'trellum_fixed_verifier', http)
        http.main()

    encoded = output.getvalue()
    assert len(encoded) <= native.MAX_OUTPUT
    result = json.loads(encoded)
    assert result['state'] == 'success'
    assert result['proof']['files'][0] == {'path': 'reports/fresh/generator.py', 'content': content}
    assert result['proof']['manifest'][0]['sha256'] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize('change', ['symlink', 'submodule', 'unsupported_file', 'blob_hash', 'blob_size', 'truncated', 'missing_target', 'too_many'])
def test_unsupported_or_inexact_source_refuses(change):
    values, base, directory, blob = objects()
    tree = values[base + '/git/trees/' + directory]
    if change == 'symlink': tree['tree'][0]['mode'] = '120000'
    elif change == 'submodule': tree['tree'][0].update(mode='160000', type='commit')
    elif change == 'unsupported_file': tree['tree'][0]['path'] = 'rows.json'
    elif change == 'blob_hash': values[base + '/git/blobs/' + blob]['content'] = base64.b64encode(b'wrong bytes!').decode()
    elif change == 'blob_size': values[base + '/git/blobs/' + blob]['size'] += 1
    elif change == 'truncated': tree['truncated'] = True
    elif change == 'missing_target': values[base + '/git/trees/' + 'b' * 40]['tree'] = []
    elif change == 'too_many':
        tree['tree'] = [dict(tree['tree'][0], path=str(i) + '.py') for i in range(native.MAX_FILES + 1)]
    class Reader:
        def __init__(self, token): pass
        def get(self, path): return values[path]
    with patch.object(http, 'Reader', Reader), pytest.raises(http.Refused):
        native.observe(request())
