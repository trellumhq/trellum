"""Contract tests for the five native HTTP readers, without network access."""

import http.client
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from trellum.data import provider_apis as api

TOKEN = "fixture-secret-token"
OPTIONS = {"start": "2025-01-01", "end": date(2025, 1, 2)}
FIRST_DAY = 1735689600
CONFIG = {
    "appsflyer": {"access_token": TOKEN, "app_id": "com.example.mobile"},
    "adjust": {"access_token": TOKEN, "app_token": "fixtureapp"},
    "stripe": {"access_token": "rk_test_fixture"},
    "vercel": {"access_token": TOKEN, "project_id": "prj_fixture", "team_id": "team_fixture"},
    "revenuecat": {"access_token": TOKEN, "project_id": "projfixture"},
}


@pytest.fixture
def transport(monkeypatch):
    connection_factory = MagicMock()
    monkeypatch.setattr(api.http.client, "HTTPSConnection", connection_factory)
    connection = connection_factory.return_value
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.length = None
    response.getheader.return_value = "identity"
    return connection_factory, connection, response


@pytest.mark.parametrize(
    "kind,host,path,query,body,expected",
    [
        (
            "appsflyer", "hq.appsflyer.com",
            "/export/com.example.mobile/partners_by_date_report/v5",
            {"from": "2025-01-01", "to": "2025-01-02"},
            b"\xef\xbb\xbfDate,Media Source,Campaign,Installs\r\n"
            b"2025-01-01,Organic,Campaign A,4\r\n"
            b"2025-01-01,Organic,Campaign B,3\r\n",
            [{"date": "2025-01-01", "media_source": "Organic", "installs": 7}],
        ),
        (
            "adjust", "automate.adjust.com", "/reports-service/report",
            {
                "app_token__in": "fixtureapp", "date_period": "2025-01-01:2025-01-02",
                "dimensions": "day,network", "metrics": "installs",
                "utc_offset": "+00:00", "format_dates": "false",
            },
            {"rows": [{"day": "2025-01-01", "network": "Organic", "installs": "7"}]},
            [{"date": "2025-01-01", "network": "Organic", "installs": 7}],
        ),
        (
            "stripe", "api.stripe.com", "/v1/invoices",
            {"created[gte]": str(FIRST_DAY), "created[lt]": str(FIRST_DAY + 2 * 86400), "limit": "100"},
            {
                "has_more": False,
                "data": [{
                    "id": "in_fixture", "created": FIRST_DAY, "status": "paid", "currency": "eur",
                    "amount_paid": 500, "customer_email": "customer@example.test",
                }],
            },
            [{
                "invoice_id": "in_fixture", "date": "2025-01-01",
                "status": "paid", "currency": "eur", "amount_paid": 500,
            }],
        ),
        (
            "vercel", "api.vercel.com", "/v7/deployments",
            {
                "projectId": "prj_fixture", "teamId": "team_fixture", "target": "production",
                "since": str(FIRST_DAY * 1000 - 1), "until": str((FIRST_DAY + 2 * 86400) * 1000),
                "limit": "100",
            },
            {
                "deployments": [{
                    "uid": "dpl_fixture", "created": str(FIRST_DAY * 1000), "target": "production",
                    "readyState": "READY", "creator": {"email": "creator@example.test"},
                }],
                "pagination": {"next": None, "count": 1},
            },
            [{"deployment_id": "dpl_fixture", "date": "2025-01-01", "status": "READY"}],
        ),
        (
            "revenuecat", "api.revenuecat.com", "/v2/projects/projfixture/charts/actives",
            {"start_date": "2025-01-01", "end_date": "2025-01-02", "resolution": "0", "realtime": "true"},
            {
                "object": "chart_data", "resolution": "day",
                "values": [
                    {"cohort": FIRST_DAY, "measure": 0.0, "value": 12.0},
                    {"cohort": FIRST_DAY + 86_400, "measure": 0, "value": 0, "incomplete": False},
                ],
            },
            [{"date": "2025-01-01", "active_subscriptions": 12},
             {"date": "2025-01-02", "active_subscriptions": 0}],
        ),
    ],
)
def test_provider_read_projects_only_documented_columns(
    transport, monkeypatch, kind, host, path, query, body, expected,
):
    factory, connection, response = transport
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example.test")
    monkeypatch.setenv("SSLKEYLOGFILE", "/invalid/ambient-keylog")
    response.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()

    assert api.fetch_api(kind, CONFIG[kind], OPTIONS) == expected
    assert tuple(expected[0]) == api.API_COLUMNS[kind]
    assert factory.call_args.args == (host,)
    assert 0 < factory.call_args.kwargs["timeout"] <= 10
    context = factory.call_args.kwargs["context"]
    assert context.check_hostname and context.keylog_filename is None
    method, url = connection.request.call_args.args
    assert method == "GET"
    target = urlsplit(url)
    assert (target.scheme, target.netloc, target.path) == ("", "", path)
    assert parse_qs(target.query) == {key: [value] for key, value in query.items()}
    assert CONFIG[kind]["access_token"] not in url
    headers = connection.request.call_args.kwargs["headers"]
    assert headers["Authorization"] == f"Bearer {CONFIG[kind]['access_token']}"
    connection.close.assert_called_once()


@pytest.mark.parametrize(
    "kind,changes,match",
    [
        ("appsflyer", {"app_id": "../another"}, "app_id"),
        ("adjust", {"app_token": "app1,app2"}, "app_token"),
        ("stripe", {"access_token": "sk_live_all_access"}, "restricted"),
        ("vercel", {"access_token": "value\r\nX-Header: value"}, "access_token"),
        ("vercel", {"team_id": ""}, "team_id"),
        ("revenuecat", {"project_id": "https://other.example.test"}, "project_id"),
        ("revenuecat", {"host": "https://other.example.test"}, "Unexpected"),
    ],
)
def test_invalid_connection_rejected_offline(transport, kind, changes, match):
    with pytest.raises(api.ProviderAPIError, match=match) as error:
        api.fetch_api(kind, CONFIG[kind] | changes, OPTIONS)
    for value in changes.values():
        if value:
            assert value not in str(error.value)
    transport[0].assert_not_called()


def test_default_and_partial_dates():
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    assert api.api_dates({}) == (yesterday - timedelta(days=6), yesterday)
    assert api.api_dates({"end": "2025-01-07"}) == (date(2025, 1, 1), date(2025, 1, 7))
    assert api.api_dates({"start": "2025-01-01"}) == (date(2025, 1, 1), date(2025, 1, 7))


@pytest.mark.parametrize(
    "options",
    [
        {"start": "20250101"}, {"start": "2025-02-29"},
        {"start": datetime(2025, 1, 1)}, {"start": "9999-12-31"}, {"end": "0001-01-01"},
        {"start": "2025-01-02", "end": "2025-01-01"},
        {"start": "2025-01-01", "end": "2025-02-01"}, {"url": "https://other.example.test"},
    ],
)
def test_invalid_date_window_does_not_connect(transport, options):
    with pytest.raises(api.ProviderAPIError):
        api.fetch_api("adjust", CONFIG["adjust"], options)
    transport[0].assert_not_called()


@pytest.mark.parametrize("status", [302, 401, 403, 429, 500, 504])
def test_unsuccessful_responses_never_read_body_or_follow_redirect(transport, status):
    factory, connection, response = transport
    response.status = status
    response.getheader.return_value = "https://other.example.test/?token=" + TOKEN
    response.read.return_value = TOKEN.encode()
    with pytest.raises(api.ProviderAPIError) as error:
        api.fetch_api("appsflyer", CONFIG["appsflyer"], OPTIONS)
    assert TOKEN not in str(error.value)
    response.read.assert_not_called()
    factory.assert_called_once()
    connection.request.assert_called_once()
    connection.close.assert_called_once()


@pytest.mark.parametrize(
    "network_error,message",
    [
        (TimeoutError(TOKEN), "timed out"),
        (http.client.IncompleteRead(TOKEN.encode()), "connection failed"),
        (OSError(TOKEN), "connection failed"),
    ],
)
def test_transport_errors_are_sanitized_and_connection_closed(transport, network_error, message):
    _, connection, response = transport
    response.read.side_effect = network_error
    with pytest.raises(api.ProviderAPIError, match=message) as error:
        api.fetch_api("adjust", CONFIG["adjust"], OPTIONS)
    assert TOKEN not in str(error.value)
    connection.close.assert_called_once()


@pytest.mark.parametrize(
    "kind,body,match",
    [
        ("appsflyer", b"Date,Media Source\n2025-01-01,Organic\n", "unexpected"),
        ("appsflyer", b"Date,Media Source,Installs\n2025-01-01,Organic,not-counted\n", "unexpected"),
        ("adjust", b'{"rows":[],"pagination":{"next":"https://other.example.test/"}}', "limit"),
        ("adjust", b'{"rows":[],"warnings":["fixture-secret-token"]}', "warning"),
        ("adjust", b'{"rows":[{"day":"2025-01-01","network":"fixture-secret-token","installs":0}]}', "unexpected"),
        ("adjust", b'{"rows":[{"day":"2026-01-01","network":"Organic","installs":false}]}', "unexpected"),
        ("stripe", b'{"data":[],"has_more":true}', "unexpected"),
        ("stripe", b'{"data":[]}', "unexpected"),
        ("vercel", b'{"deployments":[],"pagination":{"next":123}}', "unexpected"),
        ("revenuecat", b'{"resolution":"month","values":[]}', "unexpected"),
        (
            "revenuecat", b'{"resolution":"day","values":[{"cohort":1735689600,"measure":0,'
            b'"value":1,"incomplete":true}]}', "incomplete",
        ),
        (
            "revenuecat", b'{"resolution":"day","values":[{"cohort":1735689600,"measure":0,'
            b'"value":1,"incomplete":null}]}', "unexpected",
        ),
        ("revenuecat", b'{"resolution":"day","values":[[1735689600,1]]}', "unexpected"),
    ],
)
def test_unusable_results_fail_without_partial_rows(transport, kind, body, match):
    _, connection, response = transport
    response.read.return_value = body
    with pytest.raises(api.ProviderAPIError, match=match) as error:
        api.fetch_api(kind, CONFIG[kind], OPTIONS)
    assert TOKEN not in str(error.value)
    connection.request.assert_called_once()


@pytest.mark.parametrize("size,body,match", [(None, b"x" * 11, "limit"), (10, b"{}", "unexpected")])
def test_payload_bounds_and_incomplete_body(transport, monkeypatch, size, body, match):
    _, _, response = transport
    monkeypatch.setattr(api, "_MAX_BYTES", 10)
    response.length = size
    response.read.return_value = body
    with pytest.raises(api.ProviderAPIError, match=match):
        api.fetch_api("stripe", CONFIG["stripe"], OPTIONS)
    response.read.assert_called_once_with(11)


def test_adjust_empty_report(transport):
    _, _, response = transport
    response.status = 204
    assert api.fetch_api("adjust", CONFIG["adjust"], OPTIONS) == []
    response.read.assert_not_called()


def _paged_result(kind, ids, next_page):
    if kind == "stripe":
        return {
            "data": [
                {"id": f"in_{suffix}", "created": FIRST_DAY, "status": "paid",
                 "currency": "eur", "amount_paid": 500}
                for suffix in ids
            ],
            "has_more": next_page is not None,
        }
    return {
        "deployments": [
            {"uid": f"dpl_{suffix}", "created": str(FIRST_DAY * 1000), "target": "production",
             "readyState": "READY"}
            for suffix in ids
        ],
        "pagination": {"next": str(next_page) if next_page is not None else None},
    }


@pytest.mark.parametrize("kind", ["stripe", "vercel"])
def test_pagination_requests_next_page_and_preserves_filters(transport, kind):
    _, connection, response = transport
    cursor = FIRST_DAY * 1000
    response.read.side_effect = [
        json.dumps(_paged_result(kind, ["one"], cursor)).encode(),
        json.dumps(_paged_result(kind, ["two"], None)).encode(),
    ]
    rows = api.fetch_api(kind, CONFIG[kind], OPTIONS)
    id_field = api.API_COLUMNS[kind][0]
    assert [row[id_field].rsplit("_", 1)[-1] for row in rows] == ["one", "two"]
    first, second = [urlsplit(call.args[1]) for call in connection.request.call_args_list]
    assert first.path == second.path
    query = parse_qs(first.query)
    if kind == "stripe":
        query["starting_after"] = ["in_one"]
    else:
        query["until"] = [str(cursor)]
    assert parse_qs(second.query) == query


@pytest.mark.parametrize("kind", ["stripe", "vercel"])
@pytest.mark.parametrize("failure", ["repeat", "limit"])
def test_pagination_rejects_repeated_rows_and_excess_pages(transport, monkeypatch, kind, failure):
    _, connection, response = transport
    monkeypatch.setattr(api, "_MAX_PAGES", 2)
    cursor = (FIRST_DAY + 1) * 1000
    second_id = "one" if failure == "repeat" else "two"
    response.read.side_effect = [
        json.dumps(_paged_result(kind, ["one"], cursor)).encode(),
        json.dumps(_paged_result(kind, [second_id], cursor - 1)).encode(),
    ]
    match = "unexpected" if failure == "repeat" else "limit"
    with pytest.raises(api.ProviderAPIError, match=match):
        api.fetch_api(kind, CONFIG[kind], OPTIONS)
    assert connection.request.call_count == 2


def test_vercel_pagination_rejects_a_cursor_without_progress(transport):
    _, connection, response = transport
    cursor = (FIRST_DAY + 1) * 1000
    response.read.side_effect = [
        json.dumps(_paged_result("vercel", [suffix], cursor)).encode()
        for suffix in ("one", "two")
    ]
    with pytest.raises(api.ProviderAPIError, match="unexpected"):
        api.fetch_api("vercel", CONFIG["vercel"], OPTIONS)
    assert connection.request.call_count == 2


@pytest.mark.parametrize("kind", ["stripe", "vercel"])
def test_empty_page_without_continuation(transport, kind):
    response = transport[2]
    response.read.return_value = json.dumps(_paged_result(kind, [], None)).encode()
    assert api.fetch_api(kind, CONFIG[kind], OPTIONS) == []
