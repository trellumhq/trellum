"""Catalogue descriptions and setup guidance for the portal's source types."""
from dataclasses import dataclass

from apps.datasources.models import BETA_TYPES, ORG_ALLOWED_TYPES, DataSource


@dataclass(frozen=True)
class Connector:
    kind: str
    name: str
    summary: str
    guidance: str
    keywords: str = ""
    beta: bool = False

    @property
    def icon(self):
        icon = "firebase" if self.kind == "firebase_analytics" else self.kind
        return f"datasources/icons/{icon}.svg"

    @property
    def query(self):
        return f"type={self.kind}"


FIREBASE_GUIDANCE = (
    "Create a service account in a Google Cloud project with the Google Analytics Data API enabled. "
    "Give its email the Viewer role in your GA4 property’s Property access management. "
    "Create a JSON key for the account and paste it into the protected credentials field. "
    "The connector reads daily active users for one Firebase app stream."
)

_SQL_GUIDANCE = "Have your database host and name ready, along with a read-only database account."
_AVAILABLE_DETAILS = {
    "postgres": ("Relational database", _SQL_GUIDANCE, "postgres sql"),
    "mysql": ("Relational database", _SQL_GUIDANCE, "sql mariadb"),
    "vertica": ("Analytics database", _SQL_GUIDANCE, "sql warehouse"),
    "clickhouse": ("Columnar analytics database", _SQL_GUIDANCE, "sql warehouse"),
    "sqlserver": ("Microsoft relational database", _SQL_GUIDANCE, "mssql t-sql"),
    "redshift": ("AWS data warehouse", _SQL_GUIDANCE, "amazon sql"),
    "trino": ("Distributed SQL query engine", "Have your coordinator host, catalog, schema, and user ready.", "presto"),
    "databricks": ("Databricks SQL warehouse", "Have your workspace host, SQL warehouse HTTP path, and access token ready.", "lakehouse spark"),
    "snowflake": ("Cloud data warehouse", "Have your Snowflake account identifier, warehouse, and read-only login ready.", "sql"),
    "bigquery": ("Google Cloud data warehouse", "Choose a Google Cloud project and dataset, and prepare credentials with read access.", "gcp sql"),
    "firebase_analytics": (
        "Daily active users", FIREBASE_GUIDANCE, "google analytics ga4 mobile app",
    ),
    "google_sheets": ("Spreadsheet reports", "Have the spreadsheet URL or ID ready. Share it with the service account that will read it.", "google spreadsheet workbook"),
    "sqlite": ("SQLite database file", "Enable file uploads, save the source, then upload the SQLite database from Data sources.", "database upload"),
    "duckdb": ("DuckDB database file", "Enable file uploads, save the source, then upload the DuckDB database from Data sources.", "database upload"),
    "file": ("CSV, Excel, Parquet, or text", "For a portal upload, enable file uploads, save the source, then upload from Data sources.", "csv xlsx parquet yaml json upload"),
    "image": ("Logos, backgrounds, and assets", "For a portal upload, enable file uploads, save the source, then upload the image from Data sources.", "upload png svg jpeg"),
    "onedrive": ("Files from Microsoft 365", "Have the tenant ID, app registration credentials, and path to the file ready.", "office spreadsheet sharepoint"),
    "http_api": ("Custom HTTP and JSON endpoints", "Choose a base URL and the authentication method your API uses.", "custom rest json bearer"),
    "string": ("Short text value", "Enter a short value a report can reference by name.", "scalar"),
    "secret": ("Protected value for report builds", "Enter the secret a report needs or use a secret reference if enabled for your role.", "scalar token password"),
    "text": ("Multiline text value", "Enter the text a report can reference by name.", "scalar"),
    "number": ("Numeric value", "Enter a number a report can reference by name.", "scalar"),
    "boolean": ("True or false value", "Choose True or False for reports to read.", "scalar"),
    "json": ("Structured value", "Enter valid JSON for reports to read.", "scalar object array"),
}
_BETA_DETAILS = {
    "google_play": (
        "Store acquisition by country",
        "In Play Console, copy the Cloud Storage bucket URI from the Store performance downloads. "
        "Enter the Android package name. Grant a Google service account access to bulk reports and paste its JSON key.",
        "android installs app acquisition store performance",
    ),
    "google_ads": (
        "Daily campaign spend",
        "Enable the Google Ads API on a Cloud project with production access. Grant a service account read access "
        "to the Google Ads customer, or to the manager account you use to access that customer. "
        "Enter the customer ID and the manager ID if applicable, then paste the service account JSON key.",
        "ads advertising adwords marketing spend",
    ),
    "appsflyer": (
        "Mobile installs by media source",
        "Find the app ID in AppsFlyer and create an API token with access to the aggregate Partners report for the app.",
        "mobile install campaign acquisition",
    ),
    "stripe": (
        "Paid invoice amounts",
        "In Stripe, create a restricted API key with read access to Invoices. "
        "Use a key from the account and mode whose paid invoices you want to report on.",
        "billing payments invoices",
    ),
    "adjust": (
        "Daily installs by network",
        "Copy the app token from Adjust and create a Report Service API token with read access to that app.",
        "mobile install acquisition attribution",
    ),
    "revenuecat": (
        "Active subscriptions",
        "Copy the RevenueCat project ID and create a v2 secret API key with chart data read access for the project.",
        "mobile app payments subscriptions mrr",
    ),
    "s3": (
        "Read a CSV object",
        "Enter a bucket name, region, and the full key of one CSV object. "
        "Use AWS credentials scoped to s3:GetObject on that object. Include the session token for temporary credentials.",
        "aws files bucket object csv storage",
    ),
    "vercel": (
        "Production deployments",
        "Copy the Vercel project ID and, for a team-owned project, the team ID. "
        "Create a Vercel access token scoped to the project's owner with access to deployment data.",
        "web deployments hosting",
    ),
}
_NAMES = {"file": "Data file", "image": "Image", "json": "JSON", "http_api": "HTTP API"}
_DETAILS = {**_AVAILABLE_DETAILS, **_BETA_DETAILS}
AVAILABLE = {
    kind: Connector(kind, _NAMES.get(kind, label), *_DETAILS[kind], beta=kind in BETA_TYPES)
    for kind, label in DataSource.TYPES
}


def source_icon(kind):
    """Use a local icon even for declarations of an unrecognized type."""
    connector = AVAILABLE.get(kind)
    return connector.icon if connector else "datasources/icons/custom.svg"


def available_for(org_page):
    if not org_page:
        return AVAILABLE
    return {kind: connector for kind, connector in AVAILABLE.items() if kind in ORG_ALLOWED_TYPES}


def recommended_for(available, added):
    """Suggest options that do not already have a visible binding."""
    first = ("google_sheets", "bigquery", "postgres", "file") if "file" in added else (
        "google_sheets", "postgres", "file", "bigquery",
    )
    priority = dict.fromkeys((*first, "http_api", *available))
    return [available[kind] for kind in priority if kind in available and kind not in added][:2]
