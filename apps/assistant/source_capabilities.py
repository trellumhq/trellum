"""Safe connector capability details for AI settings, independent of grants."""
from django.core.exceptions import ValidationError

from apps.datasources.models import DataSource

from .source_models import TABULAR_TYPES, validate_source_eligible

SQL_SETUP = {
    "postgres": "Use a dedicated database reader with access only to the intended tables or reviewed views.",
    "vertica": "Use a dedicated reader with direct SELECT and USAGE grants and no custom roles or object ownership. A trusted TLS certificate is required.",
    "mysql": "Use a dedicated SELECT-only database user and a trusted TLS certificate.",
    "clickhouse": "Use a dedicated SELECT-only user, HTTPS and database resource limits.",
    "sqlserver": "Use a dedicated database reader and a trusted TLS certificate. Set Schema for a schema other than dbo. The worker needs Microsoft ODBC Driver 18, included in the portal image.",
    "redshift": "Use a dedicated database reader and a trusted TLS certificate. Set Schema for a schema other than public.",
    "trino": "Configure the catalog and schema with a dedicated reader and HTTPS.",
    "databricks": "Configure a Unity Catalog catalog and schema with a dedicated reader token. Permission inspection is required; legacy Hive metastore connections are unavailable.",
    "snowflake": "Configure the warehouse, database and schema with a dedicated read-only role.",
    "bigquery": "Configure the project, dataset and inline service-account credentials with read access to that dataset.",
    "sqlite": "The database file must be inside this source's storage directory. Only base tables are readable.",
    "duckdb": "The database file must be inside this source's storage directory. Only base tables without custom functions or macros are readable.",
}


def source_capability(datasource, *, studio=None):
    label = dict(DataSource.TYPES).get(datasource.type, datasource.type)
    language = (
        "HTTP requests" if datasource.type == "http_api" else
        "Tabular reads" if datasource.type in TABULAR_TYPES else "SQL"
    )
    try:
        validate_source_eligible(datasource, studio=studio)
    except ValidationError as error:
        return {"supported": False, "label": label,
                "reason": " ".join(error.messages), "query_language": language}
    return {"supported": True, "label": label, "reason": "", "query_language": language,
            "setup": SQL_SETUP.get(datasource.type, "")}
