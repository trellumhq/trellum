"""Resolve a connected repository's credentials in worker processes."""
import json
import time

from django.db import transaction
from django.utils import timezone

from . import provider_api as api
from .provider_models import StudioRepoProviderCredential as Credential


def _credential(repo):
    credential = Credential.objects.filter(repo=repo).first()
    if (credential is None or not api.config(credential.provider)
            or repo.repo_url != api.clone_url(credential.provider, credential.repository_key)):
        raise api.ProviderError("Reconnect the hosted repository to restore its credentials.")
    return credential


def hosted_read_enabled(repo):
    if repo.auth_method != "hosted":
        return False
    try:
        _credential(repo)
    except api.ProviderError:
        return False
    return True


def clone_credentials(repo):
    credential = _credential(repo)
    if credential.provider == "github":
        return "x-access-token", api.mint_github_token(credential.installation_id, credential.github_repo_id)
    authorization = json.loads(credential.authorization)
    if authorization["expires"] and authorization["expires"] <= time.time() + 90:
        authorization = _renew(credential)
    username = "oauth2" if credential.provider == "gitlab" else "x-token-auth"
    return username, authorization["token"]


def _renew(credential):
    with transaction.atomic():
        current = Credential.objects.select_for_update().get(pk=credential.pk)
        old = json.loads(current.authorization)
        if not old["expires"] or old["expires"] > time.time() + 90:
            return old
        if current.refresh_started_at:
            raise api.ProviderError("Credential renewal is in progress or could not be confirmed. Reconnect if it persists.")
        claimed = timezone.now()
        current.refresh_started_at = claimed
        current.save(update_fields=["refresh_started_at"])

    # Rotating refresh tokens are single-use. Keep the claim on an unknown
    # outcome so another worker cannot repeat the same remote write.
    new = api.refresh(current.provider, old)
    updated = Credential.objects.filter(
        pk=current.pk, refresh_started_at=claimed,
    ).update(authorization=json.dumps(new), refresh_started_at=None)
    if not updated:
        raise api.ProviderError("The repository authorization changed during credential renewal.")
    return new


def github_publishing_enabled(repo):
    if repo.auth_method != "hosted" or not api.config("github").get("write"):
        return False
    credential = Credential.objects.filter(repo=repo, provider="github").first()
    return bool(credential and credential.installation_id and credential.github_repo_id and credential.publish_granted
                and repo.repo_url == api.clone_url("github", credential.repository_key))


def github_publish_token(repo):
    credential = _credential(repo)
    if (credential.provider != "github" or not credential.installation_id
            or not credential.github_repo_id or not credential.publish_granted):
        raise api.ProviderError("Hosted GitHub publishing credentials are unavailable.")
    return api.mint_github_token(credential.installation_id, credential.github_repo_id, write=True)
