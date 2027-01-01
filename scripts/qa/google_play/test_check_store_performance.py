from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scripts.qa.google_play import check_store_performance as proof
from trellum.data import google_play

EXAMPLE = Path(__file__).with_name("example_store_performance.csv").read_text()
DAY = date(2026, 11, 5)
PACKAGE = "com.example.app"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-8"])
def test_rows_keep_zero_and_missing_distinct(encoding):
    payload = EXAMPLE.replace(",Country,", ",Country/region,").encode(encoding)
    assert proof.report_row(payload, PACKAGE, DAY, "US") == (0, 0)
    assert proof.report_row(payload, PACKAGE, DAY, "CA") == (20, 2)
    assert proof.report_row(payload, PACKAGE, DAY, "NL") is None


@pytest.mark.parametrize("data", [
    EXAMPLE + "2026-11-05,com.example.app,US,0,0,0\n",
    EXAMPLE.replace("2026-11-06", "2026-12-06"),
    EXAMPLE.replace("com.example.app", "com.other.app"),
    EXAMPLE.replace(",Country,", ",Traffic source,"),
    EXAMPLE.replace(",0,0,0", ",0,,0"),
    EXAMPLE.replace(",30,0.1", ",30,NaN"),
])
def test_rejects_ambiguous_or_malformed_report(data):
    with pytest.raises(proof.ProofError, match="Invalid or ambiguous"):
        proof.report_row(data.encode(), PACKAGE, DAY, "US")
    with pytest.raises(proof.ProofError, match="Invalid or ambiguous"):
        proof.report_sample(data.encode(), PACKAGE, DAY)


def test_offline_cli_and_safe_comparison_output(tmp_path, capsys, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("offline execution attempted an HTTPS connection")

    monkeypatch.setattr(google_play.http.client, "HTTPSConnection", no_network)
    report = tmp_path / "private.csv"
    report.write_text(EXAMPLE)
    report.chmod(0o600)
    args = ["--csv", str(report), "--package", PACKAGE, "--day", "2026-11-05", "--country", "US"]
    assert proof.main(args + ["--expected-visitors", "0", "--expected-acquisitions", "0"]) == 0
    assert proof.main(args + ["--expected-visitors", "0"]) == 0
    assert proof.main(args + ["--expected-visitors", "1"]) == 1
    assert proof.main([*args[:-1], "NL"]) == 1
    out, err = capsys.readouterr()
    assert out == (
        "Matching row verified against expected visitors and acquisitions.\n"
        "Matching row verified against expected visitors.\n"
    )
    assert err == "The row differs from the expected counts.\nNo matching country and day in the report.\n"


def test_rejects_public_symlink_and_oversize_inputs(tmp_path):
    report = tmp_path / "report.csv"
    symlink = tmp_path / "link.csv"
    report.write_text(EXAMPLE)
    report.chmod(0o644)
    symlink.symlink_to(report)
    with pytest.raises(proof.ProofError):
        proof.read_private(report, "report CSV", 1000)
    report.chmod(0o600)
    with pytest.raises(proof.ProofError):
        proof.read_private(symlink, "report CSV", 1000)
    with pytest.raises(proof.ProofError):
        proof.read_private(report, "report CSV", 20)


@pytest.mark.parametrize(("status", "data", "length", "error"), [
    (200, b"example-data", "12", None),
    (200, b"example-data", "13", "incomplete"),
    (200, b"00000000000000000", None, "size limit"),
    (302, b"private provider response", None, "could not return"),
    (403, b"private provider response", None, "denied access"),
    (404, b"private provider response", None, "did not find"),
])
def test_download_uses_scoped_auth_and_one_exact_object(monkeypatch, status, data, length, error):
    credentials = MagicMock(token="mock-access-token")
    credentials.with_scopes.return_value = credentials
    validate = MagicMock(return_value=credentials)
    monkeypatch.setattr(google_play, "validate_service_account", validate)
    monkeypatch.setattr(google_play, "MAX_REPORT", 16)

    token_connection = MagicMock()
    token_response = token_connection.getresponse.return_value.__enter__.return_value
    token_response.status = 200
    token_response.read.return_value = b'{"access_token":"mock-access-token"}'

    def refresh(request):
        result = request("https://oauth2.googleapis.com/token", "POST", b"assertion", {})
        assert result.status == 200

    credentials.refresh.side_effect = refresh
    storage = MagicMock()
    storage_response = storage.getresponse.return_value.__enter__.return_value
    storage_response.status = status
    storage_response.getheader.return_value = length
    storage_response.read.return_value = data
    connect = MagicMock(side_effect=[token_connection, storage])
    monkeypatch.setattr(google_play.http.client, "HTTPSConnection", connect)
    if error:
        with pytest.raises(proof.ProofError, match=error):
            proof.download_report("fake credentials", "pubsite_prod_rev_123", PACKAGE, DAY)
    else:
        assert proof.download_report("fake credentials", "pubsite_prod_rev_123", PACKAGE, DAY) == data

    validate.assert_called_once_with("fake credentials")
    credentials.with_scopes.assert_called_once_with(["https://www.googleapis.com/auth/devstorage.read_only"])
    assert [call.args[0] for call in connect.call_args_list] == ["oauth2.googleapis.com", "storage.googleapis.com"]
    token_connection.request.assert_called_once_with("POST", "/token", b"assertion", {})
    storage.request.assert_called_once_with(
        "GET",
        "/storage/v1/b/pubsite_prod_rev_123/o/stats%2Fstore_performance%2F"
        "store_performance_com.example.app_202611_country.csv?alt=media",
        headers={"Authorization": "Bearer mock-access-token"},
    )
    if status != 200:
        storage_response.read.assert_not_called()
    storage.close.assert_called_once()


def test_rejects_untrusted_token_uri_without_network(monkeypatch):
    connect = MagicMock()
    monkeypatch.setattr(google_play.http.client, "HTTPSConnection", connect)
    with pytest.raises(proof.ProofError, match="Could not authenticate"):
        proof.download_report('{"type":"service_account","token_uri":"https://example.test/"}',
                              "pubsite_prod_rev_123", PACKAGE, DAY)
    connect.assert_not_called()


def test_missing_token_fields_are_sanitized(monkeypatch):
    credentials = MagicMock()
    credentials.with_scopes.return_value = credentials
    credentials.refresh.side_effect = KeyError("private provider response")
    monkeypatch.setattr(google_play, "validate_service_account", MagicMock(return_value=credentials))
    connect = MagicMock()
    monkeypatch.setattr(google_play.http.client, "HTTPSConnection", connect)
    with pytest.raises(proof.ProofError, match=r"^Could not authenticate the Google service account"):
        proof.download_report("fake credentials", "pubsite_prod_123", PACKAGE, DAY)
    connect.assert_not_called()


@pytest.mark.parametrize(("location", "bucket"), [
    ("pubsite_prod_rev_123", "pubsite_prod_rev_123"),
    ("pubsite_prod_123", "pubsite_prod_123"),
    ("gs://pubsite_prod_rev_123", "pubsite_prod_rev_123"),
    ("gs://pubsite_prod_rev_123/stats/other.csv", "pubsite_prod_rev_123"),
])
def test_live_arguments_accept_documented_bucket_locations(location, bucket, tmp_path, monkeypatch, capsys):
    bucket_file = tmp_path / "bucket"
    key_file = tmp_path / "key"
    bucket_file.write_text(location + "\n")
    key_file.write_text("fake key")
    bucket_file.chmod(0o600)
    key_file.chmod(0o600)
    download = MagicMock(return_value=EXAMPLE.encode())
    monkeypatch.setattr(proof, "download_report", download)
    assert proof.main([
        "--bucket-file", str(bucket_file), "--credentials-file", str(key_file),
        "--package", PACKAGE, "--day", "2026-11-05", "--country", "US",
    ]) == 0
    download.assert_called_once_with("fake key", bucket, PACKAGE, DAY)
    assert capsys.readouterr().out == "Matching report row found.\n"


@pytest.fixture
def sample_args(tmp_path, monkeypatch):
    args = []
    for option, content in (
        ("bucket", "gs://pubsite_prod_rev_123/stats/ignored.csv"),
        ("credentials", "fake key"),
        ("package", PACKAGE),
    ):
        path = tmp_path / option
        path.write_text(content + "\n")
        path.chmod(0o600)
        args.extend([f"--{option}-file", str(path)])
    download = MagicMock(return_value=EXAMPLE.encode())
    monkeypatch.setattr(proof, "download_report", download)
    return args, download


def test_sample_cli_prints_only_one_row(sample_args, capsys):
    args, download = sample_args
    data = EXAMPLE + "2026-11-05,com.example.app,GB,5,30,0.2\n2026-11-05,com.example.app,AU,6,30,0.2\n"
    download.return_value = data.encode()
    assert proof.main(args + ["--sample-month", "2026-11"]) == 0
    download.assert_called_once_with("fake key\n", "pubsite_prod_rev_123", PACKAGE, date(2026, 11, 1))
    assert capsys.readouterr() == ("Date: 2026-11-05, Country: AU, Visitors: 30, Acquisitions: 6\n", "")


@pytest.mark.parametrize("data", [EXAMPLE.splitlines()[0], "\n".join(EXAMPLE.splitlines()[:2])])
def test_sample_fails_without_positive_visitors(sample_args, capsys, data):
    args, download = sample_args
    download.return_value = data.encode()
    assert proof.main(args + ["--sample-month", "2026-11"]) == 1
    assert capsys.readouterr() == ("", "No country and day with positive visitors in the report.\n")


@pytest.mark.parametrize("selector", [
    ["--sample-month", "2026-11", "--day", "2026-11-05"],
    ["--sample-month", "2026-11", "--country", "US"],
    ["--sample-month", "2026-11", "--expected-visitors", "30"],
    ["--sample-month", "2026-11", "--expected-acquisitions", "3"],
    ["--sample-month", "2026-13"],
    ["--sample-month", "2026-11-01"],
    ["--day", "2026-11-05"],
])
def test_invalid_selectors_fail_before_download(sample_args, selector):
    args, download = sample_args
    with pytest.raises(SystemExit) as error:
        proof.main(args + selector)
    assert error.value.code == 2
    download.assert_not_called()


@pytest.mark.parametrize("location", [
    "https://example.test/pubsite_prod_rev_123",
    "gs://pubsite_prod_rev_123.example.test/stats",
    "gs://pubsite_prod_rev_123@other.test/stats",
    "gs://pubsite_prod_rev_123?alt=media",
    "pubsite_prod_rev_123/stats",
])
def test_invalid_bucket_locations_fail_before_download(sample_args, capsys, location):
    args, download = sample_args
    Path(args[1]).write_text(location)
    assert proof.main(args + ["--sample-month", "2026-11"]) == 1
    download.assert_not_called()
    assert location not in capsys.readouterr().err
