"""Byte-exact bounded Git SHA-1 planning. Never imports or executes source."""
import base64
import hashlib
import re

from .remote_verify_http import MAX_ENTRIES, Refused, oid, require, tree

MAX_SOURCE = 2 * 1024 * 1024
MAX_FILES = 128
MAX_PLAN = 4 * 1024 * 1024


def object_oid(kind, content):
    return hashlib.sha1(kind.encode() + b' ' + str(len(content)).encode() + b'\0' + content).hexdigest()


def tree_oid(entries):
    require(len(entries) <= MAX_ENTRIES)
    # Git compares directories as though their name had a trailing slash.
    names = sorted(entries, key=lambda n: n.encode('ascii') + (b'/' if entries[n][0] == 'tree' else b''))
    raw = b''.join(entries[n][1].lstrip('0').encode() + b' ' + n.encode('ascii') + b'\0'
                   + bytes.fromhex(oid(entries[n][2])) for n in names)
    return object_oid('tree', raw)


def complete_tree(value, expected):
    entries = tree(value, expected)
    # The recomputed object identity proves completeness, not just a provider flag.
    require(tree_oid(entries) == expected)
    return entries


def additions(files, slug):
    require(type(files) is list and 2 <= len(files) <= MAX_FILES)
    require(type(slug) is str and re.fullmatch('[a-z0-9][a-z0-9-]{0,199}', slug))
    root, seen, total, result = 'reports/' + slug + '/', set(), 0, []
    prefixes = {}
    raw_paths = {f.get('path') for f in files if type(f) is dict}
    is_report = (root + 'generator.py') in raw_paths and (root + 'report.yaml') in raw_paths
    png_stems, json_stems = set(), set()
    for f in files:
        require(type(f) is dict and len(f) == 2 and 'path' in f)
        path = f['path']
        require(type(path) is str and len(path) <= 512 and path.startswith(root))
        parts = path[len(root):].split('/')
        require(len(parts) <= 8 and all(re.fullmatch('[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}', p)
                and p not in ('.', '..') for p in parts))
        for depth in range(1, len(parts) + 1):
            prefix = '/'.join(parts[:depth])
            require(prefixes.setdefault(prefix.casefold(), prefix) == prefix)
        require(path.casefold() not in seen)
        seen.add(path.casefold())

        if is_report:
            require(set(f) == {'path', 'content'})
            content = f['content']
            require((path.endswith('.py') or path == root + 'report.yaml') and type(content) is str)
            try:
                data = content.encode('utf-8', errors='strict')
            except UnicodeError:
                raise Refused() from None
            require(len(data) <= 512 * 1024)
            total += len(data)
            require(total <= MAX_SOURCE)
            result.append({'path': path, 'contents': base64.b64encode(data).decode('ascii')})
            continue

        rel = path[len(root):]
        if rel in ('report.yaml', 'content.md', 'slides.yaml'):
            require(set(f) == {'path', 'content'} and type(f['content']) is str)
            try:
                data = f['content'].encode('utf-8', errors='strict')
            except UnicodeError:
                raise Refused() from None
            require(len(data) <= 512 * 1024)
            total += len(data)
            require(total <= MAX_SOURCE)
            result.append({'path': path, 'contents': base64.b64encode(data).decode('ascii')})
        elif m := re.fullmatch(r'evidence/([A-Za-z0-9][A-Za-z0-9._-]{0,79})\.png', rel):
            require(set(f) == {'path', 'content_base64'} and type(f['content_base64']) is str)
            try:
                data = base64.b64decode(f['content_base64'], validate=True)
            except Exception:
                raise Refused() from None
            require(0 < len(data) <= 1024 * 1024 and data.startswith(b'\x89PNG\r\n\x1a\n'))
            png_stems.add(m.group(1))
            total += len(data)
            require(total <= MAX_SOURCE)
            result.append({'path': path, 'contents': base64.b64encode(data).decode('ascii')})
        elif m := re.fullmatch(r'evidence/([A-Za-z0-9][A-Za-z0-9._-]{0,79})\.json', rel):
            require(set(f) == {'path', 'content'} and type(f['content']) is str)
            try:
                data = f['content'].encode('utf-8', errors='strict')
            except UnicodeError:
                raise Refused() from None
            require(len(data) <= 16 * 1024)
            json_stems.add(m.group(1))
            total += len(data)
            require(total <= MAX_SOURCE)
            result.append({'path': path, 'contents': base64.b64encode(data).decode('ascii')})
        else:
            raise Refused()

    if is_report:
        require({root + 'generator.py', root + 'report.yaml'} <= {f['path'] for f in result})
    else:
        source_paths = {f['path'] for f in result}
        has_article = {root + 'report.yaml', root + 'content.md'} <= source_paths
        has_pres = {root + 'report.yaml', root + 'slides.yaml'} <= source_paths
        require((has_article ^ has_pres) and png_stems == json_stems and len(png_stems) <= 8)
    return sorted(result, key=lambda f: f['path'])


def resulting_tree(root_value, reports_value, files, slug):
    root = complete_tree(root_value, root_value['sha'])
    require(not any(n.casefold() == 'reports' and n != 'reports' for n in root))
    if 'reports' in root:
        require(root['reports'][:2] == ('tree', '040000') and reports_value is not None)
        reports = complete_tree(reports_value, root['reports'][2])
    else:
        require(reports_value is None)
        reports = {}
    require(not any(n.casefold() == slug.casefold() for n in reports), 'collision')
    approved = additions(files, slug)
    trie = {}
    for f in approved:
        parts = f['path'].split('/')[2:]
        node = trie
        for part in parts[:-1]:
            require(not isinstance(node.get(part), tuple))
            node = node.setdefault(part, {})
        require(parts[-1] not in node)
        node[parts[-1]] = ('blob', '100644', object_oid('blob', base64.b64decode(f['contents'], validate=True)))

    def build(node):
        return tree_oid({n: ('tree', '040000', build(v)) if isinstance(v, dict) else v for n, v in node.items()})
    reports[slug] = ('tree', '040000', build(trie))
    root['reports'] = ('tree', '040000', tree_oid(reports))
    return tree_oid(root), approved
