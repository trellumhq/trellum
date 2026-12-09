"""Offline SDK contracts, not live warehouse qualification."""
import re
import threading
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from trellum.data import _assistant_sql_remote as remote
from trellum.data.assistant_query import QueryExecutionError, QueryRejected


def user_query(sql):
    clean = sql.lower().translate(str.maketrans('', '', '`"[]'))
    return bool(re.search(r'from (?:source|sales)\.orders\b', clean))


ENGINES = ['mysql', 'clickhouse', 'sqlserver', 'redshift', 'trino', 'databricks', 'snowflake']


def request(engine, **changes):
    info = dict(host='db.example.com', user='reader', password='secret', database='source',
                schema='sales', catalog='source', account='account', warehouse='warehouse',
                http_path='/sql/1/warehouses/example', access_token='secret')
    schema = 'source' if engine in {'mysql', 'clickhouse'} else 'sales'
    if engine == 'snowflake':
        info.update(database='SOURCE', schema='SALES')
        schema = 'SALES'
    value = dict(engine=engine, conn_info=info, query=f'SELECT amount FROM {schema}.orders',
                 relations=['*'], timeout_seconds=5, max_rows=10, max_bytes=4096)
    value.update(changes)
    return value


class Cursor:
    def __init__(self, engine):
        self.engine, self.statements, self.closed, self.cancelled = engine, [], False, False
        self.description = [('amount',)]
        self.rows = iter([])
        self.hostile = None
        self._request = SimpleNamespace(
            post=lambda sql: self.execute(sql) and SimpleNamespace(ok=True, headers={'X-Trino-Started-Transaction-Id': 'txn'}),
            process=lambda response: SimpleNamespace(next_uri=None))
        self.sfqid = 'query-id'

    def execute(self, sql, *args, **kwargs):
        self.statements.append(sql)
        lower = sql.lower()
        rows = []
        if 'show grants' in lower:
            if self.engine == 'trino':
                rows = [('owner', 'USER', 'reader', 'USER', 'source', 'sales', 'orders', 'SELECT', False, False)]
            elif self.engine == 'snowflake':
                rows = [(None, 'SELECT', 'TABLE', 'SOURCE.SALES.orders', 'ROLE', 'READER', False, 'OWNER')]
            else:
                rows = [('GRANT SELECT ON source.* TO reader',)]
        elif 'current_role()' in lower:
            rows = [('READER',)]
        elif 'usesuper' in lower:
            rows = [(False, False, False)]
        elif 'has_table_privilege' in lower:
            rows = [(False,) * 5]
        elif 'is_srvrolemember' in lower:
            rows = [(0, 0)]
        elif 'fn_my_permissions' in lower:
            rows = [('SELECT',)]
        elif 'system.information_schema.metastores' in lower:
            rows = [(False,)]
        elif "is_member('admins')" in lower:
            rows = [(False,)]
        elif 'select current_user()' in lower:
            rows = [('reader@example.com',)]
        elif 'information_schema.columns' in lower or 'from system.columns' in lower:
            schema = 'source' if self.engine in {'mysql', 'clickhouse'} else ('SALES' if self.engine == 'snowflake' else 'sales')
            rows = [(schema, 'orders', 'amount', 'decimal(12,2)', 1)]
        elif user_query(sql):
            rows = [(Decimal('12.34'),)] if self.hostile is None else [(self.hostile,)]
            self.description = [('amount',)]
        self.rows = iter(rows)
        return self

    def execute_async(self, sql):
        return self.execute(sql)

    def abort_query(self, query_id):
        self.cancelled = True
        return True

    def get_results_from_sfqid(self, query_id):
        pass

    def fetchone(self):
        return next(self.rows, None)

    def close(self):
        self.closed = True

    def cancel(self):
        self.cancelled = True


class Connection:
    def __init__(self, cursor):
        self.cur, self.closed, self.timeout = cursor, False, None
        self.ssl, self.server_capabilities = True, 512
        self._request_authentication = lambda: None
    def connect(self):
        self._request_authentication()
    def is_still_running(self, status):
        return False
    def get_query_status_throw_if_error(self, query_id):
        return 'DONE'
    def cursor(self):
        return self.cur
    def close(self):
        self.closed = True
    def cancel(self):
        self.cur.cancel()


def install(monkeypatch, engine, cursor):
    connection = Connection(cursor)
    options = {}
    def connect(*args, **kwargs):
        options.update(kwargs)
        options['args'] = args
        return connection
    if engine == 'clickhouse':
        class Stream:
            def __init__(self, sql):
                cursor.execute(sql)
                self.source = SimpleNamespace(column_names=[d[0] for d in cursor.description])
            def __enter__(self):
                return self
            def __iter__(self):
                return self
            def __next__(self):
                value = cursor.fetchone()
                if value is None:
                    raise StopIteration
                return value
            def __exit__(self, *args):
                pass
        def get_client(**kwargs):
            options.update(kwargs)
            connection.query_rows_stream = lambda sql, **kw: Stream(sql)
            return connection
        sdk = SimpleNamespace(get_client=get_client)
    else:
        sdk = SimpleNamespace(connect=connect, cursors=SimpleNamespace(SSCursor=object))
    imports = {'pymysql': sdk, 'psycopg': sdk, 'pyodbc': sdk, 'snowflake.connector': sdk,
               'trino.dbapi': sdk, 'databricks.sql': sdk,
               'clickhouse_connect': sdk,
               'trino.auth': SimpleNamespace(BasicAuthentication=lambda *args: args)}
    real_import = remote.importlib.import_module
    monkeypatch.setattr(remote.importlib, 'import_module', lambda name: imports[name] if name in imports else real_import(name))
    return connection, options


@pytest.mark.parametrize('engine', ENGINES)
def test_real_sdk_options_boundary_and_authority_ack(monkeypatch, engine):
    cursor = Cursor(engine)
    conn, options = install(monkeypatch, engine, cursor)
    def ready():
        assert not any(user_query(sql) for sql in cursor.statements)
        assert cursor.statements  # setup/permission/column probes precede authority ACK
    req = request(engine)
    req['conn_info'] = dict(req['conn_info'], tls_mode='verify-full')
    result = remote.run(req, ready)
    assert result['rows'] == [['12.34']]
    assert conn.closed
    assert options.get('password', options.get('access_token', 'secret')) == 'secret'
    if engine == 'mysql':
        assert options['ssl_verify_cert'] and options['ssl_verify_identity']
        assert options['connect_timeout'] == options['read_timeout'] == 5
        assert 'START TRANSACTION READ ONLY' in cursor.statements
        assert 'SET SESSION MAX_EXECUTION_TIME=5000' in cursor.statements
    elif engine == 'clickhouse':
        assert options['secure'] and options['verify']
        assert options['settings']['readonly'] == 1
        assert options['settings']['max_execution_time'] == 5
        assert options['query_retries'] == 0
    elif engine == 'sqlserver':
        assert 'TrustServerCertificate=no' in options['args'][0]
        assert conn.timeout == 5
        assert any('fn_my_permissions' in sql for sql in cursor.statements)
    elif engine == 'redshift':
        assert options['sslmode'] == 'verify-full'
        assert options['connect_timeout'] == 5
        assert 'BEGIN READ ONLY' in cursor.statements
    elif engine == 'snowflake':
        assert options['authenticator'] == 'snowflake'
        assert options['session_parameters']['STATEMENT_TIMEOUT_IN_SECONDS'] == 5
        assert 'USE SECONDARY ROLES NONE' in cursor.statements
    elif engine == 'trino':
        assert options['http_scheme'] == 'https' and options['verify']
        assert options['session_properties']['query_max_run_time'] == '5s'
        assert options['max_attempts'] == 1
        assert 'START TRANSACTION READ ONLY' in cursor.statements
    else:
        assert options['_tls_verify_hostname'] and not options['_tls_no_verify']
        assert options['session_configuration']['STATEMENT_TIMEOUT'] == '5'
        assert not options['use_cloud_fetch']


@pytest.mark.parametrize('engine', ENGINES)
def test_ack_failure_never_executes_user_query(monkeypatch, engine):
    cursor = Cursor(engine)
    conn, _ = install(monkeypatch, engine, cursor)
    def ready():
        raise QueryExecutionError('Execution authority was not confirmed.', confirmed=True)
    with pytest.raises(QueryExecutionError, match='authority'):
        remote.run(request(engine), ready)
    assert not any(user_query(sql) for sql in cursor.statements)
    assert conn.closed


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('hostile', [{'nested': 1}, object(), b'unsafe'])
def test_unsafe_driver_values_rejected(monkeypatch, engine, hostile):
    cursor = Cursor(engine)
    cursor.hostile = hostile
    conn, _ = install(monkeypatch, engine, cursor)
    with pytest.raises(QueryExecutionError, match='unsupported'):
        remote.run(request(engine), lambda: None)
    assert conn.closed


@pytest.mark.parametrize('engine', ENGINES)
def test_cross_source_queries_rejected_before_authority(monkeypatch, engine):
    cursor = Cursor(engine)
    install(monkeypatch, engine, cursor)
    with pytest.raises(QueryRejected):
        remote.run(request(engine, query='SELECT amount FROM other.orders'), lambda: pytest.fail('authority'))
    assert not any('information_schema.columns' in s for s in cursor.statements)


@pytest.mark.parametrize('engine', ENGINES)
def test_user_commands_rejected_before_connect(monkeypatch, engine):
    monkeypatch.setattr(remote, '_connect', lambda *args: pytest.fail('connected'))
    with pytest.raises(QueryRejected):
        remote.run(request(engine, query='DELETE FROM sales.orders'), lambda: None)


@pytest.mark.parametrize('engine', ['mysql', 'clickhouse'])
@pytest.mark.parametrize('grant', ['GRANT ALL PRIVILEGES ON *.* TO reader',
                                  'GRANT reader_role TO reader',
                                  'GRANT SELECT ON source.* TO reader WITH GRANT OPTION'])
def test_admin_and_role_grants_fail_closed(monkeypatch, engine, grant):
    cursor = Cursor(engine)
    install(monkeypatch, engine, cursor)
    original = cursor.execute
    def execute(sql, *args, **kwargs):
        result = original(sql, *args, **kwargs)
        if sql == 'SHOW GRANTS':
            cursor.rows = iter([(grant,)])
        return result
    cursor.execute = execute
    with pytest.raises(QueryRejected, match='read-only'):
        remote.run(request(engine), lambda: pytest.fail('authority'))


def test_native_cancel_ack_without_terminal_error_remains_unconfirmed(monkeypatch):
    cursor = Cursor('trino')
    install(monkeypatch, 'trino', cursor)
    original = cursor.execute
    running = threading.Event()
    def execute(sql):
        if user_query(sql):
            running.set()
            while not cursor.cancelled:
                time.sleep(0.01)
            raise RuntimeError('secret server error')
        return original(sql)
    cursor.execute = execute
    req = request('trino')
    req['_cancelled'] = running.is_set
    with pytest.raises(QueryExecutionError) as caught:
        remote.run(req, lambda: None)
    assert not caught.value.confirmed
    assert 'secret' not in str(caught.value)


def test_wildcard_query_inspects_references_without_discovery(monkeypatch):
    cursor = Cursor('mysql')
    install(monkeypatch, 'mysql', cursor)
    monkeypatch.setattr(remote, '_discover', lambda *args: pytest.fail('discovered unrelated tables'))
    assert remote.run(request('mysql'), lambda: None)['rows'] == [['12.34']]


def test_large_scalar_and_envelope_are_bounded(monkeypatch):
    cursor = Cursor('mysql')
    install(monkeypatch, 'mysql', cursor)
    cursor.hostile = 'x' * 10000
    with pytest.raises(QueryExecutionError, match='unsupported'):
        remote.run(request('mysql'), lambda: None)


def test_duplicate_columns_remain_positional(monkeypatch):
    cursor = Cursor('mysql')
    install(monkeypatch, 'mysql', cursor)
    original = cursor.execute
    def execute(sql):
        result = original(sql)
        if user_query(sql):
            cursor.description = [('amount',), ('amount',)]
            cursor.rows = iter([(1, 2)])
        return result
    cursor.execute = execute
    result = remote.run(request('mysql'), lambda: None)
    assert result['columns'] == ['amount', 'amount']
    assert result['rows'] == [[1, 2]]


def install_bigquery(monkeypatch, *, permissions=None, state='DONE', value=Decimal('12.34')):
    import json
    calls = []
    field = SimpleNamespace(name='amount', field_type='NUMERIC', mode='NULLABLE', fields=[])
    job = SimpleNamespace(state=state)
    job.cancel = lambda **kwargs: calls.append(('cancel', kwargs)) or True
    job.reload = lambda **kwargs: calls.append(('reload', kwargs))
    class Result:
        schema = [field]
        def __iter__(self):
            return iter([(value,)])
    job.result = lambda **kwargs: calls.append(('result', kwargs)) or Result()
    class Client:
        def __init__(self, **kwargs):
            calls.append(('client', kwargs))
        def list_tables(self, *args, **kwargs):
            calls.append(('list', kwargs))
            return [SimpleNamespace(table_id='orders')]
        def _call_api(self, **kwargs):
            calls.append(('iam', kwargs))
            return {'permissions': permissions if permissions is not None else ['bigquery.tables.getData']}
        def get_table(self, *args, **kwargs):
            calls.append(('table', kwargs))
            return SimpleNamespace(schema=[field], table_type='TABLE', external_data_configuration=None)
        def query(self, query, **kwargs):
            calls.append(('query', kwargs))
            return job
        def close(self):
            calls.append(('close', None))
    sdk = SimpleNamespace(Client=Client, QueryJobConfig=lambda **kwargs: SimpleNamespace(**kwargs))
    class Credentials:
        @classmethod
        def from_service_account_info(cls, info, **kwargs):
            calls.append(('credentials', kwargs))
            return object()
    imports = {'google.cloud.bigquery': sdk,
               'google.oauth2.service_account': SimpleNamespace(Credentials=Credentials),
               'google.auth.transport.requests': SimpleNamespace(AuthorizedSession=lambda *a, **k: calls.append(('transport', k)))}
    original = remote.importlib.import_module
    monkeypatch.setattr(remote.importlib, 'import_module', lambda name: imports[name] if name in imports else original(name))
    req = request('bigquery', query='SELECT amount FROM project.sales.orders')
    req['conn_info'].update(project='project', credentials_json=json.dumps({
        'type': 'service_account', 'token_uri': 'https://oauth2.googleapis.com/token'}))
    return req, calls, job


def test_bigquery_explicit_readonly_credentials_bounded_sdk_and_ack(monkeypatch):
    req, calls, _ = install_bigquery(monkeypatch)
    def ready():
        assert any(c[0] == 'iam' for c in calls)
        assert not any(c[0] == 'query' for c in calls)
    result = remote.run(req, ready)
    assert result['rows'] == [['12.34']]
    by_name = dict(calls)
    assert by_name['credentials']['scopes'] == ['https://www.googleapis.com/auth/bigquery.readonly']
    assert by_name['transport']['refresh_timeout'] == 5
    assert by_name['query']['api_method'] == 'QUERY'
    assert by_name['query']['job_retry'] is None and by_name['query']['retry'] is None
    assert by_name['query']['job_config'].job_timeout_ms == 5000
    assert by_name['result']['page_size'] == 1
    assert not any(c[0] == 'list' for c in calls)
    assert calls[-1][0] == 'close'


@pytest.mark.parametrize('permission', ['bigquery.tables.updateData', 'bigquery.tables.setIamPolicy', 'bigquery.tables.delete'])
def test_bigquery_inherited_write_permission_rejected(monkeypatch, permission):
    req, calls, _ = install_bigquery(monkeypatch, permissions=['bigquery.tables.getData', permission])
    with pytest.raises(QueryRejected, match='Data Viewer'):
        remote.run(req, lambda: pytest.fail('authority'))
    assert not any(c[0] == 'query' for c in calls)


def test_bigquery_cancellation_requires_done_state_not_cancel_true(monkeypatch):
    req, calls, _ = install_bigquery(monkeypatch, state='RUNNING')
    # First pre-submit authority check succeeds; cancellation starts once a job exists.
    req['_cancelled'] = lambda: any(c[0] == 'query' for c in calls)
    with pytest.raises(QueryExecutionError) as caught:
        remote.run(req, lambda: None)
    assert not caught.value.confirmed
    assert any(c[0] == 'cancel' for c in calls)


def test_bigquery_cancel_done_state_is_terminal_evidence(monkeypatch):
    req, calls, _ = install_bigquery(monkeypatch, state='DONE')
    req['_cancelled'] = lambda: any(c[0] == 'query' for c in calls)
    with pytest.raises(QueryExecutionError) as caught:
        remote.run(req, lambda: None)
    assert caught.value.confirmed


def test_bigquery_ack_failure_never_submits_job(monkeypatch):
    req, calls, _ = install_bigquery(monkeypatch)
    def ready():
        raise QueryExecutionError('Authority revoked.', confirmed=True)
    with pytest.raises(QueryExecutionError, match='revoked'):
        remote.run(req, ready)
    assert not any(c[0] == 'query' for c in calls)
    assert calls[-1][0] == 'close'


@pytest.mark.parametrize('value', [{'record': 1}, b'bytes', object()])
def test_bigquery_unsafe_results_rejected(monkeypatch, value):
    req, _, _ = install_bigquery(monkeypatch, value=value)
    with pytest.raises(QueryRejected, match='type'):
        remote.run(req, lambda: None)


def test_bigquery_cross_dataset_preflight_never_reaches_metadata(monkeypatch):
    req, calls, _ = install_bigquery(monkeypatch)
    req['query'] = 'SELECT amount FROM project.other.orders'
    with pytest.raises(QueryRejected, match='confined'):
        remote.run(req, lambda: pytest.fail('authority'))
    assert not any(c[0] in {'iam', 'table', 'query'} for c in calls)


def test_trino_transaction_response_id_is_carried(monkeypatch):
    cursor = Cursor('trino')
    install(monkeypatch, 'trino', cursor)
    remote.run(request('trino'), lambda: None)
    assert cursor._request.transaction_id == 'txn'


def test_trino_missing_transaction_id_never_authorizes(monkeypatch):
    cursor = Cursor('trino')
    install(monkeypatch, 'trino', cursor)
    cursor._request.post = lambda sql: SimpleNamespace(ok=True, headers={})
    with pytest.raises(QueryRejected, match='read-only transaction'):
        remote.run(request('trino'), lambda: pytest.fail('authority'))


def test_describe_is_scoped_bounded_and_reports_truncation(monkeypatch):
    cursor = Cursor('mysql')
    install(monkeypatch, 'mysql', cursor)
    monkeypatch.setattr(remote, '_discover', lambda *args: {('source', f'table{i}') for i in range(101)})
    original = cursor.execute
    def execute(sql):
        result = original(sql)
        if 'information_schema.columns' in sql.lower():
            cursor.rows = iter([('source', 'table', 'amount', 'int', 1)])
        return result
    cursor.execute = execute
    result = remote.run(request('mysql', query=None), lambda: None)
    assert result['truncated']
    assert len(result['rows']) <= 10
    assert sum('information_schema.columns' in s for s in cursor.statements) == 100


@pytest.mark.parametrize('bad', [{'timeout_seconds': float('nan')}, {'max_rows': True},
                                 {'max_bytes': 3}, {'timeout_seconds': 0}])
def test_invalid_bounds_rejected_without_connection(monkeypatch, bad):
    monkeypatch.setattr(remote, '_connect', lambda *args: pytest.fail('connect'))
    with pytest.raises(QueryRejected, match='bounds'):
        remote.run(request('mysql', **bad), lambda: None)


def test_mysql_cancel_uses_separate_authenticated_native_client(monkeypatch):
    calls = []
    original = SimpleNamespace(thread_id=lambda: 73)
    killer = SimpleNamespace(kill=lambda ident: calls.append(('kill', ident)),
                             close=lambda: calls.append(('close',)))
    cursor = SimpleNamespace(close=lambda: calls.append(('cursor_close',)))
    monkeypatch.setattr(remote, '_connect', lambda *args: (killer, cursor))
    remote._cancel('mysql', original, None, {}, 1, {})
    assert calls == [('kill', 73), ('cursor_close',), ('close',)]


def test_snowflake_cancel_uses_native_abort_id_without_confirming_stop():
    calls = []
    cursor = SimpleNamespace(sfqid='query-id', abort_query=lambda qid: calls.append(qid) or True)
    assert remote._cancel('snowflake', None, cursor, {}, 1, {}) is None
    assert calls == ['query-id']


def test_mysql_tls_downgrade_refused_before_authentication(monkeypatch):
    cursor = Cursor('mysql')
    conn, _ = install(monkeypatch, 'mysql', cursor)
    conn.server_capabilities = 0
    conn._request_authentication = lambda: pytest.fail('plaintext authentication')
    req = request('mysql')
    req['conn_info'] = dict(req['conn_info'], tls_mode='verify-full')
    with pytest.raises(QueryRejected, match='must support TLS'):
        remote.run(req, lambda: pytest.fail('authority'))
    assert not cursor.statements


@pytest.mark.parametrize('engine', ['mysql', 'clickhouse', 'sqlserver', 'redshift', 'trino'])
def test_network_sql_defaults_to_tls_disabled_and_supports_require(monkeypatch, engine):
    cursor = Cursor(engine)
    _, options = install(monkeypatch, engine, cursor)
    result = remote.run(request(engine), lambda: None)
    assert result['rows'] == [['12.34']]
    if engine == 'mysql':
        assert 'ssl' not in options
    elif engine == 'clickhouse':
        assert options['secure'] is False
    elif engine == 'sqlserver':
        assert 'Encrypt=no;' in options['args'][0]
    elif engine == 'redshift':
        assert options['sslmode'] == 'disable'
    elif engine == 'trino':
        assert options['http_scheme'] == 'http'

    cursor2 = Cursor(engine)
    _, opts_req = install(monkeypatch, engine, cursor2)
    req2 = request(engine)
    req2['conn_info'] = dict(req2['conn_info'], tls_mode='require')
    remote.run(req2, lambda: None)
    if engine == 'mysql':
        assert 'ssl' in opts_req and 'ssl_verify_cert' not in opts_req
    elif engine == 'clickhouse':
        assert opts_req['secure'] is True and opts_req['verify'] is False
    elif engine == 'sqlserver':
        assert 'Encrypt=yes;TrustServerCertificate=yes;' in opts_req['args'][0]
    elif engine == 'redshift':
        assert opts_req['sslmode'] == 'require'
    elif engine == 'trino':
        assert opts_req['http_scheme'] == 'https' and opts_req['verify'] is False


def test_remote_pre_execution_connect_failure_is_confirmed(monkeypatch):
    def fail_connect(*args, **kwargs):
        raise ConnectionRefusedError('connection refused')

    monkeypatch.setattr(remote, '_connect', fail_connect)
    with pytest.raises(QueryExecutionError, match='Connection refused') as exc_info:
        remote.run(request('redshift'), lambda: pytest.fail('ready must not be called'))
    assert exc_info.value.confirmed is True


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('byte_cut', [False, True])
def test_bounded_truncated_results_consume_terminal_response(monkeypatch, engine, byte_cut):
    cursor = Cursor(engine)
    install(monkeypatch, engine, cursor)
    original = cursor.execute
    def execute(sql, *args, **kwargs):
        value = original(sql, *args, **kwargs)
        if user_query(sql):
            cursor.rows = iter([(str(i) * 50 if byte_cut else i,) for i in range(11)])
        return value
    cursor.execute = execute
    req = request(engine, max_bytes=300 if byte_cut else 4096)
    result = remote.run(req, lambda: None)
    assert result['truncated']
    assert len(result['rows']) < 10 if byte_cut else len(result['rows']) == 10
    assert result['query'] == remote.validate(engine, req['query'], ['*'])
    submitted = [sql for sql in cursor.statements if user_query(sql)][0]
    tree = remote.parse(engine, submitted)
    assert tree.args['limit'] is not None
    assert not cursor.cancelled


@pytest.mark.parametrize('engine', ENGINES + ['bigquery', 'vertica'])
@pytest.mark.parametrize('suffix', ['', ' LIMIT 3', ' LIMIT 100', ' LIMIT 0', ' LIMIT 3 OFFSET 2'])
def test_sql_row_bound_preserves_order_existing_limit_and_union(engine, suffix):
    import sqlglot

    from trellum.data._assistant_sql_policy import DIALECTS
    query = 'SELECT amount FROM sales.orders UNION SELECT amount FROM sales.orders ORDER BY amount DESC' + suffix
    sql = sqlglot.parse_one(query).sql(dialect=DIALECTS[engine])
    bounded = remote._bounded_query(engine, sql, 11)
    tree = remote.parse(engine, bounded)
    # SQL Server renders a union with TOP as an outer SELECT.
    limit = tree.args['limit']
    count = limit.expression if isinstance(limit, remote.exp.Limit) else limit.args['count']
    assert int(count.this) == (min(int(suffix.split()[1]), 11) if suffix else 11)
    assert tree.args['order'] is not None
    assert len(list(tree.find_all(remote.exp.Union))) == 1
    if 'OFFSET' in suffix:
        assert int(tree.args['offset'].expression.this) == 2
    import sqlite3
    with sqlite3.connect(':memory:') as db:
        db.execute("ATTACH ':memory:' AS sales")
        db.execute('CREATE TABLE sales.orders(amount integer)')
        db.executemany('INSERT INTO sales.orders VALUES (?)', [(i,) for i in range(25)])
        original_sql = sqlglot.transpile(sql, read=DIALECTS[engine], write='sqlite')[0]
        bounded_sql = sqlglot.transpile(bounded, read=DIALECTS[engine], write='sqlite')[0]
        assert db.execute(bounded_sql).fetchall() == db.execute(original_sql).fetchall()[:11]


@pytest.mark.parametrize('failure', ['network', 'extra_rows'])
def test_truncated_result_without_terminal_proof_fails_closed(monkeypatch, failure):
    cursor = Cursor('trino')
    install(monkeypatch, 'trino', cursor)
    original = cursor.execute
    def execute(sql):
        value = original(sql)
        if user_query(sql):
            def rows():
                yield from [(i,) for i in range(11)]
                if failure == 'network':
                    raise OSError('lost terminal response')
                yield from [(1,)] * 100
            cursor.rows = rows()
        return value
    cursor.execute = execute
    with pytest.raises(QueryExecutionError) as caught:
        remote.run(request('trino'), lambda: None)
    assert not caught.value.confirmed
    assert cursor.cancelled


# Output columns and system grant rows documented by Snowflake SHOW GRANTS:
# https://docs.snowflake.com/en/sql-reference/sql/show-grants
@pytest.mark.parametrize('name', ['ALERT_VIEWER', 'CLASSIFICATION_VIEWER', 'CORE_VIEWER',
    'DATA_PRIVACY_VIEWER', 'ML_USER', 'MONITORING_VIEWER', 'NOTIFICATION_VIEWER',
    'SNOWFLAKE_TEMPLATE_SNOWGIT_VIEWER', 'SPCS_REGISTRY_VIEWER'])
@pytest.mark.parametrize('prefix', ['', 'SNOWFLAKE.'])
def test_snowflake_irrevocable_public_system_grants(monkeypatch, name, prefix):
    cursor = Cursor('snowflake')
    install(monkeypatch, 'snowflake', cursor)
    original = cursor.execute
    def execute(sql):
        value = original(sql)
        if sql == 'SHOW GRANTS TO ROLE "PUBLIC"':
            cursor.rows = iter([(None, 'USAGE', 'DATABASE_ROLE', prefix + name, 'ROLE', 'PUBLIC', False, '')])
        return value
    cursor.execute = execute
    assert remote.run(request('snowflake'), lambda: None)['rows']


@pytest.mark.parametrize('changes', [{3:'CUSTOM_READER'}, {3:'OTHER.CORE_VIEWER'}, {1:'OWNERSHIP'},
    {2:'ROLE'}, {4:'USER'}, {5:'READER'}, {6:True}, {7:'ACCOUNTADMIN'}])
def test_snowflake_other_role_or_write_grants_rejected(monkeypatch, changes):
    cursor = Cursor('snowflake')
    install(monkeypatch, 'snowflake', cursor)
    row = [None, 'USAGE', 'DATABASE_ROLE', 'CORE_VIEWER', 'ROLE', 'PUBLIC', False, '']
    for key, value in changes.items():
        row[key] = value
    original = cursor.execute
    def execute(sql):
        value = original(sql)
        if sql == 'SHOW GRANTS TO ROLE "PUBLIC"':
            cursor.rows = iter([row])
        return value
    cursor.execute = execute
    with pytest.raises(QueryRejected):
        remote.run(request('snowflake'), lambda: pytest.fail('authority'))


def test_snowflake_installed_sdk_grant_row_decoding(monkeypatch):
    pytest.importorskip('snowflake.connector')
    import pyarrow as pa
    from pyarrow.cffi import ffi
    from snowflake.connector._internal.arrow_context import ArrowConverterContext
    from snowflake.connector._internal.arrow_stream_utils import create_row_iterator
    from snowflake.connector.cursor import SnowflakeCursor

    names = ['created_on', 'privilege', 'granted_on', 'name', 'granted_to',
             'grantee_name', 'grant_option', 'granted_by']
    values = [None, 'USAGE', 'DATABASE_ROLE', 'CORE_VIEWER', 'ROLE', 'PUBLIC', False, '']
    fields = [pa.field(name, pa.bool_() if name == 'grant_option' else pa.string(),
                      metadata={'logicalType': 'BOOLEAN' if name == 'grant_option' else 'TEXT'})
              for name in names]
    batch = pa.RecordBatch.from_arrays([pa.array([value], type=field.type)
                                       for value, field in zip(values, fields)], schema=pa.schema(fields))
    reader = pa.RecordBatchReader.from_batches(batch.schema, [batch])
    stream = ffi.new('struct ArrowArrayStream*')
    pointer = int(ffi.cast('uintptr_t', stream))
    reader._export_to_c(pointer)
    sdk_cursor = SnowflakeCursor(None)
    sdk_cursor._iterator = create_row_iterator(pointer, context=ArrowConverterContext())
    row = sdk_cursor.fetchone()
    assert type(row) is tuple and row == tuple(values) and row[6] is False
    assert sdk_cursor.fetchone() is None
    cursor = Cursor('snowflake')
    original = cursor.execute
    def execute(sql):
        value = original(sql)
        if sql == 'SHOW GRANTS TO ROLE "PUBLIC"':
            cursor.rows = iter([row])
        return value
    cursor.execute = execute
    remote._boundary('snowflake', None, cursor, {}, 1, set())


@pytest.mark.parametrize('terminal_reply', [False, True])
def test_byte_cut_cancellation_ack_requires_terminal_response(monkeypatch, terminal_reply):
    cursor = Cursor('trino')
    install(monkeypatch, 'trino', cursor)
    submitted = threading.Event()
    cancelled = threading.Event()
    monkeypatch.setattr(remote, '_cancel', lambda *args: cancelled.set())
    original = cursor.execute
    def execute(sql):
        value = original(sql)
        if user_query(sql):
            def rows():
                yield ('x' * 50,)
                yield ('y' * 50,)
                submitted.set()
                assert cancelled.wait(2), 'watchdog did not request cancellation'
                if not terminal_reply:
                    raise OSError('cancel ACK received but terminal response lost')
            cursor.rows = rows()
        return value
    cursor.execute = execute
    with pytest.raises(QueryExecutionError) as caught:
        remote.run(request('trino', max_bytes=300, _cancelled=submitted.is_set), lambda: None)
    assert caught.value.confirmed is terminal_reply
    assert caught.value.cancelled


@pytest.mark.parametrize('kind', ['nvarchar', 'nchar', 'ntext', 'datetime2', 'datetimeoffset', 'smalldatetime', 'geography', 'sql_variant'])
@pytest.mark.parametrize('describing', [False, True])
def test_sqlserver_standard_scalar_metadata_allows_reads(monkeypatch, kind, describing):
    cursor = Cursor('sqlserver')
    install(monkeypatch, 'sqlserver', cursor)
    original = cursor.execute
    def execute(sql, *args, **kwargs):
        value = original(sql, *args, **kwargs)
        if 'information_schema.columns' in sql.lower():
            cursor.rows = iter([('sales', 'orders', 'amount', 'decimal(12,2)', 1),
                                ('sales', 'orders', 'details', kind, 2)])
        return value
    cursor.execute = execute
    if kind in {'geography', 'sql_variant'}:
        with pytest.raises(QueryRejected, match='column type'):
            remote.run(request('sqlserver', relations=['sales.orders'],
                               query=None if describing else 'SELECT amount FROM sales.orders'),
                       lambda: pytest.fail('unsupported metadata admitted'))
        assert not any(user_query(sql) for sql in cursor.statements)
        return
    result = remote.run(request('sqlserver', relations=['sales.orders'],
                                query=None if describing else 'SELECT amount FROM sales.orders'), lambda: None)
    assert len(result['rows']) == 2 if describing else result['rows'] == [['12.34']]


@pytest.mark.parametrize('kind', ['timestamp(3) with time zone', 'timestamp(6) without time zone', 'timestamp(6)', 'decimal(12,2)'])
def test_trino_scalar_precision_metadata_allows_reads(monkeypatch, kind):
    cursor = Cursor('trino')
    install(monkeypatch, 'trino', cursor)
    original = cursor.execute
    def execute(sql, *args, **kwargs):
        value = original(sql, *args, **kwargs)
        if 'information_schema.columns' in sql.lower():
            cursor.rows = iter([('sales', 'orders', 'amount', 'decimal(12,2)', 1),
                                ('sales', 'orders', 'details', kind, 2)])
        return value
    cursor.execute = execute
    assert remote.run(request('trino'), lambda: None)['rows'] == [['12.34']]
