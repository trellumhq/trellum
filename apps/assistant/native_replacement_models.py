"""Private source-import lifecycle; replacement outcomes retain no source bytes."""
import uuid
from django.db import models
from django.core.exceptions import ValidationError
from apps.core.crypto import EncryptedJSONField


class PrivateIdentityQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if (not set(kwargs) <= {'state', 'attempt', 'lease_until'}
                or 'state' in kwargs and kwargs['state'] not in ('running', 'cancelled', 'refused')):
            raise ValidationError('Native operation evidence is immutable.')
        return super().update(**kwargs)

    def bulk_update(self, *args, **kwargs):
        raise ValidationError('Native operation evidence is immutable.')


class ReplacementQuerySet(PrivateIdentityQuerySet):
    def update(self, **kwargs):
        if set(kwargs) != {'state'} or kwargs['state'] not in ('cancelled', 'refused', 'expired', 'needs_input', 'revoked_access'):
            raise ValidationError('Native operation evidence is immutable.')
        return models.QuerySet.update(self.filter(state='accepted'), **kwargs)


class NativeSourceImport(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey('assistant.AssistantSession', on_delete=models.CASCADE, related_name='+')
    request = EncryptedJSONField()
    digest = models.CharField(max_length=64)
    state = models.CharField(max_length=16, default='pending')
    attempt = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    accepted_until = models.DateTimeField()
    fresh_until = models.DateTimeField(null=True)
    proof = EncryptedJSONField(null=True)
    work = models.ForeignKey('assistant.PrivateWork', null=True, on_delete=models.CASCADE, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    objects = PrivateIdentityQuerySet.as_manager()

    class Meta:
        indexes = [models.Index(fields=['state', 'created_at', 'id'], name='assistant_native_import_queue')]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if any(getattr(old, key) != getattr(self, key) for key in
                   ('session_id', 'request', 'digest', 'accepted_until')):
                raise ValidationError('Native source request identity is immutable.')
            if old.state != 'running' and any(getattr(old, field.attname) != getattr(self, field.attname)
                    for field in self._meta.concrete_fields):
                raise ValidationError('Native source outcome is immutable.')
        return super().save(*args, **kwargs)


class NativeReplacementOperation(models.Model):
    studio_identity = models.PositiveBigIntegerField()
    reserved_bytes = models.PositiveIntegerField()
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    review = models.ForeignKey('assistant.SourceReview', on_delete=models.CASCADE, related_name='+')
    browser = EncryptedJSONField()
    login_digest = models.CharField(max_length=64)
    review_digest = models.CharField(max_length=64)
    state = models.CharField(max_length=16, default='accepted')
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ReplacementQuerySet.as_manager()

    class Meta:
        indexes = [models.Index(fields=['studio_identity', 'state'], name='assistant_native_replace_hold'),
                   models.Index(fields=['state', 'expires_at', 'created_at', 'id'], name='assistant_native_replace_queue')]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if (old.state != 'accepted' and old.state != self.state or any(getattr(old, key) != getattr(self, key) for key in
                    ('review_id', 'review_digest', 'browser', 'login_digest', 'expires_at', 'studio_identity', 'reserved_bytes'))):
                raise ValidationError('Native replacement approval is immutable.')
        if self.state == 'replaced':
            from apps.reports.native_models import NativeReplacementReceipt
            if not NativeReplacementReceipt.objects.filter(operation_identity=self.pk).exists():
                raise ValidationError('Successful replacement requires a permanent receipt.')
        return super().save(*args, **kwargs)
