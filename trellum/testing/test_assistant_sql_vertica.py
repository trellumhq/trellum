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
        dict(host='warehouse.example', database='reports', user='reader', password='hidden'), 1,
    )
    connection._logger = logging.getLogger('test-vertica-trust')
    context, required = connection._generate_ssl_context()
    assert required and context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.cert_store_stats()['x509_ca'] > 0


def test_vertica_verified_explicit_options():
    info = dict(host='warehouse.example', database='reports', user='reader', password='hidden')
    opts = adapter.connection_options(info, 1)
    assert 'tlsmode' not in opts and opts['disable_copy_local'] is True
    assert opts['ssl'].check_hostname and opts['ssl'].verify_mode == ssl.CERT_REQUIRED
    assert opts['use_prepared_statements'] is True and not opts['connection_load_balance']
    assert opts['connection_timeout'] == 1 and opts['log_path'] == ''
    for key, value in [('tlsmode','disable'),('dsn','secret'),('host','host/path'),('user','')]:
        with pytest.raises(QueryRejected):
            adapter.connection_options(dict(info, **{key:value}), 1)


class Cursor:
    def __init__(self, *, admin=False, role='', grants=None, inherited=False, owner=False, cancel=False):
        self.admin, self.role, self.inherited, self.owner = admin, role, inherited, owner
        self.grants = [('TABLE','SELECT'),('SCHEMA','USAGE')] if grants is None else grants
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
            rows = [(1,)] if self.inherited else []
        elif 'owner_name=CURRENT_USER' in sql or 'schema_owner=CURRENT_USER' in sql:
            rows = [(1,)] if self.owner else []
        elif 'FROM v_catalog.tables' in sql:
            rows = [('main','sales')]
        elif 'FROM v_catalog.columns' in sql:
            rows = [('main','sales','id','int',1)]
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


@pytest.mark.parametrize('bad', [dict(admin=True),dict(role='dbadmin'),dict(grants=[('TABLE','SELECT,INSERT')]),
    dict(grants=[('TABLE','SELECT*')]),dict(inherited=True),dict(owner=True)])
def test_rejects_broad_reader_identity(bad):
    cursor = Cursor(**bad)
    with pytest.raises(QueryRejected):
        adapter._read_boundary(cursor, 1)
    assert not any('FROM "main"."sales"' in sql for sql in cursor.sql)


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


@pytest.mark.heavy
def test_opt_in_disposable_vertica():
    """Explicit opt-in only: dedicated disposable DB with existing reader table.

    No image pull or production fallback. The parent test environment supplies
    configuration; the actual client receives credentials solely on bounded stdin.
    """
    import json
    import os
    if os.environ.get('TRELLUM_TEST_VERTICA_DISPOSABLE') != '1':
        pytest.skip('Disposable Vertica credentials were not explicitly supplied.')
    from trellum.data.assistant_sql import executor_for
    info = json.loads(os.environ['TRELLUM_TEST_VERTICA_CONNECTION'])
    relation = os.environ['TRELLUM_TEST_VERTICA_RELATION']
    result = executor_for('vertica').execute_query(info, 'SELECT count(*) FROM '+relation, [relation], timeout_seconds=5)
    assert result['columns'] and len(result['rows']) == 1
    assert executor_for('vertica').describe_source(info,[relation],timeout_seconds=5)['rows']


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
