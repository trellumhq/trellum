"""Synthetic Vertica driver contract; never claims live engine qualification."""
import logging
import ssl
import sys
import types

import pytest

from trellum.data import _assistant_sql_vertica as adapter
from trellum.data.assistant_query import QueryExecutionError, QueryRejected


def test_vertica_installed_driver_loads_trusted_roots():
    from vertica_python.vertica.connection import Connection

    connection = Connection.__new__(Connection)
    connection.options = adapter.connection_options(
        dict(host='warehouse.example', database='reports', user='reader', password='hidden', tls_mode='verify-full'), 1,
    )
    connection._logger = logging.getLogger('test-vertica-trust')
    context, required = connection._generate_ssl_context()
    assert required and context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.cert_store_stats()['x509_ca'] > 0


def test_vertica_verified_explicit_options():
    info = dict(host='warehouse.example', database='reports', user='reader', password='hidden')
    # Default is disable (matching the portal report driver).
    default_opts = adapter.connection_options(info, 1)
    assert default_opts['tlsmode'] == 'disable' and 'ssl' not in default_opts
    assert default_opts['disable_copy_local'] is True
    assert default_opts['use_prepared_statements'] is True and not default_opts['connection_load_balance']
    assert default_opts['connection_timeout'] == 1 and default_opts['log_path'] == ''

    # Require mode uses TLS without certificate verification.
    req_opts = adapter.connection_options(dict(info, tls_mode='require'), 1)
    assert 'tlsmode' not in req_opts
    assert not req_opts['ssl'].check_hostname and req_opts['ssl'].verify_mode == ssl.CERT_NONE

    # Verify-full uses verified TLS with hostname check.
    opts = adapter.connection_options(dict(info, tls_mode='verify-full'), 1)
    assert 'tlsmode' not in opts and opts['disable_copy_local'] is True
    assert opts['ssl'].check_hostname and opts['ssl'].verify_mode == ssl.CERT_REQUIRED

    for key, value in [('tls_mode', 'bogus'), ('tls_ca_cert', 'not-a-pem'), ('dsn', 'secret'), ('host', 'host/path'), ('user', '')]:
        with pytest.raises(QueryRejected):
            adapter.connection_options(dict(info, **{key: value}), 1)


def test_vertica_pre_execution_connect_error_is_confirmed(monkeypatch):
    def fail_connect(**kw):
        raise ssl.SSLCertVerificationError(1, 'certificate verify failed')

    monkeypatch.setitem(sys.modules, 'vertica_python', types.SimpleNamespace(
        connect=fail_connect,
        errors=types.SimpleNamespace(QueryError=RuntimeError, QueryCanceled=InterruptedError),
    ))
    req = dict(
        conn_info=dict(host='warehouse.example', database='reports', user='reader', password='hidden', tls_mode='verify-full'),
        query=None, relations=['main.sales'], timeout_seconds=5, max_rows=10, max_bytes=4096,
        _cancelled=lambda: False,
    )
    with pytest.raises(QueryExecutionError, match='TLS certificate verification failed') as exc_info:
        adapter.run(req, lambda: pytest.fail('ready must not be called'))
    assert exc_info.value.confirmed is True


class Cursor:
    def __init__(self, *, admin=False, role='', grants=None, inherited=None, owner=False, cancel=False, views=None, view_columns=None):
        self.admin, self.role, self.owner = admin, role, owner
        self.grants = [('TABLE', 'SELECT'), ('SCHEMA', 'USAGE')] if grants is None else grants
        self.inherited = [] if inherited is None else inherited
        self.views = [] if views is None else views
        self.view_columns = [] if view_columns is None else view_columns
        self.sql = []
        self.rows = iter([])
        self.cancel = cancel
        self.description = [('id',)]

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if 'FROM v_catalog.users' in sql:
            rows = [(self.admin, self.role)]
        elif 'FROM v_catalog.grants' in sql:
            rows = self.grants
        elif 'FROM v_catalog.inherited_privileges' in sql:
            rows = self.inherited
        elif 'owner_name=CURRENT_USER' in sql or 'schema_owner=CURRENT_USER' in sql:
            rows = [(1,)] if self.owner else []
        elif 'FROM v_catalog.tables' in sql:
            rows = [] if self.views and params else [('main', 'sales')]
        elif 'FROM v_catalog.views' in sql:
            rows = self.views
        elif 'FROM v_catalog.columns' in sql:
            rows = [] if self.view_columns else [('main', 'sales', 'id', 'int', 1)]
        elif 'FROM v_catalog.view_columns' in sql:
            rows = self.view_columns
        elif 'FROM "main"."sales"' in sql:
            if self.cancel:
                raise FakeCancelled()
            rows = [(42,)]
        else:
            rows = []
        self.rows = iter(rows)
        return self

    def fetchone(self):
        return next(self.rows, None)

    def flush_to_query_ready(self):
        pass


class FakeQueryError(Exception):
    pass


class FakeCancelled(FakeQueryError):
    pass


def test_read_boundary_sets_readonly_session_and_runtimecap():
    cursor = Cursor()
    adapter._read_boundary(cursor, 5)
    assert any('SET SESSION RUNTIMECAP' in sql for sql in cursor.sql)
    assert 'SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY' in cursor.sql
    assert 'SET SEARCH_PATH TO v_catalog' in cursor.sql
    assert not any('v_catalog.grants' in sql for sql in cursor.sql)
    assert not any('SET ROLE NONE' in sql for sql in cursor.sql)


def test_allows_views_and_scalar_columns_in_metadata():
    view_cursor = Cursor(
        views=[('analytics', 'daily_revenue_v')],
        view_columns=[
            ('analytics', 'daily_revenue_v', 'event_id', 'uuid', 1),
            ('analytics', 'daily_revenue_v', 'span', 'interval day to second', 2),
            ('analytics', 'daily_revenue_v', 'raw_blob', 'varbinary(64)', 3),
        ],
    )
    metadata, _ = adapter._metadata(view_cursor, {('analytics', 'daily_revenue_v')}, describe=True)
    assert [row[2] for row in metadata] == ['event_id', 'span']


def test_wildcard_describe_uses_batched_catalog_queries_not_n_plus_one():
    cursor = Cursor()
    metadata, more = adapter._metadata(cursor, None, describe=True)
    assert metadata == [('main', 'sales', 'id', 'int', 1)]
    assert more is False
    # Wildcard describe should query v_catalog.columns (+ view_columns) in O(1),
    # never looping per table.
    assert len(cursor.sql) <= 2
    assert not any('FROM v_catalog.tables' in sql for sql in cursor.sql)


@pytest.mark.parametrize('cancel', [False, True])
def test_ordered_guard_handshake_and_terminal_result(monkeypatch, cancel):
    cursor = Cursor(cancel=cancel)
    closed = []
    conn = types.SimpleNamespace(cursor=lambda: cursor, close=lambda:closed.append(True), cancel=lambda:None)
    monkeypatch.setitem(sys.modules, 'vertica_python', types.SimpleNamespace(connect=lambda **kw:conn,
        errors=types.SimpleNamespace(QueryCanceled=FakeCancelled,QueryError=FakeQueryError)))
    request = dict(engine='vertica',conn_info=dict(host='warehouse.example',database='reports',user='reader',password='hidden'),
        query='SELECT id FROM main.sales',relations=['*'],timeout_seconds=1,max_rows=10,max_bytes=4096,_cancelled=lambda:False)

    def ready():
        assert any('v_catalog.columns' in sql for sql in cursor.sql)
        assert not any('FROM "main"."sales"' in sql for sql in cursor.sql)

    if cancel:
        with pytest.raises(QueryExecutionError) as exc:
            adapter.run(request,ready)
        assert exc.value.confirmed and exc.value.cancelled
    else:
        assert adapter.run(request,ready)['rows'] == [[42]]
    assert closed == [True]


def test_metadata_uses_installed_sdk_prepared_parameter_protocol(monkeypatch):
    import logging

    from vertica_python.vertica.cursor import Cursor as SDKCursor
    conn = types.SimpleNamespace(options={'use_prepared_statements': True}, closed=lambda: False)
    cursor = SDKCursor(conn, logging.getLogger('test-vertica-prepared'))
    monkeypatch.setattr(cursor, 'flush_to_query_ready', lambda: None)
    prepared, bindings = [], []
    monkeypatch.setattr(cursor, '_prepare', prepared.append)
    monkeypatch.setattr(cursor, '_execute_prepared_statement', bindings.extend)
    monkeypatch.setattr(cursor, 'fetchone', lambda: None)
    with pytest.raises(ValueError, match='question mark'):
        cursor.execute('SELECT 1 WHERE schema=%s', ('main',))
    # Run every parameterized catalog query through the real SDK execute path.
    def rows(cur, sql, params=None, limit=2000):
        if params:
            cur.execute(sql, params)
            if 'v_catalog.tables' in sql:
                return [('main', 'sales')]
            return [('main', 'sales', 'id', 'int', 1)]
        return []
    monkeypatch.setattr(adapter, '_rows', rows)
    metadata, _ = adapter._metadata(cursor, {('main', 'sales')})
    assert metadata == [('main', 'sales', 'id', 'int', 1)]
    assert len(prepared) == 2 and bindings == [('main', 'sales')] * 2
    assert all(sql.count('?') == 2 and '%s' not in sql for sql in prepared)


@pytest.mark.parametrize('byte_cut', [False, True])
@pytest.mark.parametrize('lost_terminal', [False, True])
def test_vertica_bounded_truncation_requires_terminal_proof(monkeypatch, byte_cut, lost_terminal):
    cursor = Cursor()
    original = cursor.execute
    def execute(sql, params=None):
        value = original(sql, params)
        if 'FROM "main"."sales"' in sql:
            def rows():
                yield from [(str(i) * 50 if byte_cut else i,) for i in range(11)]
                if lost_terminal:
                    raise OSError('terminal response lost')
            cursor.rows = rows()
        return value
    cursor.execute = execute
    conn = types.SimpleNamespace(cursor=lambda: cursor, close=lambda: None, cancel=lambda: None)
    monkeypatch.setitem(sys.modules, 'vertica_python', types.SimpleNamespace(connect=lambda **kw:conn,
        errors=types.SimpleNamespace(QueryCanceled=FakeCancelled, QueryError=FakeQueryError)))
    req = dict(engine='vertica', conn_info=dict(host='warehouse.example', database='reports', user='reader', password='hidden'),
        query='SELECT id FROM main.sales ORDER BY id', relations=['*'], timeout_seconds=1,
        max_rows=10, max_bytes=300 if byte_cut else 4096, _cancelled=lambda: False)
    if lost_terminal:
        with pytest.raises(QueryExecutionError) as caught:
            adapter.run(req, lambda: None)
        assert not caught.value.confirmed
    else:
        result = adapter.run(req, lambda: None)
        assert result['truncated']
        assert len(result['rows']) < 10 if byte_cut else len(result['rows']) == 10
        assert result['query'] == adapter.validate('vertica', req['query'], ['main.sales'])


def test_catalog_search_filters_before_limit_and_respects_grants():
    # Execute the catalog SQL against fixture rows to check SQL semantics rather
    # than hand the adapter pre-filtered results. Live Vertica remains separate.
    import re
    import sqlite3

    with sqlite3.connect(':memory:') as db:
        db.create_function('REGEXP_LIKE', 2, lambda value, pattern: bool(re.search(pattern, value)))
        db.executescript("""
            ATTACH DATABASE ':memory:' AS v_catalog;
            CREATE TABLE v_catalog.tables (table_id, is_system_table, is_temp_table);
            CREATE TABLE v_catalog.views (table_id, is_system_view, is_local_temp_view);
            CREATE TABLE v_catalog.columns (
                table_id, table_schema, table_name, column_name, data_type, ordinal_position, is_system_table
            );
            CREATE TABLE v_catalog.view_columns AS
                SELECT table_id, table_schema, table_name, column_name, data_type, ordinal_position
                FROM v_catalog.columns;
            INSERT INTO v_catalog.tables VALUES
                (1, 0, 0), (2, 0, 1), (3, 1, 0), (4, 0, 0), (5, 0, 0), (6, 0, 0), (7, 0, 0);
            INSERT INTO v_catalog.columns VALUES
                (2, 'analytics', 'a_temp', 'revenue', 'int', 1, 0),
                (3, 'analytics', 'a_system', 'revenue', 'int', 1, 1),
                (4, 'V_MONITOR', 'a_excluded', 'revenue', 'int', 1, 0),
                (5, 'analytics', 'zz_facts', 'revenue_gross', 'NUMERIC(14,2)', 1, 0),
                (5, 'analytics', 'zz_facts', 'other', 'INTEGER', 2, 0),
                (5, 'analytics', 'zz_facts', 'revenue_blob', 'VARBINARY', 3, 0),
                (5, 'analytics', 'zz_facts', 'literal_%Q', 'INTEGER', 4, 0),
                (6, 'restricted', 'facts', 'revenue_net', 'INTEGER', 1, 0),
                (7, 'analytics', 'a_zz_facts', 'revenue_guess', 'INTEGER', 1, 0);
            INSERT INTO v_catalog.views VALUES (8, 0, 0), (9, 1, 0), (10, 0, 1);
            INSERT INTO v_catalog.view_columns VALUES
                (8, 'analytics', 'zz_revenue_view', 'day', 'DATE', 1),
                (8, 'analytics', 'zz_revenue_view', 'total', 'INT', 2),
                (9, 'analytics', 'a_system_view', 'revenue', 'INT', 1),
                (10, 'analytics', 'a_temp_view', 'revenue', 'INT', 1);
        """)
        db.executemany('INSERT INTO v_catalog.columns VALUES (?, ?, ?, ?, ?, ?, ?)', (
            (1, 'aaa', 'early', f'col{i}', 'INT', i, 0) for i in range(1, 2501)
        ))
        cursor = Cursor()

        def execute(sql, params):
            cursor.sql.append(sql)
            cursor.rows = iter(db.execute(sql, params))

        cursor.execute = execute
        hits, more = adapter._search_metadata(cursor, None, 'ReVeNuE', 2)
        assert [row[2] for row in hits] == ['revenue_guess', 'revenue_gross']
        assert more
        assert len(cursor.sql) == 1 and 'ReVeNuE' not in cursor.sql[0]
        hits, more = adapter._search_metadata(cursor, None, 'ANALYTICS.ZZ_REVENUE_VIEW', 2)
        assert [row[2] for row in hits] == ['day', 'total']
        assert not more
        grants = {('analytics', 'zz_facts'), ('analytics', 'zz_revenue_view')}
        hits, more = adapter._search_metadata(cursor, grants, 'revenue', 100)
        assert [row[2] for row in hits] == ['revenue_gross', 'day', 'total']
        assert not more
        hits, more = adapter._search_metadata(cursor, grants, '_%q', 2)
        assert [row[2] for row in hits] == ['literal_%Q']
        assert not more
        hits, more = adapter._search_metadata(cursor, grants, '  Gross   ReVeNuE  ', 2)
        assert [row[2] for row in hits] == ['revenue_gross']
        assert not more
        assert adapter._search_metadata(cursor, grants, 'gross other', 100) == ([], False)
        assert adapter._search_metadata(cursor, grants, "' OR 1=1 --", 100) == ([], False)


@pytest.mark.parametrize('search', ['', '  ', 'a\x00b', 'é' * 129, '\ud800', 'a ' * 9, 42])
def test_rejects_invalid_catalog_search_before_dispatch(search):
    from trellum.data.assistant_sql import executor_for

    with pytest.raises(QueryRejected, match='non-empty UTF-8'):
        executor_for('vertica').describe_source({}, ['*'], search=search)


@pytest.mark.parametrize('engine', ['postgres', 'sqlite', 'clickhouse'])
def test_rejects_catalog_search_for_other_engines(engine):
    from trellum.data.assistant_sql import executor_for

    with pytest.raises(QueryRejected, match='only for Vertica'):
        executor_for(engine).describe_source({}, ['*'], search='revenue')


def test_vertica_rejects_nulls_first_last_and_accepts_explicit_null_sort_key():
    from trellum.data._assistant_sql_policy import validate

    for bad in (
        'SELECT business_date, gross FROM analytics.daily ORDER BY gross DESC NULLS LAST',
        'SELECT business_date, gross FROM analytics.daily ORDER BY gross ASC NULLS FIRST',
        'SELECT business_date, ROW_NUMBER() OVER (ORDER BY gross DESC NULLS LAST) AS rn FROM analytics.daily',
    ):
        with pytest.raises(QueryRejected, match='NULLS FIRST or NULLS LAST'):
            validate('vertica', bad, ['analytics.daily'])

    explicit = validate(
        'vertica',
        'SELECT business_date, gross FROM analytics.daily '
        'WHERE business_date BETWEEN DATE \'2026-12-06\' AND DATE \'2026-12-12\' '
        'ORDER BY CASE WHEN gross IS NULL THEN 1 ELSE 0 END, gross DESC, business_date ASC LIMIT 3',
        ['analytics.daily'],
    )
    assert 'NULLS' not in explicit.upper()
    assert 'ORDER BY' in explicit.upper()

    plain = validate(
        'vertica',
        'SELECT business_date, gross FROM analytics.daily ORDER BY gross DESC, business_date ASC LIMIT 3',
        ['analytics.daily'],
    )
    assert 'NULLS' not in plain.upper()

    # Other SQL dialects that support NULLS LAST stay unaffected.
    redshift = validate(
        'redshift',
        'SELECT business_date, gross FROM analytics.daily ORDER BY gross DESC NULLS LAST',
        ['analytics.daily'],
    )
    assert 'NULLS LAST' in redshift.upper()


def test_vertica_runtimecap_query_canceled_is_timeout_not_user_cancel(monkeypatch):
    class TimeoutCursor(Cursor):
        def execute(self, sql, params=None):
            super().execute(sql, params)
            if 'FROM "main"."sales"' in sql:
                raise FakeCancelled('Execution time exceeded run time cap 00:00:25')

    cursor = TimeoutCursor()
    conn = types.SimpleNamespace(cursor=lambda: cursor, close=lambda: None, cancel=lambda: None)
    monkeypatch.setitem(sys.modules, 'vertica_python', types.SimpleNamespace(
        connect=lambda **kw: conn,
        errors=types.SimpleNamespace(QueryCanceled=FakeCancelled, QueryError=FakeQueryError),
    ))
    req = dict(
        engine='vertica',
        conn_info=dict(host='warehouse.example', database='reports', user='reader', password='hidden'),
        query='SELECT id FROM main.sales',
        relations=['*'],
        timeout_seconds=25,
        max_rows=10,
        max_bytes=4096,
        _cancelled=lambda: False,
    )
    with pytest.raises(QueryExecutionError) as exc:
        adapter.run(req, lambda: None)
    assert exc.value.confirmed is True
    assert exc.value.cancelled is False
    assert 'deadline' in str(exc.value).lower()


def test_catalog_search_pushes_filters_into_branches_without_regexp_like():
    import sqlite3

    with sqlite3.connect(':memory:') as db:
        # Deliberately do NOT register REGEXP_LIKE so any in-DB regex fails immediately.
        db.executescript("""
            ATTACH DATABASE ':memory:' AS v_catalog;
            CREATE TABLE v_catalog.tables (table_id, is_system_table, is_temp_table);
            CREATE TABLE v_catalog.views (table_id, is_system_view, is_local_temp_view);
            CREATE TABLE v_catalog.columns (
                table_id, table_schema, table_name, column_name, data_type, ordinal_position, is_system_table
            );
            CREATE TABLE v_catalog.view_columns AS
                SELECT table_id, table_schema, table_name, column_name, data_type, ordinal_position
                FROM v_catalog.columns;
            INSERT INTO v_catalog.tables VALUES (1, 0, 0);
            INSERT INTO v_catalog.views VALUES (2, 0, 0);
            INSERT INTO v_catalog.columns VALUES
                (1, 'analytics', 'daily_rev', 'gross_revenue', 'NUMERIC(14,2)', 1, 0),
                (1, 'analytics', 'daily_rev', 'raw_payload', 'VARBINARY', 2, 0);
            INSERT INTO v_catalog.view_columns VALUES
                (2, 'analytics', 'daily_rev_v', 'net_revenue', 'NUMERIC(14,2)', 1);
        """)
        cursor = Cursor()

        def execute(sql, params):
            cursor.sql.append(sql)
            cursor.rows = iter(db.execute(sql, params))

        cursor.execute = execute
        hits, more = adapter._search_metadata(cursor, None, 'revenue', 50)
        assert not more
        assert [row[2] for row in hits] == ['gross_revenue', 'net_revenue']
        assert len(cursor.sql) == 1
        sql = cursor.sql[0].upper()
        assert 'REGEXP_LIKE' not in sql
        # Filter predicates must be pushed into both the table and view branches.
        assert sql.count('INSTR(') == 2
