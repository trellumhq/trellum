"""Private browser dispatch identity; permanent engine facts remain independent."""
from django.core.exceptions import ValidationError
from django.db import models

from apps.core.crypto import EncryptedJSONField

IDENTITY = {'id', 'work', 'work_id', 'review_identity', 'review_digest', 'login_digest', 'browser', 'expires_at', 'created_at', 'policy'}


class OperationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if IDENTITY.intersection(kwargs):
            raise ValidationError('Publication operation identity is immutable.')
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, **kwargs):
        if IDENTITY.intersection(fields):
            raise ValidationError('Publication operation identity is immutable.')
        return super().bulk_update(objs, fields, **kwargs)


class PublicationOperation(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    work = models.ForeignKey('assistant.PrivateWork', on_delete=models.CASCADE, related_name='+')
    review = models.ForeignKey('assistant.SourceReview', null=True, on_delete=models.SET_NULL, related_name='+')
    review_identity = models.UUIDField()
    review_digest = models.CharField(max_length=64)
    login_digest = models.CharField(max_length=64)
    browser = EncryptedJSONField()
    policy = models.CharField(max_length=64, null=True)
    state = models.CharField(max_length=16, default='queued')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    next_at = models.DateTimeField(db_index=True)
    worker = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    checks = models.PositiveSmallIntegerField(default=0)

    objects = OperationQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if any(getattr(old, field) != getattr(self, field) for field in IDENTITY):
                raise ValidationError('Publication operation identity is immutable.')
        return super().save(*args, **kwargs)

    class Meta:
        indexes = (models.Index(fields=['state', 'next_at', 'id'], name='assistant_publish_queue'),)
