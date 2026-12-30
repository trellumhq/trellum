import pytest
from django.core.exceptions import ValidationError

from apps.studios.models import StudioRepo
from apps.studios.repository_connection import connect_repository
from apps.studios.repository_readiness import repository_ready


@pytest.mark.django_db
def test_admin_disconnect_preserves_published_state_and_rejects_retarget(
    login, org_admin, studio_tree, write_report,
):
    url = f"/s/{studio_tree.org.slug}/{studio_tree.slug}/settings/repo"
    target = "https://git.example.test/team/analytics.git"
    repo = connect_repository(studio_tree, repo_url=target, branch="main",
                              path="analytics/reports", auth_method="https_token", token="test-token")
    StudioRepo.objects.filter(pk=repo.pk).update(
        last_synced_sha="a" * 40, remote_sha="b" * 40, pending_changes={"to": "b" * 40},
        verified_sha="a" * 40, verified_generation=repo.configuration_generation,
        initialization_state="manifest", publish_requested=True, webhook_secret="test-webhook",
    )
    repo.refresh_from_db()
    source = write_report("old")
    client = login(org_admin)
    page = client.get(url).content.decode()
    assert "analytics/trellum.yaml" in page and "schema_version: 1" in page

    form_data = {
        "repo_url": "https://different.example.test/new.git", "branch": "main",
        "path": "reports", "auth_method": "https_token", "sync_interval_minutes": 5,
        "publish_mode": "manual", "configuration_generation": repo.configuration_generation,
    }
    blocked = client.post(url, form_data, headers={"X-Trellum-Form": "1"})
    assert blocked.status_code == 400
    assert "Disconnect the current repository" in blocked.json()["errors"]["__all__"][0]
    repo.refresh_from_db()
    assert repo.repo_url == target and repo.token == "test-token"

    result = client.post(url, {
        "disconnect_repository": "1", "configuration_generation": repo.configuration_generation,
    }, headers={"X-Trellum-Form": "1"})
    assert result.status_code == 200 and result.json()["repo_configured"] is False
    repo.refresh_from_db()
    assert not repo.repo_url and not repo.token and not repo.webhook_secret
    assert not repo.sync_requested and not repo.publish_requested and not repo.pending_changes
    assert repo.last_synced_sha == "a" * 40 and source.is_dir()
    assert not repository_ready(StudioRepo.objects.select_related("studio").get(pk=repo.pk).studio)

    with pytest.raises(ValidationError, match="different repository"):
        connect_repository(studio_tree, repo_url=form_data["repo_url"], branch="main", path="reports")
    connected = connect_repository(studio_tree, repo_url=target, branch="main", path="analytics/reports")
    assert connected.pk == repo.pk and connected.sync_requested
    assert not connected.token and not connected.webhook_secret and not connected.verified_sha


@pytest.mark.django_db
def test_onboarding_repository_completion_requires_verified_current_generation(org, studio):
    from apps.orgs.views import _getting_started

    repo = connect_repository(studio, repo_url="https://git.example.test/team/project.git",
                              branch="main", path="reports")
    assert not _getting_started(org)["items"][1]["done"]
    StudioRepo.objects.filter(pk=repo.pk).update(
        initialization_state="manifest", last_synced_sha="a" * 40,
        verified_sha="a" * 40, verified_generation=repo.configuration_generation,
    )
    assert _getting_started(org)["items"][1]["done"]
    StudioRepo.objects.filter(pk=repo.pk).update(webhook_secret="rotated")
    assert not _getting_started(org)["items"][1]["done"]


@pytest.mark.django_db(transaction=True)
def test_disconnect_waits_for_studio_sync_without_changing_configuration(login, org_admin, studio):
    from django.db import connections
    from apps.runner.gitsync import GITSYNC_LOCK_NAMESPACE

    repo = connect_repository(studio, repo_url="https://git.example.test/team/project.git",
                              branch="main", path="reports")
    peer = connections["default"].copy(alias="author_repository_connection_peer")
    try:
        with peer.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s, %s)", [GITSYNC_LOCK_NAMESPACE, studio.pk])
        response = login(org_admin).post(
            f"/s/{studio.org.slug}/{studio.slug}/settings/repo", {
                "disconnect_repository": "1", "configuration_generation": repo.configuration_generation,
            }, headers={"X-Trellum-Form": "1"},
        )
        assert response.status_code == 409 and "synchronization is in progress" in response.json()["message"]
    finally:
        peer.close()
    repo.refresh_from_db()
    assert repo.repo_url == "https://git.example.test/team/project.git"
