"""Daily active users for one Firebase app stream through the GA4 Data API."""

from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import warnings
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HOST = "analyticsdata.googleapis.com"
# Public Google OAuth endpoint hostname.
TOKEN_HOST = "oauth2.googleapis.com"  # noqa: S105
TOKEN_URL = f"https://{TOKEN_HOST}/token"
SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
DAYS = 7
MAX_DAYS = 90
MAX_BODY = 32 * 1024
MAX_INPUT = 16 * 1024
TIMEOUT = 15
ID_PATTERN = r"[1-9][0-9]{0,19}"
# Syntax check for a provider-issued bearer token.
TOKEN_PATTERN = r"[A-Za-z0-9._~+/-]+=*"  # noqa: S105


class GA4Error(RuntimeError):
    """A sanitized GA4 data source error."""


def date_window(start, end):
    if start is None and end is None:
        return "9daysAgo", "3daysAgo", DAYS
    try:
        dates = []
        for value in (start, end):
            if type(value) is date:
                dates.append(value)
            elif isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                dates.append(date.fromisoformat(value))
            else:
                raise ValueError
        first, last = dates
        days = (last - first).days + 1
        if not 1 <= days <= MAX_DAYS:
            raise ValueError
    except ValueError:
        raise GA4Error(f"Provide both dates as YYYY-MM-DD or date objects for 1 to {MAX_DAYS} consecutive days.") from None
    return first.isoformat(), last.isoformat(), days


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def validate_service_account(credentials_json):
    """Load a customer-supplied Google service account key for Analytics reads."""
    try:
        from google.oauth2 import service_account
    except ImportError:
        raise GA4Error("Install google-auth to read Firebase Analytics.") from None

    try:
        if not isinstance(credentials_json, str) or len(credentials_json.encode("utf-8")) > MAX_INPUT:
            raise ValueError
        info = json.loads(credentials_json, object_pairs_hook=_unique_fields)
        if not isinstance(info, dict) or info.get("type") != "service_account":
            raise ValueError
        if info.get("token_uri") != TOKEN_URL or info.get("universe_domain", "googleapis.com") != "googleapis.com":
            raise ValueError
        email = info["client_email"]
        if not isinstance(email, str) or not re.fullmatch(
            r"[A-Za-z0-9._-]{1,63}@[A-Za-z0-9.-]{1,190}\.gserviceaccount\.com", email
        ):
            raise ValueError
        key = info["private_key"]
        if not isinstance(key, str) or not re.fullmatch(
            r"-----BEGIN PRIVATE KEY-----\n[A-Za-z0-9+/=\n]+\n-----END PRIVATE KEY-----\n?", key
        ):
            raise ValueError
        key_id = info["private_key_id"]
        if not isinstance(key_id, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", key_id):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise GA4Error("Provide valid Google service account JSON for Firebase Analytics.") from None

    # Give google-auth only the fields needed to sign and exchange the assertion.
    try:
        credentials = service_account.Credentials.from_service_account_info(
            {"token_uri": TOKEN_URL, "client_email": email, "private_key": key, "private_key_id": key_id},
            scopes=[SCOPE],
        )
        # Some google-auth key loaders accept non-RSA PEM keys until signing.
        credentials.sign_bytes(b"Trellum Firebase Analytics key validation")
    except GA4Error:
        raise
    except Exception:
        raise GA4Error("Provide valid Google service account JSON for Firebase Analytics.") from None
    return credentials


def _token_request(url, method, body, headers, **kwargs):
    # google-auth supplies the signed assertion. Keep redirects, proxies and
    # provider error bodies out of the credential exchange.
    if url != TOKEN_URL or method != "POST":
        raise GA4Error("Unexpected Google service account token endpoint.")
    connection = http.client.HTTPSConnection(TOKEN_HOST, timeout=TIMEOUT)
    try:
        connection.request(method, "/token", body, headers)
        with connection.getresponse() as response:
            if response.status != 200:
                raise GA4Error("Google rejected the service account token request. Check that the key is active.")
            data = response.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise GA4Error("Google service account token response exceeded the size limit.")
        return SimpleNamespace(status=200, data=data)
    finally:
        connection.close()


def _issue_token(credentials_json):
    credentials = validate_service_account(credentials_json)

    from google.auth.exceptions import GoogleAuthError

    try:
        credentials.refresh(_token_request)
        token = credentials.token
        if not isinstance(token, str) or len(token) > MAX_INPUT or not re.fullmatch(TOKEN_PATTERN, token):
            raise ValueError
    except ssl.SSLCertVerificationError:
        raise GA4Error("Could not verify Google's TLS certificate. Check Python's CA trust store.") from None
    except (GoogleAuthError, OSError, http.client.HTTPException, AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise GA4Error("Could not authenticate the Google service account.") from None
    return token


def request_report(credentials_json, property_id, stream_id, start, end, days=DAYS):
    token = _issue_token(credentials_json)
    body = {
        "dateRanges": [{"startDate": start, "endDate": end}],
        "dimensions": [{"name": "date"}, {"name": "streamId"}],
        "metrics": [{"name": "activeUsers"}],
        "dimensionFilter": {"filter": {
            "fieldName": "streamId",
            "stringFilter": {"matchType": "EXACT", "value": stream_id, "caseSensitive": True},
        }},
        "orderBys": [{"dimension": {"dimensionName": "date"}, "desc": False}],
        "keepEmptyRows": True,
        "limit": str(days),
    }
    connection = None
    try:
        connection = http.client.HTTPSConnection(HOST, timeout=TIMEOUT)
        connection.request(
            "POST", f"/v1beta/properties/{property_id}:runReport", json.dumps(body),
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with connection.getresponse() as response:
            if response.status != 200:
                status = response.status
                if status in (401, 403):
                    raise GA4Error(f"GA4 denied access (HTTP {status}). Check the service account’s property access.")
                if status == 429:
                    raise GA4Error("GA4 quota or rate limit reached (HTTP 429).")
                if 300 <= status < 400:
                    raise GA4Error("GA4 returned an unexpected redirect.")
                raise GA4Error(f"GA4 returned HTTP {status}.")
            data = response.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise GA4Error("GA4 response exceeded the size limit.")
        return json.loads(data)
    except ssl.SSLCertVerificationError:
        raise GA4Error("Could not verify the GA4 TLS certificate. Check Python's CA trust store.") from None
    except (OSError, http.client.HTTPException):
        raise GA4Error("Could not complete the GA4 HTTPS request.") from None
    except (ValueError, RecursionError):
        raise GA4Error("GA4 returned invalid JSON.") from None
    finally:
        if connection is not None:
            connection.close()


def validate_report(report, stream_id, start, now, days=DAYS):
    try:
        if not isinstance(report, dict):
            raise ValueError
        if [header["name"] for header in report["dimensionHeaders"]] != ["date", "streamId"]:
            raise ValueError
        metrics = report["metricHeaders"]
        if len(metrics) != 1 or metrics[0]["name"] != "activeUsers" or metrics[0]["type"] != "TYPE_INTEGER":
            raise ValueError
        metadata = report["metadata"]
        zone = ZoneInfo(metadata["timeZone"])
        if start == "9daysAgo":
            today = now.astimezone(zone).date()
            first = today - timedelta(days=9)
        else:
            first = date.fromisoformat(start)
        expected = [first + timedelta(days=offset) for offset in range(days)]

        rows = report.get("rows", [])
        row_count = report.get("rowCount", 0)
        if not isinstance(rows, list) or type(row_count) is not int or not len(rows) <= row_count <= days:
            raise ValueError

        daily = {}
        for row in rows:
            day_value, row_stream = row["dimensionValues"]
            (metric,) = row["metricValues"]
            raw_day = day_value["value"]
            count = metric["value"]
            if row_stream["value"] != stream_id or not re.fullmatch(r"[0-9]{8}", raw_day):
                raise ValueError
            day = date.fromisoformat(f"{raw_day[:4]}-{raw_day[4:6]}-{raw_day[6:]}")
            if day not in expected or (daily and day <= next(reversed(daily))):
                raise ValueError
            if not re.fullmatch(r"[0-9]{1,19}", count) or int(count) > 2**63 - 1:
                raise ValueError
            daily[day] = int(count)

        flags = (
            ("subjectToThresholding", bool, "GA4 privacy thresholds apply."),
            ("samplingMetadatas", list, "GA4 reports sampling."),
            ("dataLossFromOtherRow", bool, "GA4 reports aggregation into an “other” row."),
            ("dataTruncationReasons", list, "GA4 reports truncation."),
            ("emptyReason", str, "GA4 reports an empty result."),
        )
        caveats = []
        for field, value_type, message in flags:
            value = metadata.get(field)
            if field in metadata and type(value) is not value_type:
                raise ValueError
            if value:
                caveats.append(message)
        restrictions = metadata.get("schemaRestrictionResponse", {})
        active_restrictions = restrictions.get("activeMetricRestrictions", [])
        if not isinstance(active_restrictions, list):
            raise ValueError
        if active_restrictions:
            caveats.append("GA4 reports active metric restrictions.")
        if row_count > len(rows):
            caveats.append("GA4 returned fewer rows than its reported row count.")
        if len(daily) < days:
            caveats.append("Partial coverage. A missing day has no returned row.")
    except (AttributeError, KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
        raise GA4Error("GA4 response did not match the requested report.") from None

    return zone.key, [(day, daily.get(day)) for day in expected], caveats


def _request_with_deadline(credentials_json, property_id, stream_id, start, end, days):
    # Socket timeouts are per operation. A child process lets the build stop DNS
    # or a slow-drip HTTP response without modifying the build's signal state.
    try:
        completed = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve())],
            input=json.dumps([credentials_json, property_id, stream_id, start, end, days]).encode(),
            env={
                key: os.environ[key]
                for key in ("SSL_CERT_FILE", "SSL_CERT_DIR", "SYSTEMROOT")
                if key in os.environ
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=TIMEOUT,
            check=True,
        )
        ok, result = json.loads(completed.stdout)
    except subprocess.TimeoutExpired:
        raise GA4Error("The GA4 HTTPS request exceeded its deadline.") from None
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise GA4Error("Could not complete the GA4 HTTPS request.") from None
    if not ok:
        raise GA4Error(result)
    return result


def _worker():
    # Only errors generated by request_report cross this boundary.
    args = json.load(sys.stdin)
    try:
        result = True, request_report(*args)
    except GA4Error as error:
        result = False, str(error)
    json.dump(result, sys.stdout)


def _numeric_id(value, field):
    if type(value) is int and 0 < value < 10**20:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(ID_PATTERN, value):
        raise GA4Error(f"Firebase Analytics requires a numeric {field}.")
    return value


def read_daily_active_users(source, options):
    """Read GA4 daily active users into a DataFrame with nullable counts."""
    import pandas as pd

    from trellum.data.resolvers import _load_dotenv_once

    if options.keys() - {"start", "end"}:
        raise GA4Error("Firebase Analytics accepts only the start and end read options.")
    if source.keys() - {"name", "type", "description", "property_id", "stream_id", "credentials", "local_env", "runtime_binding"}:
        raise GA4Error("Unsupported Firebase Analytics source configuration. Set IDs and a local credential prefix.")
    credentials = source.get("credentials", {})
    if not isinstance(credentials, dict) or credentials.keys() - {"local"}:
        raise GA4Error("Firebase Analytics credentials must specify a local environment prefix.")
    prefix = credentials.get("local", source.get("local_env"))
    if not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", prefix):
        raise GA4Error("Set credentials.local to the Firebase Analytics environment prefix.")

    property_id = _numeric_id(source.get("property_id"), "property_id")
    stream_id = _numeric_id(source.get("stream_id"), "stream_id")
    start, end, days = date_window(options.get("start"), options.get("end"))
    try:
        _load_dotenv_once()
        credentials_json = os.getenv(f"{prefix}_CREDENTIALS_JSON")
    except (ValueError, OSError):
        raise GA4Error("Could not resolve the Firebase Analytics environment credentials.") from None
    if not credentials_json or len(credentials_json) > MAX_INPUT:
        raise GA4Error("Set Google service account JSON in the configured prefix's CREDENTIALS_JSON variable.")

    now = datetime.now(timezone.utc)
    report = _request_with_deadline(credentials_json, property_id, stream_id, start, end, days)
    zone, daily, caveats = validate_report(report, stream_id, start, now, days)
    frame = pd.DataFrame({
        "date": [day for day, _ in daily],
        "active_users": pd.array([count for _, count in daily], dtype="Int64"),
    })
    frame.attrs.update(
        property_timezone=zone,
        returned_days=int(frame["active_users"].count()),
        requested_days=days,
        quality_warnings=caveats,
    )
    for caveat in caveats:
        warnings.warn(caveat, stacklevel=4)
    return frame


def probe_firebase_analytics(info: dict) -> tuple[bool, str]:
    """Verify access and recent evidence for the configured stream in a bounded caller."""
    try:
        property_id = _numeric_id(info.get("property_id"), "property_id")
        stream_id = _numeric_id(info.get("stream_id"), "stream_id")
        start, end, days = date_window(None, None)
        now = datetime.now(timezone.utc)
        report = request_report(info.get("credentials_json"), property_id, stream_id, start, end, days)
        _, daily, _ = validate_report(report, stream_id, start, now, days)
    except GA4Error as error:
        return False, str(error)
    if all(count is None for _, count in daily):
        return False, "GA4 accepted the request but returned no recent rows for the configured stream."
    return True, "Verified GA4 property access and recent data for the configured stream."


if __name__ == "__main__":
    _worker()
