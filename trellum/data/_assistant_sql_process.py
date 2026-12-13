"""Bounded credential-stdin protocol for one owned SQL client process."""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

from trellum.data.assistant_query import QueryExecutionError, QueryRejected


def _bounded_config(value):
    pending = [(value, 0)]
    budget = 0
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if count > 1000 or depth > 10:
            raise QueryRejected('SQL connection configuration exceeds supported bounds.')
        if isinstance(item, dict):
            if len(item) > 100 or any(type(k) is not str for k in item):
                raise QueryRejected('SQL connection configuration is invalid.')
            pending.extend((v, depth + 1) for pair in item.items() for v in pair)
        elif isinstance(item, list):
            if len(item) > 100:
                raise QueryRejected('SQL connection configuration exceeds supported bounds.')
            pending.extend((v, depth + 1) for v in item)
        elif isinstance(item, str):
            if len(item) > 16384:
                raise QueryRejected('SQL connection configuration exceeds supported bounds.')
            budget += len(item.encode('utf-8', errors='replace'))
        elif item is not None and type(item) not in (int, float, bool):
            raise QueryRejected('SQL connection configuration is invalid.')
        elif type(item) is int and item.bit_length() > 64:
            raise QueryRejected('SQL connection configuration is invalid.')
        if budget > 60000:
            raise QueryRejected('SQL connection configuration exceeds supported bounds.')


def _terminal_evidence(proc, result, ready, local):
    if proc.returncode != 0:
        raise QueryExecutionError('SQL client failed.', confirmed=local or not ready)
    if result.get('error') == 'rejected':
        raise QueryRejected(result.get('message', 'SQL source is unsupported.'))
    if result.get('error'):
        raise QueryExecutionError(result.get('message', 'SQL query failed.'),
                                  confirmed=bool(result.get('confirmed')), cancelled=bool(result.get('cancelled')))
    if not ready:
        raise QueryExecutionError('SQL client omitted execution authority handshake.', confirmed=False)
    evidence = result.get('result')
    if not isinstance(evidence, dict) or set(evidence) != {'columns', 'rows', 'query', 'executed_at', 'truncated', 'elapsed_ms'}:
        raise QueryExecutionError('SQL client response is invalid.', confirmed=local)
    return evidence


def validate_catalog_search(search):
    """Validate up to eight whitespace-separated literal Vertica catalog terms."""
    if search is None:
        return
    try:
        if (isinstance(search, str) and 1 <= len(search) <= 256
                and '\x00' not in search and len(search.encode('utf-8')) <= 256
                and 1 <= len(search.split()) <= 8):
            return
    except UnicodeError:
        pass
    raise QueryRejected('Catalog search must be non-empty UTF-8 with at most 8 terms and 256 bytes.')


def dispatch(engine, conn_info, query, relations, *, timeout_seconds=10,
             max_rows=200, max_bytes=65536, cancelled=None, on_started=None, search=None):
    if search is not None:
        if engine != 'vertica' or query is not None:
            raise QueryRejected('Catalog search is available only for Vertica source descriptions.')
        validate_catalog_search(search)
    if (type(timeout_seconds) not in (int, float) or not 0.05 <= timeout_seconds <= 60
            or type(max_rows) is not int or not 1 <= max_rows <= 10000
            or type(max_bytes) is not int or not 1024 <= max_bytes <= 4 * 1024 * 1024):
        raise QueryRejected('Execution bounds are unsupported.')
    if not isinstance(conn_info, dict):
        raise QueryRejected('SQL connection configuration is invalid.')
    if any(str(key).startswith('ssh') for key in conn_info):
        raise QueryRejected('Chat SQL over SSH requires a pinned-host-key transport and verified database TLS; this transport is unavailable.')
    _bounded_config(conn_info)
    request = dict(engine=engine, conn_info=conn_info, query=query, relations=relations,
                   timeout_seconds=timeout_seconds, max_rows=max_rows, max_bytes=max_bytes)
    if search is not None:
        request['search'] = search
    try:
        payload = json.dumps(request, allow_nan=False).encode() + b'\n'
        if len(payload) > 65536:
            raise ValueError
    except (ValueError, TypeError):
        raise QueryRejected('SQL connection configuration exceeds supported bounds.') from None
    if cancelled and cancelled():
        raise QueryExecutionError('Query cancelled before execution.', confirmed=True, cancelled=True)
    child = Path(__file__).with_name('_assistant_sql_child.py')
    deadline = time.monotonic() + timeout_seconds
    child_env = {
        'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/nonexistent',
        'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1',
    }
    for env_key in ('SSL_CERT_FILE', 'SSL_CERT_DIR'):
        if os.environ.get(env_key):
            child_env[env_key] = os.environ[env_key]
    proc = subprocess.Popen([sys.executable, '-I', str(child)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=child_env,
                            start_new_session=True, bufsize=0)
    local = engine in {'sqlite', 'duckdb'}
    pending = memoryview(payload)
    incoming = bytearray()
    ready = False
    result = None
    stopping = None
    stop_deadline = None
    selector = selectors.DefaultSelector()
    os.set_blocking(proc.stdout.fileno(), False)
    os.set_blocking(proc.stdin.fileno(), False)
    selector.register(proc.stdout, selectors.EVENT_READ)
    selector.register(proc.stdin, selectors.EVENT_WRITE)
    try:
        while True:
            is_cancelled = bool(cancelled and cancelled())
            if (is_cancelled or time.monotonic() >= deadline) and stopping is None:
                if ready and not local:
                    stopping = is_cancelled
                    stop_deadline = time.monotonic() + 2
                    pending = memoryview(b'{"cancel":true}\n')
                    try:
                        selector.register(proc.stdin, selectors.EVENT_WRITE)
                    except KeyError:
                        pass
                else:
                    raise QueryExecutionError('Query cancelled or exceeded its deadline.',
                                              confirmed=True, cancelled=is_cancelled)
            if stopping is not None and time.monotonic() >= stop_deadline:
                raise QueryExecutionError('Query cancelled or exceeded its deadline. Remote completion is unconfirmed.'
                                          if not local else 'Query cancelled or exceeded its deadline.',
                                          confirmed=local or not ready, cancelled=stopping)
            if result is not None and proc.poll() is not None:
                evidence = _terminal_evidence(proc, result, ready, local)
                if stopping is not None:
                    raise QueryExecutionError('Query cancelled or exceeded its deadline.', confirmed=True, cancelled=stopping)
                return evidence
            for key, _ in selector.select(0.05):
                if key.fileobj is proc.stdin:
                    try:
                        written = os.write(proc.stdin.fileno(), pending[:4096])
                    except BrokenPipeError:
                        selector.unregister(proc.stdin)
                        continue
                    pending = pending[written:]
                    if not pending:
                        selector.unregister(proc.stdin)
                else:
                    data = os.read(proc.stdout.fileno(), 4096)
                    if not data:
                        if proc.poll() is not None and result is None:
                            raise QueryExecutionError('SQL client stopped without a terminal response.', confirmed=local or not ready)
                        continue
                    if len(incoming) + len(data) > max_bytes + 4096:
                        raise QueryExecutionError('SQL client response exceeds supported bounds.', confirmed=local)
                    incoming.extend(data)
                    while b'\n' in incoming:
                        line, _, rest = incoming.partition(b'\n')
                        incoming = bytearray(rest)
                        try:
                            frame = json.loads(line)
                        except (ValueError, UnicodeError):
                            raise QueryExecutionError('SQL client response is invalid.', confirmed=local) from None
                        if frame == {'ready': True} and not ready and result is None:
                            # This callback is the worker's durable authority handshake.
                            if on_started:
                                on_started(None)
                            if cancelled and cancelled():
                                raise QueryExecutionError('Query cancelled before execution.', confirmed=True, cancelled=True)
                            ready = True
                            pending = memoryview(b'{"go":true}\n')
                            selector.register(proc.stdin, selectors.EVENT_WRITE)
                        elif isinstance(frame, dict) and 'ready' not in frame and result is None:
                            result = frame
                        else:
                            raise QueryExecutionError('SQL client protocol is invalid.', confirmed=local)
    finally:
        selector.close()
        # Always kill the whole owned group, including after a clean leader exit.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2)
        proc.stdin.close()
        proc.stdout.close()
