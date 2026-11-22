"""Erasable private verification, with independent content-free process slots."""
import uuid

from django.core.exceptions import ValidationError
from django.db import models

from apps.core.crypto import EncryptedJSONField

IDENTITY_FIELDS = {'work', 'work_id', 'revision', 'revision_id', 'key', 'digest', 'request'}


class VerificationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if IDENTITY_FIELDS.intersection(kwargs):
            raise ValidationError('Remote verification request identity is immutable.')
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, **kwargs):
        if IDENTITY_FIELDS.intersection(fields):
            raise ValidationError('Remote verification request identity is immutable.')
        return super().bulk_update(objs, fields, **kwargs)


class RemoteVerification(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    work = models.ForeignKey('assistant.PrivateWork', on_delete=models.CASCADE, related_name='+')
    revision = models.ForeignKey('assistant.WorkRevision', on_delete=models.CASCADE, related_name='+')
    key = models.CharField(max_length=80)
    digest = models.CharField(max_length=64)
    request = EncryptedJSONField()
    proof = EncryptedJSONField(null=True)
    state = models.CharField(max_length=16, default='pending', db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_until = models.DateTimeField()
    retain_until = models.DateTimeField(db_index=True)
    attempt = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    verified_at = models.DateTimeField(null=True)
    fresh_until = models.DateTimeField(null=True)

    objects = VerificationQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            if any(getattr(self, n) != getattr(original, n) for n in
                   ('work_id', 'revision_id', 'key', 'digest', 'request')):
                raise ValidationError('Remote verification request identity is immutable.')
        return super().save(*args, **kwargs)

    class Meta:
        constraints = (models.UniqueConstraint(fields=['work', 'key'], name='assistant_remote_verify_key'),)


class RemoteVerificationSlot(models.Model):
    # No cascading FK: deleting private content cannot free a live process.
    slot = models.PositiveSmallIntegerField(primary_key=True)
    verification = models.UUIDField()
    attempt = models.UUIDField()
    deadline = models.DateTimeField()
