"""Hosted onboarding with synthetic provider responses and real portal permissions."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.urls import reverse

from apps.studios import provider_api as api, provider_operations as operations
from apps.studios.models import StudioRepo
from apps.studios.provider_credentials import clone_credentials, github_publishing_enabled
from apps.studios.provider_models import RepositoryOnboarding as Flow, StudioRepoProviderCredential as Credential

KEY = "owner/analysis"
HEAD = "a" * 40


@pytest.fixture
def provider_config(settings):
    settings.TRELLUM_REPO_PROVIDER_ORIGIN = "https://testserver"
    settings.TRELLUM_REPO_PROVIDERS = {
        provider: {"client_id": "test-client", "client_secret": "fixture-only", "write": True}
        for provider in api.LABELS
    }
    settings.TRELLUM_REPO_PROVIDERS["github"].update(app_slug="test-app", app_id="1", private_key="fixture-only")
    return settings.TRELLUM_REPO_PROVIDERS


@pytest.fixture
def studio_url(studio):
    return reverse("studio-repository-provider", args=[studio.org.slug, studio.slug])


def start(client, url, provider="github"):
    response = client.post(url, {"action": "start", "provider": provider}, secure=True)
    assert response.status_code == 302
    assert "fixture-only" not in response.url
    return parse_qs(urlsplit(response.url).query)["state"][0]


@pytest.mark.django_db
def test_configured_studio_admin_gets_a_session_bound_single_use_callback(provider_config, studio_url, login, org_admin):
    client = login(org_admin)
    other_client = Client()
    other_client.force_login(org_admin)
    state = start(client, studio_url)
    callback = reverse("repository-provider-callback")
    data = {"state": state, "code": "synthetic-code"}
    assert other_client.get(callback, data, secure=True).status_code == 404
    assert client.get(callback, {**data, "state": state[::-1]}, secure=True).status_code == 404
    assert client.get(callback, data, secure=True).status_code == 302
    flow = Flow.objects.get()
    assert flow.status == "queued" and not flow.state_digest
    assert flow.payload == json.dumps({"code": "synthetic-code"})
    assert client.get(callback, data, secure=True).status_code == 404
    assert client.get(studio_url, secure=True).status_code == 202
    assert other_client.get(studio_url, secure=True).status_code == 404


@pytest.mark.django_db
def test_start_requires_configuration_role_and_csrf(settings, provider_config, studio_url, login, org_admin, member):
    assert login(member).post(studio_url, {"action": "start", "provider": "github"}, secure=True).status_code in (403, 404)
    client = Client(enforce_csrf_checks=True)
    client.force_login(org_admin)
    assert client.post(studio_url, {"action": "start", "provider": "github"}, secure=True).status_code == 403
    settings.TRELLUM_REPO_PROVIDER_ORIGIN = ""
    assert login(org_admin).post(studio_url, {"action": "start", "provider": "github"}, secure=True).status_code == 404


@pytest.mark.parametrize("provider", ["github", "gitlab", "bitbucket"])
@pytest.mark.django_db
def test_inspect_propose_and_connect(provider, provider_config, studio_url, studio, login, org_admin, monkeypatch):
    client = login(org_admin)
    state = start(client, studio_url, provider)
    callback = reverse("repository-provider-callback")
    assert client.get(callback, {"state": state, "code": "fixture"}, secure=True).status_code == 302
    monkeypatch.setattr(api, "exchange", lambda *_a, **_kw: {"token": "synthetic-token", "expires": None})
    monkeypatch.setattr(api, "list_repos", lambda *_a: [KEY])
    assert operations.run_once([])
    assert b"synthetic-token" not in client.get(studio_url, secure=True).content

    info = {"key": KEY, "installation": 5 if provider == "github" else None,
            "github_repo_id": 11 if provider == "github" else None, "branch": "main", "write": True}
    monkeypatch.setattr(api, "repo_info", lambda *_a: dict(info))
    monkeypatch.setattr(api, "base_head", lambda *_a: HEAD)
    checked = []
    monkeypatch.setattr(api, "manifest_exists", lambda *args: checked.append(args[-1]) or False)
    post = {"repository": KEY, "reports_path": "sales/exports"}
    assert client.post(studio_url, {"action": "inspect", **post}, secure=True).status_code == 202
    assert operations.run_once([])
    assert checked == ["sales/trellum.yaml"]
    assert api.manifest_content("sales/exports") == 'schema_version: 1\nreports_path: "exports"\n'

    proposals = []
    monkeypatch.setattr(api, "propose_manifest", lambda *args: proposals.append(args) or "https://example.test/review")
    proposal = {"action": "propose", "base_head": HEAD, **post}
    assert client.post(studio_url, proposal, secure=True).status_code == 400
    assert client.post(studio_url, {**proposal, "reports_path": "elsewhere", "confirm_proposal": "yes"},
                       secure=True).status_code == 400
    assert proposals == []
    assert client.post(studio_url, {**proposal, "confirm_proposal": "yes"}, secure=True).status_code == 202
    assert operations.run_once([])
    assert len(proposals) == 1
    assert proposals[0][2]["manifest"] == "sales/trellum.yaml"

    connect = {"action": "connect", "base_head": HEAD, **post}
    if provider == "github":
        connect["confirm_publish"] = "yes"
    assert client.post(studio_url, connect, secure=True).status_code == 302
    assert not Flow.objects.exists()
    repo = StudioRepo.objects.get(studio=studio)
    assert repo.auth_method == "hosted" and not repo.token and repo.path == "sales/exports"
    assert repo.repo_url == api.clone_url(provider, KEY)
    assert github_publishing_enabled(repo) is (provider == "github")
    monkeypatch.setattr(api, "mint_github_token", lambda *_a, **_kw: "installation-token")
    expected = {
        "github": ("x-access-token", "installation-token"),
        "gitlab": ("oauth2", "synthetic-token"),
        "bitbucket": ("x-token-auth", "synthetic-token"),
    }
    assert clone_credentials(repo) == expected[provider]


@pytest.mark.django_db
def test_private_creation_requires_confirmation_and_unknown_result_is_terminal(
        provider_config, studio_url, login, org_admin, monkeypatch):
    client = login(org_admin)
    state = start(client, studio_url, "gitlab")
    client.get(reverse("repository-provider-callback"), {"state": state, "code": "fixture"}, secure=True)
    monkeypatch.setattr(api, "exchange", lambda *_a, **_kw: {"token": "synthetic-token", "expires": None})
    monkeypatch.setattr(api, "list_repos", lambda *_a: [])
    assert operations.run_once([])
    create = {"action": "create", "name": "new-project"}
    assert client.post(studio_url, create, secure=True).status_code == 400
    assert client.post(studio_url, {**create, "confirm_create": "yes"}, secure=True).status_code == 202

    def unknown(*_args):
        raise api.ProviderUnavailable("Provider could not confirm creation.")

    monkeypatch.setattr(api, "create_private", unknown)
    assert operations.run_once([])
    assert not operations.run_once([])
    assert Flow.objects.get().status == "unconfirmed"
    assert not Flow.objects.get().authorization
    assert client.post(studio_url, {**create, "confirm_create": "yes"}, secure=True).status_code == 400


@pytest.mark.django_db
def test_read_only_installation_cannot_publish(provider_config, studio):
    repo = StudioRepo.objects.create(studio=studio, repo_url=api.clone_url("github", KEY), auth_method="hosted")
    Credential.objects.create(repo=repo, provider="github", repository_key=KEY, installation_id=2, github_repo_id=3)
    assert not github_publishing_enabled(repo)


def test_github_requires_exact_repository_in_user_installation(monkeypatch):
    responses = {
        "/repos/owner/analysis": {"full_name": KEY, "id": 11, "default_branch": "main"},
        "/user/installations": {"installations": [{"account": {"login": "owner"}, "id": 5}]},
        "/user/installations/5/repositories": {"repositories": [{"full_name": "owner/other", "id": 22}]},
    }
    monkeypatch.setattr(api, "api", lambda _p, _m, path, *_a, **_kw: responses[path])
    with pytest.raises(api.ProviderError, match="Give the GitHub App access"):
        api.repo_info("github", KEY, "synthetic-token")
