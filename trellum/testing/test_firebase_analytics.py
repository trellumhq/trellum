"""Standalone report reads with synthetic GA4 data and no network calls."""
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from trellum import project
from trellum.data import firebase_analytics as ga4
from trellum.data import resolvers
from trellum.data.datasource_config import invalidate_datasource_cache
from trellum.report import ReportContext
from trellum.runner.execute import run_report

TOKEN = "fixture-test-credential"
SOURCE = {
    "name": "app",
    "type": "firebase_analytics",
    "property_id": 101,
    "stream_id": "202",
    "credentials": {"local": "SYNTHETIC_GA4"},
}


def ga_response(count):
    return {
        "dimensionHeaders": [{"name": "date"}, {"name": "streamId"}],
        "metricHeaders": [{"name": "activeUsers", "type": "TYPE_INTEGER"}],
        "rows": [
            {
                "dimensionValues": [{"value": day}, {"value": "202"}],
                "metricValues": [{"value": str(users)}],
            }
            for day, users in (("20250301", count), ("20250303", 0))
        ],
        "rowCount": 2,
        "metadata": {
            "timeZone": "Pacific/Auckland",
            "subjectToThresholding": True,
            "samplingMetadatas": [{"samplesReadCount": "4", "samplingSpaceSize": "8", "diagnostic": TOKEN}],
        },
    }


@pytest.fixture(scope="module")
def account():
    pytest.importorskip("google.oauth2.service_account")
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return {
        "type": "service_account",
        "client_email": "fixture-reader@sample-test.iam.gserviceaccount.com",
        "private_key_id": "a" * 40,
        "private_key": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ).decode(),
        "token_uri": ga4.TOKEN_URL,
        "universe_domain": "googleapis.com",
    }


@pytest.fixture
def local_project(tmp_path, monkeypatch):
    monkeypatch.setattr(project, "_project_root_override", str(tmp_path))
    monkeypatch.setattr(resolvers, "_dotenv_loaded", False)
    monkeypatch.delenv("SYNTHETIC_GA4_CREDENTIALS_JSON", raising=False)
    sources = tmp_path / "data-sources"
    sources.mkdir()
    (sources / "config.yaml").write_text(json.dumps({"sources": {"app": SOURCE}}))
    invalidate_datasource_cache()
    yield tmp_path
    invalidate_datasource_cache()


@pytest.mark.heavy
def test_report_build_and_rebuild(local_project, monkeypatch, capsys, account):
    script = local_project / "synthetic_transport.py"
    # Run the actual isolated worker protocol. Install the mock in the child so
    # a real socket can never be opened, even if the build path changes.
    script.write_text("""
import base64
import http.client
import json
import runpy
import sys
from urllib.parse import parse_qs
from unittest.mock import MagicMock, call, patch

worker, fixture = sys.argv[1:]
auth = MagicMock()
report = MagicMock()
with patch.object(http.client, "HTTPSConnection", side_effect=[auth, report]) as https:
    auth_response = auth.getresponse.return_value.__enter__.return_value
    auth_response.status = 200
    auth_response.read.return_value = b'{"access_token":"fixture-test-credential","expires_in":3600}'
    response = report.getresponse.return_value.__enter__.return_value
    response.status = 200
    with open(fixture, "rb") as source:
        response.read.return_value = source.read()
    runpy.run_path(worker, run_name="__main__")
    assert https.call_args_list == [
        call("oauth2.googleapis.com", timeout=15),
        call("analyticsdata.googleapis.com", timeout=15),
    ]
    method, path, body, _ = auth.request.call_args.args
    assert (method, path) == ("POST", "/token")
    assertion = parse_qs(body.decode())["assertion"][0].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(assertion + "=" * (-len(assertion) % 4)))
    assert claims["aud"] == "https://oauth2.googleapis.com/token"
    assert claims["scope"] == "https://www.googleapis.com/auth/analytics.readonly"
    assert claims["iss"] == "fixture-reader@sample-test.iam.gserviceaccount.com"
    assert "sub" not in claims
    method, path, body, headers = report.request.call_args.args
    assert method == "POST"
    assert path == "/v1beta/properties/101:runReport"
    assert headers["Authorization"] == "Bearer fixture-test-credential"
    request = json.loads(body)
    assert request["dateRanges"] == [{"startDate": "2025-03-01", "endDate": "2025-03-03"}]
    assert request["limit"] == "3"
    assert request["keepEmptyRows"] is True
""")
    fixture = local_project / "ga-response.json"
    real_run = subprocess.run

    def fake_transport(command, **kwargs):
        assert command == [sys.executable, "-I", str(Path(ga4.__file__).resolve())]
        assert "SYNTHETIC_GA4_CREDENTIALS_JSON" not in kwargs["env"]
        assert account["client_email"] not in str(command)
        return real_run([*command[:2], str(script), command[-1], str(fixture)], **kwargs)

    monkeypatch.setenv("SYNTHETIC_GA4_CREDENTIALS_JSON", json.dumps(account))
    monkeypatch.setattr(ga4.subprocess, "run", fake_transport)
    report = local_project / "reports" / "active-users"
    report.mkdir(parents=True)
    (report / "report.yaml").write_text(
        "name: Daily active users\nslug: active-users\ndata_sources: [app]\n"
    )
    (report / "generator.py").write_text("""
from datetime import date
import json
from trellum import BaseReport

class Report(BaseReport):
    def generate(self, ctx):
        frame = ctx.read_source("app", start=date(2025, 3, 1), end="2025-03-03")
        assert frame["active_users"].dtype.name == "Int64"
        data = {
            "daily": json.loads(frame.to_json(orient="records", date_format="iso")),
            "quality": frame.attrs,
        }
        ctx.set_custom_output("<html><body>Daily active users</body></html>", data)
""")
    out = local_project / "output" / "active-users"
    for count in (12, 21):
        fixture.write_text(json.dumps(ga_response(count)))
        with pytest.warns(UserWarning) as warnings:
            run_report(str(report), output_dir=str(out), auto_refresh=False)
        data = json.loads((out / "data.json").read_text())
        assert [row["date"][:10] for row in data["daily"]] == ["2025-03-01", "2025-03-02", "2025-03-03"]
        assert [row["active_users"] for row in data["daily"]] == [count, None, 0]
        assert data["quality"] == {
            "property_timezone": "Pacific/Auckland",
            "returned_days": 2,
            "requested_days": 3,
            "quality_warnings": [
                "GA4 privacy thresholds apply.",
                "GA4 reports sampling.",
                "Partial coverage. A missing day has no returned row.",
            ],
        }
        assert [str(warning.message) for warning in warnings] == data["quality"]["quality_warnings"]
    log = capsys.readouterr()
    for private in (TOKEN, account["client_email"], account["private_key"].splitlines()[1]):
        assert private not in log.out + log.err
        for artifact in out.rglob("*"):
            if artifact.is_file():
                assert private.encode() not in artifact.read_bytes()


def test_daily_counts_keep_zero_and_missing_distinct(local_project, monkeypatch, account):
    monkeypatch.setenv("SYNTHETIC_GA4_CREDENTIALS_JSON", json.dumps(account))
    ctx = ReportContext(config={"data_sources": ["app"]}, slug="synthetic", output_dir=str(local_project))
    with patch.object(ga4, "_request_with_deadline", return_value=ga_response(42)):
        with pytest.warns(UserWarning):
            frame = ctx.read_source("app", start="2025-03-01", end=date(2025, 3, 3))
    assert frame["active_users"].equals(pd.Series([42, pd.NA, 0], name="active_users", dtype="Int64"))
    assert frame.attrs["returned_days"] == 2


@pytest.mark.parametrize(
    ("source_options", "read_options", "message"),
    [
        ({}, {}, "CREDENTIALS_JSON"),
        ({"access_token": TOKEN}, {}, "Unsupported Firebase Analytics source"),
        ({}, {"access_token": TOKEN}, "only the start and end"),
        ({}, {"url": TOKEN}, "only the start and end"),
        ({"property_id": True}, {}, "numeric property_id"),
        ({"stream_id": f"202/{TOKEN}"}, {}, "numeric stream_id"),
        ({}, {"start": "2025-03-01"}, "1 to 90"),
        ({}, {"start": "2025-03-01", "end": "2025-05-30"}, "1 to 90"),
        ({}, {"start": date(2025, 3, 2), "end": "2025-03-01"}, "1 to 90"),
    ],
)
def test_invalid_or_missing_settings_fail_before_network(local_project, source_options, read_options, message):
    ctx = ReportContext(config={"data_sources": [{**SOURCE, **source_options}]}, slug="synthetic", output_dir=str(local_project))
    with patch.object(ga4, "_request_with_deadline") as transport:
        with pytest.raises(ga4.GA4Error, match=message) as error:
            ctx.read_source("app", **read_options)
        transport.assert_not_called()
    assert TOKEN not in str(error.value)


def test_ga4_central_source_must_be_declared(local_project):
    ctx = ReportContext(config={}, slug="synthetic", output_dir=str(local_project))
    with pytest.raises(ValueError, match="not declared"):
        ctx.read_source("app")


def test_default_window_and_env_file(local_project, monkeypatch, account):
    credentials_json = json.dumps(account)
    (local_project / ".env").write_text(f"SYNTHETIC_GA4_CREDENTIALS_JSON='{credentials_json}'\n")
    # Restore the environment even though dotenv loads the value.
    monkeypatch.setenv("SYNTHETIC_GA4_CREDENTIALS_JSON", "")
    monkeypatch.delenv("SYNTHETIC_GA4_CREDENTIALS_JSON")
    ctx = ReportContext(config={"data_sources": ["app"]}, slug="synthetic", output_dir=str(local_project))
    payload = ga_response(4)
    del payload["rows"], payload["rowCount"]
    payload["metadata"] = {"timeZone": "UTC"}
    with patch.object(ga4, "_request_with_deadline", return_value=payload) as transport:
        with pytest.warns(UserWarning, match="Partial coverage"):
            frame = ctx.read_source("app")
    transport.assert_called_once_with(credentials_json, "101", "202", "9daysAgo", "3daysAgo", 7)
    assert frame["active_users"].equals(pd.Series([pd.NA] * 7, name="active_users", dtype="Int64"))


@pytest.mark.heavy
def test_hard_deadline_kills_a_worker_that_cannot_finish(monkeypatch, tmp_path):
    would_finish = tmp_path / "late-file"
    real_run = subprocess.run
    program = "import pathlib, sys, time; time.sleep(2); pathlib.Path(sys.argv[1]).touch()"
    real_process = Mock(wraps=real_run)

    def simulate_stalled_worker(command, **kwargs):
        return real_process([command[0], "-I", "-c", program, str(would_finish)], **kwargs)

    monkeypatch.setattr(ga4, "TIMEOUT", 0.1)
    monkeypatch.setattr(ga4.subprocess, "run", simulate_stalled_worker)
    with pytest.raises(ga4.GA4Error, match="exceeded its deadline") as error:
        ga4._request_with_deadline(TOKEN, "101", "202", "2025-03-01", "2025-03-03", 3)
    # subprocess.run kills and reaps the stalled child on timeout.
    real_process.assert_called_once()
    assert not would_finish.exists()
    assert TOKEN not in str(error.value)


def test_access_token_has_no_fallback(local_project, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_GA4_ACCESS_TOKEN", TOKEN)
    with patch.object(ga4, "_request_with_deadline") as transport:
        with pytest.raises(ga4.GA4Error, match="CREDENTIALS_JSON"):
            ga4.read_daily_active_users(SOURCE, {})
        transport.assert_not_called()


@pytest.mark.parametrize("override", [
    {"type": "authorized_user", "refresh_token": TOKEN},
    {"token_uri": f"https://example.test/{TOKEN}"},
    {"universe_domain": "example.test"},
    {"private_key": TOKEN},
    {"private_key": "-----BEGIN PRIVATE KEY-----\nZGVmYXVsdA==\n-----END PRIVATE KEY-----\n"},
])
def test_bad_service_accounts_fail_before_network(account, override):
    with patch.object(ga4.http.client, "HTTPSConnection") as https:
        with pytest.raises(ga4.GA4Error, match="valid Google service account JSON") as error:
            ga4.request_report(json.dumps({**account, **override}), "101", "202", "9daysAgo", "3daysAgo")
        https.assert_not_called()
    assert TOKEN not in str(error.value)
    assert account["client_email"] not in str(error.value)
    assert error.value.__suppress_context__


def test_non_rsa_key_fails_validation(account):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    )
    with pytest.raises(ga4.GA4Error, match="valid Google service account JSON"):
        ga4.validate_service_account(json.dumps({**account, "private_key": key.decode()}))


def test_redirect_does_not_send_assertion_again(account):
    with patch.object(ga4.http.client, "HTTPSConnection") as https:
        response = https.return_value.getresponse.return_value.__enter__.return_value
        response.status = 302
        response.getheader.return_value = "https://example.test"
        with pytest.raises(ga4.GA4Error, match="rejected the service account token request"):
            ga4.request_report(json.dumps(account), "101", "202", "9daysAgo", "3daysAgo")
    https.assert_called_once_with("oauth2.googleapis.com", timeout=15)
    https.return_value.request.assert_called_once()
    response.read.assert_not_called()
    response.getheader.assert_not_called()


@pytest.mark.parametrize("has_rows", [False, True])
def test_probe_distinguishes_empty_stream_from_explicit_zero(account, has_rows):
    payload = ga_response(0)
    payload["metadata"] = {"timeZone": "UTC"}
    day = datetime.now(timezone.utc).date() - timedelta(days=5)
    payload["rowCount"] = 1 if has_rows else 0
    payload["rows"] = payload["rows"][:payload["rowCount"]]
    if has_rows:
        payload["rows"][0]["dimensionValues"][0]["value"] = day.strftime("%Y%m%d")
    with patch.object(ga4, "request_report", return_value=payload) as reader:
        ok, message = ga4.probe_firebase_analytics({
            "credentials_json": json.dumps(account), "property_id": 101, "stream_id": "202",
        })
    assert ok == has_rows
    assert ("recent data" if has_rows else "no recent rows") in message
    assert all(value not in message for value in (TOKEN, "101", "202", account["client_email"]))
    reader.assert_called_once_with(json.dumps(account), "101", "202", "9daysAgo", "3daysAgo", 7)


def test_runtime_binding_controls_report_ids_and_credentials(local_project, monkeypatch, account):
    locked = {**SOURCE, "runtime_binding": True}
    (local_project / "data-sources" / "config.yaml").write_text(json.dumps({"sources": {"app": locked}}))
    inline = {**SOURCE, "property_id": 303, "stream_id": 404, "credentials": {"local": "INLINE"}}
    ctx = ReportContext(config={"data_sources": [inline]}, slug="synthetic", output_dir=str(local_project))
    monkeypatch.setenv("INLINE_CREDENTIALS_JSON", TOKEN)
    with patch.object(ga4, "_request_with_deadline", return_value=ga_response(42)) as transport:
        with pytest.raises(ga4.GA4Error, match="CREDENTIALS_JSON"):
            ctx.read_source("app")
        transport.assert_not_called()
        credentials_json = json.dumps(account)
        monkeypatch.setenv("SYNTHETIC_GA4_CREDENTIALS_JSON", credentials_json)
        with pytest.warns(UserWarning):
            ctx.read_source("app", start="2025-03-01", end="2025-03-03")
        transport.assert_called_once_with(credentials_json, "101", "202", "2025-03-01", "2025-03-03", 3)
