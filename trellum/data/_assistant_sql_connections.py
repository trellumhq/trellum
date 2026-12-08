"""Explicit authenticated remote clients with verified TLS and finite timeouts."""
from __future__ import annotations

import importlib

from trellum.data.assistant_query import QueryRejected


def _text(info, key):
    value = info.get(key)
    if type(value) is not str or not value or len(value) > 16384 or '\x00' in value:
        raise QueryRejected('Explicit connection credentials and source scope are required.')
    return value


class _ClickCursor:
    def __init__(self, client, settings):
        self.client, self.settings, self.stream = client, settings, None
        self.description = None

    def execute(self, sql):
        self.close()
        self.stream = self.client.query_rows_stream(sql, settings=self.settings)
        self.stream.__enter__()
        self.iterator = iter(self.stream)
        self.description = [(name,) for name in self.stream.source.column_names]

    def fetchone(self):
        return next(self.iterator, None)

    def cancel(self):
        # Closing HTTP cannot prove cancellation. Server max_execution_time stays active.
        self.close()

    def close(self):
        if self.stream is not None:
            self.stream.__exit__(None, None, None)
            self.stream = None


def _connect(engine, info, timeout, request):
    user, password = (_text(info, 'user'), _text(info, 'password')) if engine != 'databricks' else (None, None)
    if info.get('secure') is False or info.get('sslmode') in {'disable', 'allow', 'prefer', 'require'}:
        raise QueryRejected('Verified TLS is required for remote Chat sources.')
    if engine == 'mysql':
        sdk = importlib.import_module('pymysql')
        conn = sdk.connect(host=_text(info, 'host'), port=int(info.get('port', 3306)),
                           user=user, password=password, database=_text(info, 'database'),
                           connect_timeout=timeout, read_timeout=timeout, write_timeout=timeout,
                           ssl_verify_cert=True, ssl_verify_identity=True, ssl={},
                           local_infile=False, autocommit=False, defer_connect=True,
                           init_command=f'SET SESSION MAX_EXECUTION_TIME={timeout * 1000}', cursorclass=sdk.cursors.SSCursor)
        # Older PyMySQL releases silently downgrade when a server omits SSL.
        # Check the handshake capability BEFORE the authentication packet.
        authenticate = conn._request_authentication
        def authenticate_tls():
            if not conn.ssl or not conn.server_capabilities & 512:
                raise QueryRejected('The MySQL server must support verified TLS.')
            return authenticate()
        conn._request_authentication = authenticate_tls
        conn.connect()
    elif engine == 'redshift':
        sdk = importlib.import_module('psycopg')
        conn = sdk.connect(host=_text(info, 'host'), port=int(info.get('port', 5439)),
                           user=user, password=password, dbname=_text(info, 'database'),
                           sslmode='verify-full', connect_timeout=timeout,
                           options=f'-c statement_timeout={timeout * 1000}', autocommit=True)
    elif engine == 'sqlserver':
        sdk = importlib.import_module('pyodbc')
        sdk.pooling = False
        def odbc(value):
            return '{' + value.replace('}', '}}') + '}'
        host = _text(info, 'host')
        port = int(info.get('port', 1433))
        if not 1 <= port <= 65535:
            raise QueryRejected('Source port is invalid.')
        connection = ('DRIVER={ODBC Driver 18 for SQL Server};SERVER=' + odbc(f'tcp:{host},{port}')
                      + ';DATABASE=' + odbc(_text(info, 'database')) + ';UID=' + odbc(user)
                      + ';PWD=' + odbc(password) + ';Encrypt=yes;TrustServerCertificate=no;'
                      'ApplicationIntent=ReadOnly;')
        conn = sdk.connect(connection, timeout=timeout, autocommit=False)
        conn.timeout = timeout
    elif engine == 'snowflake':
        sdk = importlib.import_module('snowflake.connector')
        conn = sdk.connect(account=_text(info, 'account'), user=user, password=password,
                           authenticator='snowflake', warehouse=_text(info, 'warehouse'),
                           database=_text(info, 'database'), schema=_text(info, 'schema'),
                           login_timeout=timeout, network_timeout=timeout, socket_timeout=timeout,
                           client_session_keep_alive=False, client_store_temporary_credential=False,
                           client_request_mfa_token=False, disable_ocsp_checks=False,
                           session_parameters={'STATEMENT_TIMEOUT_IN_SECONDS': timeout,
                                               'STATEMENT_QUEUED_TIMEOUT_IN_SECONDS': timeout,
                                               'ABORT_DETACHED_QUERY': True})
    elif engine == 'trino':
        sdk = importlib.import_module('trino.dbapi')
        auth = importlib.import_module('trino.auth').BasicAuthentication(user, password)
        conn = sdk.connect(host=_text(info, 'host'), port=int(info.get('port', 443)),
                           user=user, catalog=_text(info, 'catalog'), schema=_text(info, 'schema'),
                           http_scheme='https', verify=True, auth=auth, request_timeout=timeout,
                           max_attempts=1, session_properties={'query_max_run_time': f'{timeout}s',
                                                              'query_max_execution_time': f'{timeout}s'})
    elif engine == 'databricks':
        sdk = importlib.import_module('databricks.sql')
        conn = sdk.connect(server_hostname=_text(info, 'host'), http_path=_text(info, 'http_path'),
                           access_token=_text(info, 'access_token'), catalog=_text(info, 'catalog'),
                           schema=_text(info, 'schema'), _socket_timeout=timeout,
                           _tls_no_verify=False, _tls_verify_hostname=True, use_cloud_fetch=False,
                           _retry_stop_after_attempts_count=1,
                           session_configuration={'STATEMENT_TIMEOUT': str(timeout)})
    elif engine == 'clickhouse':
        sdk = importlib.import_module('clickhouse_connect')
        settings = {'readonly': 1, 'max_execution_time': timeout,
                    'max_result_rows': max(2001, request['max_rows'] + 1),
                    'max_result_bytes': max(262144, request['max_bytes'] + 1),
                    'result_overflow_mode': 'throw', 'timeout_overflow_mode': 'throw',
                    'max_block_size': 1, 'max_memory_usage': 268435456}
        conn = sdk.get_client(host=_text(info, 'host'), port=int(info.get('port', 8443)),
                              username=user, password=password, database=_text(info, 'database'),
                              secure=True, verify=True, connect_timeout=timeout,
                              send_receive_timeout=timeout, query_retries=0, settings=settings)
        return conn, _ClickCursor(conn, settings)
    else:
        raise QueryRejected('Remote SQL engine is unsupported.')
    return conn, conn.cursor()
