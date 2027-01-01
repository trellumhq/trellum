import json
import os
import ssl
import subprocess
import sys
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

import check_daily
from trellum.data import firebase_analytics

TOKEN = "fixture-token"
PROPERTY = "123456789"
STREAM = "987654321"
START = "2026-04-01"
END = "2026-04-07"


@pytest.fixture
def args(tmp_path):
    argv = []
    for option, content in (
        ("--credentials-file", "synthetic credentials JSON"), ("--property-file", PROPERTY), ("--stream-file", STREAM)
    ):
        path = tmp_path / option[2:]
        path.write_text(content + "\n")
        path.chmod(0o600)
        argv.extend((option, str(path)))
    return argv


@pytest.fixture
def report():
    return {
        "dimensionHeaders": [{"name": "date"}, {"name": "streamId"}],
        "metricHeaders": [{"name": "activeUsers", "type": "TYPE_INTEGER"}],
        "rows": [
            {
                "dimensionValues": [{"value": "20260401"}, {"value": STREAM}],
                "metricValues": [{"value": "3"}],
            },
            {
                "dimensionValues": [{"value": "20260402"}, {"value": STREAM}],
                "metricValues": [{"value": "0"}],
            },
        ],
        "rowCount": 2,
        "metadata": {"timeZone": "Europe/Amsterdam"},
    }


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(firebase_analytics, "_issue_token", lambda text: TOKEN)
    with patch.object(firebase_analytics.http.client, "HTTPSConnection") as factory:
        connection = factory.return_value
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 200
        yield factory, connection, response


def test_request_and_sanitized_output(args, report, transport, capsys):
    factory, connection, response = transport
    report["metadata"].update({
        "subjectToThresholding": True,
        "samplingMetadatas": [{"samplesReadCount": "4", "samplingSpaceSize": "16"}],
        "dataLossFromOtherRow": True,
        "dataTruncationReasons": [{}],
        "emptyReason": "provider-only diagnostic",
    })
    response.read.return_value = json.dumps(report).encode()
    assert check_daily.main([*args, "--start", START, "--end", END]) == 0

    factory.assert_called_once_with("analyticsdata.googleapis.com", timeout=15)
    method, path, body, headers = connection.request.call_args.args
    assert (method, path) == ("POST", f"/v1beta/properties/{PROPERTY}:runReport")
    assert headers == {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    assert json.loads(body) == {
        "dateRanges": [{"startDate": START, "endDate": END}],
        "dimensions": [{"name": "date"}, {"name": "streamId"}],
        "metrics": [{"name": "activeUsers"}],
        "dimensionFilter": {"filter": {
            "fieldName": "streamId",
            "stringFilter": {"matchType": "EXACT", "value": STREAM, "caseSensitive": True},
        }},
        "orderBys": [{"dimension": {"dimensionName": "date"}, "desc": False}],
        "keepEmptyRows": True,
        "limit": "7",
    }
    response.read.assert_called_once_with(32769)
    connection.close.assert_called_once()
    out, err = capsys.readouterr()
    assert not err
    assert "Europe/Amsterdam" in out
    assert "2026-04-01  3" in out
    assert "2026-04-02  0" in out
    assert "2026-04-03  missing" in out
    assert "2026-04-07  missing" in out
    for message in ("Partial coverage", "privacy thresholds", "sampling", "truncation", "other"):
        assert message in out
    for private in (PROPERTY, STREAM, TOKEN, "provider-only diagnostic"):
        assert private not in out


def test_default_dates_use_property_time_zone(args, report, transport, capsys):
    _, connection, response = transport
    response.read.return_value = json.dumps(report).encode()
    # It is April 10 in the property even though UTC is still April 9.
    with patch.object(check_daily, "datetime") as clock:
        clock.now.return_value = datetime(2026, 4, 9, 22, 30, tzinfo=timezone.utc)
        assert check_daily.main(args) == 0
    assert json.loads(connection.request.call_args.args[2])["dateRanges"] == [
        {"startDate": "9daysAgo", "endDate": "3daysAgo"},
    ]
    assert "2026-04-01  3" in capsys.readouterr().out


@pytest.mark.parametrize("status", [302, 401, 403, 429, 500])
def test_http_error_does_not_read_provider_body(args, status, transport, capsys):
    _, connection, response = transport
    response.status = status
    response.read.return_value = f"{TOKEN} {PROPERTY} {STREAM}".encode()
    assert check_daily.main(args) == 1
    response.read.assert_not_called()
    connection.request.assert_called_once()
    out, err = capsys.readouterr()
    assert not out
    assert err.startswith("GA4")
    assert all(value not in err for value in (TOKEN, PROPERTY, STREAM))


def test_deadline_is_sanitized(args, transport, capsys):
    _, connection, _ = transport
    connection.request.side_effect = TimeoutError(TOKEN)
    assert check_daily.main(args) == 1
    assert capsys.readouterr().err == "Could not complete the GA4 HTTPS request.\n"


@pytest.mark.parametrize("body", [b"x" * 32769, b"{bad JSON"])
def test_invalid_or_over_size_body(args, body, transport, capsys):
    _, _, response = transport
    response.read.return_value = body
    assert check_daily.main(args) == 1
    assert capsys.readouterr().err.startswith("GA4")


@pytest.mark.parametrize("change", ["stream", "date", "metric", "duplicate", "limit", "timezone"])
def test_unexpected_report_rows_fail_closed(args, report, change, transport, capsys):
    _, _, response = transport
    if change == "stream":
        report["rows"][0]["dimensionValues"][1]["value"] = "987654323"
    elif change == "date":
        report["rows"][0]["dimensionValues"][0]["value"] = "20260408"
    elif change == "metric":
        report["rows"][0]["metricValues"][0]["value"] = "-1"
    elif change == "duplicate":
        report["rows"][1] = report["rows"][0]
    elif change == "limit":
        report["rowCount"] = 8
    elif change == "timezone":
        report["metadata"]["timeZone"] = TOKEN
    response.read.return_value = json.dumps(report).encode()
    assert check_daily.main([*args, "--start", START, "--end", END]) == 1
    out, err = capsys.readouterr()
    assert not out
    assert err == "GA4 response did not match the requested report.\n"


def test_empty_response_produces_missing_days(args, report, transport, capsys):
    _, _, response = transport
    del report["rowCount"], report["rows"]
    response.read.return_value = json.dumps(report).encode()
    assert check_daily.main([*args, "--start", START, "--end", END]) == 0
    assert capsys.readouterr().out.count("  missing\n") == 7


def test_group_readable_credentials_are_rejected(args, tmp_path, transport, capsys):
    factory, _, _ = transport
    (tmp_path / "credentials-file").chmod(0o640)
    assert check_daily.main(args) == 1
    factory.assert_not_called()
    assert capsys.readouterr().err == "Invalid service account credentials file. Use a private, owner-only regular file.\n"


def test_invalid_range_never_connects(args, transport):
    factory, _, _ = transport
    assert check_daily.main([*args, "--start", START, "--end", "2026-04-08"]) == 1
    factory.assert_not_called()


@pytest.fixture
def comparison(args, report, tmp_path):
    reference = tmp_path / "reference.csv"
    dates_and_counts = [
        ("20260401", 3), ("2026-04-02", 0), ("20260403", 1), ("2026-04-04", 2),
        ("20260405", 4), ("2026-04-06", 5), ("20260407", 6),
    ]
    reference.write_text("Date,Active users\n" + "".join(
        f"{day},{count}\n" for day, count in dates_and_counts
    ))
    report["rows"] = [
        {
            "dimensionValues": [{"value": day.replace("-", "")}, {"value": STREAM}],
            "metricValues": [{"value": str(count)}],
        }
        for day, count in dates_and_counts
    ]
    report["rowCount"] = 7
    return [*args, "--start", START, "--end", END, "--reference-csv", str(reference)], reference


@pytest.mark.parametrize("mismatch", [False, True])
def test_reference_compares_exactly_by_date(comparison, report, transport, capsys, mismatch):
    argv, reference = comparison
    header, *rows = reference.read_text().splitlines()
    reference.write_text("\n".join([header, *reversed(rows)]) + "\n")
    _, _, response = transport
    if mismatch:
        report["rows"][2]["metricValues"][0]["value"] = "27"
    response.read.return_value = json.dumps(report).encode()
    assert check_daily.main(argv) == (1 if mismatch else 0)
    out, err = capsys.readouterr()
    assert not err
    assert out == ("Matched days: 6/7\nMismatch: 2026-04-03\n" if mismatch else "Matched days: 7/7\n")


@pytest.mark.parametrize("change", ["duplicate", "extra", "too_few", "bad_header", "zeros", "negative", "large"])
def test_invalid_reference_does_not_connect(comparison, transport, capsys, change):
    argv, reference = comparison
    header, *rows = reference.read_text().splitlines()
    if change == "duplicate":
        rows[1] = rows[0]
    elif change == "extra":
        rows.append("20260408,3")
    elif change == "too_few":
        rows.pop()
    elif change == "bad_header":
        header = "date,count"
    elif change == "zeros":
        rows = [f"{row.split(',')[0]},0" for row in rows]
    elif change == "negative":
        rows[0] = "20260401,-1"
    elif change == "large":
        rows[0] = "20260401," + "1" * 1024
    reference.write_text("\n".join([header, *rows]) + "\n")
    factory, _, _ = transport
    assert check_daily.main(argv) == 1
    factory.assert_not_called()
    out, err = capsys.readouterr()
    assert not out
    assert str(reference) not in err


def test_reference_requires_explicit_dates(comparison, transport, capsys):
    argv, _ = comparison
    factory, _, _ = transport
    assert check_daily.main(argv[:6] + argv[-2:]) == 1
    factory.assert_not_called()
    assert "explicit --start and --end" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX named pipes")
def test_reference_rejects_named_pipe_without_waiting(tmp_path):
    reference = tmp_path / "reference.csv"
    os.mkfifo(reference)
    missing = str(tmp_path / "unused-provider-input")
    result = subprocess.run(
        [
            sys.executable, check_daily.__file__,
            "--credentials-file", missing, "--property-file", missing, "--stream-file", missing,
            "--start", START, "--end", END, "--reference-csv", str(reference),
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "Invalid reference CSV. Supply one count for each requested date.\n"


@pytest.mark.parametrize("change", ["missing", "extra", "zero", "threshold", "sample", "truncate", "restricted"])
def test_reference_rejects_unsuitable_report(comparison, report, transport, capsys, change):
    argv, _ = comparison
    _, _, response = transport
    if change == "missing":
        report["rows"].pop()
        report["rowCount"] -= 1
    elif change == "extra":
        report["rows"][-1]["dimensionValues"][0]["value"] = "20260408"
    elif change == "zero":
        for row in report["rows"]:
            row["metricValues"][0]["value"] = "0"
    else:
        report["metadata"].update({
            "threshold": {"subjectToThresholding": True},
            "sample": {"samplingMetadatas": [{}]},
            "truncate": {"dataTruncationReasons": [{}]},
            "restricted": {"schemaRestrictionResponse": {"activeMetricRestrictions": [{"metricName": TOKEN}]}},
        }[change])
    response.read.return_value = json.dumps(report).encode()
    assert check_daily.main(argv) == 1
    out, err = capsys.readouterr()
    assert not out
    assert err.startswith("GA4")
    assert TOKEN not in err


def test_tls_error_points_to_the_python_trust_store(args, transport, capsys):
    _, connection, _ = transport
    connection.request.side_effect = ssl.SSLCertVerificationError(TOKEN)
    assert check_daily.main(args) == 1
    err = capsys.readouterr().err
    assert "Check Python's CA trust store" in err
    assert TOKEN not in err
