"""Trino database driver."""

from __future__ import annotations

from typing import Any

from trellum.data.drivers import register_driver


class TrinoDriver:

    @property
    def default_port(self) -> int:
        return 8080

    def connect(self, conn_info: dict) -> Any:
        import trino.dbapi

        from trellum.data._tls import resolve_tls_mode, validate_ca_cert

        password = conn_info.get("password")
        port = conn_info.get("port", self.default_port)
        # Preserve Trino's default (HTTPS when password or port 443 is set)
        # unless tls_mode or secure is explicitly supplied.
        default_mode = "verify-full" if (bool(password) or port == 443) else "disable"
        tls_mode = resolve_tls_mode(conn_info, default=default_mode)
        auth = None
        if password:
            from trino.auth import BasicAuthentication
            auth = BasicAuthentication(conn_info["user"], password)
        kwargs: dict[str, Any] = dict(
            host=conn_info["host"],
            port=port,
            user=conn_info["user"],
            catalog=conn_info.get("catalog"),
            schema=conn_info.get("schema"),
            http_scheme="https" if tls_mode != "disable" else "http",
            auth=auth,
        )
        if tls_mode == "require":
            kwargs["verify"] = False
        elif tls_mode == "verify-full":
            ca_cert = validate_ca_cert(conn_info.get("tls_ca_cert") or "")
            if ca_cert:
                # trino-python-client uses requests; verify accepts a CA bundle path.
                import os
                import tempfile
                fd, path = tempfile.mkstemp(prefix="trellum-trino-ca-", suffix=".pem")
                os.chmod(path, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(ca_cert)
                    handle.write("\n")
                kwargs["verify"] = path
                conn = trino.dbapi.connect(**kwargs)
                orig_close = conn.close

                def _close_and_unlink():
                    try:
                        return orig_close()
                    finally:
                        try:
                            os.unlink(path)
                        except OSError:
                            pass

                conn.close = _close_and_unlink
                return conn
            kwargs["verify"] = True
        return trino.dbapi.connect(**kwargs)


register_driver("trino", TrinoDriver())
