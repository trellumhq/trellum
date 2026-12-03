"""Read only eligible bounded Git blobs, without expanding the sparse checkout."""
import hashlib
import os
import selectors
import signal
import subprocess
import time

from trellum.repository_context import (
    MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES, materialize, note_path,
)


def git_bytes(sync, args, cap, *, timeout=30):
    """Bound stdout in flight and stop the process group on timeout/overflow."""
    proc = subprocess.Popen(['git', *args], cwd=sync.cache_dir, env=sync._auth_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    data = bytearray()
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ValueError('Context Git read timed out.')
                chunk = os.read(proc.stdout.fileno(), min(8192, cap + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > cap:
                    raise ValueError('Context Git read exceeds limit.')
        if proc.wait(timeout=max(0.01, deadline - time.monotonic())):
            raise ValueError('Context Git read failed.')
        return bytes(data)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        proc.stdout.close()


def collect_git(sync, revision):
    deadline = time.monotonic() + 60
    def read(args, cap):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('Context Git collection timed out.')
        return git_bytes(sync, args, cap, timeout=min(30, remaining))
    prefix = sync._root_file_relpath('context')
    raw = read(['ls-tree', '-r', '-z', '-l', revision, '--', prefix], 128 * 1024)
    entries, total = [], 0
    records = raw.rstrip(b'\0').split(b'\0') if raw else []
    if len(records) > 256:
        raise ValueError('Context tree count limit.')
    for record in records:
        meta, path = record.split(b'\t', 1)
        mode, kind, oid, size = meta.split()
        path = path.decode('utf-8')
        rel = 'context' + path[len(prefix):]
        if mode not in (b'100644', b'100755') or kind != b'blob':
            raise ValueError('Context Git file type is forbidden.')
        if len(rel.encode()) > 240 or len(rel.split('/')) > 5:
            raise ValueError('Context path limit.')
        if not note_path(rel):
            continue
        size = int(size)
        total += size
        if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or len(entries) >= MAX_FILES:
            raise ValueError('Context byte or file count limit.')
        entries.append((rel, oid.decode('ascii'), size))
    files = {}
    for rel, oid, size in entries:
        data = read(['cat-file', 'blob', oid], MAX_FILE_BYTES)
        text = data.decode('utf-8')
        if len(data) != size or any(ord(c) < 32 and c not in '\n\r\t' for c in text):
            raise ValueError('Context must be plain UTF-8 text.')
        files[rel] = {'text': text, 'bytes': size, 'sha256': hashlib.sha256(data).hexdigest()}
    return files


def materialize_git(sync, revision):
    return materialize(None, sync.studio.project_root, owner='git', revision=revision,
                       loader=lambda: collect_git(sync, revision))
