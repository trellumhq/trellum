"""Tests for file (CSV/Excel), Google Sheets, and OneDrive/SharePoint assistant reads."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace

import openpyxl
import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from apps.assistant import answer_review, source_queries, source_tools
from apps.assistant.models import AssistantSession, SourceQuery, SourceReadGrant
from apps.assistant.source_grant_forms import SourceGrantForm, source_choices
from apps.assistant.tools import AssistantToolbox
from apps.datasources.models import DataSource
from apps.orgs.models import OrgAssistantConfig, Organization, OrgMembership
from apps.studios.models import Studio, StudioMembership
from trellum.data import assistant_tabular as tab

pytestmark = pytest.mark.django_db


def _make_xlsx_bytes(sheets: dict[str, list[list]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        ws.title = name
        first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_sheet_target_and_request_spec_validation():
    assert tab.validate_sheet_targets(["Summary", "Q4 Budget"]) == ["Summary", "Q4 Budget"]
    assert tab.validate_sheet_targets(["*"]) == ["*"]
    for bad in ([], [""], ["ok", "ok"], ["bad\nname"], ["x" * 129]):
        with pytest.raises(tab.TabularRequestRejected):
            tab.validate_sheet_targets(bad)

    canon = tab.validate_tabular_request(
        {"sheet": "Summary", "columns": ["Region", "Revenue"], "limit": 25, "offset": 5},
        ["Summary", "Details"],
    )
    assert json.loads(canon) == {"columns": ["Region", "Revenue"], "limit": 25, "offset": 5, "sheet": "Summary"}

    # Sheet outside allowlist is rejected
    with pytest.raises(tab.TabularRequestRejected, match="outside the granted"):
        tab.validate_tabular_request({"sheet": "Payroll"}, ["Summary"])

    # Invalid extra key or bounds rejected
    with pytest.raises(tab.TabularRequestRejected):
        tab.validate_tabular_request({"sheet": "Summary", "sql": "SELECT 1"}, ["Summary"])
    with pytest.raises(tab.TabularRequestRejected):
        tab.validate_tabular_request({"limit": 5001}, ["*"])


def test_csv_and_excel_describe_and_read(tmp_path):
    csv_file = tmp_path / "targets.csv"
    csv_file.write_text("region,quarter,target_eur,active\nNL,2026-Q4,125000.50,true\nDE,2026-Q4,240000,false\n", encoding="utf-8")

    desc_csv = tab.describe_tabular_source("file", {"resolved_path": str(csv_file)}, ["*"], source_label="targets")
    assert desc_csv["columns"] == ["sheet", "column_name", "data_type", "row_count"]
    assert [r[1] for r in desc_csv["rows"]] == ["region", "quarter", "target_eur", "active"]
    assert desc_csv["rows"][0][3] == 2

    read_csv = tab.execute_tabular_request(
        "file", {"resolved_path": str(csv_file)},
        json.dumps({"columns": ["region", "target_eur", "active"], "limit": 10}),
        ["*"], source_label="targets",
    )
    assert read_csv["columns"] == ["region", "target_eur", "active"]
    assert read_csv["rows"] == [["NL", 125000.5, True], ["DE", 240000, False]]

    # Multi-sheet Excel workbook with strict sheet allowlist (Secret sheet hidden!)
    xlsx_file = tmp_path / "budget.xlsx"
    xlsx_file.write_bytes(_make_xlsx_bytes({
        "Summary": [["dept", "budget_eur"], ["Growth", 50000], ["Infra", 32000]],
        "Payroll": [["employee", "salary"], ["Alice", 180000]],
    }))

    desc_xl = tab.describe_tabular_source("file", {"resolved_path": str(xlsx_file)}, ["Summary"], source_label="budget")
    assert all(r[0] == "Summary" for r in desc_xl["rows"])
    assert [r[1] for r in desc_xl["rows"]] == ["dept", "budget_eur"]

    read_xl = tab.execute_tabular_request(
        "file", {"resolved_path": str(xlsx_file)},
        json.dumps({"sheet": "Summary"}), ["Summary"], source_label="budget",
    )
    assert read_xl["columns"] == ["dept", "budget_eur"]
    assert read_xl["rows"] == [["Growth", 50000], ["Infra", 32000]]

    with pytest.raises(tab.TabularRequestRejected):
        tab.execute_tabular_request(
            "file", {"resolved_path": str(xlsx_file)},
            json.dumps({"sheet": "Payroll"}), ["Summary"], source_label="budget",
        )


def test_onedrive_client_credentials_read_and_secret_scrubbing(monkeypatch):
    xlsx_bytes = _make_xlsx_bytes({
        "Q4_Plan": [["channel", "spend"], ["Paid Search", 12000], ["Email", 2500]],
        "Private": [["note"], ["do-not-read"]],
    })

    class FakeMSAL:
        def __init__(self, client_id, authority, client_credential, http_client=None, timeout=None):
            assert client_credential == "super-secret-azure-key"
            assert http_client is not None and http_client.trust_env is False
        def acquire_token_for_client(self, scopes):
            return {"access_token": "graph-bearer-token-9999"}

    class FakeResp:
        def __init__(self, *, status=200, json_body=None, raw_bytes=b"", headers=None):
            self.status_code = status
            self._json = json_body
            self._raw = raw_bytes
            self.headers = headers or {}
        def json(self):
            return self._json
        def iter_content(self, chunk_size=65536):
            yield self._raw
        def close(self):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    class FakeSession:
        def __init__(self):
            self.trust_env = True
        def get(self, url, headers=None, timeout=None, stream=False, allow_redirects=True):
            assert allow_redirects is False
            assert headers["Authorization"] == "Bearer graph-bearer-token-9999"
            if "/sites/" in url and "/drive/root:" not in url:
                return FakeResp(json_body={"id": "site-123"})
            return FakeResp(raw_bytes=xlsx_bytes, headers={"Content-Length": str(len(xlsx_bytes))})
        def close(self):
            pass

    import msal
    import requests
    monkeypatch.setattr(msal, "ConfidentialClientApplication", FakeMSAL)
    monkeypatch.setattr(requests, "Session", FakeSession)

    info = {
        "tenant_id": "tenant-1",
        "client_id": "client-1",
        "client_secret": "super-secret-azure-key",
        "site_url": "contoso.sharepoint.com:/sites/bi",
        "path": "/Finance/Q4_Plan.xlsx",
    }

    desc = tab.describe_tabular_source("onedrive", info, ["Q4_Plan"], source_label="sharepoint_plan")
    assert all(r[0] == "Q4_Plan" for r in desc["rows"])
    assert [r[1] for r in desc["rows"]] == ["channel", "spend"]

    res = tab.execute_tabular_request("onedrive", info, json.dumps({"sheet": "Q4_Plan"}), ["Q4_Plan"], source_label="sharepoint_plan")
    assert res["rows"] == [["Paid Search", 12000], ["Email", 2500]]
    assert "super-secret-azure-key" not in json.dumps(res)
    assert "graph-bearer-token-9999" not in json.dumps(res)

    # Disallowed sheet blocked before even downloading
    with pytest.raises(tab.TabularRequestRejected):
        tab.execute_tabular_request("onedrive", info, json.dumps({"sheet": "Private"}), ["Q4_Plan"])


def test_google_sheets_describe_and_read(monkeypatch):
    class FakeWorksheet:
        def __init__(self, title, values):
            self.title = title
            self._values = values
            self.row_count = len(values)
        def get_values(self, rng):
            if rng == "A1:GR1":
                return self._values[:1]
            if rng.startswith("A2:"):
                return self._values[1:]
            return self._values

    class FakeSpreadsheet:
        def worksheets(self):
            return [
                FakeWorksheet("KPIs", [["month", "mrr", "churn"], ["2026-10", "45000", "2.1"], ["2026-11", "48500", "1.9"]]),
                FakeWorksheet("Confidential", [["secret"], ["hidden"]]),
            ]

    monkeypatch.setattr(tab, "_open_google_spreadsheet", lambda *a, **kw: FakeSpreadsheet())
    info = {"path": "https://docs.google.com/spreadsheets/d/abc123", "credentials_json": '{"private_key":"secret-pk-9999"}'}

    desc = tab.describe_tabular_source("google_sheets", info, ["KPIs"], source_label="finance_sheet")
    assert all(r[0] == "KPIs" for r in desc["rows"])
    assert [r[1] for r in desc["rows"]] == ["month", "mrr", "churn"]

    read = tab.execute_tabular_request("google_sheets", info, json.dumps({"sheet": "KPIs"}), ["KPIs"], source_label="finance_sheet")
    assert read["columns"] == ["month", "mrr", "churn"]
    assert read["rows"] == [["2026-10", 45000, 2.1], ["2026-11", 48500, 1.9]]


def test_portal_tabular_datasource_grant_describe_read_and_preview(django_user_model, settings, tmp_path):
    settings.DATA_DIR = str(tmp_path)
    org = Organization.objects.create(name="Tabular Org", slug="tab-org")
    studio = Studio.objects.create(org=org, name="BI", slug="bi")
    user = django_user_model.objects.create_user(email="analyst@tab.test", password="pw", name="Analyst")
    OrgMembership.objects.create(org=org, user=user, role="admin")
    StudioMembership.objects.create(studio=studio, user=user, role="developer")
    OrgAssistantConfig.objects.create(org=org, enabled=True, provider="openai", model="gpt-5-mini", api_key="sk-test")

    # Write a real 75-row CSV file inside the studio's data-sources/files/ directory.
    rel_path = "data-sources/files/campaigns.csv"
    full_path = studio.project_root / rel_path
    full_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["campaign_id,channel,spend_eur"] + [f"C{i},search,{i * 100}" for i in range(1, 76)]
    full_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ds = DataSource.objects.create(
        studio=studio, name="campaign_targets", type="file",
        description="Monthly campaign target spreadsheet",
        config={"path": rel_path, "upload": True},
    )

    # Source appears in SourceGrantForm choices and validates cleanly.
    assert ds in list(source_choices(studio))
    grant_form = SourceGrantForm(
        data={"datasource": str(ds.pk), "revision": "0", "users": [str(user.pk)], "enabled": "on"},
        studio=studio, base_url="/s/tab-org/bi/settings/assistant-sources",
    )
    assert grant_form.is_valid(), grant_form.errors

    grant = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=True)
    grant.users.add(user)

    session = AssistantSession.objects.create(org=org, studio=studio, user=user, purpose="workspace")
    box = AssistantToolbox(studio, actor=user, session=session, scope="full")

    # 1. list_data_sources exposes safe file metadata without full server path.
    listed = json.loads(source_tools.execute(box, "list_data_sources", {}))
    assert len(listed["sources"]) == 1
    src = listed["sources"][0]
    assert src["name"] == "campaign_targets"
    assert src["type"] == "file"
    assert src["file_name"] == "campaigns.csv"
    assert "allowed_sheets" not in src
    assert str(tmp_path) not in json.dumps(listed)

    # 2. describe_source works on file sources!
    desc_admit = json.loads(source_tools.execute(box, "describe_source", {"source_id": grant.pk}))
    assert desc_admit["state"] == SourceQuery.ACCEPTED
    assert source_queries.process_next(worker_id="tab-worker") is True
    desc_job = SourceQuery.objects.get(pk=desc_admit["id"])
    assert desc_job.state == SourceQuery.SUCCEEDED
    assert [r[1] for r in desc_job.result["rows"]] == ["campaign_id", "channel", "spend_eur"]

    # 3. read_tabular_source stores full 75-row snapshot and returns 50-row preview!
    read_admit = json.loads(source_tools.execute(box, "read_tabular_source", {"source_id": grant.pk}))
    assert read_admit["state"] == SourceQuery.ACCEPTED
    assert read_admit["kind"] == SourceQuery.TABULAR
    assert source_queries.process_next(worker_id="tab-worker") is True
    read_job = SourceQuery.objects.get(pk=read_admit["id"])
    assert read_job.state == SourceQuery.SUCCEEDED
    assert len(read_job.result["rows"]) == 75

    public = source_queries.public_result(read_job, actor=user, studio=studio, session=session)
    assert len(public["result"]["rows"]) == source_queries.PREVIEW_ROWS
    assert public["result"]["total_rows"] == 75
    assert public["result"]["preview_truncated"] is True
    assert public["result"]["snapshot_available"] is True

    # 4. Provenance integrates into answer_review cell registry.
    ev = source_tools.evidence(read_job, public)
    ref = answer_review.reference({
        "role": "tool", "name": "read_tabular_source", "tool_use_id": "call_tab_1",
        "is_error": False, "provenance": ev,
    })
    assert ref is not None and ref["context"]["rows_returned"] == 75

    # 5. Path traversal on file source fails closed at resolve_grant!
    ds.config = {"path": "../../etc/passwd"}
    ds.save()
    res_err = source_tools.execute(box, "read_tabular_source", {"source_id": grant.pk})
    assert res_err.startswith("Error:")


def test_portal_onedrive_and_google_sheets_full_grant_and_worker_pipeline(django_user_model, monkeypatch):
    org = Organization.objects.create(name="Cloud Sheets Org", slug="cloud-org")
    studio = Studio.objects.create(org=org, name="Growth", slug="growth")
    user = django_user_model.objects.create_user(email="lead@cloud.test", password="pw", name="Lead")
    OrgMembership.objects.create(org=org, user=user, role="admin")
    StudioMembership.objects.create(studio=studio, user=user, role="developer")
    OrgAssistantConfig.objects.create(org=org, enabled=True, provider="openai", model="gpt-5-mini", api_key="sk-test")

    # 1. OneDrive / SharePoint Excel workbook through full SourceGrantForm + worker pipeline
    od_ds = DataSource.objects.create(
        studio=studio, name="sp_budget", type="onedrive",
        description="SharePoint Q4 budget workbook",
        config={
            "tenant_id": "tenant-abc", "client_id": "client-abc",
            "site_url": "contoso.sharepoint.com:/sites/finance",
            "path": "/Shared/Q4_Budget.xlsx",
        },
        credentials={"client_secret": "ultra-secret-ms-cred"},
    )
    assert od_ds in list(source_choices(studio))
    od_form = SourceGrantForm(
        data={"datasource": str(od_ds.pk), "revision": "0", "users": [str(user.pk)], "enabled": "on"},
        studio=studio, base_url="/s/cloud-org/growth/settings/assistant-sources",
    )
    assert od_form.is_valid(), od_form.errors
    od_grant = SourceReadGrant.objects.create(studio=studio, datasource=od_ds, enabled=True)
    od_grant.users.add(user)

    # 2. Google Sheets source through full SourceGrantForm + worker pipeline
    gs_ds = DataSource.objects.create(
        studio=studio, name="gs_forecast", type="google_sheets",
        description="Marketing weekly forecast sheet",
        config={"path": "https://docs.google.com/spreadsheets/d/test-sheet-id"},
        credentials={"credentials_json": '{"type":"service_account","private_key":"secret-google-pk"}'},
    )
    assert gs_ds in list(source_choices(studio))
    gs_form = SourceGrantForm(
        data={"datasource": str(gs_ds.pk), "revision": "0", "users": [str(user.pk)], "enabled": "on"},
        studio=studio, base_url="/s/cloud-org/growth/settings/assistant-sources",
    )
    assert gs_form.is_valid(), gs_form.errors
    gs_grant = SourceReadGrant.objects.create(studio=studio, datasource=gs_ds, enabled=True)
    gs_grant.users.add(user)

    # Mock outbound Microsoft Graph + Google Sheets transport inside the worker
    xlsx_bytes = _make_xlsx_bytes({
        "Budget": [["team", "q4_eur"], ["Paid", 85000], ["Brand", 40000]],
        "Salaries": [["person", "pay"], ["CEO", 999999]],
    })
    monkeypatch.setattr(tab, "_download_onedrive_bytes", lambda info, **kw: (xlsx_bytes, ".xlsx", ["ephemeral-graph-tok"]))

    class FakeWS:
        def __init__(self, title, values):
            self.title, self._values, self.row_count = title, values, len(values)
        def get_values(self, rng):
            if rng == "A1:GR1":
                return self._values[:1]
            if rng.startswith("A2:"):
                return self._values[1:]
            return self._values

    class FakeSS:
        def worksheets(self):
            return [
                FakeWS("Weekly", [["week", "leads"], ["2026-W46", "410"], ["2026-W47", "465"]]),
                FakeWS("PrivateTab", [["note"], ["hidden"]]),
            ]

    monkeypatch.setattr(tab, "_open_google_spreadsheet", lambda *a, **kw: FakeSS())

    session = AssistantSession.objects.create(org=org, studio=studio, user=user, purpose="workspace")
    box = AssistantToolbox(studio, actor=user, session=session, scope="full")

    # list_data_sources returns both cloud sources with zero secrets exposed
    listed_raw = source_tools.execute(box, "list_data_sources", {})
    assert "ultra-secret-ms-cred" not in listed_raw
    assert "secret-google-pk" not in listed_raw
    listed = json.loads(listed_raw)["sources"]
    assert {s["name"]: s["type"] for s in listed} == {"sp_budget": "onedrive", "gs_forecast": "google_sheets"}

    # OneDrive: describe -> read Budget -> reject Salaries
    from apps.assistant import storage
    od_desc = json.loads(source_tools.execute(box, "describe_source", {"source_id": od_grant.pk}))
    assert source_queries.process_next(worker_id="cloud-w") is True
    storage.release(session)
    od_desc_job = SourceQuery.objects.get(pk=od_desc["id"])
    assert od_desc_job.state == SourceQuery.SUCCEEDED
    assert {r[0] for r in od_desc_job.result["rows"]} == {"Budget", "Salaries"}

    od_read = json.loads(source_tools.execute(box, "read_tabular_source", {"source_id": od_grant.pk, "sheet": "Budget"}))
    assert source_queries.process_next(worker_id="cloud-w") is True
    storage.release(session)
    od_read_job = SourceQuery.objects.get(pk=od_read["id"])
    assert od_read_job.state == SourceQuery.SUCCEEDED
    assert od_read_job.result["rows"] == [["Paid", 85000], ["Brand", 40000]]
    assert "ultra-secret-ms-cred" not in json.dumps(od_read_job.result)

    od_bad_limit = source_tools.execute(box, "read_tabular_source", {"source_id": od_grant.pk, "sheet": "Budget", "offset": -1})
    assert od_bad_limit.startswith("Error:") and "offset" in od_bad_limit

    # Google Sheets: describe -> read Weekly -> verify answer_review cell registry
    gs_desc = json.loads(source_tools.execute(box, "describe_source", {"source_id": gs_grant.pk}))
    assert source_queries.process_next(worker_id="cloud-w") is True
    storage.release(session)
    gs_desc_job = SourceQuery.objects.get(pk=gs_desc["id"])
    assert gs_desc_job.state == SourceQuery.SUCCEEDED
    assert {r[0] for r in gs_desc_job.result["rows"]} == {"Weekly", "PrivateTab"}

    gs_read = json.loads(source_tools.execute(box, "read_tabular_source", {"source_id": gs_grant.pk, "sheet": "Weekly"}))
    assert source_queries.process_next(worker_id="cloud-w") is True
    storage.release(session)
    gs_read_job = SourceQuery.objects.get(pk=gs_read["id"])
    assert gs_read_job.state == SourceQuery.SUCCEEDED
    assert gs_read_job.result["rows"] == [["2026-W46", 410], ["2026-W47", 465]]

    gs_pub = source_queries.public_result(gs_read_job, actor=user, studio=studio, session=session)
    gs_ref = answer_review.reference({
        "role": "tool", "name": "read_tabular_source", "tool_use_id": "call_gs_1",
        "is_error": False, "provenance": source_tools.evidence(gs_read_job, gs_pub),
    })
    assert gs_ref is not None and gs_ref["context"]["rows_returned"] == 2

    gs_bad_limit = source_tools.execute(box, "read_tabular_source", {"source_id": gs_grant.pk, "sheet": "Weekly", "limit": 999999})
    assert gs_bad_limit.startswith("Error:") and "limit" in gs_bad_limit


def test_audit_regressions_tabular_security_and_bounds(tmp_path, monkeypatch):
    # 1. Header deduplication produces strictly unique column names
    assert tab._dedupe_headers(["sales", "sales_2", "sales"]) == ["sales", "sales_2", "sales_3"]

    # 2. CSV & Parquet enforce whole-file '*' grant (named sheet grant rejected!)
    csv_file = tmp_path / "data.csv"
    csv_file.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(tab.TabularRequestRejected, match="\\*"):
        tab.execute_tabular_request("file", {"resolved_path": str(csv_file)}, "{}", ["Sheet1"])
    with pytest.raises(tab.TabularRequestRejected, match="\\*"):
        tab.describe_tabular_source("file", {"resolved_path": str(csv_file)}, ["Sheet1"])

    # 3. Legacy .xls is no longer accepted
    assert ".xls" not in tab.SUPPORTED_FILE_EXTS
    xls_file = tmp_path / "legacy.xls"
    xls_file.write_bytes(b"dummy")
    with pytest.raises(tab.TabularRequestRejected, match="Unsupported file extension"):
        tab.describe_tabular_source("file", {"resolved_path": str(xls_file)}, ["*"])

    # 4. SharePoint full https:// URLs normalize to Graph syntax and reject traversal/injection
    assert tab.normalize_sharepoint_site_ref("https://contoso.sharepoint.com/sites/eng/") == "contoso.sharepoint.com:/sites/eng"
    assert tab.normalize_sharepoint_site_ref("contoso.sharepoint.com:/sites/eng") == "contoso.sharepoint.com:/sites/eng"
    for bad_site in (
        "http://contoso.sharepoint.com/sites/eng",
        "contoso.sharepoint.com:/sites/../admin",
        "../organization",
        "contoso.sharepoint.com:/sites/eng?foo=1",
        "contoso.sharepoint.com:/sites/%2e%2e/admin",
    ):
        with pytest.raises(tab.TabularRequestRejected):
            tab.normalize_sharepoint_site_ref(bad_site)
    for bad_path in ("/Finance/../Secrets.xlsx", "/Finance/%2e%2e/Secrets.xlsx", "/Finance/a.xlsx?x=1"):
        with pytest.raises(tab.TabularRequestRejected):
            tab._validate_onedrive_file_path(bad_path)

    # 5. Google Sheets rejects credentials_path and silent ADC when portal flags are False (default)
    with pytest.raises(tab.TabularRequestRejected, match="inline service-account credentials_json"):
        tab._open_google_spreadsheet({"path": "sheet-1", "credentials_path": "/etc/secret.json"})
    with pytest.raises(tab.TabularRequestRejected, match="inline service-account credentials_json"):
        tab._open_google_spreadsheet({"path": "sheet-1"})

    # 6. Google Sheets read fetches header + bounded offset window only (never rows 2..offset!)
    requested_ranges = []

    class WindowWS:
        title = "BigSheet"
        row_count = 50000
        def get_values(self, rng):
            requested_ranges.append(rng)
            if rng == "A1:GR1":
                return [["id", "val"]]
            return [["101", "x"], ["102", "y"]]

    class WindowSS:
        def worksheets(self):
            return [WindowWS()]

    monkeypatch.setattr(tab, "_open_google_spreadsheet", lambda *a, **kw: WindowSS())
    res = tab.execute_tabular_request(
        "google_sheets",
        {"path": "id-1", "credentials_json": '{"private_key":"pk-1234"}'},
        json.dumps({"sheet": "BigSheet", "offset": 100, "limit": 10}),
        ["BigSheet"],
    )
    assert requested_ranges == ["A1:GR1", "A102:GR112"]
    assert res["rows"] == [[101, "x"], [102, "y"]]

    # 7. NaN/Infinity rejected, inner credentials_json scrubbed, OneDrive 302 uses SSRF-pinned IP fetch
    with pytest.raises(tab.TabularRequestRejected):
        tab.validate_tabular_request('{"sheet": "S", "offset": NaN}', ["*"])
    secrets = tab._secrets_to_scrub({
        "client_secret": "cs+1/2",
        "credentials_json": json.dumps({"private_key": "pk\nline", "private_key_id": "pkid-9"}),
    })
    scrubbed = tab._scrub("cs%2B1%2F2 pk\\nline pkid-9", secrets)
    assert "cs%2B1%2F2" not in scrubbed and "pk\\nline" not in scrubbed and "pkid-9" not in scrubbed

    import msal
    import requests
    from trellum.data import assistant_http_api as http_api

    class FakeResp:
        def __init__(self, status_code, headers=None, json_data=None):
            self.status_code = status_code
            self.headers = headers or {}
            self._json = json_data or {}

        def json(self):
            return self._json

        def close(self):
            pass

    class FakeSession:
        def __init__(self):
            self.trust_env = True

        def get(self, url, **kwargs):
            if "/sites/" in url and "/content" not in url:
                return FakeResp(200, json_data={"id": "site-123"})
            return FakeResp(302, headers={"Location": "https://evil-private.example/secret.csv"})

        def close(self):
            pass

    class FakeApp:
        def __init__(self, *a, **kw):
            pass

        def acquire_token_for_client(self, scopes):
            return {"access_token": "graph-tok-1"}

    monkeypatch.setattr(msal, "ConfidentialClientApplication", FakeApp)
    monkeypatch.setattr(requests, "Session", FakeSession)
    monkeypatch.setattr(
        http_api.socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(http_api.socket.AF_INET, http_api.socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))],
    )
    with pytest.raises(tab.TabularExecutionError, match="rejected"):
        tab._download_onedrive_bytes(
            {
                "tenant_id": "11111111-1111-1111-1111-111111111111",
                "client_id": "client-1",
                "client_secret": "sec-1",
                "site_url": "contoso.sharepoint.com:/sites/eng",
                "path": "/a.csv",
            },
            deadline=tab.time.monotonic() + 10.0,
        )


