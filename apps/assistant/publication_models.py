"""Private immutable admission and independent permanent content-free receipt."""
import uuid

from django.core.exceptions import ValidationError
from django.db import models

from apps.core.crypto import EncryptedJSONField

from .review_models import ImmutableReviewQuerySet


class PublicationIntent(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    review = models.ForeignKey('assistant.SourceReview', on_delete=models.CASCADE, related_name='publication_intents')
    digest = models.CharField(max_length=64)
    content = EncryptedJSONField()
    byte_count = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    objects = ImmutableReviewQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if any(getattr(old, n) != getattr(self, n) for n in (
                    'review_id', 'digest', 'content', 'byte_count', 'created_at', 'expires_at')):
                raise ValidationError('Publication intents are immutable.')
        return super().save(*args, **kwargs)


class ReceiptQuerySet(ImmutableReviewQuerySet):
    def delete(self):
        raise ValidationError('Publication receipts are permanent.')


class PublicationReceipt(models.Model):
    """No content or account/tenant/repository FK; never standing authority."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    studio_identity = models.PositiveBigIntegerField()
    slug = models.CharField(max_length=200)
    repository_identity = models.CharField(max_length=64)
    configuration_generation = models.PositiveBigIntegerField()
    intent_digest = models.CharField(max_length=64)
    review_digest = models.CharField(max_length=64)
    manifest_digest = models.CharField(max_length=64)
    expected_parent = models.CharField(max_length=40)
    quarantine_identity = models.UUIDField()
    quarantine_generation = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    objects = ReceiptQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Publication receipts are permanent.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Publication receipts are permanent.')

    class Meta:
        constraints = (models.UniqueConstraint(fields=['studio_identity', 'slug'], name='assistant_publication_target'),)
