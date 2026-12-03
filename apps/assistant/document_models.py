"""Private analysis capture evidence and isolated document preview records."""
import uuid

from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.utils import timezone

from apps.core.crypto import EncryptedJSONField

from .payload_tombstones import GeneratedDataExpired, PayloadQuerySet
from .work_models import RevisionQuerySet


class CaptureQuerySet(RevisionQuerySet):
    def _erase_generated_payload(self, *, identity, expired_at):
        if expired_at is None or not connection.in_atomic_block:
            raise ValidationError('An erasure needs its factual timestamp.')
        rows = self.filter(pk=identity, data_expired_at__isnull=True)
        return models.QuerySet.update(rows, payload=None, retained_byte_count=0,
                                      data_expired_at=expired_at)


class WorkspaceCapture(models.Model):
    """Session-owned image evidence upload/capture and bounded provenance."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey('assistant.AssistantSession', on_delete=models.CASCADE, related_name='workspace_captures')
    operation_uuid = models.UUIDField()
    request_digest = models.CharField(max_length=64)
    origin = models.CharField(max_length=24)  # live_report | private_chart | import
    state = models.CharField(max_length=24, default='accepted')  # accepted | running | ready | failed | unconfirmed
    message = models.CharField(max_length=200, default='')
    stem_hint = models.CharField(max_length=80, default='')
    label = models.CharField(max_length=200, default='')
    payload = EncryptedJSONField(null=True)
    origin_facts = EncryptedJSONField(null=True)
    provenance = models.JSONField(default=list)
    png_sha256 = models.CharField(max_length=64, default='')
    png_byte_count = models.PositiveIntegerField(default=0)
    sidecar_sha256 = models.CharField(max_length=64, default='')
    sidecar_byte_count = models.PositiveIntegerField(default=0)
    byte_count = models.PositiveIntegerField(default=0)
    retained_byte_count = models.PositiveIntegerField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    accepted_at = models.DateTimeField(default=timezone.now, db_index=True)
    finished_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(default=timezone.now)
    data_expired_at = models.DateTimeField(null=True)
    objects = CaptureQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['session', 'operation_uuid'], name='assistant_capture_session_op'),
        ]
        indexes = [
            models.Index(fields=['session', 'created_at'], name='assistant_capture_session_idx'),
        ]

    def delete(self, *args, **kwargs):
        if RevisionCapture.objects.filter(capture_id=self.pk).exists():
            raise ValidationError('Captures bound to saved analysis revisions cannot be deleted individually.')
        return super().delete(*args, **kwargs)


class RevisionCapture(models.Model):
    """Immutable binding between a saved analysis_document revision and a capture."""
    revision = models.ForeignKey('assistant.WorkRevision', on_delete=models.CASCADE, related_name='capture_bindings')
    capture = models.ForeignKey(WorkspaceCapture, on_delete=models.CASCADE, related_name='revision_bindings')
    stem = models.CharField(max_length=80)
    objects = RevisionQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['revision', 'capture'], name='assistant_rev_capture_unique'),
            models.UniqueConstraint(fields=['revision', 'stem'], name='assistant_rev_capture_stem'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Revision capture bindings are immutable.')
        kwargs['force_insert'] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Revision capture bindings cannot be deleted individually; discard the work.')


class DocumentPreviewPreparation(models.Model):
    """Leased isolated rendering job for an exact analysis_document revision."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    revision = models.ForeignKey('assistant.WorkRevision', on_delete=models.CASCADE, related_name='document_preparations')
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
        constraints = [
            models.UniqueConstraint(fields=['revision', 'idempotency_key'], name='assistant_doc_preview_req_key'),
        ]
        indexes = [
            models.Index(fields=['state', 'accepted_at'], name='assistant_doc_prep_queue_idx'),
        ]


class PreparedDocumentPreview(models.Model):
    """Immutable encrypted native HTML preview for a validated analysis_document revision."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    preparation = models.OneToOneField(DocumentPreviewPreparation, on_delete=models.CASCADE, related_name='output')
    revision = models.ForeignKey('assistant.WorkRevision', on_delete=models.RESTRICT, related_name='prepared_document_outputs')
    binding = models.CharField(max_length=64)
    renderer = models.CharField(max_length=64)
    validation_contract = models.CharField(max_length=64, null=True)
    content_digest = models.CharField(max_length=64, null=True)
    title = models.CharField(max_length=512)
    document_format = models.CharField(max_length=24, default='article')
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
        if self._state.adding and self.revision_id is not None:
            if RevisionCapture.objects.filter(revision_id=self.revision_id, capture__data_expired_at__isnull=False).exists():
                raise GeneratedDataExpired()
        if self._state.adding:
            kwargs['force_insert'] = True
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            names = ('preparation_id', 'revision_id', 'binding', 'renderer',
                     'title', 'document_format', 'content', 'byte_count', 'created_at',
                     'validation_contract', 'content_digest', 'retained_byte_count', 'data_expired_at')
            if any(getattr(original, n) != getattr(self, n) for n in names):
                raise ValidationError('Prepared document previews are immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Discard the private work to erase prepared document previews.')
