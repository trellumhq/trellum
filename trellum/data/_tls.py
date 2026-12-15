"""Shared TLS mode and CA certificate helpers for SQL drivers and Chat reads."""
from __future__ import annotations

import os
import ssl
import tempfile
from contextlib import contextmanager

TLS_MODES = ("disable", "require", "verify-full")
DEFAULT_TLS_MODE = "disable"
MAX_CA_CERT_BYTES = 65536


def normalize_tls_mode(value: object, *, default: str = DEFAULT_TLS_MODE) -> str:
    """Validate and normalize a TLS mode value."""
    if value is None or value == "":
        return default
    if not isinstance(value, str):
        raise ValueError("TLS mode must be one of: disable, require, verify-full.")
    mode = value.strip().lower()
    if not mode:
        return default
    if mode not in TLS_MODES:
        raise ValueError("TLS mode must be one of: disable, require, verify-full.")
    return mode


def resolve_tls_mode(conn_info: dict, *, default: str = DEFAULT_TLS_MODE) -> str:
    """Resolve effective TLS mode from a connection info mapping.

    Explicit ``tls_mode`` wins. Legacy ``tlsmode`` / ``sslmode`` keys are
    accepted for backwards compatibility, followed by ``secure`` (Trino and
    ClickHouse). When none are set, ``default`` (``disable``) applies.
    """
    for key in ("tls_mode", "tlsmode", "sslmode"):
        raw = conn_info.get(key)
        if raw is not None and raw != "":
            return normalize_tls_mode(raw, default=default)
    if "secure" in conn_info and conn_info["secure"] is not None and conn_info["secure"] != "":
        secure = conn_info["secure"]
        if isinstance(secure, bool):
            return "verify-full" if secure else "disable"
        raw_secure = str(secure).strip().lower()
        if raw_secure in ("1", "true", "yes", "on"):
            return "verify-full"
        if raw_secure in ("0", "false", "no", "off"):
            return "disable"
    return default


def validate_ca_cert(pem: object) -> str:
    """Validate an optional PEM-encoded CA certificate bundle."""
    if pem is None or pem == "":
        return ""
    if not isinstance(pem, str) or "\x00" in pem:
        raise ValueError("TLS CA certificate must be a valid PEM certificate.")
    cleaned = pem.strip()
    if not cleaned:
        return ""
    if len(cleaned.encode("utf-8")) > MAX_CA_CERT_BYTES:
        raise ValueError("TLS CA certificate exceeds the 64 KiB limit.")
    if "-----BEGIN CERTIFICATE-----" not in cleaned or "-----END CERTIFICATE-----" not in cleaned:
        raise ValueError("TLS CA certificate must be a valid PEM certificate.")
    try:
        ssl.create_default_context(cadata=cleaned)
    except (ssl.SSLError, ValueError):
        raise ValueError("TLS CA certificate must be a valid PEM certificate.") from None
    return cleaned


def build_ssl_context(tls_mode: str, ca_cert: str = "") -> ssl.SSLContext | None:
    """Build an ``ssl.SSLContext`` for the requested TLS mode and optional CA PEM."""
    mode = normalize_tls_mode(tls_mode)
    if mode == "disable":
        return None
    if mode == "require":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    cert = validate_ca_cert(ca_cert)
    return ssl.create_default_context(cadata=cert) if cert else ssl.create_default_context()


@contextmanager
def ca_cert_temp_file(ca_cert: str):
    """Yield a 0600 temporary PEM file path when ``ca_cert`` is set, else ``None``."""
    cert = validate_ca_cert(ca_cert)
    if not cert:
        yield None
        return
    fd, path = tempfile.mkstemp(prefix="trellum-ca-", suffix=".pem")
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(cert)
            handle.write("\n")
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def classify_pre_exec_error(exc: Exception, engine: str) -> str:
    """Return a safe, fixed-vocabulary error message for pre-execution failures.

    Never echoes raw exception text (which may contain credentials, hostnames,
    or internal SQL details).
    """
    label = engine.capitalize() if engine not in {"sqlserver", "clickhouse", "postgres", "mysql", "bigquery"} else {
        "sqlserver": "SQL Server",
        "clickhouse": "ClickHouse",
        "postgres": "PostgreSQL",
        "mysql": "MySQL",
        "bigquery": "BigQuery",
    }[engine]
    chain = []
    cur = exc
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    for err in chain:
        name = type(err).__name__.lower()
        text = str(err).lower()
        if isinstance(err, ssl.SSLCertVerificationError) or "certificate verify failed" in text or "cert" in name:
            return f"{label} TLS certificate verification failed. Check the TLS mode or provide the server CA certificate."
        if isinstance(err, ssl.SSLError) or "ssl" in name or "tls" in text or "ssl" in text:
            return f"{label} TLS handshake failed. Check the data source TLS mode (disable, require, or verify-full)."
        if isinstance(err, TimeoutError) or "timed out" in text or "timeout" in name:
            return f"Timed out connecting to {label}."
        if isinstance(err, ConnectionRefusedError) or "connection refused" in text:
            return f"Connection refused by {label}."
        if "gaierror" in name or "name or service not known" in text or "nodename nor servname" in text:
            return f"Could not resolve the {label} host address."
        if any(tok in text for tok in ("authentication failed", "invalid password", "access denied", "login failed", "password authentication")):
            return f"{label} authentication failed. Check the data source credentials."
    return f"Could not connect to {label}. Check host, port, credentials, and TLS mode."


def classify_sql_error(exc: Exception, engine: str) -> str:
    """Return a safe, fixed-vocabulary SQL error hint for confirmed query errors.

    Never echoes raw database messages, row values, SQL text, or credentials.
    """
    label = {
        "sqlserver": "SQL Server",
        "clickhouse": "ClickHouse",
        "postgres": "PostgreSQL",
        "mysql": "MySQL",
        "bigquery": "BigQuery",
    }.get(engine, engine.capitalize())
    state = str(getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or "").upper()
    text = str(exc).lower()
    if state == "57014" or any(tok in text for tok in ("runtimecap", "run time cap", "statement timeout", "max_execution_time", "exceeded its deadline")):
        return f"{label} query exceeded its deadline."
    if state == "42501" or any(tok in text for tok in ("permission denied", "insufficient privilege", "access denied for")):
        return f"{label} SQL error: the database identity lacks SELECT or USAGE permission on a referenced object."
    if state == "42703" or any(tok in text for tok in ("unknown column", "invalid column", "unrecognized name")) or ("column" in text and "does not exist" in text):
        return f"{label} SQL error: a referenced column does not exist. Check column names with describe_source."
    if state in {"42P01", "3F000"} or any(tok in text for tok in ("table or view does not exist", "doesn't exist", "unknown table")) or (("relation" in text or "table" in text or "schema" in text) and "does not exist" in text):
        return f"{label} SQL error: a referenced table, view, or schema does not exist. Check qualified names with describe_source."
    if state == "42803" or "must appear in the group by" in text or "not a group by" in text:
        return f"{label} SQL error: ungrouped column in SELECT or aggregate error. Add non-aggregated columns to GROUP BY."
    if state == "42702" or "ambiguous" in text:
        return f"{label} SQL error: ambiguous column reference. Qualify columns with their table alias."
    if state == "22012" or "division by zero" in text or "divide by zero" in text:
        return f"{label} SQL error: division by zero. Guard denominators with NULLIF(denom, 0)."
    if state in {"42883", "42804", "22P02"} or any(tok in text for tok in ("no function matches", "cannot cast", "type mismatch", "invalid input syntax", "does not match any function")) or ("function" in text and "does not exist" in text):
        return f"{label} SQL error: data type mismatch or unsupported function signature. Check column types with describe_source and cast explicitly."
    if state == "42601" or "syntax error" in text:
        return f"{label} SQL error: syntax error in query. Check {label} SQL syntax and retry."
    return f"{label} query failed."
