"""Portal admission, worker authority and delivery for connector-specific SQL."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from apps.assistant import source_queries as service
from apps.assistant.models import SourceQuery
from apps.assistant.source_access import supported_sources_queryset
from apps.assistant.source_models import SQL_SOURCE_TYPES, validate_source_eligible
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import admit, public

pytestmark = pytest.mark.django_db


def configure(ctx, engine):
    source = ctx[3].datasource
    source.type = engine
    source.config = {"host": "synthetic.invalid", "database": "commerce", "path": "warehouse.db",
                     "schema": "analytics", "project": "synthetic-project"}
    source.credentials = {"user": "reader", "password": "test-only", "credentials_json": "{}"}
    source.save()
    return source


@pytest.mark.parametrize("engine", SQL_SOURCE_TYPES)
def test_sql_connector_uses_its_executor_and_fresh_worker_authority(source_context, engine, monkeypatch):
    source = configure(source_context, engine)
    observed = []

    def execute(info, query, relations, **kwargs):
        assert relations == ["*"]
        if engine in ("sqlite", "duckdb"):
            assert set(info) == {"path"}
        else:
            assert info["password"] == "test-only"
        kwargs["on_started"](None)
        observed.append(info)
        return {"columns": ["total"], "rows": [[42]], "truncated": False, "elapsed_ms": 1,
                "query": query, "executed_at": "2026-12-07T10:00:00+00:00"}

    executor = SimpleNamespace(validate_query=Mock(side_effect=lambda sql, _: sql.strip()),
                               execute_query=Mock(side_effect=execute))
    selected = []
    monkeypatch.setattr(service, "sql_executor", lambda kind: selected.append(kind) or executor)
    job, _ = admit(source_context)
    assert service.process_next(worker_id="connector-test")
    assert public(job, source_context)["result"]["rows"] == [[42]]
    assert selected == [engine, engine] and observed
    job.refresh_from_db()
    assert job.backend_pid is None
    assert source.pk in supported_sources_queryset(source_context[0]).values_list("pk", flat=True)
    source_context[3].users.clear()
    with pytest.raises(PermissionDenied):
        public(job, source_context)


@pytest.mark.parametrize("failure", ["revoked", "unknown_remote_stop"])
def test_connector_handshake_and_uncertain_stop_cannot_deliver_data(source_context, monkeypatch, failure):
    configure(source_context, "vertica")
    from trellum.data.assistant_query import QueryExecutionError

    def execute(*args, **kwargs):
        if failure == "revoked":
            source_context[3].users.clear()
            kwargs["on_started"](None)
            pytest.fail("revoked read passed the authority handshake")
        raise QueryExecutionError("Remote completion is unconfirmed.", confirmed=False)

    monkeypatch.setattr(service, "sql_executor", lambda _: SimpleNamespace(
        validate_query=lambda sql, _: sql, execute_query=execute))
    job, _ = admit(source_context)
    assert service.process_next(worker_id="connector-test")
    job.refresh_from_db()
    assert job.state == (SourceQuery.FAILED if failure == "revoked" else SourceQuery.UNCONFIRMED)
    assert not job.result


@pytest.mark.heavy
def test_real_sqlite_source_worker_reads_only_the_confined_database(source_context):
    import sqlite3

    from apps.datasources.materialize import storage_root

    source = configure(source_context, "sqlite")
    source.config = {"path": "warehouse.db"}
    source.save()
    path = storage_root(source) / "warehouse.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE sales (country TEXT, revenue INTEGER)")
        database.executemany("INSERT INTO sales VALUES (?, ?)", [("NL", 25), ("DE", 17)])
    job, _ = admit(source_context, sql="SELECT country, revenue FROM main.sales ORDER BY country")
    assert service.process_next(worker_id="sqlite-test")
    payload = public(job, source_context)
    assert payload["state"] == SourceQuery.SUCCEEDED, payload
    assert payload["result"]["rows"] == [["DE", 17], ["NL", 25]]
    source.config = {"path": "../outside.db"}
    source.save()
    with pytest.raises(PermissionDenied):
        public(job, source_context)


@pytest.mark.parametrize("missing", ["schema", "credentials_json"])
def test_bigquery_requires_explicit_dataset_and_credentials(source_context, missing):
    source = configure(source_context, "bigquery")
    if missing == "schema":
        source.config.pop(missing)
    else:
        source.credentials.pop(missing)
    with pytest.raises(ValidationError):
        validate_source_eligible(source, studio=source_context[0])
