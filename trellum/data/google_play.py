"""Google Play Console monthly country export using Cloud Storage."""

from __future__ import annotations

import csv
import http.client
import io
import re
from datetime import date
from urllib.parse import quote

from trellum.data.firebase_analytics import (
    MAX_INPUT,
    TIMEOUT,
    TOKEN_PATTERN,
    GA4Error,
    _token_request,
    validate_service_account,
)

HOST = "storage.googleapis.com"
SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"
MAX_REPORT = 4 * 1024 * 1024
PACKAGE = r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+"
BUCKET = r"pubsite_prod_(?:rev_)?[0-9]{1,40}"
BUCKET_LOCATION = rf"(?P<bucket>{BUCKET})|gs://(?P<gs_bucket>{BUCKET})(?:/[^\x00-\x1f\x7f]*)?"
COUNTRY = r"[A-Z]{2}"
COUNT = r"[0-9]{1,19}"
MONTH = r"[0-9]{4}-[0-9]{2}"
DAY = rf"{MONTH}-[0-9]{{2}}"
FIELDS = ("Date", "Package name", "Country", "Store listing acquisitions",
          "Store listing visitors", "Store listing conversion rate")


class GooglePlayError(RuntimeError):
    """A message safe to print without provider details."""


def report_rows(payload, package, day):
    """Yield validated (day, country, visitors, acquisitions) rows."""
    try:
        encoding = "utf-16" if payload.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        rows = csv.reader(io.StringIO(payload.decode(encoding), newline=""), strict=True)
        headers = ["Country" if field == "Country/region" else field for field in next(rows, [])]
        if len(headers) != len(FIELDS) or set(headers) != set(FIELDS):
            raise ValueError
        columns = [headers.index(field) for field in FIELDS]
        seen = set()
        for row in rows:
            if len(row) != len(FIELDS):
                raise ValueError
            raw_day, app, region, acquisitions, visitors, rate = (row[index] for index in columns)
            if not re.fullmatch(DAY, raw_day):
                raise ValueError
            row_day = date.fromisoformat(raw_day)
            key = row_day, region
            if (app != package or (row_day.year, row_day.month) != (day.year, day.month)
                    or not re.fullmatch(COUNTRY, region) or key in seen
                    or not all(re.fullmatch(COUNT, count) for count in (visitors, acquisitions))
                    or not re.fullmatch(r"(?:0(?:\.[0-9]{1,30})?|1(?:\.0{1,30})?)", rate)):
                raise ValueError
            seen.add(key)
            yield row_day, region, int(visitors), int(acquisitions)
    except (ValueError, csv.Error):
        raise GooglePlayError("Invalid or ambiguous Store Performance country CSV. Check the export, app, and month.") from None


def download_report(credentials_json, bucket, package, day):
    from google.auth.exceptions import GoogleAuthError

    try:
        credentials = validate_service_account(credentials_json).with_scopes([SCOPE])
        credentials.refresh(_token_request)
        token = credentials.token
        if not isinstance(token, str) or len(token) > MAX_INPUT or not re.fullmatch(TOKEN_PATTERN, token):
            raise ValueError
    except (GA4Error, GoogleAuthError, OSError, http.client.HTTPException, AttributeError,
            KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise GooglePlayError("Could not authenticate the Google service account. Check the JSON key.") from None

    month = f"{day.year:04d}{day.month:02d}"
    object_name = f"stats/store_performance/store_performance_{package}_{month}_country.csv"
    route = f"/storage/v1/b/{bucket}/o/{quote(object_name, safe='')}?alt=media"
    connection = http.client.HTTPSConnection(HOST, timeout=TIMEOUT)
    try:
        connection.request("GET", route, headers={"Authorization": f"Bearer {token}"})
        with connection.getresponse() as response:
            if response.status in (401, 403):
                raise GooglePlayError("Google denied access to the report. Check Play Console permissions.")
            if response.status == 404:
                raise GooglePlayError("Google did not find the requested monthly country report.")
            if response.status != 200:
                raise GooglePlayError("Google could not return the monthly country report.")
            length = response.getheader("Content-Length")
            if length is not None and not re.fullmatch(COUNT, length):
                raise GooglePlayError("Google returned an invalid report length.")
            if length is not None and int(length) > MAX_REPORT:
                raise GooglePlayError("The monthly country report exceeded the size limit.")
            payload = response.read(MAX_REPORT + 1)
            if len(payload) > MAX_REPORT:
                raise GooglePlayError("The monthly country report exceeded the size limit.")
            if length is not None and len(payload) != int(length):
                raise GooglePlayError("Google returned an incomplete report.")
        return payload
    except (OSError, http.client.HTTPException):
        raise GooglePlayError("Could not download the report over HTTPS.") from None
    finally:
        connection.close()
