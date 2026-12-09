"""ClickHouse database driver."""

from __future__ import annotations

from typing import Any

from trellum.data.drivers import register_driver


class ClickHouseDriver:

    @property
    def default_port(self) -> int:
        return 8443

    def connect(self, conn_info: dict) -> Any:
        import clickhouse_connect

        from trellum.data._tls import resolve_tls_mode, validate_ca_cert

        tls_mode = resolve_tls_mode(conn_info)
        kwargs: dict[str, Any] = dict(
            host=conn_info["host"],
            port=conn_info.get("port", self.default_port),
            username=conn_info.get("user", "default"),
            password=conn_info.get("password", ""),
            secure=tls_mode != "disable",
        )
        if tls_mode == "require":
            kwargs["verify"] = False
        elif tls_mode == "verify-full":
            kwargs["verify"] = True
            ca_cert = validate_ca_cert(conn_info.get("tls_ca_cert") or "")
            if ca_cert:
                import os
                import tempfile
                fd, path = tempfile.mkstemp(prefix="trellum-ch-ca-", suffix=".pem")
                os.chmod(path, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(ca_cert)
                    handle.write("\n")
                kwargs["ca_cert"] = path
                client = clickhouse_connect.get_client(**kwargs)
                orig_close = getattr(client, "close", None)

                def _close_and_unlink():
                    try:
                        if callable(orig_close):
                            return orig_close()
                    finally:
                        try:
                            os.unlink(path)
                        except OSError:
                            pass

                client.close = _close_and_unlink
                return client
        return clickhouse_connect.get_client(**kwargs)


register_driver("clickhouse", ClickHouseDriver())
