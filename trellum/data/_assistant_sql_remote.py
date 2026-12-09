"""Explicit remote Chat clients. Only the supervised child may call this module.

A client-side timeout or a successful cancel request is not proof of remote
termination. Unknown failures deliberately retain the uncertainty reservation.
"""
from __future__ import annotations

import importlib
import json
import math
import re
import threading
import time

from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from trellum.data._assistant_sql_connections import _connect, _text
from trellum.data._assistant_sql_policy import (
    DIALECTS,
    parse,
    relation_grants,
    relation_key,
    validate,
)
from trellum.data._tls import ca_cert_temp_file, classify_pre_exec_error
from trellum.data.assistant_query import QueryExecutionError, QueryRejected

_SAFE_TYPES = frozenset('''boolean|bool|tinyint|smallint|mediumint|int|integer|bigint|
int8|int16|int32|int64|int128|int256|uint8|uint16|uint32|uint64|uint128|uint256|
real|float|float32|float64|double|double precision|decimal|numeric|number|
char|varchar|character varying|text|string|fixedstring|date|date32|datetime|datetime64|
time|timestamp|timestamp_ntz|timestamp_ltz|timestamp_tz|timestamp with time zone|
timestamp without time zone|uuid|uniqueidentifier|bit|money|smallmoney'''.replace('\n', '').split('|'))
_SQLSERVER_TYPES = frozenset('nvarchar nchar ntext datetime2 datetimeoffset smalldatetime'.split())


def _ident(value):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9$-]{0,255}', value):
        raise QueryRejected('Source identifier is unsupported.')
    return value


def _literal(value):
    # Metadata values are constrained separately; no user SQL is interpolated here.
    return "'" + _ident(value).replace("'", "''") + "'"


def _quote(engine, value):
    _ident(value)
    if engine in {'mysql', 'clickhouse', 'databricks', 'bigquery'}:
        return '`' + value + '`'
    if engine == 'sqlserver':
        return '[' + value + ']'
    return '"' + value + '"'


def _rows(cursor, sql, maximum=2000):
    cursor.execute(sql)
    result = []
    for _ in range(maximum + 1):
        row = cursor.fetchone()
        if row is None:
            return result
        result.append(tuple(row))
    raise QueryRejected('Source metadata exceeds supported bounds.')


def _one(cursor, sql):
    rows = _rows(cursor, sql, 1)
    if len(rows) != 1:
        raise QueryRejected('Source identity could not be verified.')
    return rows[0]


def _read_grants(rows):
    # Reject role grants, grant options, PROXY, routines and all write/admin grants.
    if not rows:
        raise QueryRejected('A dedicated read-only source identity is required.')
    for row in rows:
        grant = row[0]
        if type(grant) is not str or len(grant) > 65536:
            raise QueryRejected('Source grants are unsupported.')
        match = re.fullmatch(r'GRANT (SELECT|USAGE)(?:, (?:SELECT|USAGE))* ON .+ TO .+', grant)
        if not match or 'WITH GRANT OPTION' in grant or ' ON FUNCTION ' in grant or ' ON PROCEDURE ' in grant:
            raise QueryRejected('A dedicated read-only source identity is required.')




def _boundary(engine, conn, cursor, info, timeout, allowed):
    if engine == 'mysql':
        _read_grants(_rows(cursor, 'SHOW GRANTS', 100))
        cursor.execute('SET ROLE NONE')
        cursor.execute(f'SET SESSION MAX_EXECUTION_TIME={timeout * 1000}')
        cursor.execute('START TRANSACTION READ ONLY')
    elif engine == 'clickhouse':
        _read_grants(_rows(cursor, 'SHOW GRANTS', 100))
    elif engine == 'redshift':
        cursor.execute('BEGIN READ ONLY')
        cursor.execute(f'SET statement_timeout TO {timeout * 1000}')
        # Redshift's documented user and privilege views, not PG role semantics.
        if any(_one(cursor, 'SELECT usesuper,usecreatedb,usecatupd FROM pg_user WHERE usename=current_user')):
            raise QueryRejected('A dedicated read-only source identity is required.')
        if _rows(cursor, "SELECT role_name FROM svv_user_grants WHERE user_name=current_user LIMIT 1", 1):
            raise QueryRejected('Redshift role inheritance requires a dedicated direct-grant identity.')
        if _rows(cursor, "SELECT privilege_type FROM svv_system_privileges WHERE identity_name=current_user LIMIT 1", 1):
            raise QueryRejected('A dedicated read-only source identity is required.')
        for parts in allowed:
            name = '.'.join(_quote(engine, p) for p in parts)
            if any(_one(cursor, 'SELECT ' + ','.join(
                    "has_table_privilege(current_user," + "'" + name + "'" + ", '" + p + "')"
                    for p in ('INSERT', 'UPDATE', 'DELETE', 'DROP', 'REFERENCES')))):
                raise QueryRejected('A dedicated read-only source identity is required.')
    elif engine == 'sqlserver':
        admin = _one(cursor, "SELECT IS_SRVROLEMEMBER('sysadmin'),IS_MEMBER('db_owner')")
        if any(v is None or v != 0 for v in admin):
            raise QueryRejected('A dedicated read-only source identity is required.')
        for target, cls in [('NULL', 'SERVER'), ('NULL', 'DATABASE')] + [
                ("'" + '.'.join(_quote(engine, p) for p in parts[-2:]) + "'", 'OBJECT') for parts in allowed]:
            perms = _rows(cursor, f"SELECT permission_name FROM sys.fn_my_permissions({target},'{cls}')", 200)
            permitted = {'CONNECT', 'CONNECT SQL', 'SELECT', 'VIEW DEFINITION', 'VIEW ANY DATABASE',
                         'VIEW ANY COLUMN ENCRYPTION KEY DEFINITION', 'VIEW ANY COLUMN MASTER KEY DEFINITION'}
            if not perms or any(r[0] not in permitted for r in perms):
                raise QueryRejected('A dedicated read-only source identity is required.')
        cursor.execute(f'SET LOCK_TIMEOUT {timeout * 1000}')
        # This is an extra cost bound, NOT a runtime deadline. Native timeout
        # sends attention; without a terminal response cancellation is unknown.
        cursor.execute(f'SET QUERY_GOVERNOR_COST_LIMIT {timeout}')
    elif engine == 'snowflake':
        cursor.execute('USE SECONDARY ROLES NONE')
        role = _one(cursor, 'SELECT CURRENT_ROLE()')[0]
        _ident(role)
        for principal in (role, 'PUBLIC'):
            rows = _rows(cursor, 'SHOW GRANTS TO ROLE ' + _quote(engine, principal), 500)
            for row in rows:
                # SHOW GRANTS: created_on, privilege, granted_on, name,
                # granted_to, grantee_name, grant_option, granted_by.
                # SHOW GRANTS documents these irrevocable system grants to
                # PUBLIC with an empty grantor; custom/inherited roles still fail.
                system_role = (len(row) >= 8 and principal == 'PUBLIC'
                    and row[1:3] == ('USAGE', 'DATABASE_ROLE')
                    and isinstance(row[3], str)
                    and row[3].removeprefix('SNOWFLAKE.') in {'ALERT_VIEWER', 'CLASSIFICATION_VIEWER', 'CORE_VIEWER',
                        'DATA_PRIVACY_VIEWER', 'ML_USER', 'MONITORING_VIEWER',
                        'NOTIFICATION_VIEWER', 'SNOWFLAKE_TEMPLATE_SNOWGIT_VIEWER',
                        'SPCS_REGISTRY_VIEWER'}
                    and row[4:6] == ('ROLE', 'PUBLIC') and row[7] == '')
                if (len(row) < 7 or row[6] not in (False, 'false', 'FALSE')
                        or (not system_role and (row[1], row[2]) not in {('SELECT', 'TABLE'), ('SELECT', 'VIEW'),
                            ('USAGE', 'DATABASE'), ('USAGE', 'SCHEMA'), ('USAGE', 'WAREHOUSE')})):
                    raise QueryRejected('A dedicated read-only Snowflake role without inherited roles is required.')
    elif engine == 'trino':
        _trino_begin(cursor)
        for parts in allowed:
            for row in _rows(cursor, 'SHOW GRANTS ON TABLE ' + '.'.join(_quote(engine, p) for p in parts), 500):
                # grantor, grantor_type, grantee, grantee_type, catalog,
                # schema, table, privilege, grantable, with_hierarchy.
                if len(row) < 9 or row[7] != 'SELECT' or row[8] not in (False, 'NO'):
                    raise QueryRejected('A dedicated read-only source identity is required.')
    elif engine == 'databricks':
        if _one(cursor, "SELECT is_member('admins')")[0] is not False:
            raise QueryRejected('A non-administrator Databricks principal is required.')
        if _one(cursor, 'SELECT metastore_owner=current_user() OR '
                'is_account_group_member(metastore_owner) FROM system.information_schema.metastores LIMIT 2')[0] is not False:
            raise QueryRejected('A non-owner Databricks metastore principal is required.')
        user = _one(cursor, 'SELECT current_user()')[0]
        # Catalog/schema privilege visibility is a security requirement; no
        # fallback when the principal cannot inspect effective source grants.
        for catalog, schema in {(p[-3] if len(p) == 3 else _text(info, 'catalog'), p[-2]) for p in allowed}:
            base = _quote(engine, catalog) + '.information_schema.'
            conditions = ('grantee=' + "'" + str(user).replace("'", "''") + "' OR is_account_group_member(grantee)")
            for view in ('catalog_privileges', 'schema_privileges', 'table_privileges'):
                sql = f'SELECT privilege_type FROM {base}{view} WHERE ({conditions})'
                if view != 'catalog_privileges':
                    sql += ' AND ' + ('schema_name' if view == 'schema_privileges' else 'table_schema') + '=' + _literal(schema)
                sql += ' LIMIT 501'
                rows = _rows(cursor, sql, 500)
                if any(r[0] not in {'SELECT', 'USE CATALOG', 'USE SCHEMA', 'USE_CATALOG', 'USE_SCHEMA', 'BROWSE'} for r in rows):
                    raise QueryRejected('A dedicated read-only Databricks principal is required.')
            for view, owner_col, schema_col in [('catalogs', 'catalog_owner', None), ('schemata', 'schema_owner', 'schema_name'),
                                               ('tables', 'table_owner', 'table_schema')]:
                sql = f'SELECT {owner_col} FROM {base}{view} WHERE ({owner_col}=current_user() OR is_account_group_member({owner_col}))'
                if schema_col:
                    sql += ' AND ' + schema_col + '=' + _literal(schema)
                if _rows(cursor, sql + ' LIMIT 1', 1):
                    raise QueryRejected('Source owners cannot be used for Databricks Chat.')


def _metadata(engine, cursor, info, allowed, *, describing=False):
    result = []
    for parts in sorted({p[-2:] for p in allowed}):
        schema, table = parts[-2:]
        prefix = ''
        if engine in {'trino', 'snowflake', 'databricks', 'sqlserver'}:
            catalog = _text(info, 'catalog' if engine in {'trino', 'databricks'} else 'database')
            configured = _text(info, 'catalog' if engine in {'trino', 'databricks'} else 'database')
            if catalog != configured:
                raise QueryRejected('Cross-catalog source relations are unsupported.')
            prefix = _quote(engine, catalog) + '.'
        if engine == 'mysql' and schema != info['database']:
            raise QueryRejected('Cross-database source relations are unsupported.')
        if engine == 'clickhouse':
            if schema != info['database']:
                raise QueryRejected('Cross-database source relations are unsupported.')
            sql = ('SELECT database,table,name,type,position FROM system.columns WHERE database='
                   + _literal(schema) + ' AND table=' + _literal(table) + ' ORDER BY position LIMIT 2001')
        else:
            sql = ('SELECT table_schema,table_name,column_name,data_type,ordinal_position FROM '
                   + prefix + 'information_schema.columns WHERE table_schema=' + _literal(schema)
                   + ' AND table_name=' + _literal(table) + ' ORDER BY ordinal_position')
            sql = sql.replace('SELECT ', 'SELECT TOP (2001) ', 1) if engine == 'sqlserver' else sql + ' LIMIT 2001'
        rows = _rows(cursor, sql, 2001)
        if not rows:
            raise QueryRejected('Granted source relations are unavailable.')
        for row in rows:
            kind = str(row[3]).lower()
            if engine == 'clickhouse':
                kind = re.sub(r'^(?:nullable|lowcardinality)\((.*)\)$', r'\1', kind)
            base = re.sub(r'\(\d+(?:,\s*\d+)?\)(?= (?:with|without) time zone$)|\([^)]*\)$', '', kind).strip()
            if base not in _SAFE_TYPES and not (engine == 'sqlserver' and base in _SQLSERVER_TYPES):
                raise QueryRejected('Source column type is unsupported.')
            result.append(list(row))
            if len(result) > 2000:
                if describing:
                    return result
                raise QueryRejected('Source metadata exceeds supported bounds.')
    return result


def _bounded_query(engine, query, maximum):
    """Cap the outer result without moving ORDER BY or enlarging a user limit."""
    tree = parse(engine, query)
    limit = tree.args.get('limit')
    if limit is not None:
        count = limit.expression if isinstance(limit, exp.Limit) else limit.args.get('count')
        options = limit.args.get('limit_options')
        if (not isinstance(count, exp.Literal) or not count.is_int
                or int(count.this) < 0 or (options and
                    (options.args.get('percent') or options.args.get('with_ties')))):
            raise QueryRejected('Query row limit is unsupported.')
        maximum = min(maximum, int(count.this))
    tree = tree.limit(maximum)
    return tree.sql(dialect=DIALECTS[engine], identify=True, comments=False)


def _consume_terminal(cursor, maximum):
    # Evidence may stop at a byte boundary. Drain only the SQL-bounded tail;
    # a failed read or an extra row cannot prove remote completion.
    for _ in range(maximum + 1):
        if cursor.fetchone() is None:
            return True
    raise QueryExecutionError('Query result exceeded its SQL bound; completion is unconfirmed.')


def _evidence(cursor, query, request, started):
    from trellum.data._assistant_sql_embedded import evidence
    return evidence(cursor, query, request, started)


def run(request: dict, ready: callable) -> dict:
    _validate_request(request)
    engine = request.get('engine')
    if engine == 'vertica':
        from trellum.data._assistant_sql_vertica import run as vertica_run
        return vertica_run(request, ready)
    if engine == 'bigquery':
        return _bigquery(request, ready)
    started = time.monotonic()
    timeout = max(1, math.ceil(request['timeout_seconds']))
    info = dict(request['conn_info'])
    if engine in {'redshift', 'sqlserver', 'snowflake'}:
        info.setdefault('schema', {'redshift': 'public', 'sqlserver': 'dbo', 'snowflake': 'PUBLIC'}[engine])
    if engine == 'snowflake':
        for key in ('database', 'schema'):
            info[key] = _text(info, key).upper()
    allowed = relation_grants(engine, request['relations'])
    for parts in allowed or ():
        for part in parts:
            _ident(part)
    query = request.get('query')
    if query is not None:
        query = validate(engine, query, request['relations'])
    conn = cursor = None
    stop = threading.Event()
    cancelled = threading.Event()
    terminal = False
    submitted = False
    ready_reached = False
    listing_truncated = False
    try:
        try:
            ca_ctx = ca_cert_temp_file(info.get('tls_ca_cert') or '')
        except ValueError as exc:
            raise QueryRejected(str(exc)) from None
        with ca_ctx as ca_path:
            conn, cursor = _connect(engine, info, timeout, request, ca_path=ca_path)
            def watch():
                while not stop.wait(0.05):
                    callback = request.get('_cancelled')
                    if time.monotonic() - started >= request['timeout_seconds'] or (callback and callback()):
                        cancelled.set()
                        try:
                            _cancel(engine, conn, cursor, info, timeout, request)
                        except Exception:
                            pass
                        return
            threading.Thread(target=watch, daemon=True).start()
            if allowed is None:
                if query is not None:
                    allowed = _referenced(engine, query)
                else:
                    discovered = _discover(engine, cursor, info)
                    listing_truncated = len(discovered) > 100
                    allowed = set(sorted(discovered)[:100])
            _scope(engine, info, allowed)
            _boundary(engine, conn, cursor, info, timeout, allowed)
            metadata = _metadata(engine, cursor, info, allowed, describing=query is None)
            listing_truncated |= len(metadata) > 2000
            metadata = metadata[:2000]
            ready()
            ready_reached = True
            if cancelled.is_set():
                raise QueryExecutionError('Query cancellation is unconfirmed.')
            if query is None:
                class Metadata:
                    description = [(c,) for c in ('table_schema', 'table_name', 'column_name', 'data_type', 'ordinal_position')]
                    iterator = iter(metadata)
                    def fetchone(self):
                        return next(self.iterator, None)
                result = _evidence(Metadata(), 'Granted source metadata', request, started)
                result['truncated'] |= listing_truncated
                return result
            bounded = _bounded_query(engine, query, request['max_rows'] + 1)
            submitted = True
            if engine == 'snowflake':
                cursor.execute_async(bounded)
                query_id = cursor.sfqid
                while conn.is_still_running(conn.get_query_status_throw_if_error(query_id)):
                    if cancelled.is_set():
                        # Wait for the terminal status; abort acknowledgement alone
                        # cannot release the uncertainty reservation.
                        cursor.abort_query(query_id)
                    time.sleep(0.05)
                cursor.get_results_from_sfqid(query_id)
            else:
                cursor.execute(bounded)
            result = _evidence(cursor, query, request, started)
            terminal = _consume_terminal(cursor, request['max_rows'] + 1)
            if cancelled.is_set():
                raise QueryExecutionError('Query cancelled.', confirmed=terminal, cancelled=True)
            return result
    except QueryRejected:
        if submitted:
            raise QueryExecutionError('Remote query evidence is unsupported; completion is unconfirmed.') from None
        raise
    except QueryExecutionError:
        raise
    except ImportError:
        raise QueryRejected('The remote Chat client dependency is not installed.') from None
    except ValueError as exc:
        if not ready_reached and 'TLS CA certificate' in str(exc):
            raise QueryRejected(str(exc)) from None
        if not ready_reached:
            raise QueryExecutionError(classify_pre_exec_error(exc, engine), confirmed=True) from None
        confirmed = terminal or (getattr(exc, 'sqlstate', None) == '57014' and engine in {'redshift', 'snowflake'})
        raise QueryExecutionError('Remote SQL execution failed; completion may be unconfirmed.', confirmed=confirmed,
                                  cancelled=cancelled.is_set()) from None
    except Exception as exc:
        if not ready_reached:
            raise QueryExecutionError(classify_pre_exec_error(exc, engine), confirmed=True) from None
        confirmed = terminal or (getattr(exc, 'sqlstate', None) == '57014' and engine in {'redshift', 'snowflake'})
        raise QueryExecutionError('Remote SQL execution failed; completion may be unconfirmed.', confirmed=confirmed,
                                  cancelled=cancelled.is_set()) from None
    finally:
        stop.set()
        if submitted and not terminal and conn is not None:
            try:
                _cancel(engine, conn, cursor, info, timeout, request)
            except Exception:
                pass
        for resource in (cursor, conn):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass


def _bigquery(request, ready):
    """Use jobs.query with readonly OAuth scopes; never ADC or jobs.insert retry."""
    started = time.monotonic()
    info = request['conn_info']
    project, dataset = _ident(_text(info, 'project')), _ident(_text(info, 'schema'))
    timeout = max(1, math.ceil(request['timeout_seconds']))
    client = job = None
    try:
        sdk = importlib.import_module('google.cloud.bigquery')
        sa = importlib.import_module('google.oauth2.service_account')
        transport = importlib.import_module('google.auth.transport.requests')
        raw = info.get('credentials_json')
        credentials_info = json.loads(raw) if type(raw) is str else raw
        if (type(credentials_info) is not dict or credentials_info.get('type') != 'service_account'
                or credentials_info.get('token_uri') != 'https://oauth2.googleapis.com/token'
                or credentials_info.get('universe_domain', 'googleapis.com') != 'googleapis.com'):
            raise QueryRejected('An inline Google service-account credential is required.')
        credentials = sa.Credentials.from_service_account_info(credentials_info,
            scopes=['https://www.googleapis.com/auth/bigquery.readonly'])
        # Explicit transport ensures token refresh itself has a finite HTTP timeout.
        auth_session = transport.AuthorizedSession(credentials, refresh_timeout=timeout)
        client = sdk.Client(project=project, credentials=credentials, _http=auth_session)
        allowed = relation_grants('bigquery', request['relations'])
        listing_truncated = False
        if allowed is None and request.get('query') is not None:
            allowed = _referenced('bigquery', request['query'])
        elif allowed is None:
            allowed = set()
            for table in client.list_tables(f'{project}.{dataset}', max_results=101, page_size=101,
                                             retry=None, timeout=timeout):
                allowed.add((project, dataset, _ident(table.table_id)))
                if len(allowed) > 100:
                    listing_truncated = True
                    allowed = set(sorted(allowed)[:100])
                    break
        metadata = []
        mutations = ['bigquery.tables.updateData', 'bigquery.tables.update', 'bigquery.tables.delete',
                     'bigquery.tables.setIamPolicy', 'bigquery.tables.createSnapshot']
        for parts in sorted(allowed):
            if len(parts) == 2:
                parts = (project,) + parts
            if len(parts) != 3 or parts[:2] != (project, dataset):
                raise QueryRejected('BigQuery Chat is confined to the configured project and dataset.')
            for part in parts:
                _ident(part)
            path = f'/projects/{project}/datasets/{dataset}/tables/{parts[2]}'
            # Effective permissions include inherited project/dataset grants;
            # absence is admission preflight, not a replacement for server IAM.
            permissions = client._call_api(retry=None, timeout=timeout, method='POST',
                path=path + ':testIamPermissions',
                data={'permissions': ['bigquery.tables.getData'] + mutations}).get('permissions', [])
            if 'bigquery.tables.getData' not in permissions or any(p in permissions for p in mutations):
                raise QueryRejected('BigQuery Chat requires a source-scoped Data Viewer service account.')
            table = client.get_table('.'.join(parts), retry=None, timeout=timeout)
            if table.table_type not in {'TABLE', 'VIEW'} or table.external_data_configuration is not None:
                raise QueryRejected('BigQuery external source relations are unsupported.')
            for ordinal, field in enumerate(table.schema, 1):
                if field.mode == 'REPEATED' or field.fields or field.field_type.upper() not in {
                    'STRING', 'INTEGER', 'INT64', 'FLOAT', 'FLOAT64', 'NUMERIC', 'BIGNUMERIC',
                    'BOOLEAN', 'BOOL', 'DATE', 'DATETIME', 'TIME', 'TIMESTAMP'}:
                    raise QueryRejected('Source column type is unsupported.')
                metadata.append([dataset, parts[2], field.name, field.field_type, ordinal])
                if len(metadata) > 2000:
                    raise QueryRejected('Source metadata exceeds supported bounds.')
        query = request.get('query')
        if query is not None:
            query = validate('bigquery', query, request['relations'])
        ready()
        callback = request.get('_cancelled')
        if callback and callback():
            raise QueryExecutionError('Query cancelled before execution.', confirmed=True, cancelled=True)
        if query is None:
            names, rows = ['table_schema', 'table_name', 'column_name', 'data_type', 'ordinal_position'], iter(metadata)
        else:
            config = sdk.QueryJobConfig(use_legacy_sql=False, use_query_cache=False,
                                        job_timeout_ms=timeout * 1000)
            # jobs.query accepts readonly scopes and jobTimeoutMs. Never silently
            # switch to jobs.insert, which needs broader OAuth authorization.
            job = client.query(_bounded_query('bigquery', query, request['max_rows'] + 1), job_config=config, api_method='QUERY', retry=None,
                               job_retry=None, timeout=timeout)
            while True:
                if (callback and callback()) or time.monotonic() - started >= request['timeout_seconds']:
                    job.cancel(retry=None, timeout=1)
                    job.reload(retry=None, timeout=1)
                    raise QueryExecutionError('Query cancelled.', confirmed=job.state == 'DONE', cancelled=True)
                job.reload(retry=None, timeout=min(1, timeout))
                if job.state == 'DONE':
                    break
                time.sleep(0.05)
            rows_result = job.result(timeout=timeout, retry=None, job_retry=None,
                                     page_size=1, max_results=request['max_rows'] + 1)
            names = [field.name for field in rows_result.schema]
            rows = iter(rows_result)
        class Cursor:
            description = [(name,) for name in names]
            def fetchone(self):
                return next(rows, None)
        result = _evidence(Cursor(), query or 'Granted source metadata', request, started)
        result['truncated'] |= listing_truncated
        return result
    except (QueryRejected, QueryExecutionError):
        raise
    except ImportError:
        raise QueryRejected('The BigQuery Chat client dependency is not installed.') from None
    except Exception:
        confirmed = False
        if job is not None:
            try:
                job.cancel(retry=None, timeout=1)
                job.reload(retry=None, timeout=1)
                confirmed = job.state == 'DONE'
            except Exception:
                pass
        raise QueryExecutionError('BigQuery execution failed; remote completion may be unconfirmed.', confirmed=confirmed) from None
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _discover(engine, cursor, info):
    """Discover only this configured source, never all server databases."""
    prefix = ''
    if engine in {'trino', 'databricks', 'snowflake', 'sqlserver'}:
        catalog = _text(info, 'catalog' if engine in {'trino', 'databricks'} else 'database')
        prefix = _quote(engine, catalog) + '.'
    if engine == 'clickhouse':
        database = _text(info, 'database')
        sql = ('SELECT database,name FROM system.tables WHERE database=' + _literal(database)
               + " AND engine NOT IN ('Dictionary','File','URL','Executable','ExecutablePool') ORDER BY name LIMIT 101")
    else:
        schema = _text(info, 'database') if engine == 'mysql' else _text(info, 'schema')
        sql = ('SELECT table_schema,table_name FROM ' + prefix
               + 'information_schema.tables WHERE table_schema=' + _literal(schema)
               + " AND table_type IN ('BASE TABLE','VIEW') ORDER BY table_name")
        sql = sql.replace('SELECT ', 'SELECT TOP (101) ', 1) if engine == 'sqlserver' else sql + ' LIMIT 101'
    rows = _rows(cursor, sql, 101)
    if not rows:
        raise QueryRejected('No readable relations were found in the configured source scope.')
    allowed = set()
    for schema, table in rows:
        _ident(schema)
        _ident(table)
        allowed.add((schema, table))

    return allowed


def _referenced(engine, query):
    tree = parse(engine, query)
    return {relation_key(engine, source) for scope in traverse_scope(tree)
            for _, source in scope.selected_sources.values() if isinstance(source, exp.Table)}


def _scope(engine, info, allowed):
    for parts in allowed:
        for part in parts:
            _ident(part)
        if engine in {'mysql', 'clickhouse'}:
            if len(parts) != 2 or parts[0] != _text(info, 'database'):
                raise QueryRejected('Query relations must remain in the configured source database.')
        else:
            catalog = _text(info, 'catalog' if engine in {'trino', 'databricks'} else 'database')
            schema = _text(info, 'schema')
            if parts[-2] != schema or (len(parts) == 3 and parts[0] != catalog):
                raise QueryRejected('Query relations must remain in the configured source scope.')


def _trino_begin(cursor):
    # The DBAPI's execute(START TRANSACTION) discards the transaction-id response
    # header. Carry it explicitly using the native client's request protocol.
    request = cursor._request
    response = request.post('START TRANSACTION READ ONLY')
    if not response.ok:
        raise QueryRejected('Trino read-only transactions are unavailable.')
    transaction = response.headers.get('X-Trino-Started-Transaction-Id')
    status = request.process(response)
    while status.next_uri:
        response = request.get(status.next_uri)
        transaction = response.headers.get('X-Trino-Started-Transaction-Id') or transaction
        status = request.process(response)
    if not transaction or transaction == 'NONE':
        raise QueryRejected('Trino did not establish a read-only transaction.')
    request.transaction_id = transaction


def _cancel(engine, conn, cursor, info, timeout, request):
    if engine == 'mysql':
        # A second authenticated connection can terminate this identity's own
        # connection without PROCESS/CONNECTION_ADMIN privileges.
        killer, kill_cursor = _connect(engine, info, timeout, request)
        try:
            killer.kill(conn.thread_id())
        finally:
            kill_cursor.close()
            killer.close()
    elif engine == 'clickhouse':
        # Read-only credentials cannot assume KILL QUERY privilege. Closing HTTP
        # leaves the independently installed server execution cap in effect.
        cursor.close()
    elif engine == 'redshift':
        conn.cancel()
    elif engine == 'snowflake':
        if cursor.sfqid:
            cursor.abort_query(cursor.sfqid)
    else:
        cursor.cancel()


def _validate_request(request):
    if (type(request) is not dict or type(request.get('conn_info')) is not dict
            or request.get('engine') not in {'mysql', 'clickhouse', 'sqlserver', 'redshift',
                'trino', 'databricks', 'snowflake', 'bigquery', 'vertica'}
            or type(request.get('timeout_seconds')) not in (int, float)
            or not math.isfinite(request['timeout_seconds']) or not 0 < request['timeout_seconds'] <= 60
            or type(request.get('max_rows')) is not int or not 1 <= request['max_rows'] <= 5000
            or type(request.get('max_bytes')) is not int or not 256 <= request['max_bytes'] <= 2 * 1024**2
            or (request.get('query') is not None and type(request['query']) is not str)):
        raise QueryRejected('Remote SQL request bounds or configuration are invalid.')
    info = request['conn_info']
    if any(key in info for key in ('credentials_path', 'api_endpoint', 'dsn', 'authenticator', 'ssh_host')):
        raise QueryRejected('Ambient credentials and alternate endpoints are not supported for Chat.')
