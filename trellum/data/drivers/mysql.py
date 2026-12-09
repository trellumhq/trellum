"""MySQL database driver."""

from __future__ import annotations

from typing import Any

from trellum.data.drivers import register_driver


class MySQLDriver:

    @property
    def default_port(self) -> int:
        return 3306

    def connect(self, conn_info: dict) -> Any:
        import pymysql

        from trellum.data._tls import build_ssl_context, resolve_tls_mode

        tls_mode = resolve_tls_mode(conn_info)
        kwargs: dict[str, Any] = dict(
            host=conn_info["host"],
            port=conn_info.get("port", self.default_port),
            database=conn_info.get("database"),
            user=conn_info["user"],
            password=conn_info["password"],
            cursorclass=pymysql.cursors.DictCursor,
        )
        ssl_ctx = build_ssl_context(tls_mode, str(conn_info.get("tls_ca_cert") or ""))
        if ssl_ctx is not None:
            kwargs["ssl"] = ssl_ctx
        return pymysql.connect(**kwargs)


register_driver("mysql", MySQLDriver())
