"""Offline dialect policies and disposable embedded SQL execution only."""
import json
import sqlite3
import time

import pytest

from trellum.data import assistant_query
from trellum.data.assistant_sql import SQL_TYPES, QueryExecutionError, QueryRejected, executor_for

ENGINES = tuple(e for e in SQL_TYPES if e != 'postgres')


def test_catalog_preserves_postgres():
    assert len(SQL_TYPES) == 12
    assert executor_for('postgres') is assistant_query
    with pytest.raises(QueryRejected):
        executor_for('file')


@pytest.mark.parametrize('engine', ENGINES)
def test_engine_policy(engine):
    schema = 'main' if engine in {'sqlite', 'duckdb'} else 'analytics'
    table = schema + '.sales'
    executor = executor_for(engine)
    query = executor.validate_query('SELECT count(*),sum(id) FROM ' + table, [table])
    assert executor.validate_query(query, [table]) == query
    assert executor.validate_query('WITH x AS (SELECT * FROM ' + table + ') SELECT * FROM x', [table])


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('query', [
    'DELETE FROM main.sales', 'SELECT 1; SELECT 2',
    'SELECT * FROM main.other', 'SELECT * FROM information_schema.columns',
    "SELECT * FROM read_csv('/etc/passwd')", "SELECT load_extension('/tmp/test')",
    'SELECT * FROM main.sales FOR UPDATE', 'SELECT * INTO main.created FROM main.sales',
    "COPY main.sales TO '/tmp/out'", "ATTACH '/tmp/other' AS other", 'PRAGMA database_list',
    'SELECT evil(id) FROM main.sales', 'SELECT main.evil(id) FROM main.sales',
    'WITH x AS (DELETE FROM main.sales RETURNING *) SELECT * FROM x',
    'WITH RECURSIVE x AS (SELECT 1) SELECT * FROM x',
])
def test_hostile_sql(engine, query):
    with pytest.raises(QueryRejected):
        executor_for(engine).validate_query(query, ['main.sales'])


@pytest.mark.parametrize('engine, relation', [('bigquery','project.dataset.sales'),
    ('trino','catalog.analytics.sales'), ('snowflake','DB.ANALYTICS.SALES'),
    ('databricks','catalog.analytics.sales'), ('sqlserver','db.analytics.sales')])
def test_catalog_qualification(engine, relation):
    assert executor_for(engine).validate_query('SELECT * FROM '+relation, [relation])
    with pytest.raises(QueryRejected):
        executor_for(engine).validate_query('SELECT * FROM '+relation, ['other.sales'])


@pytest.fixture
def sqlite_source(tmp_path):
    path = tmp_path / 'data.db'
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE sales(id INTEGER, value TEXT); CREATE TABLE private(secret TEXT); CREATE VIEW exposed AS SELECT * FROM private; INSERT INTO sales VALUES (1,'hello'),(2,'world'),(3,'end');")
    conn.commit()
    conn.close()
    return {'path': str(path)}


@pytest.mark.heavy
def test_sqlite_query_describe_and_byte_bounds(sqlite_source):
    executor = executor_for('sqlite')
    started = []
    result = executor.execute_query(sqlite_source, 'SELECT id,value,id FROM main.sales', ['main.sales'], max_rows=2, on_started=started.append)
    assert result['columns'] == ['id', 'value', 'id:1']  # SQLite subquery aliases duplicate names.
    assert result['rows'] == [[1, 'hello', 1], [2, 'world', 2]]
    assert result['truncated'] and started == [None]
    assert len(json.dumps(result).encode()) <= 65536
    metadata = executor.describe_source(sqlite_source, ['main.sales'])
    assert [r[2] for r in metadata['rows']] == ['id', 'value']
    assert set(r[1] for r in executor.describe_source(sqlite_source, ['*'])['rows']) == {'sales', 'private'}


@pytest.mark.heavy
def test_sqlite_cte_aggregates_preserve_base_table_authorization(sqlite_source):
    executor = executor_for('sqlite')
    query = '''WITH regional AS (
        SELECT value AS region, SUM(id) AS total FROM main.sales GROUP BY value
    ), overall AS (SELECT SUM(id) AS total FROM main.sales), results AS (
        SELECT region, total FROM regional
        UNION ALL SELECT 'Overall', total FROM overall
    ) SELECT region, total FROM results ORDER BY region'''
    result = executor.execute_query(sqlite_source, query, ['main.sales'])
    assert result['rows'] == [['Overall', 6], ['end', 3], ['hello', 1], ['world', 2]]
    for query in (
        'WITH exposed AS (SELECT * FROM main.sales) SELECT * FROM main.exposed',
        'WITH exposed AS (SELECT secret FROM main.private) SELECT * FROM exposed',
    ):
        with pytest.raises(QueryRejected):
            executor.execute_query(sqlite_source, query, ['main.sales'])


@pytest.mark.heavy
def test_sqlite_denies_views_path_options_and_large_values(sqlite_source, tmp_path):
    executor = executor_for('sqlite')
    with pytest.raises(QueryRejected):
        executor.execute_query(sqlite_source, 'SELECT * FROM main.exposed', ['main.exposed'])
    with pytest.raises(QueryRejected):
        executor.execute_query({'path':str(tmp_path/'absent')}, 'SELECT 1', ['main.sales'])
    with pytest.raises(QueryRejected):
        executor.execute_query(dict(sqlite_source, uri=True), 'SELECT 1', ['main.sales'])
    conn = sqlite3.connect(sqlite_source['path'])
    conn.execute('UPDATE sales SET value=?', ('secret'*10000,))
    conn.commit()
    conn.close()
    with pytest.raises(QueryExecutionError) as exc:
        executor.execute_query(sqlite_source, 'SELECT value FROM main.sales', ['main.sales'], max_bytes=1024)
    assert exc.value.confirmed and 'secret' not in str(exc.value)


@pytest.mark.heavy
def test_authority_cancellation_happens_before_sql(sqlite_source):
    state = []
    with pytest.raises(QueryExecutionError) as exc:
        executor_for('sqlite').execute_query(sqlite_source, 'SELECT * FROM main.sales', ['main.sales'],
            on_started=lambda identity: state.append(identity), cancelled=lambda: bool(state))
    assert state == [None] and exc.value.confirmed and exc.value.cancelled


@pytest.mark.heavy
def test_embedded_wall_deadline_kills_and_reaps(sqlite_source, monkeypatch):
    import os

    from trellum.data import _assistant_sql_process as process

    # Three rows can finish this join before the deadline on a fast runner.
    with sqlite3.connect(sqlite_source['path']) as connection:
        connection.executemany('INSERT INTO sales(id) VALUES (?)', [(i,) for i in range(4, 101)])
    spawned = []
    real_popen = process.subprocess.Popen
    def popen(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        spawned.append(child)
        return child
    monkeypatch.setattr(process.subprocess, 'Popen', popen)
    started = time.monotonic()
    sql = 'SELECT sum(a.id*b.id*c.id*d.id*e.id*f.id*g.id*h.id*i.id*j.id*k.id*l.id) FROM ' + ','.join('main.sales '+a for a in 'abcdefghijkl')
    with pytest.raises(QueryExecutionError) as exc:
        executor_for('sqlite').execute_query(sqlite_source, sql, ['main.sales'], timeout_seconds=0.2)
    assert exc.value.confirmed
    assert time.monotonic() - started < 3
    assert len(spawned) == 1 and spawned[0].returncode is not None
    with pytest.raises(ChildProcessError):
        os.waitpid(spawned[0].pid, os.WNOHANG)


@pytest.mark.heavy
def test_duckdb_real_read_and_macro_guards(tmp_path):
    duckdb = pytest.importorskip('duckdb')
    path = tmp_path/'sample.duckdb'
    conn = duckdb.connect(str(path))
    conn.execute('CREATE TABLE sales(id INT)')
    conn.execute('INSERT INTO sales VALUES (2),(3)')
    conn.close()
    executor = executor_for('duckdb')
    info = {'path':str(path)}
    assert executor.execute_query(info,'SELECT sum(id) FROM main.sales',['main.sales'])['rows'] == [[5]]
    assert executor.describe_source(info,['*'])['rows'][0][2] == 'id'
    conn = duckdb.connect(str(path))
    conn.execute('CREATE MACRO lower(x) AS x')
    conn.close()
    with pytest.raises(QueryRejected, match='macros'):
        executor.execute_query(info, 'SELECT lower(id) FROM main.sales',['main.sales'])


def test_configuration_bound_before_serialization(monkeypatch):
    from trellum.data import _assistant_sql_process as process
    monkeypatch.setattr(process.json, 'dumps', lambda *a, **k: pytest.fail('must bound before serialization'))
    with pytest.raises(QueryRejected):
        process.dispatch('sqlite', {'path': 'x' * 100000}, 'SELECT 1', ['main.sales'])


@pytest.mark.heavy
@pytest.mark.parametrize('behavior', ['hang', 'oversize', 'nohandshake', 'badjson'])
def test_hostile_child_is_bounded_and_reaped(tmp_path, monkeypatch, behavior):
    from trellum.data import _assistant_sql_process as process
    script = tmp_path / '_assistant_sql_child.py'
    prelude = "import os,sys,time,json\nrequest=json.loads(sys.stdin.readline())\n"
    code = {
        'hang': "print('{\"ready\":true}',flush=True)\nsys.stdin.readline()\ntime.sleep(30)",
        'oversize': "print('x'*20000,flush=True)\ntime.sleep(30)",
        'badjson': "print('not json',flush=True)\ntime.sleep(30)",
        'nohandshake': "print(json.dumps({'result':dict(columns=[],rows=[],query='x',executed_at='x',truncated=False,elapsed_ms=1)}),flush=True)",
    }[behavior]
    script.write_text(prelude + code)
    monkeypatch.setattr(process, '__file__', str(tmp_path / 'parent.py'))
    spawned = []
    real_popen = process.subprocess.Popen

    def popen(*args, **kwargs):
        assert 'supersecret' not in repr(args) + repr(kwargs['env'])
        child = real_popen(*args, **kwargs)
        spawned.append(child)
        return child

    monkeypatch.setattr(process.subprocess, 'Popen', popen)
    start = time.monotonic()
    with pytest.raises(QueryExecutionError) as exc:
        process.dispatch('mysql', {'password':'supersecret'}, 'SELECT 1', ['main.sales'], timeout_seconds=0.1, max_bytes=1024)
    assert not exc.value.confirmed
    assert time.monotonic() - start < 3
    assert spawned[0].poll() is not None


@pytest.mark.heavy
def test_wildcard_query_is_independent_of_unrelated_table_count(sqlite_source):
    conn = sqlite3.connect(sqlite_source['path'])
    for index in range(110):
        conn.execute(f'CREATE TABLE extra{index:03d}(id INTEGER)')
    conn.commit()
    conn.close()
    executor = executor_for('sqlite')
    result = executor.execute_query(sqlite_source,'SELECT sum(id) FROM main.sales',['*'])
    assert result['rows'] == [[6]]
    metadata = executor.describe_source(sqlite_source,['*'])
    assert metadata['truncated']
    assert len({r[1] for r in metadata['rows']}) == 100


@pytest.mark.heavy
def test_duckdb_wildcard_query_is_independent_of_unrelated_table_count(tmp_path):
    duckdb = pytest.importorskip('duckdb')
    path = tmp_path/'many.duckdb'
    conn = duckdb.connect(str(path))
    conn.execute('CREATE TABLE sales(id INT)')
    conn.execute('INSERT INTO sales VALUES (6)')
    for index in range(105):
        conn.execute(f'CREATE TABLE extra{index:03d}(id INT)')
    conn.close()
    executor = executor_for('duckdb')
    assert executor.execute_query({'path':str(path)},'SELECT sum(id) FROM main.sales',['*'])['rows'] == [[6]]
    assert executor.describe_source({'path':str(path)},['*'])['truncated']


@pytest.mark.heavy
def test_remote_cancel_requires_terminal_ack(tmp_path, monkeypatch):
    from trellum.data import _assistant_sql_process as process
    script = tmp_path / '_assistant_sql_child.py'
    script.write_text('''import json,sys
json.loads(sys.stdin.readline())
print('{"ready":true}',flush=True)
assert json.loads(sys.stdin.readline()) == {"go":True}
assert json.loads(sys.stdin.readline()) == {"cancel":True}
print('{"error":"execution","message":"Terminal cancellation.","confirmed":true,"cancelled":true}',flush=True)
''')
    monkeypatch.setattr(process, '__file__', str(tmp_path/'parent.py'))
    with pytest.raises(QueryExecutionError) as exc:
        process.dispatch('mysql',{},'SELECT 1',['main.sales'],timeout_seconds=0.1)
    assert exc.value.confirmed and exc.value.cancelled
