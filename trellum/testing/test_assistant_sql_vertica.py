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


@pytest.mark.parametrize('bad', [
    dict(admin=True),
    dict(role='dbadmin'),
    dict(role='pseudosuperuser'),
    dict(role='analytics_ro*'),
    dict(grants=[('TABLE', 'SELECT,INSERT')]),
    dict(grants=[('TABLE', 'SELECT*')]),
    dict(inherited=[('TABLE', 'INSERT')]),
    dict(owner=True),
])
def test_rejects_broad_reader_identity(bad):
    cursor = Cursor(**bad)
    with pytest.raises(QueryRejected):
        adapter._read_boundary(cursor, 1)
    assert not any('FROM "main"."sales"' in sql for sql in cursor.sql)


def test_allows_readonly_custom_roles_and_inherited_select_and_views():
    cursor = Cursor(
        role='analytics_ro, public',
        grants=[
            ('ROLE', ''),
            ('TABLE', 'SELECT, REFERENCES'),
            ('SCHEMA', 'USAGE'),
            ('SCALAR FUNCTION', 'EXECUTE'),
            ('RESOURCE POOL', 'USAGE'),
            ('MODEL', 'SELECT'),
        ],
        inherited=[('TABLE', 'SELECT'), ('VIEW', 'SELECT')],
    )
    adapter._read_boundary(cursor, 1)
    assert not any('SET ROLE NONE' in sql for sql in cursor.sql)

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
