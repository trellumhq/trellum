"""Private review content follows work/account/tenant erasure, never safety fences."""
import uuid
from django.core.exceptions import ValidationError
from django.db import models
from apps.core.crypto import EncryptedJSONField


class ImmutableReviewQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('Private review snapshots are immutable.')

    def bulk_update(self, *args, **kwargs):
        raise ValidationError('Private review snapshots are immutable.')


class SourceReview(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    work = models.ForeignKey('assistant.PrivateWork', on_delete=models.CASCADE, related_name='source_reviews')
    revision = models.ForeignKey('assistant.WorkRevision', on_delete=models.CASCADE, related_name='+')
    digest = models.CharField(max_length=64)
    content = EncryptedJSONField()
    byte_count = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    objects = ImmutableReviewQuerySet.as_manager()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['work', 'digest'], name='assistant_review_digest')]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            if any(getattr(self, n) != getattr(original, n) for n in ('work_id', 'revision_id', 'digest', 'content', 'byte_count', 'created_at', 'expires_at')):
                raise ValidationError('Private review snapshots are immutable.')
        return super().save(*args, **kwargs)


class SourceDisclosureConfirmation(models.Model):
    """One acknowledgement per immutable review; erasure follows its source."""
    review = models.OneToOneField(SourceReview, primary_key=True, on_delete=models.CASCADE,
                                  related_name='disclosure_confirmation')
    binding = models.CharField(max_length=64)
    confirmed_at = models.DateTimeField(auto_now_add=True)
    objects = ImmutableReviewQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            if any(getattr(self, name) != getattr(original, name) for name in ('review_id', 'binding', 'confirmed_at')):
                raise ValidationError('Disclosure acknowledgement is immutable.')
        return super().save(*args, **kwargs)
