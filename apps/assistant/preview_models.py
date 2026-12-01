"""Private preparation jobs and immutable encrypted native output."""
import uuid

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from apps.core.crypto import EncryptedJSONField

from .payload_tombstones import PayloadQuerySet


class PreviewPreparation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    candidate = models.ForeignKey('assistant.AnalysisCandidate', on_delete=models.CASCADE, related_name='preparations')
    idempotency_key = models.CharField(max_length=80)
    binding = models.CharField(max_length=64)
    renderer = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default='accepted')
    message = models.CharField(max_length=200, default='')
    accepted_at = models.DateTimeField(default=timezone.now, db_index=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['candidate', 'idempotency_key'], name='assistant_preview_request_key')]


class PreviewReservation(models.Model):
    """Capacity survives erasure and lease expiry until the supervisor is reaped.

    Deliberately no content/cascade FK. A dead worker's started reservation is
    retained for operator reconciliation, never released by a clock alone.
    """
    id = models.UUIDField(primary_key=True, editable=False)
    organization_id = models.BigIntegerField(db_index=True)
    conversation_id = models.BigIntegerField(db_index=True)
    started = models.BooleanField(default=False)
    lease_token = models.UUIDField(null=True)
    reserved_bytes = models.PositiveIntegerField(null=True)


class PreparedPreview(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    preparation = models.OneToOneField(PreviewPreparation, on_delete=models.CASCADE, related_name='output')
    candidate = models.ForeignKey('assistant.AnalysisCandidate', on_delete=models.CASCADE, related_name='prepared_outputs')
    revision = models.ForeignKey('assistant.WorkRevision', on_delete=models.RESTRICT, related_name='+')
    binding = models.CharField(max_length=64)
    renderer = models.CharField(max_length=64)
    validation_contract = models.CharField(max_length=64, null=True)
    content_digest = models.CharField(max_length=64, null=True)
    title = models.CharField(max_length=512)
    content = EncryptedJSONField(null=True)
    byte_count = models.PositiveIntegerField()
    retained_byte_count = models.PositiveIntegerField(null=True)
    data_expired_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(default=timezone.now)
    objects = PayloadQuerySet.as_manager()

    @transaction.atomic
    def save(self, *args, **kwargs):
        from .work import lock_scope
        lock_scope()
        if self._state.adding and self.candidate_id is not None:
            from .analysis_models import AnalysisCandidate
            if AnalysisCandidate.objects.filter(pk=self.candidate_id, data_expired_at__isnull=False).exists():
                from .payload_tombstones import GeneratedDataExpired
                raise GeneratedDataExpired()
        if self._state.adding:
            kwargs['force_insert'] = True
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            names = ('preparation_id', 'candidate_id', 'revision_id', 'binding', 'renderer',
                     'title', 'content', 'byte_count', 'created_at', 'validation_contract', 'content_digest',
                     'retained_byte_count', 'data_expired_at')
            if any(getattr(original, n) != getattr(self, n) for n in names):
                raise ValidationError('Prepared previews are immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Discard the private work to erase prepared content.')
