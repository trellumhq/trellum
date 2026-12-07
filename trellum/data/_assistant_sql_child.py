"""Private isolated child entry point; no credentials in process arguments."""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import resource
import select
import time
import sys

# -I ignores ambient Python paths. Only this installed package's trusted root is
# restored, never a caller-selected import path.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    logging.disable(logging.CRITICAL)
    wire = os.fdopen(os.dup(1), 'w', buffering=1)
    # Native client debug output must not become a protocol frame or leak secrets.
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.dup2(null, 2)
    os.close(null)

    def emit(frame):
        raw = json.dumps(frame, allow_nan=False)
        if len(raw.encode()) > output_limit:
            raw = '{"error":"execution","message":"SQL evidence exceeds supported bounds.","confirmed":false}'
        wire.write(raw + '\n')

    output_limit = 8192
    request = {}
    try:
        raw = sys.stdin.buffer.readline(65537)
        if len(raw) > 65536 or not raw.endswith(b'\n'):
            raise ValueError
        request = json.loads(raw)
        output_limit = request['max_bytes'] + 2048
        cpu = math.ceil(request['timeout_seconds']) + 2
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        from trellum.data.assistant_query import QueryRejected, QueryExecutionError

        def ready():
            emit({'ready': True})
            if sys.stdin.buffer.readline(32) != b'{"go":true}\n':
                raise QueryExecutionError('Execution authority was not confirmed.', confirmed=True)

        if request['engine'] in {'sqlite', 'duckdb'}:
            from trellum.data._assistant_sql_embedded import run
        elif request['engine'] == 'vertica':
            from trellum.data._assistant_sql_vertica import run
        else:
            try:
                from trellum.data._assistant_sql_remote import run
            except ImportError:
                raise QueryRejected('This SQL engine has no installed safe Chat execution adapter.') from None
        deadline = time.monotonic() + request['timeout_seconds']
        stopped = False

        def cancelled():
            nonlocal stopped
            if not stopped and select.select([sys.stdin.buffer], [], [], 0)[0]:
                stopped = os.read(sys.stdin.fileno(), 256) != b''
            return stopped or time.monotonic() >= deadline

        request['_cancelled'] = cancelled
        result = run(request, ready)
        emit({'result': result})
    except Exception as exc:
        from trellum.data.assistant_query import QueryRejected, QueryExecutionError
        if isinstance(exc, QueryRejected):
            emit({'error': 'rejected', 'message': str(exc)})
        elif isinstance(exc, QueryExecutionError):
            emit({'error': 'execution', 'message': str(exc), 'confirmed': exc.confirmed, 'cancelled': exc.cancelled})
        else:
            emit({'error': 'execution', 'message': 'SQL client failed safely.',
                  'confirmed': request.get('engine') in {'sqlite', 'duckdb'}})


if __name__ == '__main__':
    main()
