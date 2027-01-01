"""Focused Beta report reader tests with synthetic provider responses."""

import json
import os
from datetime import date

import pytest

from trellum import project
from trellum.data import beta_connectors as beta
from trellum.data import resolvers
from trellum.data._beta_storage_ads import (
    ADS_COLUMNS,
    BetaReadError,
    ads_rows,
    ads_window,
    csv_table,
)
from trellum.data.datasource_config import invalidate_datasource_cache
from trellum.report import ReportContext
from trellum.testing import test_firebase_analytics

account = test_firebase_analytics.account


PLAY_PAYLOAD = (
    "Date,Package name,Country/region,Store listing acquisitions,Store listing visitors,Store listing conversion rate\n"
    "2026-11-05,com.example.app,US,0,0,0\n"
    "2026-11-05,com.example.app,CA,2,20,0.1\n"
)
AWS_FIELDS = {
    "bucket": "test-beta-fixture",
    "object_key": "reports/identifier values.csv",
    "region": "eu-west-1",
    "aws_access_key_id": "AKIA" + "A" * 16,
    "aws_secret_access_key": "a" * 40,
}


@pytest.fixture
def local_project(tmp_path, monkeypatch):
    monkeypatch.setattr(project, "_project_root_override", str(tmp_path))
    monkeypatch.setattr(resolvers, "_dotenv_loaded", False)
    invalidate_datasource_cache()
    yield tmp_path
    invalidate_datasource_cache()


def context(tmp_path, sources):
    return ReportContext(config={"data_sources": sources}, slug="beta-example", output_dir=str(tmp_path))


@pytest.fixture
def isolated_worker(tmp_path, monkeypatch):
    def install(code):
        fixture = tmp_path / "synthetic_provider.py"
        fixture.write_text(
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from trellum.data import beta_connectors as beta\n"
            + code
            + "\nbeta._worker()\n"
        )
        monkeypatch.setattr(
            beta, "_WORKER_COMMAND",
            [beta.sys.executable, "-I", str(fixture), beta._WORKER_PATH],
        )
    return install


def test_native_binding_override_and_explicit_membership(local_project, monkeypatch):
    managed = {
        "type": "s3", "bucket": "managed-bucket", "object_key": "real.csv", "region": "eu-west-1",
        "credentials": {"local": "BOUND"}, "runtime_binding": True,
    }
    source_dir = local_project / "data-sources"
    source_dir.mkdir()
    (source_dir / "config.yaml").write_text(json.dumps({"sources": {"store": managed}}))
    (local_project / ".env").write_text(
        f"BOUND_AWS_ACCESS_KEY_ID={AWS_FIELDS['aws_access_key_id']}\n"
        f"BOUND_AWS_SECRET_ACCESS_KEY={AWS_FIELDS['aws_secret_access_key']}\n"
    )
    for field in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(f"BOUND_{field}", raising=False)

    def fake_fetch(kind, info, options):
        assert kind == "s3" and options == {}
        assert info["bucket"] == "managed-bucket" and info["object_key"] == "real.csv"
        assert info["aws_access_key_id"] == AWS_FIELDS["aws_access_key_id"]
        return ("item_id",), [{"item_id": "00001"}]

    monkeypatch.setattr(beta, "_read_with_deadline", fake_fetch)
    with pytest.raises(ValueError, match="not declared"):
        context(local_project, []).read_source("store")
    report = context(local_project, [{"name": "store", "type": "file", "path": "stale.csv"}])
    assert report.read_source("store").to_dict("records") == [{"item_id": "00001"}]
    assert context(local_project, ["store"]).read_source("store").to_dict("records") == [{"item_id": "00001"}]


def test_standalone_rejects_inline_secrets_and_uses_exact_prefix(local_project, monkeypatch):
    source = {"name": "data", "type": "s3", "credentials": {"local": "CHECKED"}}
    source.update({field: AWS_FIELDS[field] for field in beta.CONFIG_FIELDS["s3"]})
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", AWS_FIELDS["aws_access_key_id"])
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", AWS_FIELDS["aws_secret_access_key"])
    for field in beta.SECRET_FIELDS["s3"]:
        monkeypatch.delenv(f"CHECKED_{field.upper()}", raising=False)
    with pytest.raises(ValueError, match="access key ID"):
        context(local_project, [source]).read_source("data")
    with pytest.raises(ValueError, match="Unsupported Beta source"):
        context(local_project, [{**source, "aws_secret_access_key": "private"}]).read_source("data")


@pytest.mark.heavy
def test_ctx_google_play_runs_subprocess_and_reads_country_counts(local_project, monkeypatch, isolated_worker, account):
    isolated_worker(f"""
def download(key, bucket, package, month):
    assert json_key in key
    assert (bucket, package, month.isoformat()) == ('pubsite_prod_rev_123', 'com.example.app', '2026-11-01')
    return {PLAY_PAYLOAD!r}.encode('utf-16')
json_key = 'fixture-reader'
beta.google_play.download_report = download
""")
    monkeypatch.setenv("PLAY_CREDENTIALS_JSON", json.dumps(account))
    source = {
        "name": "store", "type": "google_play", "credentials": {"local": "PLAY"},
        "bucket": "gs://pubsite_prod_rev_123/stats/path", "package_name": "com.example.app",
    }
    frame = context(local_project, [source]).read_source("store", month="2026-11")
    assert tuple(frame.columns) == beta.PLAY_COLUMNS
    assert frame.to_dict("records") == [
        dict(zip(beta.PLAY_COLUMNS, ("2026-11-05", "US", 0, 0))),
        dict(zip(beta.PLAY_COLUMNS, ("2026-11-05", "CA", 20, 2))),
    ]


@pytest.mark.heavy
def test_ctx_google_ads_reads_actual_subprocess_without_manager(local_project, monkeypatch, isolated_worker, account):
    isolated_worker("""
import http.client
from unittest.mock import MagicMock

token, ads = MagicMock(), MagicMock()
token_response = token.getresponse.return_value.__enter__.return_value
token_response.status = 200
token_response.read.return_value = b'{"access_token":"synthetic-token","expires_in":3600}'
ads_response = ads.getresponse.return_value.__enter__.return_value
ads_response.status = 200
ads_response.read.return_value = b'{"results":[{"segments":{"date":"2026-11-05"},"campaign":{"id":"234","name":"Beta"},"customer":{"currencyCode":"USD"},"metrics":{"costMicros":"89000","impressions":"3"}}]}'

def check(method, route, payload, headers):
    assert method == 'POST'
    assert route == '/v26/customers/1234567890/googleAds:search'
    assert "BETWEEN '2026-11-05' AND '2026-11-06'" in payload
    assert headers['Authorization'] == 'Bearer synthetic-token'
    assert 'login-customer-id' not in headers and 'developer-token' not in headers

ads.request.side_effect = check
http.client.HTTPSConnection = MagicMock(side_effect=[token, ads])
""")
    monkeypatch.setenv("ADS_CREDENTIALS_JSON", json.dumps(account))
    source = {
        "name": "ads", "type": "google_ads", "credentials": {"local": "ADS"}, "customer_id": 1234567890,
    }
    frame = context(local_project, [source]).read_source("ads", start=date(2026, 11, 5), end="2026-11-06")
    assert frame.to_dict("records") == [dict(zip(ADS_COLUMNS, ("2026-11-05", "234", "Beta", "USD", 89000, 0, 3)))]


@pytest.mark.parametrize("payload", [{}, {"unexpected": True}, [], {"results": "bad"}, {"results": [{}]}])
def test_ads_rejects_malformed_success_envelope(payload):
    with pytest.raises(BetaReadError, match="invalid campaign report"):
        ads_rows(payload, "2026-11-05", "2026-11-06")


def test_ads_accepts_identifiable_empty_report():
    assert ads_rows({"fieldMask": "segments.date"}, "2026-11-05", "2026-11-06") == []
    assert ads_rows({"results": []}, "2026-11-05", "2026-11-06") == []
    assert ads_window({}, today=date(2026, 12, 1)) == ("2026-11-24", "2026-11-30")
    with pytest.raises(BetaReadError, match="row limit"):
        ads_rows({"results": [], "nextPageToken": "token-never-disclosed"}, "2026-11-05", "2026-11-06")


@pytest.mark.parametrize("payload", [b"", b"id,id\n1,2", b"id,b\n1", b"id\n\xff"])
def test_s3_rejects_malformed_csv(payload):
    with pytest.raises(BetaReadError, match="UTF-8 CSV"):
        csv_table(payload)


@pytest.mark.heavy
@pytest.mark.parametrize(("status", "detail"), [
    (200, "Verified access and data"),
    (301, "redirected the request"),
])
def test_s3_probe_executes_single_scoped_request_in_subprocess(isolated_worker, monkeypatch, status, detail):
    pytest.importorskip("boto3")
    isolated_worker(f"""
import io
import os
from botocore.awsrequest import AWSResponse
from botocore.httpsession import URLLib3Session
from urllib.parse import urlsplit

assert os.environ['AWS_CONFIG_FILE'] == os.devnull
assert os.environ['AWS_SHARED_CREDENTIALS_FILE'] == os.devnull
assert 'AWS_ENDPOINT_URL_S3' not in os.environ
requests = []

class Raw(io.BytesIO):
    def stream(self):
        yield self.read()

def send(self, request):
    requests.append(request)
    assert len(requests) == 1
    assert request.method == 'GET'
    target = urlsplit(request.url)
    assert target.netloc == 's3.eu-west-1.amazonaws.com'
    assert target.path == '/test-beta-fixture/reports/identifier%20values.csv'
    if {status} == 301:
        payload = b'<Error><Code>PermanentRedirect</Code><Message>private error</Message></Error>'
        return AWSResponse(request.url, 301, {{'x-amz-bucket-region': 'us-east-1'}}, Raw(payload))
    payload = b'identifier,amount\\n0001,0000\\n'
    return AWSResponse(request.url, 200, {{'content-length': str(len(payload))}}, Raw(payload))

URLLib3Session.send = send
""")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://must-not-be-used.invalid")
    ok, output = beta.probe_beta("s3", AWS_FIELDS)
    assert ok == (status == 200)
    assert detail in output


@pytest.mark.heavy
def test_ctx_and_probe_vercel_without_optional_team(local_project, monkeypatch, isolated_worker):
    isolated_worker("""
import http.client
from urllib.parse import parse_qs, urlsplit
from unittest.mock import MagicMock

def request(method, route, *, headers):
    assert method == 'GET'
    parsed = urlsplit(route)
    assert parsed.path == '/v7/deployments'
    params = parse_qs(parsed.query)
    assert params['projectId'] == ['prj_synthetic']
    assert params['target'] == ['production']
    assert 'teamId' not in params
    assert headers['Authorization'] == 'Bearer synthetic-token'

connection = MagicMock()
connection.request.side_effect = request
response = connection.getresponse.return_value.__enter__.return_value
response.status = 200
response.length = None
response.getheader.return_value = 'identity'
response.read.return_value = b'{"deployments":[],"pagination":{"next":null}}'
http.client.HTTPSConnection = MagicMock(return_value=connection)
""")
    monkeypatch.setenv("VERCEL_ACCESS_TOKEN", "synthetic-token")
    source = {
        "name": "deployments", "type": "vercel", "project_id": "prj_synthetic",
        "credentials": {"local": "VERCEL"},
    }
    frame = context(local_project, [source]).read_source("deployments")
    assert frame.empty
    assert tuple(frame.columns) == ("deployment_id", "date", "status")
    ok, detail = beta.probe_beta("vercel", {
        "access_token": "synthetic-token", "project_id": "prj_synthetic", "team_id": None,
    })
    assert ok
    assert "returned no rows" in detail


@pytest.mark.heavy
def test_worker_deadline_kills_a_stalled_provider(isolated_worker, tmp_path, monkeypatch):
    process_file = tmp_path / "provider.pid"
    isolated_worker(f"""
import os
import time
from pathlib import Path

def stalled(*args):
    Path({str(process_file)!r}).write_text(str(os.getpid()))
    time.sleep(5)
    return [], []

beta._fetch = stalled
""")
    monkeypatch.setattr(beta, "TIMEOUT", 1)
    assert beta.probe_beta("s3", AWS_FIELDS) == (False, "The provider read exceeded its deadline.")
    assert process_file.is_file()
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(int(process_file.read_text()), 0)


@pytest.mark.heavy
def test_worker_redacts_unexpected_errors(isolated_worker):
    isolated_worker("""
def fail(*args):
    raise RuntimeError('private provider response')
beta._fetch = fail
""")
    ok, detail = beta.probe_beta("s3", AWS_FIELDS)
    assert not ok
    assert "private provider response" not in detail


@pytest.mark.heavy
@pytest.mark.parametrize(
    "kind, config, token, host, path, body, columns",
    [
        (
            "appsflyer", {"app_id": "com.example.mobile"}, "synthetic-token", "hq.appsflyer.com",
            "/export/com.example.mobile/partners_by_date_report/v5",
            b"Date,Media Source,Installs\n2026-11-05,Organic,2\n",
            ("date", "media_source", "installs"),
        ),
        (
            "adjust", {"app_token": "fixture-app"}, "synthetic-token", "automate.adjust.com",
            "/reports-service/report", b'{"rows":[{"day":"2026-11-05","network":"Organic","installs":2}]}',
            ("date", "network", "installs"),
        ),
        (
            "stripe", {}, "rk_test_fixture", "api.stripe.com", "/v1/invoices",
            b'{"has_more":false,"data":[{"id":"in_fixture","created":1793836800,"status":"paid","currency":"eur","amount_paid":2000}]}',
            ("invoice_id", "date", "status", "currency", "amount_paid"),
        ),
        (
            "revenuecat", {"project_id": "fixture-project"}, "synthetic-token", "api.revenuecat.com",
            "/v2/projects/fixture-project/charts/actives",
            b'{"resolution":"day","values":[{"cohort":1793836800,"measure":0,"value":7,"incomplete":false}]}',
            ("date", "active_subscriptions"),
        ),
    ],
)
def test_api_report_dispatch_through_subprocess(
    local_project, isolated_worker, monkeypatch, kind, config, token, host, path, body, columns,
):
    isolated_worker(f"""
import http.client
from urllib.parse import urlsplit
from unittest.mock import MagicMock

def request(method, route, *, headers):
    assert method == 'GET'
    assert urlsplit(route).path == {path!r}
    assert headers['Authorization'] == 'Bearer ' + {token!r}

connection = MagicMock()
connection.request.side_effect = request
response = connection.getresponse.return_value.__enter__.return_value
response.status = 200
response.length = None
response.getheader.return_value = 'identity'
response.read.return_value = {body!r}

def connect(host, **kwargs):
    assert host == {host!r}
    return connection

http.client.HTTPSConnection = connect
""")
    monkeypatch.setenv("BETA_FIXTURE_ACCESS_TOKEN", token)
    source = {"name": "sample", "type": kind, "credentials": {"local": "BETA_FIXTURE"}, **config}
    frame = context(local_project, [source]).read_source("sample", start=date(2026, 11, 5), end="2026-11-05")
    assert tuple(frame.columns) == columns
    assert len(frame) == 1
    assert frame["date"].item() == "2026-11-05"
