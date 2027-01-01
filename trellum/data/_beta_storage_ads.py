"""Fixed-endpoint readers for a single S3 CSV and Google Ads campaign metrics."""

from __future__ import annotations

import csv
import http.client
import io
import json
import re
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from trellum.data.firebase_analytics import (
    MAX_INPUT,
    TOKEN_PATTERN,
    _token_request,
    validate_service_account,
)

MAX_BYTES = 4 * 1024 * 1024
MAX_ROWS = 10_000
ADS_COLUMNS = ("date", "campaign_id", "campaign_name", "currency_code", "cost_micros", "clicks", "impressions")
ADS_SCOPE = "https://www.googleapis.com/auth/adwords"
ADS_HOST = "googleads.googleapis.com"
ADS_VERSION = "v26"


class BetaReadError(RuntimeError):
    """A provider read failure safe to display."""


def aws_region(value):
    from botocore.session import Session

    session = Session()
    for partition in ("aws", "aws-cn", "aws-us-gov"):
        if value in session.get_available_regions("s3", partition_name=partition):
            return "amazonaws.com.cn" if partition == "aws-cn" else "amazonaws.com"
    raise BetaReadError("Set the AWS region of a supported Amazon S3 bucket.")


def read_s3(info):
    from boto3.session import Session
    from botocore.config import Config
    from botocore.exceptions import ClientError

    suffix = aws_region(info["region"])
    host = f"s3.{info['region']}.{suffix}"
    with closing(Session().client(
        "s3",
        region_name=info["region"],
        endpoint_url=f"https://{host}",
        aws_access_key_id=info["aws_access_key_id"],
        aws_secret_access_key=info["aws_secret_access_key"],
        aws_session_token=info.get("aws_session_token"),
        config=Config(
            signature_version="s3v4",
            connect_timeout=5,
            read_timeout=8,
            retries={"total_max_attempts": 1},
            proxies={},
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )) as client:
        attempted = False

        def guard_request(request, **_):
            nonlocal attempted
            target = urlsplit(request.url)
            if attempted or request.method != "GET" or target.scheme != "https" or target.netloc != host:
                raise BetaReadError("Amazon S3 redirected the request. Check the bucket region.")
            attempted = True

        # SDK region recovery can try a HEAD request before retrying GET.
        client.meta.events.register_first("before-send.s3", guard_request)
        try:
            result = client.get_object(Bucket=info["bucket"], Key=info["object_key"])
        except ClientError as error:
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status in (301, 302, 307, 308) or error.response.get("Error", {}).get("Code") == "AuthorizationHeaderMalformed":
                raise BetaReadError("Amazon S3 redirected the request. Check the bucket region.") from None
            if status in (401, 403):
                raise BetaReadError("Amazon S3 denied access. Check the credentials and GetObject permission.") from None
            if status == 404:
                raise BetaReadError("Amazon S3 did not find the configured object.") from None
            raise BetaReadError("Amazon S3 could not return the configured object.") from None
        body = result["Body"]
        try:
            length = result.get("ContentLength")
            if type(length) is not int or length < 0:
                raise BetaReadError("Amazon S3 returned an invalid object length.")
            if length > MAX_BYTES:
                raise BetaReadError("The Amazon S3 CSV exceeded the size limit.")
            payload = body.read(MAX_BYTES + 1)
            if len(payload) != length:
                raise BetaReadError("Amazon S3 returned an incomplete CSV object.")
        finally:
            body.close()
    return csv_table(payload)


def csv_table(payload):
    """Parse a bounded UTF-8 CSV without numeric or missing-value coercion."""
    if len(payload) > MAX_BYTES:
        raise BetaReadError("The Amazon S3 CSV exceeded the size limit.")
    try:
        reader = csv.reader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
        headers = next(reader, [])
        if (
            not 1 <= len(headers) <= 128
            or len(set(headers)) != len(headers)
            or any(not name.strip() or len(name) > 128 or "\x00" in name for name in headers)
        ):
            raise ValueError
        rows = []
        for record in reader:
            if len(rows) == MAX_ROWS:
                raise BetaReadError("The Amazon S3 CSV exceeded the row limit.")
            if len(record) != len(headers) or any("\x00" in cell for cell in record):
                raise ValueError
            rows.append(dict(zip(headers, record)))
    except (ValueError, csv.Error):
        raise BetaReadError("The Amazon S3 object must be a UTF-8 CSV with unique non-empty headers and consistent rows.") from None
    return headers, rows


def ads_window(options, today=None):
    if options.keys() - {"start", "end"}:
        raise ValueError("Google Ads accepts only start and end read options.")
    if not options:
        today = today or datetime.now(timezone.utc).date()
        end = today - timedelta(days=1)
        return (end - timedelta(days=6)).isoformat(), end.isoformat()
    try:
        start, end = (
            value.isoformat() if type(value) is date else value
            for value in (options["start"], options["end"])
        )
        if not all(isinstance(item, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", item) for item in (start, end)):
            raise ValueError
        if not 0 <= (date.fromisoformat(end) - date.fromisoformat(start)).days < 31:
            raise ValueError
    except (KeyError, ValueError):
        raise ValueError("Provide both Google Ads dates as YYYY-MM-DD for a window of 1 to 31 consecutive days.") from None
    return start, end


def read_ads(info, start, end):
    credentials = validate_service_account(info["credentials_json"]).with_scopes([ADS_SCOPE])
    try:
        credentials.refresh(_token_request)
        token = credentials.token
        if not isinstance(token, str) or len(token) > MAX_INPUT or not re.fullmatch(TOKEN_PATTERN, token):
            raise ValueError
    except Exception:
        raise BetaReadError("Could not authenticate the Google Ads service account. Check the JSON key.") from None
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if info.get("login_customer_id"):
        headers["login-customer-id"] = info["login_customer_id"]
    query = (
        "SELECT segments.date, campaign.id, campaign.name, customer.currency_code, "
        "metrics.cost_micros, metrics.clicks, metrics.impressions FROM campaign "
        f"WHERE segments.date BETWEEN '{start}' AND '{end}' "
        "ORDER BY segments.date, campaign.id"
    )
    route = f"/{ADS_VERSION}/customers/{info['customer_id']}/googleAds:search"
    payload = ads_request(route, headers, query)
    return ADS_COLUMNS, ads_rows(payload, start, end)


def ads_request(route, headers, query):
    connection = http.client.HTTPSConnection(ADS_HOST, timeout=8)
    try:
        connection.request("POST", route, json.dumps({"query": query}), headers)
        with connection.getresponse() as response:
            if response.status in (401, 403):
                raise BetaReadError("Google Ads denied access. Check the account role and the Google Cloud project's API access.")
            if response.status == 429:
                raise BetaReadError("Google Ads rate limited the request.")
            if response.status != 200:
                raise BetaReadError("Google Ads could not return the campaign report. Check the customer and manager IDs.")
            payload = response.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES:
            raise BetaReadError("The Google Ads response exceeded the size limit. Narrow the date window.")
        return json.loads(payload)
    except (ValueError, OSError, http.client.HTTPException, RecursionError):
        raise BetaReadError("Could not fetch a valid campaign report over HTTPS.") from None
    finally:
        connection.close()


def ads_rows(payload, start, end):
    try:
        if not isinstance(payload, dict):
            raise ValueError
        if payload.get("nextPageToken"):
            raise BetaReadError("The Google Ads result exceeded the row limit. Narrow the date window.")
        if "results" not in payload and not isinstance(payload.get("fieldMask"), str):
            raise ValueError
        found = payload.get("results", [])
        if not isinstance(found, list) or len(found) > MAX_ROWS:
            raise ValueError
        rows = []
        seen = set()
        for result in found:
            day = result["segments"]["date"]
            if date.fromisoformat(day).isoformat() != day or not start <= day <= end:
                raise ValueError
            campaign = result["campaign"]
            customer = result["customer"]
            campaign_id, campaign_name = campaign["id"], campaign["name"]
            currency_code = customer["currencyCode"]
            if (
                not isinstance(campaign_id, str)
                or not re.fullmatch(r"[0-9]{1,19}", campaign_id)
                or not isinstance(campaign_name, str)
                or not isinstance(currency_code, str)
                or not re.fullmatch(r"[A-Z]{3}", currency_code)
            ):
                raise ValueError
            grain = day, campaign_id
            if grain in seen:
                raise ValueError
            seen.add(grain)
            metrics = result.get("metrics", {})
            # Proto JSON can omit fields whose value is zero.
            counts = []
            for key in ("costMicros", "clicks", "impressions"):
                value = metrics.get(key, "0")
                if type(value) is int:
                    value = str(value)
                if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,19}", value):
                    raise ValueError
                count = int(value)
                if count > 2**63 - 1:
                    raise ValueError
                counts.append(count)
            rows.append(dict(zip(ADS_COLUMNS, (day, campaign_id, campaign_name, currency_code, *counts))))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise BetaReadError("Google Ads returned an invalid campaign report.") from None
    return rows
