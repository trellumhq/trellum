"""Provider credentials and session-bound repository onboarding."""
from django.conf import settings
from django.db import models

from apps.core.crypto import EncryptedTextField


class StudioRepoProviderCredential(models.Model):
    repo = models.OneToOneField("studios.StudioRepo", on_delete=models.CASCADE, related_name="hosted_credential")
    provider = models.CharField(max_length=16)
    repository_key = models.CharField(max_length=240)
    installation_id = models.PositiveBigIntegerField(null=True, blank=True)
    github_repo_id = models.PositiveBigIntegerField(null=True, blank=True)
    publish_granted = models.BooleanField(default=False)
    refresh_started_at = models.DateTimeField(null=True, blank=True)
    authorization = EncryptedTextField(blank=True, default="")


class RepositoryOnboarding(models.Model):
    studio = models.OneToOneField("studios.Studio", on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    session_digest = models.CharField(max_length=64)
    state_digest = models.CharField(max_length=64, db_index=True)
    provider = models.CharField(max_length=16)
    pkce_verifier = EncryptedTextField(blank=True, default="")
    authorization = EncryptedTextField(blank=True, default="")
    callback_url = models.URLField(max_length=500)
    status = models.CharField(max_length=16, default="authorize")
    operation = models.CharField(max_length=16, blank=True, default="")
    payload = EncryptedTextField(blank=True, default="")
    result = models.JSONField(default=dict, blank=True)
    expires_at = models.DateTimeField(db_index=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
