"""Real-driver coverage for embedded startup under the child resource limits."""
import sys

import pytest

from trellum.data.assistant_sql import executor_for


@pytest.mark.heavy
@pytest.mark.skipif(sys.platform != 'linux', reason='Linux process resource accounting')
def test_duckdb_child_stays_within_process_bounds(tmp_path, monkeypatch):
    import resource

    duckdb = pytest.importorskip('duckdb')
    from trellum.data import _assistant_sql_process as process

    path = tmp_path / 'bounded.duckdb'
    conn = duckdb.connect(str(path))
    conn.execute('CREATE TABLE sales(id INTEGER)')
    conn.execute('INSERT INTO sales VALUES (2),(3)')
    conn.close()
    children = []
    real_popen = process.subprocess.Popen

    def popen(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(process.subprocess, 'Popen', popen)
    observed = []

    def started(_):
        child = children[-1]
        assert resource.prlimit(child.pid, resource.RLIMIT_AS) == (2 * 1024**3,) * 2
        assert resource.prlimit(child.pid, resource.RLIMIT_CPU) == (12, 12)
        assert resource.prlimit(child.pid, resource.RLIMIT_FSIZE) == (0, 0)
        assert resource.prlimit(child.pid, resource.RLIMIT_CORE) == (0, 0)
        with open(f'/proc/{child.pid}/status') as status:
            stats = {line.split(':')[0]: int(line.split()[1]) for line in status
                     if line.startswith(('VmPeak:', 'VmHWM:', 'Threads:'))}
        # DuckDB 2 has one query worker and one asynchronous I/O worker.
        if int(duckdb.__version__.split('.')[0]) >= 2:
            assert stats['Threads'] <= 2
        assert stats['VmPeak'] * 1024 < 2 * 1024**3
        assert stats['VmHWM'] * 1024 < 2 * 1024**3
        observed.append(stats)

    result = executor_for('duckdb').execute_query(
        {'path': str(path)}, 'SELECT sum(id) FROM main.sales', ['main.sales'],
        on_started=started,
    )
    assert result['rows'] == [[5]]
    assert len(observed) == 1
    assert children[0].poll() == 0
    print(f'DuckDB {duckdb.__version__}: {observed[0]}')


@pytest.mark.heavy
def test_duckdb_runtime_cannot_read_other_files_or_load_extensions(tmp_path):
    duckdb = pytest.importorskip('duckdb')
    from trellum.data._assistant_sql_embedded import _duckdb

    path = tmp_path / 'restricted.duckdb'
    duckdb.connect(str(path)).close()
    private = tmp_path / 'private.csv'
    private.write_text('secret\nhidden\n')
    conn, _, _ = _duckdb({'relations': ['*'], 'query': None}, path)
    try:
        for sql in [f"SELECT * FROM read_csv('{private}')", 'INSTALL httpfs',
                    'LOAD httpfs', "SET enable_external_access=true",
                    "COPY (SELECT 1) TO 'forbidden.csv'"]:
            with pytest.raises(duckdb.Error):
                conn.execute(sql)
    finally:
        conn.close()
