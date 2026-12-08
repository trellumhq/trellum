"""Read-only embedded adapters. Caller confines existing database paths."""
from __future__ import annotations

import json
import math
import time
from datetime import date, datetime, timezone
from datetime import time as datetime_time
from decimal import Decimal
from pathlib import Path

from sqlglot import exp

from trellum.data._assistant_sql_policy import (
    parse,
    referenced_relations,
    relation_grants,
    validate,
)
from trellum.data.assistant_query import QueryExecutionError, QueryRejected

SQLITE_FUNCTIONS = frozenset('''count sum avg min max abs round ceil ceiling floor sqrt
pow power sign coalesce nullif lower upper length trim ltrim rtrim substr substring
replace concat concat_ws printf strftime date time datetime julianday unixepoch
row_number rank dense_rank percent_rank cume_dist ntile lag lead first_value
last_value nth_value like glob'''.split())


def scalar(value, limit):
    if value is None or type(value) in (str, bool, int):
        result = value
    elif isinstance(value, float):
        result = value if math.isfinite(value) else None
    elif isinstance(value, (Decimal, date, datetime_time)):
        result = str(value)
    else:
        raise QueryRejected('Query result type is unsupported.')
    if isinstance(result, str) and len(result) > limit:
        raise QueryRejected('Query scalar exceeds supported bounds.')
    return result


def evidence(cursor, query, request, started):
    names = [str(c[0]) for c in cursor.description]
    if len(names) > 200 or any(len(n) > 256 for n in names):
        raise QueryRejected('Query result columns exceed supported bounds.')
    result = dict(columns=names, rows=[], query=query,
                  executed_at=datetime.now(timezone.utc).isoformat(), truncated=False,
                  elapsed_ms=999999)
    used = len(json.dumps(result, allow_nan=False).encode())
    if used > request['max_bytes']:
        raise QueryRejected('Query evidence exceeds supported bounds.')
    for index in range(request['max_rows'] + 1):
        row = cursor.fetchone()
        if row is None:
            break
        if index == request['max_rows']:
            result['truncated'] = True
            break
        values = [scalar(v, request['max_bytes']) for v in row]
        size = len(json.dumps(values, allow_nan=False).encode()) + (2 if result['rows'] else 0)
        if used + size > request['max_bytes']:
            result['truncated'] = True
            break
        result['rows'].append(values)
        used += size
    result['elapsed_ms'] = min(999999, int((time.monotonic() - started) * 1000))
    return result


def _sqlite(request, path, deadline):
    import sqlite3
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.1)
    conn.enable_load_extension(False)
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, request['max_bytes'] + 1)
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 32768)
    conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 200)
    conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 60)
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    conn.execute('PRAGMA query_only=ON')
    conn.execute('PRAGMA trusted_schema=OFF')
    grants = relation_grants('sqlite', request['relations'])
    if grants is None and request['query']:
        grants = referenced_relations('sqlite', request['query'])
    sql = "SELECT name FROM main.sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    params = []
    if grants is not None:
        sql += ' AND lower(name) IN (' + ','.join('?' for _ in grants) + ')'
        params = [key[-1] for key in grants]
    rows = conn.execute(sql + ' ORDER BY name LIMIT 101', params).fetchmany(101)
    available = {('main', row[0].casefold()): row[0] for row in rows}
    more = grants is None and len(available) > 100
    if more:
        available.pop(next(reversed(available)))
    allowed = set(available) if grants is None else grants
    if not allowed <= set(available):
        conn.close()
        raise QueryRejected('Granted embedded relations must be existing base tables.')
    metadata = []
    for key in sorted(allowed):
        columns = conn.execute('SELECT name,type,cid FROM pragma_table_info(?) LIMIT 2001', (available[key],))
        for name, kind, ordinal in columns:
            if len(metadata) >= 2000 and request['query'] is None:
                more = True
                break
            metadata.append(['main', available[key], name, kind, ordinal + 1])
            if len(metadata) > 2000:
                conn.close()
                raise QueryRejected('Source column metadata exceeds supported bounds.')

    # SQLite reports CTE aliases in the authorizer's source field too.
    cte_sources = set()
    if request['query']:
        cte_sources = {node.alias_or_name.casefold()
                       for node in parse('sqlite', request['query']).find_all(exp.CTE)}

    def authorize(action, first, second, database, source):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            permitted_source = not source or source.casefold() in cte_sources
            return sqlite3.SQLITE_OK if (database.casefold(), first.casefold()) in allowed and permitted_source else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_OK if second and second.lower() in SQLITE_FUNCTIONS else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(authorize)
    return conn, metadata, more


def _duckdb(request, path):
    try:
        import duckdb
    except ImportError:
        raise QueryRejected('Install the DuckDB SQL dependency to use this source.') from None
    config = {
        'autoinstall_known_extensions': False, 'autoload_known_extensions': False,
        'python_enable_replacements': False, 'enable_external_access': False,
        'allow_unsigned_extensions': False, 'lock_configuration': True,
        'memory_limit': '128MB', 'threads': 1, 'max_temp_directory_size': '0B',
    }
    # DuckDB 2 adds an independent I/O pool whose stacks can exhaust RLIMIT_AS.
    if int(duckdb.__version__.split('.')[0]) >= 2:
        config['async_threads'] = 1
    conn = duckdb.connect(str(path), read_only=True, config=config)
    # Stored macros can shadow builtin scalar names. A fresh process prevents
    # Python UDF registration; persisted user macros still require rejection.
    if conn.execute('SELECT 1 FROM duckdb_functions() WHERE NOT internal LIMIT 1').fetchone():
        conn.close()
        raise QueryRejected('Embedded user functions and macros are unsupported.')
    catalog = conn.execute('SELECT current_database()').fetchone()[0]
    grants = relation_grants('duckdb', request['relations'])
    if grants is None and request['query']:
        grants = referenced_relations('duckdb', request['query'])
    sql = "SELECT table_catalog,table_schema,table_name FROM information_schema.tables WHERE table_type='BASE TABLE' AND table_catalog=?"
    params = [catalog]
    if grants is not None:
        sql += ' AND (' + (' OR '.join('(lower(table_schema)=? AND lower(table_name)=?)' for _ in grants) or 'FALSE') + ')'
        params.extend(part for key in grants for part in key[-2:])
    rows = conn.execute(sql + ' ORDER BY 1,2,3 LIMIT 101', params).fetchmany(101)
    available = {(schema.casefold(), name.casefold()): (cat, schema, name) for cat, schema, name in rows if cat == catalog and schema not in {'information_schema', 'pg_catalog'}}
    more = grants is None and len(available) > 100
    if more:
        available.pop(next(reversed(available)))
    if grants is not None:
        allowed = set()
        for key in grants:
            if len(key) == 3 and key[0] != catalog.casefold():
                conn.close()
                raise QueryRejected('Cross-catalog embedded reads are unsupported.')
            allowed.add(key[-2:])
    else:
        allowed = set(available)
    if not allowed <= set(available):
        conn.close()
        raise QueryRejected('Granted embedded relations must be bounded existing base tables.')
    # Scope the query to base tables, rejecting views even when granted.
    if request['query']:
        from sqlglot.optimizer.scope import Scope, traverse_scope

        from trellum.data._assistant_sql_policy import parse, relation_key
        for scope in traverse_scope(parse('duckdb', request['query'])):
            for _, (_, source) in scope.selected_sources.items():
                if not isinstance(source, Scope):
                    key = relation_key('duckdb', source)
                    if key[-2:] not in allowed or (len(key) == 3 and key[0] != catalog.casefold()):
                        conn.close()
                        raise QueryRejected('Query references an unsupported embedded relation.')
    metadata = []
    for key in sorted(allowed):
        cat, schema, name = available[key]
        cursor = conn.execute('SELECT table_schema,table_name,column_name,data_type,ordinal_position FROM information_schema.columns WHERE table_catalog=? AND table_schema=? AND table_name=? ORDER BY ordinal_position LIMIT 2001', [cat, schema, name])
        while True:
            row = cursor.fetchone()
            if row is None:
                break
            if len(metadata) >= 2000 and request['query'] is None:
                more = True
                break
            if len(metadata) >= 2000:
                conn.close()
                raise QueryRejected('Source column metadata exceeds supported bounds.')
            metadata.append(list(row))
    return conn, metadata, more


class MetadataCursor:
    description = [(n,) for n in ('table_schema', 'table_name', 'column_name', 'data_type', 'ordinal_position')]

    def __init__(self, rows):
        self.rows = iter(rows)

    def fetchone(self):
        return next(self.rows, None)


def run(request, ready):
    info = request['conn_info']
    if set(info) != {'path'} or not isinstance(info['path'], str) or not Path(info['path']).is_absolute():
        raise QueryRejected('Embedded SQL requires an explicit confined absolute database file path.')
    path = Path(info['path'])
    if path.is_symlink() or not path.is_file():
        raise QueryRejected('Embedded SQL requires an existing regular database file.')
    started = time.monotonic()
    deadline = started + request['timeout_seconds']
    conn = None
    try:
        if request['engine'] == 'sqlite':
            conn, metadata, more = _sqlite(request, path, deadline)
        else:
            conn, metadata, more = _duckdb(request, path)
        ready()
        query = request['query']
        if query is None:
            result = evidence(MetadataCursor(metadata), 'Source column metadata', request, started)
            result['truncated'] = result['truncated'] or more
            return result
        query = validate(request['engine'], query, request['relations'])
        bounded = f'SELECT * FROM ({query}) AS assistant_result LIMIT {request["max_rows"] + 1}'
        cursor = conn.execute(bounded)
        return evidence(cursor, bounded, request, started)
    except (QueryRejected, QueryExecutionError):
        raise
    except Exception:
        raise QueryExecutionError('Embedded SQL query failed or exceeded its bounds.', confirmed=True) from None
    finally:
        if conn is not None:
            conn.close()
