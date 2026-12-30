"""Transactional configuration changes for a studio's repository."""

from hashlib import sha256
import json
from urllib.parse import urlsplit

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection, transaction

from apps.reports.quarantine import NAMESPACE
from apps.runner.gitsync import GITSYNC_LOCK_NAMESPACE
from .models import StudioRepo


def project_identity(repo_url, branch, path):
    return sha256(json.dumps([repo_url, branch, path.rstrip("/")]).encode()).hexdigest()


def validate_connection_url(value):
    try:
        url = urlsplit(value)
        valid = (
            url.scheme == "https" and url.hostname and not url.username
            and url.password is None and not url.query and not url.fragment
            and url.path.strip("/")
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValidationError("Enter an HTTPS clone URL with no embedded credentials, query, or fragment.")


def lock_configuration(studio):
    """Match the worker's lock order and keep ownership through commit."""
    from apps.assistant import source_review
    from apps.assistant.publisher_models import PublicationAttempt, PublicationSlot

    with connection.cursor() as cursor:
        for namespace in (GITSYNC_LOCK_NAMESPACE, NAMESPACE):
            cursor.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", [namespace, studio.pk])
            if not cursor.fetchone()[0]:
                raise ValidationError("Studio synchronization is in progress. Try again when it finishes.")
    try:
        source_review._lock_scope()
    except source_review.ReviewBusy as exc:
        raise ValidationError("Publication work is in progress. Try again when it finishes.") from exc
    active = PublicationAttempt.objects.filter(studio_identity=studio.pk).values("pk")
    if PublicationSlot.objects.filter(operation__in=active).exists():
        raise ValidationError("A publication is in progress. Try again when it finishes.")


def _clear_provider_credential(repo):
    try:
        credential_model = apps.get_model("studios", "StudioRepoProviderCredential")
    except LookupError:
        return
    credential_model.objects.filter(repo=repo).delete()


def disconnect_repository(repo):
    """Detach credentials and requests. Leave published studio data in place."""
    if not repo or not repo.repo_url:
        raise ValidationError("There is no repository to disconnect.")
    repo.project_identity = repo.project_identity or project_identity(repo.repo_url, repo.branch, repo.path)
    _clear_provider_credential(repo)
    repo.repo_url = ""
    repo.auth_method = "none"
    repo.token = ""
    repo.webhook_secret = ""
    repo.sync_requested = False
    repo.sync_reason = "schedule"
    repo.publish_requested = False
    repo.publish_requested_by = None
    repo.publish_requested_to = ""
    repo.publish_rebuild_override = None
    repo.remote_sha = ""
    repo.remote_checked_at = None
    repo.pending_changes = {}
    repo.last_error = ""
    repo.initialization_state = None
    repo.verified_sha = None
    repo.verified_generation = None
    repo.save()


def save_connection(repo):
    """Persist a validated form or hosted-provider connection under the lock."""
    prior = StudioRepo.objects.filter(studio=repo.studio).first()
    identity = project_identity(repo.repo_url, repo.branch, repo.path)
    if prior and prior.repo_url:
        if identity != project_identity(prior.repo_url, prior.branch, prior.path) or (
            prior.project_identity and identity != prior.project_identity
        ):
            raise ValidationError("Disconnect the current repository before selecting a different URL, branch, or reports directory.")
        if prior.auth_method == "hosted" and repo.auth_method != "hosted":
            _clear_provider_credential(prior)
    elif prior and prior.last_synced_sha and prior.project_identity != identity:
        raise ValidationError(
            "This studio has published files from a different repository, branch, or reports directory. "
            "Connect the original destination again or use a new studio for the new project."
        )
    if repo.auth_method != "https_token":
        repo.token = ""
    repo.project_identity = identity
    repo.sync_requested = True
    repo.sync_reason = "manual"
    if prior is None:
        repo.save()
    else:
        fields = (
            "repo_url", "branch", "path", "auth_method", "token", "webhook_secret",
            "sync_interval_minutes", "auto_run_changed", "publish_mode", "project_identity",
            "publish_requested", "publish_requested_by_id", "sync_requested", "sync_reason",
        )
        changed = [field for field in fields if getattr(repo, field) != getattr(prior, field)]
        repo.save(update_fields=[*changed, "updated_at"])
        repo.refresh_from_db(fields=["configuration_generation"])
    return repo


@transaction.atomic
def connect_repository(studio, *, repo_url, branch, path, auth_method="none", token=""):
    """Provider handoff. Bind only to a currently disconnected studio."""
    lock_configuration(studio)
    repo = StudioRepo.objects.filter(studio=studio).first()
    if repo and repo.repo_url:
        raise ValidationError("Disconnect the current repository before connecting another.")
    if repo is None:
        repo = StudioRepo(studio=studio, publish_mode="manual")
    validate_connection_url(repo_url)
    repo.repo_url, repo.branch, repo.path = repo_url, branch, path
    repo.auth_method, repo.token = auth_method, token
    repo.full_clean()
    return save_connection(repo)
