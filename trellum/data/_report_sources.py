"""External report data source readers for ReportContext."""
from __future__ import annotations

from typing import Any


def read_declared_source(source: dict, source_type: str, name: str, kwargs: dict[str, Any]) -> Any:
    """Resolve credentials and read a non-file declared source into a DataFrame."""
    import pandas as pd

    from trellum.data import assistant_http_api
    from trellum.data.beta_connectors import BETA_TYPES, read_beta
    from trellum.data.query import read_source as _read_source
    from trellum.data.resolvers import resolve_credentials

    if source_type == "firebase_analytics":
        from trellum.data.firebase_analytics import read_daily_active_users

        return read_daily_active_users(source, kwargs)

    if source_type in BETA_TYPES:
        return read_beta(source, kwargs)

    cred_info = resolve_credentials(source) or {}

    if source_type == "http_api":
        info = {
            k: v
            for k, v in source.items()
            if k in ("base_url", "auth_mode", "auth_param", "allow_post", "allowed_post_paths")
        }
        info.update(cred_info)
        req_path = kwargs.pop("path", "/")
        spec = {
            "method": kwargs.pop("method", "GET"),
            "path": req_path,
            "query": kwargs.pop("query", None) or kwargs.pop("params", None) or {},
        }
        if "body" in kwargs and kwargs["body"] is not None:
            spec["body"] = kwargs.pop("body")
        if "json_path" in kwargs and kwargs["json_path"] is not None:
            spec["json_path"] = kwargs.pop("json_path")
        timeout = float(kwargs.pop("timeout", 30.0))
        max_rows = int(kwargs.pop("max_rows", 50_000))
        max_bytes = int(kwargs.pop("max_bytes", 16 * 1024 * 1024))
        allow_truncated = bool(kwargs.pop("allow_truncated", False))
        result = assistant_http_api.execute_api_request(
            info,
            spec,
            ["/"],
            timeout_seconds=timeout,
            max_rows=max_rows,
            max_bytes=max_bytes,
        )
        if result.get("truncated") and not allow_truncated:
            raise RuntimeError(
                f"HTTP API source '{name}' response was truncated at {len(result['rows'])} rows "
                f"(max_rows={max_rows}, max_bytes={max_bytes}). Narrow the request, raise max_rows/max_bytes, "
                "or pass allow_truncated=True explicitly."
            )
        return pd.DataFrame(result["rows"], columns=result["columns"])

    if source.get("site_url"):
        cred_info["site_url"] = source["site_url"]

    path = cred_info.get("path") or source.get("path")
    if not path:
        raise ValueError(
            f"Data source '{name}' has type '{source_type}' but no path was resolved.",
        )

    return _read_source(
        source_type=source_type,
        path=path,
        credentials_path=cred_info.get("credentials_path"),
        credentials_json=cred_info.get("credentials_json"),
        credentials=cred_info,
        **kwargs,
    )
