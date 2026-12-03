"""Studio-owned frozen output. Payload erasure preserves native registration."""
from django.db import models
from django.core.exceptions import ValidationError
from apps.core.crypto import EncryptedJSONField


class ArtifactQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if kwargs != {'content': None, 'byte_count': 0}:
            raise ValidationError('Frozen report identity and content are immutable.')
        return super().update(**kwargs)

    def bulk_update(self, *args, **kwargs):
        raise ValidationError('Frozen report identity and content are immutable.')


class NativeReportArtifact(models.Model):
    report = models.OneToOneField('reports.Report', primary_key=True, on_delete=models.CASCADE, related_name='native_artifact')
    receipt_identity = models.UUIDField(unique=True)
    renderer = models.CharField(max_length=64)
    content = EncryptedJSONField(null=True)
    content_digest = models.CharField(max_length=64)
    byte_count = models.PositiveIntegerField()
    activated_at = models.DateTimeField(auto_now_add=True, db_index=True)
    generated_at = models.DateTimeField(null=True)
    original_byte_count = models.IntegerField(null=True)
    # Content-free provenance: deliberately no private/account foreign keys.
    commit = models.CharField(max_length=40)
    tree = models.CharField(max_length=40)
    review_digest = models.CharField(max_length=64)

    objects = ArtifactQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Frozen report identity and content are immutable.')
        return super().save(*args, **kwargs)


class PermanentFactsQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('Native generation facts are permanent.')

    def delete(self):
        raise ValidationError('Native generation facts are permanent.')

    def bulk_update(self, *args, **kwargs):
        raise ValidationError('Native generation facts are permanent.')


class NativeGenerationFacts(models.Model):
    # Scalar identities deliberately survive report, user and private erasure.
    report_identity = models.PositiveBigIntegerField()
    receipt_identity = models.UUIDField(unique=True)
    content_digest = models.CharField(max_length=64)
    renderer = models.CharField(max_length=64)
    commit = models.CharField(max_length=40)
    tree = models.CharField(max_length=40)
    review_digest = models.CharField(max_length=64)
    generated_at = models.DateTimeField(null=True)
    activated_at = models.DateTimeField()
    expired_at = models.DateTimeField(null=True)
    original_byte_count = models.PositiveIntegerField(null=True)
    objects = PermanentFactsQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Native generation facts are permanent.')
        kwargs['force_insert'] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Native generation facts are permanent.')


class NativeReportArtifactHistory(NativeGenerationFacts):
    """Previous slot metadata; never an envelope or private source reference."""

    class Meta:
        indexes = [models.Index(fields=['report_identity', 'activated_at', 'id'], name='reports_native_history_page')]


class NativeReplacementReceipt(NativeGenerationFacts):
    """A successful local replacement, independent of Git publication."""
    operation_identity = models.UUIDField(unique=True)
    previous_receipt_identity = models.UUIDField()
    previous_content_digest = models.CharField(max_length=64)
    studio_identity = models.PositiveBigIntegerField()
    quarantine_identity = models.UUIDField()
    quarantine_generation = models.PositiveBigIntegerField()
    repository_identity = models.CharField(max_length=64)
    configuration_generation = models.PositiveBigIntegerField()
    source_hash = models.CharField(max_length=64)
    manifest_digest = models.CharField(max_length=64)
    access_digest = models.CharField(max_length=64)
