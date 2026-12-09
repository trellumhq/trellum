"""Explicit authenticated remote clients with configurable TLS and finite timeouts."""
from __future__ import annotations

import importlib

from trellum.data._tls import build_ssl_context, resolve_tls_mode, validate_ca_cert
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


def _connect(engine, info, timeout, request, *, ca_path=None):
    user, password = (_text(info, 'user'), _text(info, 'password')) if engine != 'databricks' else (None, None)
    try:
        tls_mode = resolve_tls_mode(info)
        ca_cert = validate_ca_cert(info.get('tls_ca_cert') or '')
    except ValueError as exc:
        raise QueryRejected(str(exc)) from None
    if engine == 'mysql':
        sdk = importlib.import_module('pymysql')
        kwargs = dict(
            host=_text(info, 'host'), port=int(info.get('port', 3306)),
            user=user, password=password, database=_text(info, 'database'),
            connect_timeout=timeout, read_timeout=timeout, write_timeout=timeout,
            local_infile=False, autocommit=False, defer_connect=True,
            init_command=f'SET SESSION MAX_EXECUTION_TIME={timeout * 1000}',
            cursorclass=sdk.cursors.SSCursor,
        )
        if tls_mode == 'verify-full':
            kwargs['ssl'] = build_ssl_context('verify-full', ca_cert)
            kwargs['ssl_verify_cert'] = True
            kwargs['ssl_verify_identity'] = True
        elif tls_mode == 'require':
            kwargs['ssl'] = build_ssl_context('require')
        conn = sdk.connect(**kwargs)
        if tls_mode != 'disable':
            # Older PyMySQL releases silently downgrade when a server omits SSL.
            # Check the handshake capability BEFORE the authentication packet.
            authenticate = conn._request_authentication

            def authenticate_tls():
                if not conn.ssl or not conn.server_capabilities & 512:
                    raise QueryRejected('The MySQL server must support TLS for the selected TLS mode.')
                return authenticate()

            conn._request_authentication = authenticate_tls
        conn.connect()
    elif engine == 'redshift':
        sdk = importlib.import_module('psycopg')
        kwargs = dict(
            host=_text(info, 'host'), port=int(info.get('port', 5439)),
            user=user, password=password, dbname=_text(info, 'database'),
            sslmode=tls_mode, connect_timeout=timeout,
            options=f'-c statement_timeout={timeout * 1000}', autocommit=True,
        )
        if tls_mode == 'verify-full' and ca_path:
            kwargs['sslrootcert'] = ca_path
        conn = sdk.connect(**kwargs)
    elif engine == 'sqlserver':
        sdk = importlib.import_module('pyodbc')
        sdk.pooling = False

        def odbc(value):
            return '{' + value.replace('}', '}}') + '}'

        host = _text(info, 'host')
        port = int(info.get('port', 1433))
        if not 1 <= port <= 65535:
            raise QueryRejected('Source port is invalid.')
        if tls_mode == 'disable':
            tls_part = 'Encrypt=no;'
        elif tls_mode == 'require':
            tls_part = 'Encrypt=yes;TrustServerCertificate=yes;'
        else:
            tls_part = 'Encrypt=yes;TrustServerCertificate=no;'
            if ca_path:
                tls_part += 'ServerCertificate=' + odbc(ca_path) + ';'
        connection = ('DRIVER={ODBC Driver 18 for SQL Server};SERVER=' + odbc(f'tcp:{host},{port}')
                      + ';DATABASE=' + odbc(_text(info, 'database')) + ';UID=' + odbc(user)
                      + ';PWD=' + odbc(password) + ';' + tls_part
                      + 'ApplicationIntent=ReadOnly;')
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
        auth = importlib.import_module('trino.auth').BasicAuthentication(user, password) if password else None
        default_port = 8080 if tls_mode == 'disable' else 443
        kwargs = dict(
            host=_text(info, 'host'), port=int(info.get('port', default_port)),
            user=user, catalog=_text(info, 'catalog'), schema=_text(info, 'schema'),
            http_scheme='https' if tls_mode != 'disable' else 'http',
            auth=auth, request_timeout=timeout, max_attempts=1,
            session_properties={'query_max_run_time': f'{timeout}s',
                                'query_max_execution_time': f'{timeout}s'},
        )
        if tls_mode == 'require':
            kwargs['verify'] = False
        elif tls_mode == 'verify-full':
            kwargs['verify'] = ca_path if ca_path else True
        conn = sdk.connect(**kwargs)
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
        kwargs = dict(
            host=_text(info, 'host'), port=int(info.get('port', 8443)),
            username=user, password=password, database=_text(info, 'database'),
            secure=tls_mode != 'disable', connect_timeout=timeout,
            send_receive_timeout=timeout, query_retries=0, settings=settings,
        )
        if tls_mode == 'require':
            kwargs['verify'] = False
        elif tls_mode == 'verify-full':
            kwargs['verify'] = True
            if ca_path:
                kwargs['ca_cert'] = ca_path
        conn = sdk.get_client(**kwargs)
        return conn, _ClickCursor(conn, settings)
    else:
        raise QueryRejected('Remote SQL engine is unsupported.')
    return conn, conn.cursor()
