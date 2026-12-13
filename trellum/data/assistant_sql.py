"""Engine-specific governed analytical SQL, without portal dependencies.

Embedded database paths must already be confined by the caller. Engine adapters
run in an owned process; terminating a remote client never proves job completion.
"""
from __future__ import annotations

from dataclasses import dataclass

from trellum.data import assistant_query as pg
from trellum.data._assistant_sql_policy import validate
from trellum.data._assistant_sql_process import dispatch
from trellum.data._assistant_sql_process import validate_catalog_search as validate_catalog_search

QueryRejected = pg.QueryRejected
QueryExecutionError = pg.QueryExecutionError
SQL_TYPES = ('postgres', 'mysql', 'vertica', 'clickhouse', 'sqlserver', 'redshift',
             'trino', 'databricks', 'snowflake', 'bigquery', 'sqlite', 'duckdb')


@dataclass(frozen=True)
class Executor:
    source_type: str

    def validate_query(self, sql, relations):
        return validate(self.source_type, sql, relations)

    def execute_query(self, conn_info, sql, relations, **kwargs):
        query = self.validate_query(sql, relations)
        return dispatch(self.source_type, conn_info, query, relations, **kwargs)

    def describe_source(self, conn_info, relations, **kwargs):
        validate(self.source_type, 'SELECT 1', relations)
        return dispatch(self.source_type, conn_info, None, relations, **kwargs)


def executor_for(source_type):
    if source_type == 'postgres':
        return pg
    if source_type not in SQL_TYPES:
        raise QueryRejected('This source is not a supported SQL engine.')
    return Executor(source_type)
