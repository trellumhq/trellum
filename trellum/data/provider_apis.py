"""Bounded read-only HTTP requests for native report providers."""

from __future__ import annotations

import csv
import http.client
import json
import re
import ssl
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone
from io import StringIO
from urllib.parse import urlencode

API_COLUMNS = {
    "appsflyer": ("date", "media_source", "installs"),
    "adjust": ("date", "network", "installs"),
    "stripe": ("invoice_id", "date", "status", "currency", "amount_paid"),
    "vercel": ("deployment_id", "date", "status"),
    "revenuecat": ("date", "active_subscriptions"),
}
_HOSTS = {
    "appsflyer": "hq.appsflyer.com",
    "adjust": "automate.adjust.com",
    "stripe": "api.stripe.com",
    "vercel": "api.vercel.com",
    "revenuecat": "api.revenuecat.com",
}
_REQUIRED_CONFIG = {
    "appsflyer": ("app_id",),
    "adjust": ("app_token",),
    "stripe": (),
    "vercel": ("project_id",),
    "revenuecat": ("project_id",),
}
_IDENTIFIER = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}"
_BEARER_PATTERN = r"[A-Za-z0-9._~+/-]{1,4096}={0,2}"
_MAX_BYTES = 2 * 1024 * 1024
_MAX_ROWS = 5_000
_PAGE_SIZE = 100
_MAX_PAGES = 5
_TIMEOUT = 8
_FORMAT_ERROR = "The provider returned an unexpected response."
_SIZE_ERROR = "The provider read exceeded its limit. Request a shorter date range."


class ProviderAPIError(ValueError):
    """An expected provider failure with a message safe to display."""


def validate_api(kind: str, info: Mapping) -> None:
    """Check the flat connection fields without making a network request."""
    required = _REQUIRED_CONFIG.get(kind)
    if required is None:
        raise ProviderAPIError("Unsupported API provider.")
    optional = ("team_id",) if kind == "vercel" else ()
    if not isinstance(info, Mapping) or set(info).difference((*required, *optional, "access_token")):
        raise ProviderAPIError("Unexpected provider configuration field.")
    for field in required + optional:
        if field in optional and field not in info:
            continue
        value = info.get(field)
        if not isinstance(value, str) or not re.fullmatch(_IDENTIFIER, value):
            raise ProviderAPIError(f"Provide a valid {field}.")
    token = info.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(_BEARER_PATTERN, token):
        raise ProviderAPIError("Provide a valid provider access_token.")
    if kind == "stripe" and not re.fullmatch(r"rk_(?:live|test)_[A-Za-z0-9]+", token):
        raise ProviderAPIError("Provide a Stripe restricted API key with invoice read permission.")


def _date(value: object, message: str) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ProviderAPIError(message)


def api_dates(options: Mapping) -> tuple[date, date]:
    """Resolve an inclusive UTC date range with a seven-day default."""
    if not isinstance(options, Mapping) or set(options).difference(("start", "end")):
        raise ProviderAPIError("Only start and end are supported for provider reads.")
    today = datetime.now(timezone.utc).date()
    message = "Provider dates must use YYYY-MM-DD."
    start = _date(options["start"], message) if "start" in options else None
    end = _date(options["end"], message) if "end" in options else None
    earliest = date(1970, 1, 1)
    if any(day is not None and not earliest <= day <= today for day in (start, end)):
        raise ProviderAPIError("Provider dates must be between 1970-01-01 and today (UTC).")
    if end is None:
        end = start + timedelta(days=min(6, (today - start).days)) if start else today - timedelta(days=1)
    if start is None:
        start = max(earliest, end - timedelta(days=6))
    if not 0 <= (end - start).days < 31:
        raise ProviderAPIError("Request an inclusive date range of 1 to 31 days.")
    return start, end


def _get(kind: str, path: str, query: dict, token: str, *, csv_response: bool = False) -> bytes:
    # HTTPSConnection uses a direct TLS connection and never follows Location.
    # An explicit context avoids the default context's SSLKEYLOGFILE support.
    connection = None
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        connection = http.client.HTTPSConnection(_HOSTS[kind], timeout=_TIMEOUT, context=context)
        connection.request(
            "GET",
            f"{path}?{urlencode(query)}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "text/csv" if csv_response else "application/json",
                "Accept-Encoding": "identity",
            },
        )
        with connection.getresponse() as response:
            if response.status in (401, 403):
                raise ProviderAPIError("The provider rejected the credentials or read permission.")
            if response.status == 429:
                raise ProviderAPIError("The provider rate limit was reached.")
            if response.status in (408, 504):
                raise ProviderAPIError("The provider request timed out.")
            if response.status == 204 and kind == "adjust":
                return b'{"rows":[]}'
            if response.status != 200:
                raise ProviderAPIError("The provider could not complete the read.")
            if response.length is not None and response.length > _MAX_BYTES:
                raise ProviderAPIError(_SIZE_ERROR)
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ProviderAPIError(_FORMAT_ERROR)
            declared_size = response.length
            body = response.read(_MAX_BYTES + 1)
            if len(body) > _MAX_BYTES:
                raise ProviderAPIError(_SIZE_ERROR)
            if declared_size is not None and len(body) != declared_size:
                raise ProviderAPIError(_FORMAT_ERROR)
            return body
    except TimeoutError:
        raise ProviderAPIError("The provider request timed out.") from None
    except (OSError, http.client.HTTPException):
        raise ProviderAPIError("The provider connection failed.") from None
    finally:
        if connection is not None:
            connection.close()


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ProviderAPIError(_FORMAT_ERROR)
    return value


def _json(kind: str, path: str, query: dict, token: str) -> dict:
    body = _get(kind, path, query, token)
    try:
        return _object(json.loads(body))
    except (ValueError, RecursionError):
        raise ProviderAPIError(_FORMAT_ERROR) from None


def _rows(data: dict, field: str, limit: int = _MAX_ROWS) -> list:
    rows = data.get(field)
    if not isinstance(rows, list):
        raise ProviderAPIError(_FORMAT_ERROR)
    if len(rows) > limit:
        raise ProviderAPIError(_SIZE_ERROR)
    return rows


def _integer(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ProviderAPIError(_FORMAT_ERROR)
    return value


def _integer_or_digits(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    return _integer(value)


def _text(value: object, pattern: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ProviderAPIError(_FORMAT_ERROR)
    return value


def _inside(day: date, start: date, end: date) -> str:
    if not start <= day <= end:
        raise ProviderAPIError(_FORMAT_ERROR)
    return day.isoformat()


def _date_field(value: object, start: date, end: date) -> str:
    return _inside(_date(value, _FORMAT_ERROR), start, end)


def _timestamp_day(value: object, start: date, end: date, *, scale: int = 1) -> str:
    seconds = _integer(value) // scale
    if not _unix_start(start) <= seconds < _unix_start(end + timedelta(days=1)):
        raise ProviderAPIError(_FORMAT_ERROR)
    return datetime.fromtimestamp(seconds, timezone.utc).date().isoformat()


def _unix_start(day: date) -> int:
    return int(datetime.combine(day, time.min, timezone.utc).timestamp())


def _appsflyer(info: Mapping, start: date, end: date) -> list[dict]:
    # The direct aggregate endpoint returns the CSV without a report redirect.
    body = _get(
        "appsflyer", f"/export/{info['app_id']}/partners_by_date_report/v5",
        {"from": start, "to": end}, info["access_token"], csv_response=True,
    )
    totals = defaultdict(int)
    try:
        reader = csv.reader(StringIO(body.decode("utf-8-sig"), newline=""), strict=True)
        headers = next(reader, [])
        source_header = "Media Source (pid)" if "Media Source (pid)" in headers else "Media Source"
        columns = ("Date", source_header, "Installs")
        if any(headers.count(column) != 1 for column in columns):
            raise ProviderAPIError(_FORMAT_ERROR)
        date_col, source_col, installs_col = (headers.index(column) for column in columns)
        for row_number, row in enumerate(reader, 1):
            if row_number > _MAX_ROWS:
                raise ProviderAPIError(_SIZE_ERROR)
            if len(row) != len(headers):
                raise ProviderAPIError(_FORMAT_ERROR)
            day = _date_field(row[date_col], start, end)
            source = _text(row[source_col], r"[^\x00-\x1f\x7f]{1,255}")
            totals[day, source] = _integer(totals[day, source] + _integer_or_digits(row[installs_col]))
    except (csv.Error, UnicodeError):
        raise ProviderAPIError(_FORMAT_ERROR) from None
    return [
        {"date": day, "media_source": source, "installs": installs}
        for (day, source), installs in sorted(totals.items())
    ]


def _adjust(info: Mapping, start: date, end: date) -> list[dict]:
    data = _json(
        "adjust", "/reports-service/report",
        {
            "app_token__in": info["app_token"],
            "date_period": f"{start}:{end}",
            "dimensions": "day,network",
            "metrics": "installs",
            "utc_offset": "+00:00",
            "format_dates": "false",
        },
        info["access_token"],
    )
    if data.get("pagination") is not None:
        raise ProviderAPIError(_SIZE_ERROR)
    if data.get("warnings"):
        raise ProviderAPIError("Adjust returned a warning. Check the report in Adjust.")
    return [
        {
            "date": _date_field(row.get("day"), start, end),
            "network": _text(row.get("network"), r"[^\x00-\x1f\x7f]{1,255}"),
            "installs": _integer_or_digits(row.get("installs")),
        }
        for row in map(_object, _rows(data, "rows"))
    ]


def _stripe(info: Mapping, start: date, end: date) -> list[dict]:
    query = {
        "created[gte]": _unix_start(start),
        "created[lt]": _unix_start(end + timedelta(days=1)),
        "limit": _PAGE_SIZE,
    }
    rows = []
    seen = set()
    for _ in range(_MAX_PAGES):
        data = _json("stripe", "/v1/invoices", query, info["access_token"])
        has_more = data.get("has_more")
        if type(has_more) is not bool:
            raise ProviderAPIError(_FORMAT_ERROR)
        page = _rows(data, "data", _PAGE_SIZE)
        for row in map(_object, page):
            invoice_id = _text(row.get("id"), r"in_[A-Za-z0-9_]{1,251}")
            if invoice_id in seen:
                raise ProviderAPIError(_FORMAT_ERROR)
            seen.add(invoice_id)
            rows.append({
                "invoice_id": invoice_id,
                "date": _timestamp_day(row.get("created"), start, end),
                "status": _text(row.get("status"), r"draft|open|paid|uncollectible|void"),
                "currency": _text(row.get("currency"), r"[a-z]{3}"),
                "amount_paid": _integer(row.get("amount_paid")),
            })
        if not has_more:
            return rows
        if not page:
            raise ProviderAPIError(_FORMAT_ERROR)
        query["starting_after"] = rows[-1]["invoice_id"]
    raise ProviderAPIError(_SIZE_ERROR)


def _vercel(info: Mapping, start: date, end: date) -> list[dict]:
    query = {
        "projectId": info["project_id"],
        "target": "production",
        "since": _unix_start(start) * 1000 - 1,
        "until": _unix_start(end + timedelta(days=1)) * 1000,
        "limit": _PAGE_SIZE,
    }
    if "team_id" in info:
        query["teamId"] = info["team_id"]
    rows = []
    seen = set()
    for _ in range(_MAX_PAGES):
        data = _json("vercel", "/v7/deployments", query, info["access_token"])
        pagination = _object(data.get("pagination"))
        if "next" not in pagination:
            raise ProviderAPIError(_FORMAT_ERROR)
        page = _rows(data, "deployments", _PAGE_SIZE)
        for row in map(_object, page):
            deployment_id = _text(row.get("uid"), r"dpl_[A-Za-z0-9_]{1,250}")
            if row.get("target") != "production" or deployment_id in seen:
                raise ProviderAPIError(_FORMAT_ERROR)
            seen.add(deployment_id)
            created = _integer_or_digits(row.get("created", row.get("createdAt")))
            rows.append({
                "deployment_id": deployment_id,
                "date": _timestamp_day(created, start, end, scale=1000),
                "status": _text(row.get("readyState", row.get("state")), r"[A-Z_]{1,40}"),
            })
        cursor = pagination["next"]
        if cursor is None:
            return rows
        cursor = _integer_or_digits(cursor)
        if not page or not query["since"] < cursor < query["until"]:
            raise ProviderAPIError(_FORMAT_ERROR)
        query["until"] = cursor
    raise ProviderAPIError(_SIZE_ERROR)


def _revenuecat(info: Mapping, start: date, end: date) -> list[dict]:
    # Realtime, unsegmented charts use named fields, as in RevenueCat's CLI.
    # The generic OpenAPI schema also covers positional rows from other modes.
    data = _json(
        "revenuecat", f"/v2/projects/{info['project_id']}/charts/actives",
        {"start_date": start, "end_date": end, "resolution": "0", "realtime": "true"},
        info["access_token"],
    )
    if data.get("resolution") != "day":
        raise ProviderAPIError(_FORMAT_ERROR)
    counts = {}
    for point in map(_object, _rows(data, "values", (end - start).days + 1)):
        seconds = _integer(point.get("cohort"))
        day = _timestamp_day(seconds, start, end)
        measure = point.get("measure")
        incomplete = point.get("incomplete", False)
        if seconds % 86_400 or day in counts or type(measure) not in (int, float) or measure != 0:
            raise ProviderAPIError(_FORMAT_ERROR)
        if type(incomplete) is not bool:
            raise ProviderAPIError(_FORMAT_ERROR)
        if incomplete:
            raise ProviderAPIError("RevenueCat returned incomplete chart data. Request completed days.")
        value = point.get("value")
        if type(value) is float and value.is_integer():
            value = int(value)
        counts[day] = _integer(value)
    return [{"date": day, "active_subscriptions": value} for day, value in sorted(counts.items())]


_READERS = {
    "appsflyer": _appsflyer,
    "adjust": _adjust,
    "stripe": _stripe,
    "vercel": _vercel,
    "revenuecat": _revenuecat,
}


def fetch_api(kind: str, info: Mapping, options: Mapping) -> list[dict]:
    """Fetch one bounded UTC date window and project the documented columns."""
    validate_api(kind, info)
    start, end = api_dates(options)
    rows = _READERS[kind](info, start, end)
    token = info["access_token"]
    if any(token in value for row in rows for value in row.values() if isinstance(value, str)):
        raise ProviderAPIError(_FORMAT_ERROR)
    return rows
