"""Durable identity for an explicitly requested, private source review."""
import uuid

from django.core.exceptions import ValidationError
from django.db import models

from apps.core.crypto import EncryptedJSONField

IDENTITY = {'id', 'work', 'work_id', 'revision', 'revision_id', 'verification', 'verification_id', 'request', 'digest'}


class PreparationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if IDENTITY.intersection(kwargs):
            raise ValidationError('Review operation identity is immutable.')
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, **kwargs):
        if IDENTITY.intersection(fields):
            raise ValidationError('Review operation identity is immutable.')
        return super().bulk_update(objs, fields, **kwargs)


class ReviewPreparation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    work = models.ForeignKey('assistant.PrivateWork', on_delete=models.CASCADE, related_name='+')
    revision = models.ForeignKey('assistant.WorkRevision', on_delete=models.CASCADE, related_name='+')
    verification = models.OneToOneField('assistant.RemoteVerification', on_delete=models.CASCADE, related_name='+')
    request = EncryptedJSONField()
    digest = models.CharField(max_length=64)
    state = models.CharField(max_length=16, default='pending', db_index=True)
    review = models.OneToOneField('assistant.SourceReview', null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    objects = PreparationQuerySet.as_manager()

    class Meta:
        indexes = (models.Index(fields=['state', 'created_at', 'id'], name='assistant_review_queue'),)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if any(getattr(old, name) != getattr(self, name) for name in
                   ('work_id', 'revision_id', 'verification_id', 'request', 'digest')):
                raise ValidationError('Review operation identity is immutable.')
        return super().save(*args, **kwargs)
