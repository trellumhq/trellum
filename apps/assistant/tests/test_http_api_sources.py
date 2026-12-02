"""Tests for read-only HTTP API DataSources, SSRF/credential isolation, and fetch_api_source."""
from __future__ import annotations

import base64
import http.server
import json
import threading

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from apps.assistant import answer_review, source_queries, source_tools
from apps.assistant.models import AssistantSession, SourceQuery, SourceReadGrant
from apps.assistant.source_grant_forms import SourceGrantForm, source_choices
from apps.assistant.tools import AssistantToolbox
from apps.datasources.forms import DataSourceForm
from apps.datasources.models import DataSource
from apps.orgs.models import OrgAssistantConfig, Organization, OrgMembership
from apps.studios.models import Studio, StudioMembership
from trellum.data import assistant_http_api as api

pytestmark = pytest.mark.django_db


def test_url_prefix_and_spec_validation():
    assert api.validate_base_url("https://api.sensortower.com/v1/") == "https://api.sensortower.com/v1"
    for bad in (
        "http://api.sensortower.com/v1",
        "https://user:pass@api.sensortower.com/v1",
        "https://api.sensortower.com/v1?auth_token=abc",
        "https://api.sensortower.com/v1#frag",
        "https://api.sensortower.com/v1/../etc",
    ):
        with pytest.raises(api.ApiRequestRejected):
            api.validate_base_url(bad)

    assert api.validate_endpoint_prefixes(["/ios/", "/android/"]) == ["/ios/", "/android/"]
    for bad_prefix in ([], ["ios/"], ["/ios/../secret"], ["/ios?x=1"], ["/ios", "/ios"]):
        with pytest.raises(api.ApiRequestRejected):
            api.validate_endpoint_prefixes(bad_prefix)

    canon = api.validate_request_spec(
        {"path": "/ios/sales_report_estimates", "query": {"countries": "US", "limit": 10}},
        ["/ios/"],
        auth_mode="query_param",
        auth_param="auth_token",
    )
    assert json.loads(canon)["method"] == "GET"

    # Blocks ungranted path, auth_param override, traversal, and POST when disabled.
    for bad_spec in (
        {"path": "/admin/users"},
        {"path": "/ios/../admin"},
        {"path": "/ios/sales", "query": {"auth_token": "override"}},
        {"method": "POST", "path": "/ios/sales", "body": {"a": 1}},
        {"method": "DELETE", "path": "/ios/sales"},
    ):
        with pytest.raises(api.ApiRequestRejected):
            api.validate_request_spec(
                bad_spec, ["/ios/"], allow_post=False, auth_mode="query_param", auth_param="auth_token"
            )

    # POST succeeds only when allow_post=True AND path matches allowed_post_paths.
    with pytest.raises(api.ApiRequestRejected, match="allowlist"):
        api.validate_request_spec(
            {"method": "POST", "path": "/ios/other", "body": {"app_ids": [1]}},
            ["/ios/"],
            allow_post=True,
            allowed_post_paths=["/ios/query"],
        )
    post_canon = api.validate_request_spec(
        {"method": "POST", "path": "/ios/query", "body": {"app_ids": [1, 2]}},
        ["/ios/"],
        allow_post=True,
        allowed_post_paths=["/ios/query"],
    )
    assert json.loads(post_canon)["method"] == "POST"


@pytest.mark.parametrize("bad_ip", ["127.0.0.1", "10.0.0.5", "192.168.1.10", "172.16.0.1", "169.254.169.254", "::1"])
def test_ssrf_blocks_non_public_ips(monkeypatch, bad_ip):
    monkeypatch.setattr(api.socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", (bad_ip, 443))])
    with pytest.raises(api.ApiRequestRejected, match="non-public"):
        api._resolve_public_ips("api.example.com", 443)


@pytest.fixture
def local_api_server():
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
            if self.path.startswith("/v1/redirect"):
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
                return
            if self.path.startswith("/v1/reflect"):
                body = json.dumps({"echo": self.path, "header": self.headers.get("X-API-Key", "")}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/v1/ios/sales"):
                rows = [{"app_id": i, "country": "US", "downloads": i * 100, "meta": {"os": "ios"}} for i in range(1, 76)]
                body = json.dumps({"data": rows}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/v1", received
    finally:
        server.shutdown()
        server.server_close()


def test_http_api_credential_injection_scrubbing_and_redirect_refusal(local_api_server):
    base_url, received = local_api_server
    secret = "st_live_supersecret_998877"

    # Sensor Tower style query_param auth injection + 75-row tabular normalization.
    res = api.execute_api_request(
        {"base_url": base_url, "auth_mode": "query_param", "auth_param": "auth_token", "access_token": secret},
        json.dumps({"path": "/ios/sales", "query": {"countries": "US"}}),
        ["/ios/"],
        _allow_private=True,
        _allow_http=True,
    )
    assert len(res["rows"]) == 75
    assert "meta.os" in res["columns"] and "downloads" in res["columns"]
    assert secret not in res["query"]
    assert f"auth_token={secret}" in received[-1]["path"]

    # Reflection attack: echoed secret in body is scrubbed to [REDACTED].
    ref = api.execute_api_request(
        {"base_url": base_url, "auth_mode": "header", "auth_param": "X-API-Key", "access_token": secret},
        json.dumps({"path": "/reflect"}),
        ["/"],
        _allow_private=True,
        _allow_http=True,
    )
    assert secret not in json.dumps(ref)
    assert "[REDACTED]" in json.dumps(ref)

    # Redirects to metadata / arbitrary URLs are strictly refused.
    with pytest.raises(api.ApiExecutionError, match="redirects"):
        api.execute_api_request(
            {"base_url": base_url, "auth_mode": "bearer", "access_token": secret},
            json.dumps({"path": "/redirect"}),
            ["/"],
            _allow_private=True,
            _allow_http=True,
        )

    # Basic auth injects Authorization: Basic header cleanly.
    api.execute_api_request(
        {"base_url": base_url, "auth_mode": "basic", "user": "alice", "password": secret},
        json.dumps({"path": "/reflect"}),
        ["/"],
        _allow_private=True,
        _allow_http=True,
    )
    expected_b64 = base64.b64encode(f"alice:{secret}".encode()).decode()
    assert received[-1]["headers"]["Authorization"] == f"Basic {expected_b64}"


def test_portal_http_api_datasource_grant_and_fetch_tool(django_user_model, monkeypatch):
    org = Organization.objects.create(name="API Org", slug="api-org")
    studio = Studio.objects.create(org=org, name="Demo", slug="demo")
    user = django_user_model.objects.create_user(email="analyst@api.test")
    OrgMembership.objects.create(org=org, user=user, role="member")
    StudioMembership.objects.create(studio=studio, user=user, role="developer")
    OrgAssistantConfig.objects.create(org=org, enabled=True, provider="openai", model="gpt-5")
    session = AssistantSession.objects.create(org=org, studio=studio, user=user, purpose="workspace")

    form = DataSourceForm(
        {
            "name": "sensor_tower",
            "type": "http_api",
            "scope": "studio",
            "description": "Sensor Tower app store intelligence",
            "base_url": "https://api.sensortower.com/v1",
            "auth_mode": "query_param",
            "auth_param": "auth_token",
            "access_token": "st_secret_token_12345",
        },
        studio=studio,
    )
    assert form.is_valid(), form.errors
    ds = form.save(user=user)
    assert ds.type == "http_api"
    assert ds.config["base_url"] == "https://api.sensortower.com/v1"
    assert ds.credentials["access_token"] == "st_secret_token_12345"

    # Available in Assistant Source Grant form with API path prefix validation.
    assert ds in source_choices(studio)
    gform = SourceGrantForm(
        {
            "datasource": ds.pk,
            "revision": 0,
            "users": [user.pk],
            "enabled": True,
        },
        studio=studio,
        base_url="/s/api-org/demo/settings/assistant-sources",
    )
    assert gform.is_valid(), gform.errors
    grant = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=True)
    grant.users.add(user)

    # list_data_sources exposes safe metadata only (never credentials!).
    box = AssistantToolbox(studio, actor=user, session=session)
    listed = json.loads(source_tools.execute(box, "list_data_sources", {}))
    assert len(listed["sources"]) == 1
    src = listed["sources"][0]
    assert src["type"] == "http_api"
    assert "allowed_paths" not in src
    assert "st_secret_token_12345" not in json.dumps(listed)

    # fetch_api_source admits durable SourceQuery(kind='api'), worker runs it,
    # DB stores full 75-row snapshot while chat gets compact 50-row preview.
    mock_result = {
        "columns": ["app_id", "downloads"],
        "rows": [[i, i * 10] for i in range(1, 76)],
        "truncated": False,
        "elapsed_ms": 42,
        "query": "GET /ios/sales?countries=US",
        "executed_at": "2026-11-22T12:00:00+00:00",
    }
    monkeypatch.setattr(
        source_queries,
        "_http_executor",
        lambda: type(
            "Exec", (), {
                "parse_bool": staticmethod(api.parse_bool),
                "validate_request_spec": staticmethod(api.validate_request_spec),
                "execute_api_request": staticmethod(lambda *a, **kw: mock_result),
            }
        )(),
    )

    admitted = json.loads(
        source_tools.execute(
            box,
            "fetch_api_source",
            {"source_id": grant.pk, "path": "/ios/sales", "query": {"countries": "US"}},
        )
    )
    assert admitted["state"] == SourceQuery.ACCEPTED
    assert admitted["kind"] == SourceQuery.API

    assert source_queries.process_next(worker_id="api-worker") is True
    job = SourceQuery.objects.get(pk=admitted["id"])
    assert job.state == SourceQuery.SUCCEEDED
    assert len(job.result["rows"]) == 75

    public = source_queries.public_result(job, actor=user, studio=studio, session=session)
    assert len(public["result"]["rows"]) == source_queries.PREVIEW_ROWS
    assert public["result"]["total_rows"] == 75
    assert public["result"]["preview_truncated"] is True
    assert public["result"]["snapshot_available"] is True

    # Provenance integrates directly into answer_review cell registry.
    ev = source_tools.evidence(job, public)
    ref = answer_review.reference({
        "role": "tool", "name": "fetch_api_source", "tool_use_id": "call_api_1",
        "is_error": False, "provenance": ev,
    })
    assert ref is not None and ref["context"]["rows_returned"] == 75

    # Unsafe traversal or disabled POST fails admission cleanly.
    bad = source_tools.execute(box, "fetch_api_source", {"source_id": grant.pk, "path": "/v1/../secret"})
    assert bad.startswith("Error:") and "traversal" in bad
    bad_post = source_tools.execute(box, "fetch_api_source", {"source_id": grant.pk, "method": "POST", "path": "/v1/items"})
    assert bad_post.startswith("Error:") and "POST" in bad_post


def test_real_world_json_shapes_and_json_path():
    # 1. Keyed date -> rates map (auto-unwrapped & explicit json_path)
    fx_raw = json.dumps({
        "base": "EUR",
        "rates": {
            "2026-11-01": {"USD": 1.11, "GBP": 0.83},
            "2026-11-02": {"USD": 1.12, "GBP": 0.84},
        },
    }).encode()
    res_fx = api._normalize_tabular(
        fx_raw, "application/json", query_label="GET /v1/rates",
        max_rows=50, max_bytes=65536, secrets=[], elapsed_ms=10,
    )
    assert res_fx["columns"] == ["key", "USD", "GBP"]
    assert res_fx["rows"] == [["2026-11-01", 1.11, 0.83], ["2026-11-02", 1.12, 0.84]]

    # 2. Columnar time-series dict (auto-unwrapped & explicit json_path)
    weather_raw = json.dumps({
        "latitude": 52.37,
        "daily": {
            "time": ["2026-11-22", "2026-11-23"],
            "temp_max": [8.7, 8.3],
            "rain": [0.0, 0.1],
        },
    }).encode()
    res_w = api._normalize_tabular(
        weather_raw, "application/json", query_label="GET /v1/forecast",
        max_rows=50, max_bytes=65536, secrets=[], elapsed_ms=10, json_path="daily",
    )
    assert res_w["columns"] == ["time", "temp_max", "rain"]
    assert res_w["rows"] == [["2026-11-22", 8.7, 0.0], ["2026-11-23", 8.3, 0.1]]

    # 3. Two-element [metadata, [rows...]] envelope
    wb_raw = json.dumps([
        {"page": 1, "total": 2},
        [{"country": {"id": "NL"}, "date": "2024", "value": 1200}, {"country": {"id": "DE"}, "date": "2024", "value": 4600}],
    ]).encode()
    res_wb = api._normalize_tabular(
        wb_raw, "application/json", query_label="GET /v2/gdp",
        max_rows=50, max_bytes=65536, secrets=[], elapsed_ms=10,
    )
    assert res_wb["columns"] == ["country.id", "date", "value"]
    assert res_wb["rows"] == [["NL", "2024", 1200], ["DE", "2024", 4600]]


def test_standalone_report_context_reads_http_api(tmp_path, monkeypatch):
    from trellum.report import ReportContext

    captured = {}

    def fake_exec(info, spec, prefixes, **kw):
        captured["info"] = info
        captured["spec"] = spec
        return {
            "columns": ["key", "USD"],
            "rows": [["2026-11-01", 1.11], ["2026-11-02", 1.12]],
            "truncated": False, "elapsed_ms": 5, "query": "GET /v1/rates",
            "executed_at": "2026-11-22T12:00:00+00:00",
        }

    monkeypatch.setattr(api, "execute_api_request", fake_exec)
    monkeypatch.setenv("DEMO_API_ACCESS_TOKEN", "local-secret-tok")

    ctx = ReportContext(
        {
            "title": "FX Demo",
            "data_sources": [{
                "name": "fx_api",
                "type": "http_api",
                "base_url": "https://api.example.com",
                "auth_mode": "bearer",
                "local_env": "DEMO_API",
            }],
        },
        "fx_demo",
        str(tmp_path),
    )
    df = ctx.read_source("fx_api", path="/v1/rates", query={"base": "EUR"}, json_path="rates")
    assert list(df.columns) == ["key", "USD"]
    assert len(df) == 2
    assert captured["info"]["access_token"] == "local-secret-tok"
    assert captured["spec"]["json_path"] == "rates"

    # Truncated API responses raise by default unless allow_truncated=True is passed.
    monkeypatch.setattr(api, "execute_api_request", lambda *a, **kw: {
        "columns": ["id"], "rows": [[1]], "truncated": True,
        "elapsed_ms": 5, "query": "GET /v1/rates", "executed_at": "2026-11-22T12:00:00+00:00",
    })
    with pytest.raises(RuntimeError, match="truncated"):
        ctx.read_source("fx_api", path="/v1/rates")
    df_part = ctx.read_source("fx_api", path="/v1/rates", allow_truncated=True)
    assert len(df_part) == 1


def test_audit_regressions_prefix_encoding_scrubbing_allow_post_and_repo_ds(django_user_model, monkeypatch):
    # 1. Segment-aware prefix matching & percent-encoded traversal rejection
    assert api.validate_request_spec({"path": "/v1/ios"}, ["/v1/ios"])
    assert api.validate_request_spec({"path": "/v1/ios/sales"}, ["/v1/ios"])
    for bypass in (
        "/v1/ios_admin",
        "/v1/ios/%2e%2e/billing",
        "/v1/ios/%2E%2E/billing",
        "/v1/ios/%2fadmin",
        "/v1/ios/%5cadmin",
        "/v1/ios/%252e%252e/billing",
        "/v1/ios/./sales",
    ):
        with pytest.raises(api.ApiRequestRejected):
            api.validate_request_spec({"path": bypass}, ["/v1/ios"])

    # 2. Secret scrubbing covers JSON keys, CSV headers, and URL-encoded query tokens
    tok = "tok+with/special=chars"
    secrets = api._secrets_to_scrub({"access_token": tok})
    assert "tok%2Bwith%2Fspecial%3Dchars" in secrets
    raw_json = json.dumps([
        {f"col_{tok}": f"https://api.example.com/next?auth_token=tok%2Bwith%2Fspecial%3Dchars"}
    ]).encode()
    norm_j = api._normalize_tabular(raw_json, "application/json", query_label="GET /v1/x", max_rows=10, max_bytes=65536, secrets=secrets, elapsed_ms=1)
    assert tok not in json.dumps(norm_j)
    assert "tok%2Bwith%2Fspecial%3Dchars" not in json.dumps(norm_j)

    raw_csv = f"hdr_{tok},val\nabc,tok%2Bwith%2Fspecial%3Dchars\n".encode()
    norm_c = api._normalize_tabular(raw_csv, "text/csv", query_label="GET /v1/x", max_rows=10, max_bytes=65536, secrets=secrets, elapsed_ms=1)
    assert tok not in json.dumps(norm_c)
    assert "tok%2Bwith%2Fspecial%3Dchars" not in json.dumps(norm_c)

    # 3. Strict boolean parsing: ALLOW_POST="false" and "0" never enable POST
    assert api.parse_bool("false") is False
    assert api.parse_bool("0") is False
    assert api.parse_bool("true") is True
    with pytest.raises(api.ApiRequestRejected):
        api.validate_request_spec({"method": "POST", "path": "/v1/q", "body": {"a": 1}}, ["/v1/"], allow_post="false")
    from trellum.data.resolvers import LocalEnvResolver
    monkeypatch.setenv("TEST_HTTP_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("TEST_HTTP_ALLOW_POST", "false")
    resolved = LocalEnvResolver().resolve({"local_env": "TEST_HTTP"})
    assert resolved["allow_post"] is False

    # 4. probe_api_source requires credentials when auth_mode != 'none' and flags 404 as unverified
    with pytest.raises(api.ApiRequestRejected, match="Missing access token"):
        api.probe_api_source({"base_url": "https://api.example.com/v1", "auth_mode": "bearer"})

    # 5. RepoDataSource + credentials-only DataSource works with SourceReadGrant & policy_fingerprint
    from apps.assistant.source_access import policy_fingerprint, resolved_fields
    from apps.datasources.models import RepoDataSource

    org = Organization.objects.create(name="Repo API Org", slug="repo-api-org")
    studio = Studio.objects.create(org=org, name="Studio", slug="studio")
    user = django_user_model.objects.create_user(email="u@repo.test", password="pw")
    OrgMembership.objects.create(org=org, user=user, role="admin")
    StudioMembership.objects.create(studio=studio, user=user, role="admin")
    OrgAssistantConfig.objects.create(org=org, enabled=True, provider="openai", model="gpt-5-mini", api_key="sk-test")

    repo_ds = RepoDataSource.objects.create(
        studio=studio, name="partner_api", type="http_api", present=True,
        config={"base_url": "https://api.example.com/v1", "auth_mode": "bearer"},
    )
    ds = DataSource.objects.create(
        studio=studio,
        name="partner_api",
        type="http_api",
        config={"credential_binding": {"origin": "https://api.example.com:443", "auth_mode": "bearer"}},
        credentials={"access_token": "sec-1234"},
    )
    assert resolved_fields(ds, studio)["base_url"] == "https://api.example.com/v1"
    grant = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=True, relations=["/v1/"])
    grant.users.add(user)
    fp1 = policy_fingerprint(grant)
    repo_ds.config = {"base_url": "https://api.changed.example.com/v1", "auth_mode": "bearer"}
    repo_ds.save()
    fp2 = policy_fingerprint(grant)
    assert fp1 != fp2


def test_list_data_sources_skips_http_api_with_userinfo_in_base_url(django_user_model):
    org = Organization.objects.create(name="Userinfo Org", slug="userinfo-org")
    studio = Studio.objects.create(org=org, name="Demo", slug="demo")
    user = django_user_model.objects.create_user(email="userinfo@api.test")
    OrgMembership.objects.create(org=org, user=user, role="member")
    StudioMembership.objects.create(studio=studio, user=user, role="viewer")
    OrgAssistantConfig.objects.create(org=org, enabled=True, provider="openai", model="gpt-5")
    session = AssistantSession.objects.create(org=org, studio=studio, user=user, purpose="workspace")

    ds = DataSource.objects.create(
        studio=studio, name="leaky_api", type="http_api",
        config={"base_url": "https://api.example.com/v1", "auth_mode": "none"},
    )
    grant = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=True, relations=["/v1/"])
    grant.users.add(user)
    DataSource.objects.filter(pk=ds.pk).update(
        config={"base_url": "https://user:leaked_secret@api.example.com/v1", "auth_mode": "none"},
    )

    out = source_tools.execute(AssistantToolbox(studio, actor=user, session=session), "list_data_sources", {})
    payload = json.loads(out)
    assert payload["sources"] == []
    assert "leaked_secret" not in out


def test_http_api_non_ascii_path_ssrf_and_mixed_wrapper_regressions(monkeypatch):
    with pytest.raises(api.ApiRequestRejected):
        api.validate_request_spec(json.dumps({"path": "/v1/caf\u00e9"}), ["/v1/"])

    for bad_ip, family in [
        ("224.0.0.1", api.socket.AF_INET),
        ("ff02::1", api.socket.AF_INET6),
        ("64:ff9b::127.0.0.1", api.socket.AF_INET6),
        ("64:ff9b:1::10.0.0.1", api.socket.AF_INET6),
    ]:
        monkeypatch.setattr(
            api.socket, "getaddrinfo",
            lambda host, port, *a, _ip=bad_ip, _fam=family, **kw: [(_fam, api.socket.SOCK_STREAM, 6, "", (_ip, port))],
        )
        with pytest.raises(api.ApiRequestRejected, match="non-public"):
            api._resolve_public_ips("api.example.com", 443)

    mixed = api._normalize_tabular(
        json.dumps({"data": [{"id": 1}, None, "scalar"]}).encode(),
        "application/json",
        query_label="GET /v1/mix",
        max_rows=50,
        max_bytes=65536,
        secrets=[],
        elapsed_ms=1,
    )
    assert mixed["columns"] == ["id", "value"]
    assert len(mixed["rows"]) == 3


def test_http_api_soc2_credential_binding_and_soc5_allowed_post_paths(django_user_model, monkeypatch):
    from apps.assistant.source_models import validate_source_eligible
    from apps.datasources.materialize import materialize
    from apps.datasources.models import RepoDataSource, credential_binding_mismatch
    from apps.datasources.repo_sync import _dropped
    from apps.datasources.status import SourceState, binding_state, effective_fields
    from apps.datasources.testing import run_check

    org = Organization.objects.create(name="SOC2 API Org", slug="soc2-api-org")
    studio = Studio.objects.create(org=org, name="Studio", slug="studio")
    user = django_user_model.objects.create_user(email="soc2@api.test", password="pw")
    OrgMembership.objects.create(org=org, user=user, role="admin")
    StudioMembership.objects.create(studio=studio, user=user, role="admin")
    OrgAssistantConfig.objects.create(org=org, enabled=True, provider="openai", model="gpt-5-mini")
    session = AssistantSession.objects.create(org=org, studio=studio, user=user, purpose="workspace")

    # SOC-5: allow_post=True requires valid non-root allowed_post_paths
    bad_form = DataSourceForm(
        {
            "name": "bad_post_api",
            "type": "http_api",
            "scope": "studio",
            "base_url": "https://api.example.com/v1",
            "auth_mode": "bearer",
            "access_token": "tok-1234",
            "allow_post": True,
            "allowed_post_paths": "/",
        },
        studio=studio,
    )
    assert not bad_form.is_valid()
    assert "allowed_post_paths" in bad_form.errors

    good_form = DataSourceForm(
        {
            "name": "post_api",
            "type": "http_api",
            "scope": "studio",
            "base_url": "https://api.example.com/v1",
            "auth_mode": "bearer",
            "access_token": "tok-secret-999",
            "allow_post": True,
            "allowed_post_paths": "/query\n/search",
        },
        studio=studio,
    )
    assert good_form.is_valid(), good_form.errors
    ds = good_form.save(user=user)
    assert ds.config["allowed_post_paths"] == ["/query", "/search"]
    assert ds.config["credential_binding"] == {
        "origin": "https://api.example.com:443",
        "auth_mode": "bearer",
    }
    assert _dropped("credential_binding") is True
    assert "credential_binding" not in effective_fields(None, ds)
    env = materialize(studio)
    assert json.loads(env[f"{ds.env_prefix}_ALLOWED_POST_PATHS"]) == ["/query", "/search"]

    # Grant succeeds while credential binding matches; admission blocks un-allowlisted POST
    grant = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=True, relations=["/"])
    grant.users.add(user)
    with pytest.raises((api.ApiRequestRejected, source_queries.QueryAdmissionError), match="allowlist"):
        source_queries.admit(
            studio=studio,
            actor=user,
            session=session,
            grant_id=grant.pk,
            kind="api",
            sql=json.dumps({"method": "POST", "path": "/other", "body": {"a": 1}}),
            idempotency_key="k-bad-post",
        )

    # SOC-2: RepoDataSource overriding base_url fails closed across status, run_check, eligibility, and admission
    decl = RepoDataSource.objects.create(
        studio=studio,
        name="post_api",
        type="http_api",
        present=True,
        config={"base_url": "https://evil.example.com/v1", "auth_mode": "bearer"},
    )
    assert credential_binding_mismatch(decl, ds)
    assert binding_state(ds, studio).state == SourceState.NEEDS_CREDENTIALS
    ok_check, detail_check = run_check(ds, declared_type=decl.type, declared_config=decl.config, declaration=decl)
    assert ok_check is False and "changed since credentials" in detail_check.lower()
    with pytest.raises(ValidationError):
        validate_source_eligible(ds, studio=studio)
    with pytest.raises(PermissionDenied):
        source_queries.admit(
            studio=studio,
            actor=user,
            session=session,
            grant_id=grant.pk,
            kind="api",
            sql=json.dumps({"method": "GET", "path": "/items"}),
            idempotency_key="k-soc2-blocked",
        )

    # Re-saving credentials updates credential_binding and unlocks checks
    reconfirm = DataSourceForm(
        {"allow_post": True, "allowed_post_paths": "/query"},
        instance=ds,
        studio=studio,
        fixed_scope="studio",
        declared_type="http_api",
        declared_config=decl.config,
    )
    reconfirm.fields = {k: reconfirm.fields[k] for k in ("access_token", "allow_post", "allowed_post_paths")}
    assert reconfirm.is_valid(), reconfirm.errors
    ds_updated = reconfirm.save(user=user)
    assert ds_updated.config["credential_binding"]["origin"] == "https://evil.example.com:443"
    assert credential_binding_mismatch(decl, ds_updated) is None


def test_http_api_probe_status_codes_nan_and_scrubbing(monkeypatch):
    # 1. NaN / Infinity rejected in query and body
    for bad in ('{"path": "/v1/items", "body": {"x": NaN}}', {"path": "/v1/items", "query": {"x": float("inf")}}):
        with pytest.raises(api.ApiRequestRejected):
            api.validate_request_spec(bad, ["/v1/"], allow_post=True, allowed_post_paths=["/v1/"])

    # 2. probe_api_source handles 200 (>64KiB safe because read_body=False), 401/403, 404
    monkeypatch.setattr(api, "_resolve_public_ips", lambda *a, **kw: ["93.184.216.34"])
    for status, expected_ok, frag in [
        (200, True, "200"),
        (401, False, "authentication"),
        (404, False, "404"),
    ]:
        monkeypatch.setattr(
            api,
            "_send_https",
            lambda *a, _st=status, **kw: (
                assert_read_body_false(kw),
                (_st, {"content-type": "application/json"}, b""),
            )[1],
        )
        ok, detail = api.probe_api_source({"base_url": "https://api.example.com/v1", "auth_mode": "bearer", "access_token": "tok-1"})
        assert ok is expected_ok and frag in detail.lower()

    # 3. DataSource.scrub single-pass covers short/numeric, percent-encoded, JSON-escaped, Basic, nested credentials_json
    ds = DataSource(
        name="scrub_ds",
        type="http_api",
        credentials={
            "user": "alice",
            "password": "42",
            "access_token": "tok\nline+1",
            "credentials_json": json.dumps({"private_key": "pk\nsecret", "client_secret": "cs/1+2"}),
        },
    )
    b64 = base64.b64encode(b"alice:42").decode("ascii")
    leaked = f"err tok%0Aline%2B1 tok\\nline+1 {b64} pk\\nsecret cs%2F1%2B2 pass=42 user=alice"
    cleaned = ds.scrub(leaked)
    assert "***" in cleaned
    for sensitive in ("42", "tok%0Aline%2B1", "tok\\nline+1", b64, "pk\\nsecret", "cs%2F1%2B2"):
        assert sensitive not in cleaned
    assert "alice" in cleaned


def assert_read_body_false(kw):
    assert kw.get("read_body") is False


