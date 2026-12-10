"""Conservative Vertica analytical reads with explicit password/TLS authority.

Requires a dedicated nonowner identity with no custom roles, only direct SELECT
and USAGE privileges, and no inherited grants. Server RUNTIMECAP is approximate;
the independent parent watchdog remains authoritative for client lifetime.
"""
from __future__ import annotations

import logging
import re
import threading
import time

from trellum.data._assistant_sql_embedded import MetadataCursor, evidence
from trellum.data._assistant_sql_policy import referenced_relations, relation_grants, validate
from trellum.data._tls import (
    build_ssl_context,
    classify_pre_exec_error,
    resolve_tls_mode,
    validate_ca_cert,
)
from trellum.data.assistant_query import QueryExecutionError, QueryRejected


def connection_options(info, timeout):
    allowed_keys = {'host', 'port', 'database', 'user', 'password', 'tls_mode', 'tls_ca_cert', 'tlsmode'}
    if not isinstance(info, dict) or set(info) - allowed_keys:
        raise QueryRejected('Vertica requires direct explicit password authentication.')
    if any(not isinstance(info.get(k), str) or not info[k] or '\x00' in info[k]
           or len(info[k]) > 4096 for k in ('host', 'database', 'user', 'password')):
        raise QueryRejected('Vertica connection configuration is invalid.')
    if any(c in info['host'] for c in ('/', ',', '=')):
        raise QueryRejected('Vertica connection host is invalid.')
    try:
        tls_mode = resolve_tls_mode(info)
        ca_cert = validate_ca_cert(info.get('tls_ca_cert') or '')
    except ValueError as exc:
        raise QueryRejected(str(exc)) from None
    port = info.get('port', 5433)
    if type(port) is not int or not 1 <= port <= 65535:
        raise QueryRejected('Vertica connection port is invalid.')
    options = {k: info[k] for k in ('host', 'database', 'user', 'password')}
    options.update(
        port=port,
        connection_timeout=max(0.1, timeout),
        autocommit=False,
        disable_copy_local=True,
        use_prepared_statements=True,
        connection_load_balance=False,
        backup_server_node=[],
        request_complex_types=False,
        log_level=logging.CRITICAL,
        log_path='',
    )
    if tls_mode == 'disable':
        options['tlsmode'] = 'disable'
    else:
        # tlsmode takes precedence over ssl in the driver and creates an empty CA store.
        options['ssl'] = build_ssl_context(tls_mode, ca_cert)
    return options


def _rows(cursor, sql, params=None, limit=2000):
    cursor.execute(sql, params)
    rows = []
    for _ in range(limit + 1):
        row = cursor.fetchone()
        if row is None:
            cursor.flush_to_query_ready()
            return rows
        if len(rows) == limit or any(isinstance(v, str) and len(v) > 4096 for v in row):
            raise QueryRejected('Vertica catalog metadata exceeds supported bounds.')
        rows.append(row)
    raise QueryRejected('Vertica catalog metadata exceeds supported bounds.')


_SCALAR_TYPE_RE = re.compile(
    r'(?:bool(?:ean)?|int(?:eger)?|int8|bigint|smallint|tinyint|float|float4|float8|'
    r'double precision|real|numeric|decimal|number|money|char|varchar|long varchar|uuid|'
    r'date|time|timestamp|timestamptz|timetz|'
    r'interval(?: (?:year|month|day|hour|minute|second)(?: to (?:year|month|day|hour|minute|second))?)?)'
    r'(?:\([0-9 ,]+\))?(?: with(?:out)? time zone)?'
)


def _read_boundary(cursor, seconds):
    cursor.execute("SET SESSION RUNTIMECAP '%s seconds'" % max(0.05, seconds))
    cursor.execute('SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY')
    cursor.execute('SET SEARCH_PATH TO v_catalog')


def _metadata(cursor, grants, *, describe=False):
    if grants is None and describe:
        # Single-shot wildcard discovery: avoids 100+ sequential per-table
        # catalog roundtrips that time out on large Vertica clusters.
        raw_cols = _rows(
            cursor,
            'SELECT table_schema,table_name,column_name,data_type,ordinal_position '
            'FROM v_catalog.columns WHERE NOT is_system_table '
            'ORDER BY table_schema,table_name,ordinal_position LIMIT 2001',
            limit=2001,
        )
        more = len(raw_cols) > 2000
        rows = [row for row in raw_cols[:2000] if _SCALAR_TYPE_RE.fullmatch(str(row[3]).lower())]
        if len(rows) < 2000 and not more:
            remaining = 2001 - len(rows)
            view_cols = _rows(
                cursor,
                'SELECT table_schema,table_name,column_name,data_type,ordinal_position '
                f'FROM v_catalog.view_columns ORDER BY table_schema,table_name,ordinal_position LIMIT {remaining}',
                limit=remaining,
            )
            if len(view_cols) >= remaining:
                more = True
                view_cols = view_cols[:remaining - 1]
            rows.extend(row for row in view_cols if _SCALAR_TYPE_RE.fullmatch(str(row[3]).lower()))
        if len(rows) > 2000:
            rows = rows[:2000]
            more = True
        return rows, more
    tables = _rows(cursor, 'SELECT table_schema,table_name FROM v_catalog.tables WHERE NOT is_system_table AND NOT is_temp_table ORDER BY 1,2 LIMIT 101', limit=101)
    available = {tuple(row) for row in tables}
    if grants is None and len(available) <= 100:
        views = _rows(cursor, 'SELECT table_schema,table_name FROM v_catalog.views WHERE NOT is_system_view ORDER BY 1,2 LIMIT 101', limit=101)
        available |= {tuple(row) for row in views}
    more = grants is None and len(available) > 100
    if more:
        available = set(sorted(available)[:100])
    allowed = available if grants is None else grants
    # Discover exact grants separately: the first 101 visible relations are not
    # a completeness test for an explicit subset in a large database.
    if grants is not None:
        for schema, table in grants:
            found = _rows(cursor, 'SELECT table_schema,table_name FROM v_catalog.tables WHERE table_schema=? AND table_name=? AND NOT is_system_table AND NOT is_temp_table LIMIT 1', (schema, table), limit=1)
            if not found:
                found = _rows(cursor, 'SELECT table_schema,table_name FROM v_catalog.views WHERE table_schema=? AND table_name=? AND NOT is_system_view LIMIT 1', (schema, table), limit=1)
            if not found:
                raise QueryRejected('Vertica grants must refer to existing tables or views.')
    metadata = []
    for schema, table in sorted(allowed):
        rows = _rows(cursor, 'SELECT table_schema,table_name,column_name,data_type,ordinal_position FROM v_catalog.columns WHERE table_schema=? AND table_name=? AND NOT is_system_table ORDER BY ordinal_position LIMIT 2001', (schema, table))
        if not rows:
            rows = _rows(cursor, 'SELECT table_schema,table_name,column_name,data_type,ordinal_position FROM v_catalog.view_columns WHERE table_schema=? AND table_name=? ORDER BY ordinal_position LIMIT 2001', (schema, table))
        if describe:
            rows = [row for row in rows if _SCALAR_TYPE_RE.fullmatch(str(row[3]).lower())]
            if not rows:
                continue
            if len(metadata) + len(rows) > 2000:
                rows = rows[:2000 - len(metadata)]
                more = True
        else:
            rows = [row for row in rows if _SCALAR_TYPE_RE.fullmatch(str(row[3]).lower())]
            if not rows or len(metadata) + len(rows) > 2000:
                raise QueryRejected('Vertica source column metadata exceeds supported bounds.')
        metadata.extend(rows)
        if describe and len(metadata) >= 2000:
            more = True
            break
    return metadata, more


def run(request, ready):
    try:
        import vertica_python
        from vertica_python import errors
    except ImportError:
        raise QueryRejected('Install the Vertica SQL dependency to use this source.') from None
    options = connection_options(request['conn_info'], request['timeout_seconds'])
    started = time.monotonic()
    conn = None
    done = threading.Event()
    cancel_requested = threading.Event()
    watcher = None
    ready_reached = False
    try:
        conn = vertica_python.connect(**options)
        cursor = conn.cursor()
        _read_boundary(cursor, request['timeout_seconds'])
        grants = relation_grants('vertica', request['relations'])
        if grants is None and request['query']:
            grants = referenced_relations('vertica', request['query'])
        metadata, more = _metadata(cursor, grants, describe=request['query'] is None)
        ready()
        ready_reached = True

        def watch():
            while not done.wait(0.025):
                if request['_cancelled']():
                    cancel_requested.set()
                    try:
                        conn.cancel()
                    except Exception:
                        pass
                    return

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        if request['query'] is None:
            result = evidence(MetadataCursor(metadata), 'Source column metadata', request, started)
            result['truncated'] = result['truncated'] or more
        else:
            resolved = sorted({(row[0], row[1]) for row in metadata})
            explicit = ['.'.join('"' + p.replace('"', '""') + '"' for p in pair) for pair in resolved]
            query = validate('vertica', request['query'], explicit or request['relations'])
            from trellum.data._assistant_sql_remote import _bounded_query, _consume_terminal
            cursor.execute(_bounded_query('vertica', query, request['max_rows'] + 1))
            result = evidence(cursor, query, request, started)
            # Output truncation can stop consumption early. Consume a terminal
            # response before reporting success; parent watchdog still applies.
            _consume_terminal(cursor, request['max_rows'] + 1)
            cursor.flush_to_query_ready()
        done.set()
        if watcher:
            watcher.join(timeout=0.1)
        if cancel_requested.is_set():
            raise QueryExecutionError('Vertica query cancelled or exceeded its deadline.', confirmed=True, cancelled=True)
        return result
    except (QueryRejected, QueryExecutionError):
        raise
    except errors.QueryCanceled:
        raise QueryExecutionError('Vertica returned a terminal cancellation response.', confirmed=True, cancelled=True) from None
    except Exception as exc:
        if not ready_reached:
            raise QueryExecutionError(classify_pre_exec_error(exc, 'vertica'), confirmed=True) from None
        # Only server SQL errors prove terminal execution; network/driver failures
        # do not establish that the remote operation has stopped.
        raise QueryExecutionError('Vertica query failed.', confirmed=isinstance(exc, errors.QueryError)) from None
    finally:
        done.set()
        if conn is not None:
            conn.close()
