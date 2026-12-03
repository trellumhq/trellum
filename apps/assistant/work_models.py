"""Private source records. Content is encrypted and revisions are append-only."""
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from apps.core.crypto import EncryptedJSONField


class PrivateWork(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey("assistant.AssistantSession", on_delete=models.CASCADE, related_name="private_work")
    org = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="+")
    studio = models.ForeignKey("studios.Studio", on_delete=models.CASCADE, related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    kept_revision = models.ForeignKey("assistant.WorkRevision", null=True, blank=True, on_delete=models.RESTRICT, related_name="+")
    kept_preview = models.ForeignKey("assistant.PreparedPreview", null=True, blank=True, on_delete=models.RESTRICT, related_name="+", db_index=False)
    kept_document_preview = models.ForeignKey("assistant.PreparedDocumentPreview", null=True, blank=True, on_delete=models.RESTRICT, related_name="+", db_index=False)
    created_at = models.DateTimeField(auto_now_add=True)


class RevisionQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Source revisions are immutable; append a revision.")

    def bulk_update(self, *args, **kwargs):
        raise ValidationError("Source revisions are immutable; append a revision.")

    def delete(self):
        raise ValidationError("Revisions cannot be deleted individually; discard the work deliberately.")


class WorkRevision(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    work = models.ForeignKey(PrivateWork, on_delete=models.CASCADE, related_name="revisions")
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.RESTRICT, related_name="+")
    number = models.PositiveIntegerField()
    content = EncryptedJSONField()
    byte_count = models.PositiveIntegerField()
    file_count = models.PositiveIntegerField()
    source_hash = models.CharField(max_length=64)
    source_kind = models.CharField(max_length=24, null=True, blank=True)
    # Opaque query IDs and policy pins only. No SQL, results or credentials.
    provenance = models.JSONField(default=list)
    snapshot_query_ids = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    objects = RevisionQuerySet.as_manager()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["work", "number"], name="assistant_work_revision_number")]

    def delete(self, *args, **kwargs):
        raise ValidationError("Revisions cannot be deleted individually; discard the work deliberately.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            names = ("work_id", "parent_id", "number", "content", "byte_count", "file_count", "source_hash", "source_kind", "provenance", "snapshot_query_ids", "created_at")
            if any(getattr(original, n) != getattr(self, n) for n in names):
                raise ValidationError("Source revisions are immutable; append a revision.")
            # The encryption rotation command may resave identical plaintext.
        return super().save(*args, **kwargs)


class WorkQueryRecipe(models.Model):
    """Immutable reconstruction facts; never result rows or execution authority."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    work = models.ForeignKey(PrivateWork, on_delete=models.CASCADE, related_name="query_recipes")
    original_query_id = models.UUIDField()
    policy_fingerprint = models.CharField(max_length=64)
    recipe = EncryptedJSONField()
    digest = models.CharField(max_length=64)
    byte_count = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    objects = RevisionQuerySet.as_manager()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['work', 'original_query_id'], name='assistant_work_recipe_query')]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            if any(getattr(original, f.attname) != getattr(self, f.attname) for f in self._meta.concrete_fields):
                raise ValidationError('Query recipes are immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Recipes cannot be deleted individually; discard the work deliberately.')
