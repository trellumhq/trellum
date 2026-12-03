"""Bounded text-note snapshots shared by project import and repository sync.

Only explicit context/*.md and *.txt notes are eligible. Snapshot identities
are content evidence, never access grants. The host owns the destination.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path, PurePosixPath

MAX_FILES = 128
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_DEPTH = 4
MAX_PATH = 240
SNAPSHOT = '.repository-context.json'
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
EXCLUDED_NAMES = frozenset({
    'agents', 'claude', 'cursor', 'credentials', 'secrets', 'config', 'configuration',
    'exports', 'export', 'results', 'agent-config', 'agent_config', 'password',
    'passwords', 'token', 'tokens', 'api-key', 'api_key', 'private-key', 'private_key',
})


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def note_path(path):
    p = PurePosixPath(path)
    return (type(path) is str and len(path.encode('utf-8')) <= MAX_PATH
            and p.as_posix() == path and len(p.parts) in range(2, MAX_DEPTH + 2)
            and p.parts[0] == 'context' and all(
                part not in ('.', '..') and not part.startswith('.')
                and all(c.isalnum() or c in '-_.' for c in part) for part in p.parts)
            and p.suffix.lower() in ('.md', '.txt')
            and p.stem.lower() not in EXCLUDED_NAMES
            and not any(part.lower() in EXCLUDED_NAMES for part in p.parts[1:-1]))


def read_regular(parent_fd, name, cap):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > cap:
            raise ValueError('Context file type or size limit.')
        data = stream.read(cap + 1)
        if len(data) > cap:
            raise ValueError('Context file size limit.')
        return data


def collect(root):
    """Refuse unsafe/oversized trees before publishing any of their bytes.

    Directory descriptors prevent intermediate symlink substitution. Enumeration
    itself is capped, including excluded entries, so ignored files cost bounds.
    """
    files, total, entries = {}, 0, 0
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            context_fd = os.open('context', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        except FileNotFoundError:
            return {}
        def visit(fd, prefix):
            nonlocal total, entries
            with os.scandir(fd) as listing:
                for entry in listing:
                    entries += 1
                    path = prefix + '/' + entry.name
                    if entries > 256 or len(path.encode()) > MAX_PATH:
                        raise ValueError('Context tree limit.')
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        raise ValueError('Context symlinks are forbidden.')
                    if stat.S_ISDIR(info.st_mode):
                        if len(PurePosixPath(path).parts) > MAX_DEPTH:
                            raise ValueError('Context depth limit.')
                        child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                        try:
                            visit(child, path)
                        finally:
                            os.close(child)
                    elif note_path(path):
                        if len(files) >= MAX_FILES or info.st_size > MAX_FILE_BYTES or total + info.st_size > MAX_TOTAL_BYTES:
                            raise ValueError('Context byte or count limit.')
                        data = read_regular(fd, entry.name, MAX_FILE_BYTES)
                        total += len(data)
                        if total > MAX_TOTAL_BYTES or b'\x00' in data:
                            raise ValueError('Context text or total byte limit.')
                        text = data.decode('utf-8')
                        if any(ord(c) < 32 and c not in '\n\r\t' for c in text):
                            raise ValueError('Context must be plain UTF-8 text.')
                        files[path] = {'text': text, 'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}
        try:
            visit(context_fd, 'context')
        finally:
            os.close(context_fd)
    finally:
        os.close(root_fd)
    return files


def load(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            raw = read_regular(fd, SNAPSHOT, MAX_SNAPSHOT_BYTES)
        except FileNotFoundError:
            return {'version': 1, 'files': {}, 'sources': {}, 'identity': digest({'files': {}, 'sources': {}})}
    finally:
        os.close(fd)
    snapshot = json.loads(raw)
    files = snapshot['files']
    sources = snapshot['sources']
    if type(sources) is not dict or set(sources) - {'git', 'import'}:
        raise ValueError('Invalid context owners.')
    for value in sources.values():
        if (type(value) is not dict or set(value) != {'status', 'revision'}
                or value['status'] not in ('ready', 'refused')
                or type(value['revision']) is not str or len(value['revision']) > 80):
            raise ValueError('Invalid context source status.')
    if snapshot.get('version') != 1 or len(files) > MAX_FILES or sum(v['bytes'] for v in files.values()) > MAX_TOTAL_BYTES:
        raise ValueError('Invalid context snapshot.')
    for path, value in files.items():
        data = value['text'].encode('utf-8')
        if (not note_path(path) or len(data) > MAX_FILE_BYTES or len(data) != value['bytes']
                or hashlib.sha256(data).hexdigest() != value['sha256']
                or value.get('owner') not in ('git', 'import')
                or type(value.get('revision')) is not str or len(value['revision']) > 80):
            raise ValueError('Invalid context snapshot.')
    if digest({'files': files, 'sources': snapshot['sources']}) != snapshot['identity']:
        raise ValueError('Invalid context identity.')
    return snapshot


def materialize(source, destination, *, owner, revision='', loader=None):
    """Replace one owner's notes; absent Git notes never erase imported notes.

    A rejected tree revokes that owner's prior snapshot rather than silently
    serving old notes as current. Only one bounded snapshot is retained.
    """
    import fcntl
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    lock = os.open(destination / '.repository-context.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            previous = load(destination)
            current, sources = previous['files'], previous['sources']
        except (ValueError, OSError, KeyError, TypeError):
            current, sources = {}, {}
        files = {p: v for p, v in current.items() if v['owner'] != owner}
        error = None
        try:
            incoming = loader() if loader is not None else collect(source)
            rev = revision or 'import:' + digest(incoming)
            files.update({p: dict(v, owner=owner, revision=rev) for p, v in incoming.items()})
            if len(files) > MAX_FILES or sum(v['bytes'] for v in files.values()) > MAX_TOTAL_BYTES:
                raise ValueError('Combined context limit.')
        except (OSError, ValueError, UnicodeError) as exc:
            files = {p: v for p, v in current.items() if v['owner'] != owner}
            error = exc
        sources[owner] = {'status': 'refused' if error else 'ready', 'revision': revision[:80]}
        snapshot = {'version': 1, 'files': files, 'sources': sources,
                    'identity': digest({'files': files, 'sources': sources})}
        tmp = destination / '.repository-context.tmp'
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(snapshot, stream, ensure_ascii=True, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, destination / SNAPSHOT)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        if error:
            raise ValueError('Repository context refused: unsafe or over its documented limits.') from None
        return snapshot['identity']
    finally:
        os.close(lock)
