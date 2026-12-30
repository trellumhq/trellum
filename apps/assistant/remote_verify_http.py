"""Fixed GitHub read-only protocol, also the isolated stdlib worker entrypoint.

No Django, source imports, environment credentials, proxies or response URLs.
All exceptions crossing the process boundary are fixed codes.
"""
import http.client
import ipaddress
import json
import math
import re
import resource
import signal
import socket
import ssl
import sys
import time
from urllib.parse import quote

HOST = 'api.github.com'
VERSION = '2026-03-10'
MAX_RESPONSE = 512 * 1024
MAX_TOTAL = 3 * 1024 * 1024
MAX_WIRE = MAX_RESPONSE + 32 * 1024
MAX_HEADERS = 16 * 1024
MAX_REQUESTS = 8
MAX_ENTRIES = 2048
MAX_INPUT = 8192
MAX_PROOF = 4096
WORKER_SECONDS = 20


class Refused(ValueError):
    def __init__(self, code='failure'):
        self.code = code
        super().__init__(code)


def require(condition, code='failure'):
    if not condition:
        raise Refused(code)


def configuration(url, branch):
    # Exact spelling is deliberate. No URL normalization can hide userinfo,
    # encoded separators, ports, alternate hosts or trailing path components.
    require(type(url) is str and len(url) <= 300, 'unsupported')
    match = re.fullmatch(r'https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]{1,100})', url)
    require(match is not None, 'unsupported')
    owner, repo = match.groups()
    repo = repo.removesuffix('.git')
    require(repo not in ('', '.', '..') and not repo.endswith('.git'), 'unsupported')
    require(type(branch) is str and 1 <= len(branch) <= 100
            and re.fullmatch(r'[A-Za-z0-9_./-]+', branch) is not None
            and not any(c in branch for c in ('..', '//', '@{'))
            and all(p and not p.startswith(('.', '-')) and not p.endswith(('.', '.lock')) for p in branch.split('/')), 'unsupported')
    return owner, repo


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def _constant(_):
    raise Refused()


def _float(value):
    number = float(value)
    require(math.isfinite(number))
    return number


def document(data):
    require(type(data) is bytes and len(data) <= MAX_RESPONSE)
    try:
        text = data.decode('utf-8', errors='strict')
        # Bound nesting before the parser allocates nested containers.
        depth, string, escape = 0, False, False
        for c in text:
            if string:
                if escape:
                    escape = False
                elif c == '\\':
                    escape = True
                elif c == '"':
                    string = False
            elif c == '"':
                string = True
            elif c in '[{':
                depth += 1
                require(depth <= 16)
            elif c in ']}':
                depth -= 1
                require(depth >= 0)
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=_float)
        require(type(value) is dict)
        pending = [value]
        while pending:
            item = pending.pop()
            if type(item) is dict:
                pending.extend(item.keys())
                pending.extend(item.values())
            elif type(item) is list:
                pending.extend(item)
            elif type(item) is str:
                require(not any(0xD800 <= ord(c) <= 0xDFFF for c in item))
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise Refused() from None


def oid(value):
    require(type(value) is str and re.fullmatch('[0-9a-f]{40}', value) is not None)
    return value


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, address):
        super().__init__(HOST, 443, timeout=4, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        raw = socket.create_connection((self.address, 443), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=HOST)
        except BaseException:
            raw.close()
            raise


def addresses():
    answers = socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)
    require(0 < len(answers) <= 32)
    result = []
    for answer in answers:
        address = ipaddress.ip_address(answer[4][0])
        require(address.is_global and not (address.is_private or address.is_reserved
                or address.is_multicast or address.is_unspecified or address.is_loopback
                or address.is_link_local or getattr(address, 'ipv4_mapped', None)))
        result.append(str(address))
    return result


class BoundedFile:
    """Count headers, chunk framing and trailers as well as decoded body bytes."""
    def __init__(self, stream, budget):
        self.stream, self.budget, self.used = stream, budget, 0

    def _count(self, data):
        self.used += len(data)
        require(self.used <= self.budget)
        return data

    def read(self, size=-1):
        size = self.budget + 1 if size < 0 else min(size, self.budget + 1)
        return self._count(self.stream.read(size))

    def readline(self, size=-1):
        data = self.stream.readline(8193 if size < 0 else min(size, 8193))
        require(len(data) <= 8192)
        return self._count(data)

    def flush(self):
        self.stream.flush()

    def close(self):
        self.stream.close()


class Reader:
    def __init__(self, token):
        require(type(token) is str and len(token) <= 4096
                and all(33 <= ord(c) < 127 for c in token))
        self.headers = {'Host': HOST, 'Accept': 'application/vnd.github+json',
                        'Accept-Encoding': 'identity', 'X-GitHub-Api-Version': VERSION,
                        'User-Agent': 'Trellum-read-only-verification'}
        if token:
            self.headers['Authorization'] = 'Bearer ' + token
        self.address = addresses()[0]  # Reject the entire mixed DNS set first.
        self.count, self.total = 0, 0

    def get(self, path):
        self.count += 1
        require(self.count <= getattr(self, "request_limit", MAX_REQUESTS))
        conn = PinnedHTTPS(self.address)
        budget = min(MAX_WIRE, MAX_TOTAL - self.total)
        counted = []
        class Response(http.client.HTTPResponse):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.fp = BoundedFile(self.fp, budget)
                counted.append(self.fp)
        conn.response_class = Response
        try:
            conn.request('GET', path, headers=self.headers)
            response = conn.getresponse()
            require(response.status == 200)  # Includes redirects/404/auth/rate limits.
            headers = response.getheaders()
            require(sum(len(k.encode()) + len(v.encode()) + 4 for k, v in headers) <= MAX_HEADERS)
            for name in ('content-length', 'content-encoding', 'content-type', 'transfer-encoding'):
                require(sum(k.lower() == name for k, _ in headers) <= 1)
            require(response.getheader('Content-Encoding', 'identity').lower() == 'identity')
            require(response.getheader('Content-Type', '').lower().split(';')[0].strip()
                    in ('application/json', 'application/vnd.github+json'))
            content_type = response.getheader('Content-Type', '').lower().replace(' ', '')
            require('charset=' not in content_type or content_type.endswith('charset=utf-8'))
            length = response.getheader('Content-Length')
            transfer = response.getheader('Transfer-Encoding')
            require(transfer is None or transfer.lower() == 'chunked')
            require(transfer is None or length is None)
            require(length is None or (length.isascii() and length.isdigit() and int(length) <= MAX_RESPONSE))
            data = response.read(MAX_RESPONSE + 1)
            self.total += counted[0].used
            require(len(data) <= MAX_RESPONSE and self.total <= MAX_TOTAL)
            require(length is None or int(length) == len(data))
            return document(data)
        except http.client.HTTPException:
            raise Refused() from None
        finally:
            conn.close()


def identity(value, owner, repo):
    require(type(value.get('id')) is int and 0 < value['id'] < 2**63)
    require(type(value.get('node_id')) is str and re.fullmatch('[A-Za-z0-9_=/+-]{1,200}', value['node_id']))
    require(type(value.get('full_name')) is str and value['full_name'].lower() == (owner + '/' + repo).lower())
    require(type(value.get('owner')) is dict and type(value['owner'].get('id')) is int and value['owner']['id'] > 0
            and type(value['owner'].get('login')) is str and value['owner']['login'].lower() == owner.lower())
    require(type(value.get('name')) is str and value['name'].lower() == repo.lower())
    return {'id': value['id'], 'node_id': value['node_id'], 'owner_id': value['owner']['id']}


def head(value, branch):
    require(value.get('ref') == 'refs/heads/' + branch and type(value.get('object')) is dict)
    require(value['object'].get('type') == 'commit')
    return oid(value['object'].get('sha'))


def tree(value, expected):
    require(oid(value.get('sha')) == expected and value.get('truncated') is False)
    entries = value.get('tree')
    require(type(entries) is list and len(entries) <= MAX_ENTRIES)
    result, seen = {}, set()
    for entry in entries:
        require(type(entry) is dict)
        name = entry.get('path')
        # Conservative supported names prevent case/normalization ambiguity.
        require(type(name) is str and 1 <= len(name) <= 255 and name.isascii()
                and name not in ('.', '..') and name == name.strip()
                and not any(ord(c) < 32 or ord(c) == 127 or c in '/\\:' for c in name))
        require(name.casefold() not in seen)
        seen.add(name.casefold())
        kind, mode = entry.get('type'), entry.get('mode')
        require((kind, mode) in {('tree', '040000'), ('blob', '100644'), ('blob', '100755'),
                                 ('blob', '120000'), ('commit', '160000')})
        result[name] = (kind, mode, oid(entry.get('sha')))
    return result


def observe(request):
    require(type(request) is dict and set(request) == {'url', 'branch', 'slug', 'token', 'deadline'})
    deadline = request['deadline']
    require(type(deadline) in (int, float) and math.isfinite(deadline) and time.time() < deadline)
    owner, repo = configuration(request['url'], request['branch'])
    slug, branch = request['slug'], request['branch']
    require(type(slug) is str and re.fullmatch('[a-z0-9][a-z0-9-]{0,199}', slug))
    reader = Reader(request['token'])
    base = '/repos/' + owner + '/' + repo
    ref = base + '/git/ref/heads/' + quote(branch, safe='')
    repo_identity = identity(reader.get(base), owner, repo)
    require(reader.get(base + '/hash-algorithm') == {'hash_algorithm': 'sha1'}, 'unsupported')
    sha = head(reader.get(ref), branch)
    commit = reader.get(base + '/git/commits/' + sha)
    require(oid(commit.get('sha')) == sha and type(commit.get('tree')) is dict)
    root = oid(commit['tree'].get('sha'))
    entries = tree(reader.get(base + '/git/trees/' + root), root)
    reports = entries.get('reports')
    require(not any(n.casefold() == 'reports' and n != 'reports' for n in entries))
    subtree = None
    absence = 'complete_root_without_reports'
    collision = False
    if reports is not None:
        require(reports[:2] == ('tree', '040000'))
        subtree = reports[2]
        children = tree(reader.get(base + '/git/trees/' + subtree), subtree)
        collision = any(n.casefold() == slug.casefold() for n in children)
        absence = 'complete_reports_tree_without_target'
    require(identity(reader.get(base), owner, repo) == repo_identity, 'stale')
    require(head(reader.get(ref), branch) == sha, 'stale')
    if collision:
        raise Refused('collision')
    return {'schema': 1, 'provider': 'github', 'api_version': VERSION, 'hash_algorithm': 'sha1',
            'repository': repo_identity, 'base': sha, 'root_tree': root, 'reports_tree': subtree,
            'path': 'reports/' + slug, 'absence': absence}


def main():
    # Child alarm covers DNS/parse too and survives controller death. The
    # controller independently kills/reaps at its shorter durable lease bound.
    signal.alarm(WORKER_SECONDS)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (WORKER_SECONDS, WORKER_SECONDS))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    request = {}
    try:
        request = document(sys.stdin.buffer.read(MAX_INPUT + 1))
        require(len(json.dumps(request).encode()) <= MAX_INPUT)
        deadline = request.get('deadline')
        require(type(deadline) in (int, float) and math.isfinite(deadline) and time.time() < deadline)
        signal.alarm(max(1, min(WORKER_SECONDS, math.ceil(deadline - time.time()))))
        if request.get('mode') == 'native_source_v1':
            import importlib.util
            from pathlib import Path
            spec = importlib.util.spec_from_file_location('native_source_http', Path(__file__).with_name('native_source_http.py'))
            module = importlib.util.module_from_spec(spec)
            sys.modules['trellum_fixed_verifier'] = sys.modules[__name__]
            spec.loader.exec_module(module)
            result = {'state': 'success', 'proof': module.observe(request)}
        else:
            result = {'state': 'success', 'proof': observe(request)}
    except BaseException:  # noqa: BLE001 - fixed worker boundary must never disclose exceptions
        # Never serialize exception text, URLs, headers or provider metadata.
        exc = sys.exception()
        result = {'state': exc.code if isinstance(exc, Refused) else 'failure'}
    # Native source is byte-bounded UTF-8; ASCII escapes can exceed the result
    # limit even when the exact source fits. Keep the legacy proof encoding.
    encoded = json.dumps(result, allow_nan=False, separators=(',', ':'),
                         ensure_ascii=request.get('mode') != 'native_source_v1').encode('utf-8')
    if len(encoded) > (400 * 1024 if request.get('mode') == 'native_source_v1' else MAX_PROOF):
        encoded = b'{"state":"failure"}'
    sys.stdout.buffer.write(encoded)


if __name__ == '__main__':
    main()
