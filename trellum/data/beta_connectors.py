"""Beta provider configuration and bounded read-only report execution."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from trellum.data import google_play
from trellum.data._beta_storage_ads import MAX_ROWS, BetaReadError, ads_window, read_ads, read_s3
from trellum.data.firebase_analytics import GA4Error, validate_service_account

CONFIG_FIELDS = {
    "google_play": ("bucket", "package_name"),
    "google_ads": ("customer_id", "login_customer_id"),
    "appsflyer": ("app_id",),
    "adjust": ("app_token",),
    "stripe": (),
    "vercel": ("project_id", "team_id"),
    "revenuecat": ("project_id",),
    "s3": ("bucket", "region", "object_key"),
}
SECRET_FIELDS = {
    "google_play": ("credentials_json",),
    "google_ads": ("credentials_json",),
    "appsflyer": ("access_token",),
    "adjust": ("access_token",),
    "stripe": ("access_token",),
    "vercel": ("access_token",),
    "revenuecat": ("access_token",),
    "s3": ("aws_access_key_id", "aws_secret_access_key", "aws_session_token"),
}
BETA_TYPES = frozenset(CONFIG_FIELDS)
PLAY_COLUMNS = ("date", "country", "store_listing_visitors", "store_listing_acquisitions")
SOURCE_METADATA = {"name", "type", "description", "credentials", "local_env", "runtime_binding"}
TIMEOUT = 15
MAX_INPUT = 32 * 1024
MAX_OUTPUT = 8 * 1024 * 1024

# Connector code can run from a source checkout as well as an installed wheel.
_WORKER_PATH = str(Path(__file__).resolve().parents[2])
_WORKER_COMMAND = [
    sys.executable, "-I", "-c",
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from trellum.data.beta_connectors import _worker; _worker()",
    _WORKER_PATH,
]


def _config_value(info, field, pattern, message, *, optional=False, max_length=255):
    value = info.get(field)
    if optional and value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) > max_length or not re.fullmatch(pattern, value):
        raise ValueError(message)
    return value


def _validate_google_key(value, label):
    try:
        validate_service_account(value)
    except GA4Error as error:
        if str(error).startswith("Install google-auth"):
            raise ValueError(f"Install google-auth to read {label}.") from None
        raise ValueError(f"Provide valid Google service account JSON for {label}.") from None


def _validated(kind, info):
    if not isinstance(kind, str) or kind not in BETA_TYPES:
        raise ValueError("Unsupported Beta connector type.")
    fields = (*CONFIG_FIELDS[kind], *SECRET_FIELDS[kind])
    if not isinstance(info, dict) or info.keys() - set(fields):
        raise ValueError("Unsupported Beta connector configuration fields.")
    config = {
        field: value for field, value in info.items()
        if field not in {"login_customer_id", "team_id", "aws_session_token"} or value not in (None, "")
    }
    if kind == "google_play":
        location = _config_value(
            config, "bucket", google_play.BUCKET_LOCATION,
            "Set the Play Console report bucket name or gs:// location.", max_length=4096,
        )
        bucket = re.fullmatch(google_play.BUCKET_LOCATION, location)
        config["bucket"] = bucket["bucket"] or bucket["gs_bucket"]
        _config_value(config, "package_name", google_play.PACKAGE, "Set the published Android package name.")
        _validate_google_key(config.get("credentials_json"), "Google Play")
    elif kind == "google_ads":
        for name in ("customer_id", "login_customer_id"):
            raw_value = config.get(name)
            if type(raw_value) is int and 10**9 <= raw_value < 10**10:
                config[name] = str(raw_value)
            value = _config_value(
                config, name, r"(?:[0-9]{10}|[0-9]{3}-[0-9]{3}-[0-9]{4})",
                "Set Google Ads customer IDs to 10 digits, with or without hyphens.",
                optional=name == "login_customer_id",
            )
            if value:
                config[name] = value.replace("-", "")
        _validate_google_key(config.get("credentials_json"), "Google Ads")
    elif kind == "s3":
        bucket = _config_value(config, "bucket", r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", "Set a valid Amazon S3 bucket name.")
        if ".." in bucket or re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", bucket) or bucket.endswith(("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3")):
            raise ValueError("Set the name of a general-purpose Amazon S3 bucket.")
        _config_value(config, "region", r"(?:[a-z]{2}-[a-z]+|us-gov-[a-z]+)-[0-9]+", "Set the AWS region of the Amazon S3 bucket.")
        key = _config_value(
            config, "object_key", r"[^\x00-\x1f\x7f]+\.[cC][sS][vV]", "Set the exact Amazon S3 CSV object key.",
            max_length=1024,
        )
        try:
            if len(key.encode("utf-8")) > 1024 or any(segment in {".", ".."} for segment in key.split("/")):
                raise ValueError
        except ValueError:
            raise ValueError("Set a valid Amazon S3 object key up to 1024 bytes with no relative path segments.") from None
        _config_value(config, "aws_access_key_id", r"[A-Z0-9]{16,128}", "Set a valid AWS access key ID.")
        _config_value(config, "aws_secret_access_key", r"[A-Za-z0-9/+=]{40}", "Set a valid AWS secret access key.")
        session = _config_value(
            config, "aws_session_token", r"[A-Za-z0-9/+=._~-]+",
            "Set a valid AWS session token.", optional=True, max_length=8192,
        )
        if config["aws_access_key_id"].startswith("ASIA") and not session:
            raise ValueError("Temporary AWS credentials require an AWS session token.")
        config["aws_session_token"] = session
    else:
        from trellum.data.provider_apis import validate_api

        validate_api(kind, config)
    return config


def validate_beta(kind, info):
    """Validate a flat configuration locally. Raise a safe ValueError on failure."""
    _validated(kind, info)


def _play_month(options):
    if options.keys() - {"month"}:
        raise ValueError("Google Play accepts only the month read option.")
    if "month" not in options:
        previous = datetime.now(timezone.utc).date().replace(day=1) - timedelta(days=1)
        return previous.replace(day=1)
    month = options["month"]
    if isinstance(month, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        try:
            return date.fromisoformat(f"{month}-01")
        except ValueError:
            pass
    raise ValueError("Provide the Google Play report month as YYYY-MM.")


def _read_options(kind, options):
    if kind == "google_play":
        return {"month": _play_month(options).isoformat()[:7]}
    if kind == "google_ads":
        start, end = ads_window(options)
        return {"start": start, "end": end}
    if kind == "s3":
        if options:
            raise ValueError("Amazon S3 reads the configured CSV object without read options.")
        return {}

    from trellum.data.provider_apis import api_dates

    start, end = api_dates(options)
    return {"start": start.isoformat(), "end": end.isoformat()}


def _fetch(kind, info, options):
    if kind == "google_play":
        month = _play_month(options)
        package = info["package_name"]
        payload = google_play.download_report(info["credentials_json"], info["bucket"], package, month)
        rows = [
            dict(zip(PLAY_COLUMNS, (day.isoformat(), country, visitors, acquisitions)))
            for day, country, visitors, acquisitions in google_play.report_rows(payload, package, month)
        ]
        return PLAY_COLUMNS, rows
    if kind == "google_ads":
        return read_ads(info, options["start"], options["end"])
    if kind == "s3":
        return read_s3(info)

    from trellum.data.provider_apis import API_COLUMNS, ProviderAPIError, fetch_api

    try:
        return API_COLUMNS[kind], fetch_api(kind, info, options)
    except ProviderAPIError as error:
        raise BetaReadError(str(error)) from None


def _worker():
    try:
        kind, info, options = json.loads(sys.stdin.buffer.read(MAX_INPUT + 1))
        columns, rows = _fetch(kind, info, options)
        if len(rows) > MAX_ROWS:
            raise BetaReadError("The provider result exceeded the row limit. Narrow the request.")
        # Buffer only a complete bounded result, so the parent never accepts a
        # prefix of a failed or oversized response.
        encoded = bytearray(b"[true,")
        for chunk in json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(",", ":")).iterencode((columns, rows)):
            part = chunk.encode("ascii")
            if len(encoded) + len(part) >= MAX_OUTPUT:
                raise BetaReadError("The provider result exceeded the size limit. Narrow the request.")
            encoded.extend(part)
        encoded.extend(b"]")
    except (BetaReadError, google_play.GooglePlayError) as error:
        encoded = json.dumps([False, str(error)]).encode("ascii")
    except ImportError:
        encoded = b'[false,"A required provider dependency is unavailable."]'
    except Exception:
        encoded = b'[false,"Could not read the configured provider resource. Check the connection and permissions."]'
    sys.stdout.buffer.write(encoded)


def _read_with_deadline(kind, info, options):
    input_data = json.dumps([kind, info, options], ensure_ascii=True).encode("ascii")
    if len(input_data) > MAX_INPUT:
        raise ValueError("Beta connector configuration exceeded the size limit.")
    environment = {
        key: os.environ[key] for key in ("SSL_CERT_FILE", "SSL_CERT_DIR", "SYSTEMROOT")
        if key in os.environ
    }
    environment.update(
        AWS_CONFIG_FILE=os.devnull,
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        AWS_EC2_METADATA_DISABLED="true",
    )
    try:
        completed = subprocess.run(
            _WORKER_COMMAND, input=input_data, env=environment, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=TIMEOUT, check=True,
        )
        success, result = json.loads(completed.stdout)
    except subprocess.TimeoutExpired:
        raise BetaReadError("The provider read exceeded its deadline.") from None
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise BetaReadError("Could not complete the provider read.") from None
    if not success:
        raise BetaReadError(result)
    return result


def probe_beta(kind, info):
    """Verify access by executing the same bounded read used by reports."""
    try:
        _, rows = _read_with_deadline(kind, _validated(kind, info), _read_options(kind, {}))
    except (BetaReadError, ValueError) as error:
        return False, str(error)
    if not rows:
        return True, "Verified access to the configured provider resource. The default read returned no rows."
    return True, "Verified access and data from the configured provider resource."


def read_beta(source, options):
    """Read an explicitly declared Beta connector into a DataFrame."""
    import pandas as pd

    from trellum.data.resolvers import _load_dotenv_once

    kind = source.get("type")
    if not isinstance(kind, str) or kind not in BETA_TYPES or source.keys() - (SOURCE_METADATA | set(CONFIG_FIELDS[kind])):
        raise ValueError("Unsupported Beta source configuration. Set the connector fields and a local credential prefix.")
    credentials = source.get("credentials", {})
    if not isinstance(credentials, dict) or credentials.keys() - {"local"}:
        raise ValueError("Beta connector credentials must specify a local environment prefix.")
    prefix = credentials.get("local", source.get("local_env"))
    if not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", prefix):
        raise ValueError("Set credentials.local to the Beta connector environment prefix.")
    try:
        _load_dotenv_once()
        info = {
            field: source[field] for field in CONFIG_FIELDS[kind]
            if field in source and source[field] not in (None, "")
        }
        for field in SECRET_FIELDS[kind]:
            value = os.getenv(f"{prefix}_{field.upper()}")
            if value:
                info[field] = value
    except (OSError, ValueError):
        raise ValueError("Could not resolve the Beta connector environment credentials.") from None

    columns, rows = _read_with_deadline(kind, _validated(kind, info), _read_options(kind, options))
    return pd.DataFrame(rows, columns=columns)
