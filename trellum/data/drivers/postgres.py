"""PostgreSQL database driver."""

from __future__ import annotations

from typing import Any

from trellum.data.drivers import register_driver


class PostgreSQLDriver:

    @property
    def default_port(self) -> int:
        return 5432

    def connect(self, conn_info: dict) -> Any:
        import psycopg2

        from trellum.data._tls import ca_cert_temp_file, resolve_tls_mode

        tls_mode = resolve_tls_mode(conn_info)
        kwargs: dict[str, Any] = dict(
            host=conn_info["host"],
            port=conn_info.get("port", self.default_port),
            dbname=conn_info.get("database", "postgres"),
            user=conn_info["user"],
            password=conn_info["password"],
            sslmode=tls_mode,
        )
        ca_cert = str(conn_info.get("tls_ca_cert") or "") if tls_mode == "verify-full" else ""
        with ca_cert_temp_file(ca_cert) as ca_path:
            if ca_path:
                kwargs["sslrootcert"] = ca_path
            return psycopg2.connect(**kwargs)


register_driver("postgres", PostgreSQLDriver())
