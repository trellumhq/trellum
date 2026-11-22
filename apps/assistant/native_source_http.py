"""Bounded exact native directory reads through the fixed-host verifier transport."""
import base64
import hashlib
from urllib.parse import quote
try:
    from . import remote_verify_http as http
except ImportError:
    import sys
    http = sys.modules['trellum_fixed_verifier']

MAX_FILES = 16
MAX_BYTES = 256 * 1024
MAX_OUTPUT = 400 * 1024


def observe(request):
    http.require(type(request) is dict and set(request) == {'url', 'branch', 'slug', 'token', 'deadline', 'mode'})
    http.require(request['mode'] == 'native_source_v1')
    import time
    http.require(type(request['deadline']) in (int, float) and time.time() < request['deadline'])
    owner, repository = http.configuration(request['url'], request['branch'])
    slug, branch = request['slug'], request['branch']
    import re
    http.require(type(slug) is str and re.fullmatch('[a-z0-9][a-z0-9-]{0,199}', slug))
    reader = http.Reader(request['token'])
    # This mode has a separate finite request bound, retaining all transport,
    # wire, DNS, deadline and process limits of the existing verifier.
    reader.request_limit = 9 + 2 * MAX_FILES
    root = '/repos/' + owner + '/' + repository
    ref = root + '/git/ref/heads/' + quote(branch, safe='')
    identity = http.identity(reader.get(root), owner, repository)
    http.require(reader.get(root + '/hash-algorithm') == {'hash_algorithm': 'sha1'}, 'unsupported')
    commit = http.head(reader.get(ref), branch)
    value = reader.get(root + '/git/commits/' + commit)
    http.require(http.oid(value.get('sha')) == commit and type(value.get('tree')) is dict)
    tree = http.oid(value['tree'].get('sha'))
    def children(sha):
        return http.tree(reader.get(root + '/git/trees/' + sha), sha)
    entries = children(tree)
    reports = entries.get('reports')
    http.require(reports is not None and reports[:2] == ('tree', '040000'), 'unsupported')
    entries = children(reports[2])
    target = entries.get(slug)
    http.require(target is not None and target[:2] == ('tree', '040000'), 'unsupported')
    files, manifest, total = [], [], 0
    pending = [('', target[2])]
    visited = 0
    while pending:
        prefix, sha = pending.pop()
        visited += 1
        http.require(visited <= MAX_FILES, 'unsupported')
        for name, (kind, mode, sha) in sorted(children(sha).items()):
            path = prefix + name
            http.require(len(path) <= 300 and len(path.split('/')) <= 8, 'unsupported')
            if kind == 'tree':
                http.require(len(pending) < MAX_FILES, 'unsupported')
                pending.append((path + '/', sha))
                continue
            http.require(kind == 'blob' and mode in ('100644', '100755')
                         and (path.endswith('.py') or path == 'report.yaml'), 'unsupported')
            http.require(len(files) < MAX_FILES, 'unsupported')
            blob = reader.get(root + '/git/blobs/' + sha)
            http.require(blob.get('sha') == sha and blob.get('encoding') == 'base64'
                         and type(blob.get('size')) is int and 0 <= blob['size'] <= MAX_BYTES
                         and type(blob.get('content')) is str)
            data = base64.b64decode(blob['content'].replace('\n', ''), validate=True)
            total += len(data)
            http.require(len(data) == blob['size'] and total <= MAX_BYTES)
            http.require(hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest() == sha)
            text = data.decode('utf-8', errors='strict')
            http.require('\0' not in text)
            path = 'reports/' + slug + '/' + path
            files.append({'path': path, 'content': text})
            manifest.append({'path': path, 'oid': sha, 'mode': mode,
                             'sha256': hashlib.sha256(data).hexdigest(), 'byte_count': len(data)})
    http.require(http.identity(reader.get(root), owner, repository) == identity, 'stale')
    http.require(http.head(reader.get(ref), branch) == commit, 'stale')
    return {'schema': 1, 'repository': identity, 'commit': commit, 'tree': tree,
            'directory_tree': target[2], 'files': sorted(files, key=lambda f: f['path']),
            'manifest': sorted(manifest, key=lambda f: f['path'])}
