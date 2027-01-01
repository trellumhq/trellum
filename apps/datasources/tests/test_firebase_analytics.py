"""Portal binding and report execution for Firebase Analytics with synthetic Google data."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.db import connection

from apps.core import roles
from apps.datasources import probe_child
from apps.datasources.catalog import states_for
from apps.datasources.forms import DataSourceForm
from apps.datasources.importer import import_yaml
from apps.datasources.materialize import materialize
from apps.datasources.models import DataSource, RepoDataSource
from apps.datasources.repo_sync import sync_repo_datasources
from apps.datasources.status import SourceState, report_blockers
from apps.datasources.testing import check_binding
from apps.runner.executor import child_env
from trellum.data import datasource_config, firebase_analytics
from trellum.report import ReportContext

pytestmark = pytest.mark.django_db

KIND = "firebase_analytics"
IDS = {"property_id": "123", "stream_id": "456"}
FORM_HEADERS = {"HTTP_X_TRELLUM_FORM": "1"}


@pytest.fixture(scope="module")
def account_json():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    )
    return json.dumps({
        "type": "service_account",
        "client_email": "synthetic-reader@sample.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
        "private_key": pem.decode(),
        "private_key_id": "a" * 40,
    })


def _report(studio, sources):
    return SimpleNamespace(studio=studio, config={"data_sources": sources})


def _google_response(day, stream):
    return {
        "dimensionHeaders": [{"name": "date"}, {"name": "streamId"}],
        "metricHeaders": [{"name": "activeUsers", "type": "TYPE_INTEGER"}],
        "metadata": {"timeZone": "UTC"},
        "rowCount": 1,
        "rows": [{
            "dimensionValues": [{"value": day}, {"value": stream}],
            "metricValues": [{"value": "0"}],
        }],
    }


@pytest.mark.parametrize("org_scope", [False, True])
def test_create_edit_and_test_saved_service_account(
    login, org_admin, org, studio_tree, account_json, monkeypatch, org_scope,
):
    client = login(org_admin)
    base = (
        f"/orgs/{org.slug}/settings/datasources" if org_scope
        else f"/s/{org.slug}/{studio_tree.slug}/settings/datasources"
    )
    data = {"name": "app_analytics", "type": KIND, **IDS}
    url = f"{base}/new?type={KIND}"
    marker = json.loads(account_json)["client_email"].encode()
    failed = client.post(url, {**data, "property_id": "properties/123", "credentials_json": account_json})
    assert b"Enter the numeric ID" in failed.content
    assert marker not in failed.content
    rejected = client.post(url, {**data, "credentials_json": '{"access_token":"synthetic-unauthorized"}'},
                           **FORM_HEADERS)
    assert rejected.status_code == 400
    assert "credentials_json" in rejected.json()["errors"]
    assert b"synthetic-unauthorized" not in rejected.content
    assert not DataSource.objects.filter(name=data["name"]).exists()

    response = client.post(url, {**data, "credentials_json": account_json}, **FORM_HEADERS)
    assert response.status_code == 200 and response.json()["ok"]
    assert marker not in response.content
    source = DataSource.objects.get(name=data["name"])
    assert source.scope == ("org" if org_scope else "studio")
    assert source.config == IDS
    assert source.credentials == {"credentials_json": account_json}
    with connection.cursor() as cursor:
        cursor.execute("SELECT credentials FROM datasources_datasource WHERE id = %s", [source.pk])
        encrypted = cursor.fetchone()[0]
    assert encrypted and marker.decode() not in str(encrypted)

    edit_url = f"{base}/{source.name}/edit"
    editor = client.get(edit_url)
    assert editor.status_code == 200 and marker not in editor.content
    assert b"Service account JSON" in editor.content
    assert b'aria-label="AI chat access"' not in editor.content
    response = client.post(edit_url, {
        **data, "action": "save", "description": "Android app", "credentials_json": "",
    }, **FORM_HEADERS)
    assert response.status_code == 200 and response.json()["values"]["credentials_json"] == ""
    source.refresh_from_db()
    assert source.credentials == {"credentials_json": account_json}
    assert source.description == "Android app"
    catalogue = client.get(f"{base}/new?catalog=1")
    assert KIND in {entry.kind for entry in catalogue.context["available_connectors"]}

    def report(credentials, property_id, stream_id, start, end, days):
        assert (credentials, property_id, stream_id, start, end, days) == (
            account_json, *IDS.values(), "9daysAgo", "3daysAgo", 7,
        )
        day = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y%m%d")
        return _google_response(day, stream_id)

    def fake_bounded_probe(kind, info, *, timeout):
        assert timeout > 0
        ok, detail = probe_child._probe(kind, info)
        return SimpleNamespace(ok=ok, detail=detail, timed_out=False)

    monkeypatch.setattr(firebase_analytics, "request_report", report)
    monkeypatch.setattr("apps.datasources.testing.run_probe", fake_bounded_probe)
    tested = client.post(response.json()["test_url"])
    assert tested.status_code == 200 and tested.json()["ok"], tested.content
    assert marker not in tested.content
    source.refresh_from_db()
    assert source.last_check_ok is True


def test_studio_admin_cannot_save_org_credentials(login, member, org, studio, grant_studio):
    grant_studio(member, studio, roles.ADMIN)
    data = {"name": "app_analytics", "type": KIND, **IDS, "credentials_json": "synthetic"}
    response = login(member).post(f"/orgs/{org.slug}/settings/datasources/new?type={KIND}", data)
    assert response.status_code == 403
    assert not DataSource.objects.exists()


@pytest.mark.parametrize("declared", [False, True])
def test_materialized_report_reads_only_its_firebase_source(studio_tree, account_json, monkeypatch, declared):
    source = DataSource.objects.create(
        studio=studio_tree, name="app_analytics", type=KIND,
        config={"property_id": "987", "stream_id": "654"} if declared else IDS,
        credentials={"credentials_json": account_json},
    )
    report_sources = [source.name]
    if declared:
        # Keep the inline report declaration as it came from the repository.
        # Its IDs win over the saved connection and its credential settings are discarded.
        inline = {
            "name": source.name, "type": KIND, **IDS,
            "credentials_json": "synthetic-inline-secret", "credentials_path": "ignored",
            "credentials": {"local": "UNTRUSTED_PREFIX"},
        }
        report_sources = [inline]
        config_yaml = yaml.safe_dump({"sources": {source.name: inline}})
        assert sync_repo_datasources(studio_tree, config_yaml) == 1
        assert RepoDataSource.objects.get(name=source.name).config == IDS
    report = _report(studio_tree, report_sources)
    assert report_blockers(report) == []
    assert materialize(studio_tree) == {}
    assert materialize(studio_tree, report=_report(studio_tree, [])) == {}
    env = materialize(studio_tree, report=report)
    key_name = f"{source.env_prefix}_CREDENTIALS_JSON"
    assert env[key_name] == account_json
    assert json.loads(env["TRELLUM_SCALAR_SECRET_NAMES"]) == [key_name]
    config_text = (studio_tree.datasources_dir / "config.yaml").read_text()
    assert "private_key" not in config_text and "synthetic-inline-secret" not in config_text
    assert yaml.safe_load(config_text)["sources"][source.name] == {
        "type": KIND, **IDS, "credentials": {"local": source.env_prefix}, "runtime_binding": True,
    }
    prepared_env = child_env(studio_tree, env)
    monkeypatch.setenv("FW_PROJECT_ROOT", prepared_env["FW_PROJECT_ROOT"])
    monkeypatch.setenv(key_name, prepared_env[key_name])
    datasource_config.invalidate_datasource_cache()

    def google_response(credentials, property_id, stream_id, start, end, days):
        assert credentials == account_json
        assert (property_id, stream_id) == tuple(IDS.values())
        assert (start, end, days) == ("2026-07-07", "2026-07-07", 1)
        return _google_response("20260707", stream_id)

    monkeypatch.setattr(firebase_analytics, "_request_with_deadline", google_response)
    try:
        ctx = ReportContext(report.config, "sample", str(studio_tree.output_dir))
        result = ctx.read_source(source.name, start="2026-07-07", end="2026-07-07")
        assert result["active_users"].tolist() == [0]
        monkeypatch.delenv(key_name)
        with pytest.raises(firebase_analytics.GA4Error, match="CREDENTIALS_JSON"):
            ctx.read_source(source.name, start="2026-07-07", end="2026-07-07")
    finally:
        datasource_config.invalidate_datasource_cache()


@pytest.mark.parametrize("declared_kind,binding_kind", [(KIND, "google_sheets"), ("google_sheets", KIND), ("secret", KIND)])
def test_mismatched_declaration_blocks_probe_and_materialization(studio_tree, account_json, monkeypatch,
                                                               declared_kind, binding_kind):
    source = DataSource.objects.create(
        studio=studio_tree, name="analytics", type=binding_kind,
        config=IDS if binding_kind == KIND else {"path": "sheet"}, credentials={"credentials_json": account_json},
    )
    config = {KIND: IDS, "google_sheets": {"path": "sheet"}, "secret": {}}
    RepoDataSource.objects.create(studio=studio_tree, name=source.name, type=declared_kind,
                                  config=config[declared_kind])
    state = states_for(studio_tree, [source.name])[source.name]
    assert state.state == SourceState.NEEDS_CREDENTIALS and "different types" in state.detail
    unexpected_probe = Mock()
    monkeypatch.setattr("apps.datasources.testing.run_probe", unexpected_probe)
    ok, detail = check_binding(source, studio_tree)
    assert not ok and "different types" in detail
    unexpected_probe.assert_not_called()
    report = _report(studio_tree, [source.name])
    assert report_blockers(report)
    for selected in (None, report, _report(studio_tree, [])):
        assert materialize(studio_tree, report=selected) == {}
        config_yaml = yaml.safe_load((studio_tree.datasources_dir / "config.yaml").read_text())
        assert source.name not in config_yaml["sources"]


@pytest.mark.parametrize("source_type,replacement", [(KIND, "google_sheets"), ("google_sheets", KIND)])
def test_switching_connector_type_never_reuses_saved_json(studio_tree, account_json, source_type, replacement):
    source = DataSource.objects.create(
        studio=studio_tree, name="analytics", type=source_type, credentials={"credentials_json": account_json},
    )
    data = {"name": source.name, "type": replacement, **IDS, "path": "sheet", "credentials_json": ""}
    form = DataSourceForm(data, instance=source, studio=studio_tree, fixed_scope="studio")
    if replacement == KIND:
        assert not form.is_valid()
        assert "credentials_json" in form.errors
    else:
        assert form.is_valid(), form.errors
        assert not form.candidate().credentials


def test_repository_editor_requires_fresh_credentials_for_replacement_type(
    login, org_admin, studio_tree, account_json,
):
    source = DataSource.objects.create(
        studio=studio_tree, name="app_analytics", type="google_sheets",
        config={"path": "sheet"}, credentials={"credentials_json": account_json},
    )
    declaration = RepoDataSource.objects.create(studio=studio_tree, name=source.name, type=KIND, config=IDS)
    client = login(org_admin)
    base = f"/s/{studio_tree.org.slug}/{studio_tree.slug}/settings/datasources"
    edit_url = f"{base}/{source.name}/edit"
    form = client.get(edit_url).context["form"]
    assert set(form.fields) == {"credentials_json"}
    rejected = client.post(edit_url, {"action": "save", "credentials_json": ""}, **FORM_HEADERS)
    assert rejected.status_code == 400
    assert "credentials_json" in rejected.json()["errors"]
    source.refresh_from_db()
    assert source.type == "google_sheets"
    payload = {"action": "save", "credentials_json": account_json, "property_id": "999"}
    accepted = client.post(edit_url, payload, **FORM_HEADERS)
    assert accepted.status_code == 200 and accepted.json()["ok"]
    source.refresh_from_db()
    declaration.refresh_from_db()
    assert source.type == KIND
    assert declaration.config == IDS
    assert source.credentials == {"credentials_json": account_json}
    assert "property_id" not in source.config


def test_invalid_repository_ids_do_not_fall_back_to_saved_ids(studio_tree, account_json):
    source = DataSource.objects.create(
        studio=studio_tree, name="app_analytics", type=KIND, config=IDS,
        credentials={"credentials_json": account_json},
    )
    invalid_ids = {"property_id": True, "stream_id": "not-an-id"}
    config = yaml.safe_dump({"sources": {source.name: {"type": KIND, **invalid_ids}}})
    sync_repo_datasources(studio_tree, config)
    report = _report(studio_tree, [source.name])
    assert report_blockers(report)[0].missing == ["property_id", "stream_id"]
    assert materialize(studio_tree, report=report) == {}


@pytest.mark.parametrize("old_type,new_type", [(KIND, "google_sheets"), ("google_sheets", KIND)])
def test_project_import_drops_credentials_on_type_change(studio_tree, account_json, tmp_path, old_type, new_type):
    source = DataSource.objects.create(
        studio=studio_tree, name="analytics", type=old_type,
        credentials={"credentials_json": account_json}, last_check_ok=True,
    )
    config_file = tmp_path / "import-config.yaml"
    config_file.write_text(yaml.safe_dump({"sources": {source.name: {"type": new_type, **IDS}}}))

    assert import_yaml(studio_tree, config_file) == ([source.name], [source.name])
    source.refresh_from_db()
    assert source.type == new_type
    assert source.config == (IDS if new_type == KIND else {})
    assert source.credentials is None
    assert source.last_check_ok is None
