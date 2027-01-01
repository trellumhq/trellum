"""Portal forms, binding security and report handoff for built-in Beta providers."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from django.db import connection
from django.utils import timezone

from apps.core import roles
from apps.datasources import probe_child
from apps.datasources.importer import import_yaml
from apps.datasources.materialize import materialize
from apps.datasources.models import BETA_TYPES, DataSource, RepoDataSource
from apps.datasources.repo_sync import sync_repo_datasources
from apps.datasources.status import SourceState, report_blockers, report_states
from apps.datasources.tests.test_firebase_analytics import account_json
from trellum.data import beta_connectors, datasource_config
from trellum.report import ReportContext

pytestmark = pytest.mark.django_db

FORM = {"HTTP_X_TRELLUM_FORM": "1"}
PROVIDER_CONFIG = {
    "adjust": {"app_token": "a1b2c3d4e5f6"},
    "appsflyer": {"app_id": "com.example.app"},
    "google_ads": {"customer_id": "1234567890", "login_customer_id": "2345678901"},
    "google_play": {"bucket": "gs://pubsite_prod_rev_00000000000000000000/stats/installs/", "package_name": "com.example.app"},
    "revenuecat": {"project_id": "proj123"},
    "s3": {"bucket": "test-beta-exports", "region": "eu-west-1", "object_key": "reports/sample.csv"},
    "stripe": {},
    "vercel": {"project_id": "prj_123"},
}


def _secrets(kind, account_json):
    if kind in {"google_play", "google_ads"}:
        return {"credentials_json": account_json}
    if kind == "s3":
        return {"aws_access_key_id": "AKIA0000000000000001", "aws_secret_access_key": "S" * 40}
    return {"access_token": "rk_test_synthetic123" if kind == "stripe" else "synthetic-provider-key"}


def _report(studio, sources):
    return SimpleNamespace(studio=studio, config={"data_sources": sources})


@pytest.mark.parametrize("kind", sorted(BETA_TYPES))
@pytest.mark.parametrize("org_scope", [False, True])
def test_configure_probe_replace_and_read_beta(
    kind, org_scope, login, org_admin, studio_tree, account_json, monkeypatch,
):
    studio = studio_tree
    client = login(org_admin)
    base = (
        f"/orgs/{studio.org.slug}/settings/datasources" if org_scope
        else f"/s/{studio.org.slug}/{studio.slug}/settings/datasources"
    )
    fields = PROVIDER_CONFIG[kind]
    credentials = _secrets(kind, account_json)
    data = {"name": "beta_source", "type": kind, **fields}
    marker = json.loads(account_json)["client_email"] if "credentials_json" in credentials else next(iter(credentials.values()))
    missing = client.post(base + "/new", data, **FORM)
    assert missing.status_code == 400
    assert not DataSource.objects.filter(name=data["name"]).exists()

    response = client.post(
        base + f"/new?type={kind}",
        {**data, **credentials, "user": "unrelated-user", "password": "unrelated-secret"},
        **FORM,
    )
    assert response.status_code == 200 and response.json()["source_beta"], response.content
    assert marker.encode() not in response.content
    source = DataSource.objects.get(name=data["name"])
    assert source.scope == ("org" if org_scope else "studio")
    assert source.config == {**fields, "credential_binding": fields}
    assert source.credentials == credentials
    with connection.cursor() as cursor:
        cursor.execute("SELECT credentials FROM datasources_datasource WHERE id = %s", [source.pk])
        encrypted = cursor.fetchone()[0]
    assert encrypted and marker not in str(encrypted)

    edit = base + f"/{source.name}/edit"
    assert marker.encode() not in client.get(edit).content
    response = client.post(edit, {**data, "action": "save"}, **FORM)
    assert response.status_code == 200
    source.refresh_from_db()
    assert source.credentials == credentials
    edited_credentials = {k: v.replace("synthetic", "replacement") for k, v in credentials.items()}
    if kind == "s3":
        edited_credentials = {"aws_access_key_id": "AKIA0000000000000002", "aws_secret_access_key": "T" * 40}
    response = client.post(edit, {**data, **edited_credentials, "action": "save"}, **FORM)
    assert response.status_code == 200, response.content
    assert all(response.json()["values"][key] == "" for key in credentials)
    source.refresh_from_db()
    assert source.credentials == edited_credentials
    catalogue = client.get(base + "/new?catalog=1")
    assert kind in {entry.kind for entry in catalogue.context["available_connectors"]}

    def provider_read(provider, info, options):
        assert provider == kind
        assert set(options) == ({"month"} if kind == "google_play" else set() if kind == "s3" else {"start", "end"})
        assert all(info[key] == value for key, value in edited_credentials.items())
        return ["example"], [{"example": 1}]

    def probe(provider, info, *, timeout):
        assert timeout > 0
        ok, detail = probe_child._probe(provider, info)
        return SimpleNamespace(ok=ok, detail=detail, timed_out=False)

    monkeypatch.setattr(beta_connectors, "_read_with_deadline", provider_read)
    monkeypatch.setattr("apps.datasources.testing.run_probe", probe)
    tested = client.post(response.json()["test_url"])
    assert tested.status_code == 200 and tested.json()["ok"], tested.content
    source.refresh_from_db()
    assert source.last_check_ok
    assert materialize(studio) == {}
    assert materialize(studio, report=_report(studio, ["other_source"])) == {}
    assert materialize(studio, report=_report(studio, [source.name, {"name": source.name, "type": "http_api"}])) == {}
    report = _report(studio, [{"name": source.name}])
    env = materialize(studio, report=report)
    expected = {f"{source.env_prefix}_{key.upper()}": value for key, value in edited_credentials.items()}
    from trellum.log_capture import SecretFilter
    from trellum.redaction import environment_secrets

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    secrets = environment_secrets()
    for secret in edited_credentials.values():
        assert SecretFilter(secrets).feed(secret.encode(), final=True) == b"[REDACTED]"
    assert json.loads(env.pop("TRELLUM_SCALAR_SECRET_NAMES")) == list(expected)
    assert env == expected
    rendered = (studio.datasources_dir / "config.yaml").read_text()
    assert all(secret not in rendered for secret in edited_credentials.values())
    assert yaml.safe_load(rendered)["sources"][source.name] == {
        "type": kind, **fields, "runtime_binding": True, "credentials": {"local": source.env_prefix},
    }
    monkeypatch.setenv("FW_PROJECT_ROOT", str(studio.project_root))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    datasource_config.invalidate_datasource_cache()
    try:
        ctx = ReportContext(report.config, "sample", str(studio.output_dir))
        assert ctx.read_source(source.name)["example"].tolist() == [1]
    finally:
        datasource_config.invalidate_datasource_cache()


@pytest.mark.parametrize("kind", sorted(BETA_TYPES))
def test_declaration_and_legacy_import_keep_only_beta_fields(kind, studio_tree, account_json, tmp_path):
    studio = studio_tree
    fields = PROVIDER_CONFIG[kind]
    credentials = _secrets(kind, account_json)
    source = DataSource.objects.create(
        studio=studio, name="beta_source", type="http_api", credentials={"access_token": "old-credential"},
    )
    raw = yaml.safe_dump({"sources": {source.name: {
        "type": kind, **fields, **credentials, "password": "unrelated-secret",
        "credentials": {"local": "UNTRUSTED"}, "local_env": "UNTRUSTED",
    }}})
    assert sync_repo_datasources(studio, raw) == 1
    assert RepoDataSource.objects.get(name=source.name).config == fields
    assert materialize(studio, report=_report(studio, [source.name])) == {}
    path = tmp_path / "source.yaml"
    path.write_text(raw)
    assert import_yaml(studio, path) == ([source.name], [source.name])
    source.refresh_from_db()
    assert source.config == fields
    assert source.credentials is None


def test_beta_scope_permissions_and_type_switch(login, member, studio, grant_studio):
    grant = grant_studio(member, studio, roles.DEVELOPER)
    client = login(member)
    org = studio.org
    base = f"/s/{org.slug}/{studio.slug}/settings/datasources"
    setup = base + "/new?type=stripe"
    data = {"name": "stripe_billing", "type": "stripe", "access_token": "rk_test_synthetic"}
    assert client.get(setup).status_code == 403
    assert client.post(setup, data, **FORM).status_code == 403
    grant.role = roles.ADMIN
    grant.save(update_fields=["role"])
    assert client.post(f"/orgs/{org.slug}/settings/datasources/new?type=stripe", data, **FORM).status_code == 403
    assert client.post(setup, data, **FORM).status_code == 200
    source = DataSource.objects.get(name=data["name"])
    edit = base + f"/{source.name}/edit"
    response = client.post(edit, {
        "action": "save", "name": source.name, "type": "appsflyer", "app_id": "com.example.app",
    }, **FORM)
    assert response.status_code == 400
    source.refresh_from_db()
    assert source.type == "stripe" and source.credentials["access_token"] == data["access_token"]

    response = client.post(edit, {
        "action": "save", "name": source.name, "type": "http_api", "base_url": "https://example.org",
    }, **FORM)
    assert response.status_code == 200
    source.refresh_from_db()
    assert source.type == "http_api" and source.credentials is None


def test_changed_repo_resource_blocks_probe_draft_and_build_until_reapproved(
    login, org_admin, studio_tree, monkeypatch,
):
    studio = studio_tree
    client = login(org_admin)
    base = f"/s/{studio.org.slug}/{studio.slug}/settings/datasources"
    initial = {"app_id": "com.example.first"}
    changed = {"app_id": "com.example.second"}
    credentials = {"access_token": "synthetic-first-resource"}
    data = {"name": "app_installations", "type": "appsflyer"}
    assert client.post(base + "/new", {**data, **initial, **credentials}, **FORM).status_code == 200
    source = DataSource.objects.get(name=data["name"])
    edit = base + f"/{source.name}/edit"
    DataSource.objects.filter(pk=source.pk).update(last_check_ok=True, last_check_at=timezone.now())

    def declare(config):
        sync_repo_datasources(studio, yaml.safe_dump({"sources": {source.name: {
            "type": source.type, **config, "access_token": "repository-secret",
            "credential_binding": config,
        }}}))

    declare(initial)
    report = _report(studio, [source.name])
    assert report_states(report)[0].last_check_ok is True
    env_key = f"{source.env_prefix}_ACCESS_TOKEN"
    assert materialize(studio, report=report)[env_key] == credentials["access_token"]

    declare(changed)
    assert RepoDataSource.objects.get(name=source.name).config == changed
    assert report_blockers(report) == [report_states(report)[0]]
    state = report_states(report)[0]
    assert state.state == SourceState.NEEDS_CREDENTIALS and state.last_check_ok is None
    assert "Provider settings changed" in state.detail
    assert materialize(studio, report=report) == {}
    editor = client.get(edit)
    assert b"com.example.first" in editor.content and b"com.example.second" in editor.content
    assert b"repository-secret" not in editor.content and b"synthetic-first-resource" not in editor.content

    probe = Mock(return_value=SimpleNamespace(ok=True, detail="Verified.", timed_out=False))
    monkeypatch.setattr("apps.datasources.testing.run_probe", probe)
    test_url = f"/s/{studio.org.slug}/{studio.slug}/api/datasources/{source.name}/test"
    tested = client.post(test_url)
    assert not tested.json()["ok"]
    for action in ("test_draft", "save"):
        response = client.post(edit, {"action": action, "revision": editor.context["revision"]}, **FORM)
        assert response.status_code == 400
        assert b"Provider settings changed" in response.content
    probe.assert_not_called()
    source.refresh_from_db()
    assert source.credentials == credentials

    approved = {"access_token": "synthetic-second-resource"}
    response = client.post(edit, {"action": "save", **approved}, **FORM)
    assert response.status_code == 200, response.content
    assert approved["access_token"].encode() not in response.content
    source.refresh_from_db()
    assert source.config == {**changed, "credential_binding": changed}
    assert source.credentials == approved and source.last_check_ok is None
    assert not report_blockers(report)
    assert materialize(studio, report=report)[env_key] == approved["access_token"]
    assert client.post(test_url).json()["ok"]
    assert probe.call_args.args == ("appsflyer", {**changed, **approved})


def test_import_changed_beta_resource_keeps_approval_and_invalidates_check(
    studio_tree, tmp_path,
):
    fields = {"app_id": "com.example.first"}
    source = DataSource.objects.create(
        studio=studio_tree, name="app_installations", type="appsflyer",
        config={**fields, "credential_binding": fields}, credentials={"access_token": "synthetic-first-resource"},
        last_check_ok=True, last_check_at=timezone.now(),
    )
    changed = {"app_id": "com.example.second"}
    path = tmp_path / "source.yaml"
    path.write_text(yaml.safe_dump({"sources": {source.name: {
        "type": source.type, **changed, "access_token": "imported-secret", "credential_binding": changed,
    }}}))
    assert import_yaml(studio_tree, path) == ([source.name], [source.name])
    source.refresh_from_db()
    assert source.config == {**changed, "credential_binding": fields}
    assert source.credentials == {"access_token": "synthetic-first-resource"}
    assert source.last_check_ok is None and source.last_check_at is None
    assert materialize(studio_tree, report=_report(studio_tree, [source.name])) == {}
