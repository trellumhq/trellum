"""Synthetic Vertica driver contract; never claims live engine qualification."""
import sys
import types

import pytest

from trellum.data import _assistant_sql_vertica as adapter
from trellum.data.assistant_query import QueryRejected, QueryExecutionError


def test_vertica_verified_explicit_options():
    info = dict(host='warehouse.example', database='reports', user='reader', password='hidden')
    opts = adapter.connection_options(info, 1)
    assert opts['tlsmode'] == 'verify-full' and opts['disable_copy_local'] is True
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
        elif 'assistant_result' in sql:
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
    assert not any('assistant_result' in sql for sql in cursor.sql)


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
        assert not any('assistant_result' in sql for sql in cursor.sql)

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
