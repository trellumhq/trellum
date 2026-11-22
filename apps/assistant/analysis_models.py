"""Private candidate content and independent, content-free execution receipts."""
import uuid

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from apps.core.crypto import EncryptedJSONField
from .payload_tombstones import PayloadQuerySet


class AnalysisExecutionReceipt(models.Model):
    # No foreign keys: exact cleanup identity survives every content cascade.
    id = models.UUIDField(primary_key=True, editable=False)
    lease_token = models.UUIDField()
    owner = models.UUIDField()
    version = models.PositiveBigIntegerField(default=1)
    input_hash = models.CharField(max_length=64)
    receipt = models.JSONField()
    updated_at = models.DateTimeField(default=timezone.now)


class CandidateQuerySet(PayloadQuerySet):
    def _retain_build_witness(self, *, identity, request_sha256, witness):
        from django.db import connection
        from .build_evidence import witness_bytes
        if not connection.in_atomic_block:
            raise ValidationError('Witness preservation requires its family transaction.')
        witness_bytes(witness)
        return models.QuerySet.update(self.filter(pk=identity, request_sha256=request_sha256,
            data_expired_at__isnull=True, build_request_witness__isnull=True),
            build_request_witness=witness)


class CandidateManager(models.Manager.from_queryset(CandidateQuerySet)):
    def get_queryset(self):
        return super().get_queryset().defer('build_request_witness')


class AnalysisCandidate(models.Model):
    """Unvalidated, unservable bytes. Never report source or a safe preview.

    Content follows work retention/erasure. No serving or content-read API is
    supplied. Rotation discovers the encrypted field through the shared registry.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.ForeignKey("assistant.AgentRun", on_delete=models.CASCADE, related_name="candidates")
    revision = models.ForeignKey("assistant.WorkRevision", on_delete=models.CASCADE, related_name="+")
    input_hash = models.CharField(max_length=64)
    request_sha256 = models.CharField(max_length=64)
    input_manifest_sha256 = models.CharField(max_length=64)
    termination_report_sha256 = models.CharField(max_length=64)
    quarantine_sha256 = models.CharField(max_length=64)
    provenance = models.JSONField(default=list)
    manifest = models.JSONField(default=list)
    # Content-free executed-input hashes/paths survive generated payload expiry.
    build_request_witness = EncryptedJSONField(null=True)
    content = EncryptedJSONField(null=True)
    byte_count = models.PositiveIntegerField()
    retained_byte_count = models.PositiveIntegerField(null=True)
    data_expired_at = models.DateTimeField(null=True)
    file_count = models.PositiveIntegerField()
    state = models.CharField(max_length=24, default="candidate_unservable", editable=False)
    created_at = models.DateTimeField(default=timezone.now)
    objects = CandidateManager()

    def delete(self, *args, **kwargs):
        raise ValidationError('Discard private work deliberately to erase its candidates.')

    @transaction.atomic
    def save(self, *args, **kwargs):
        from .work import lock_scope
        lock_scope()
        if self._state.adding:
            kwargs['force_insert'] = True
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            names = ('run_id', 'revision_id', 'input_hash', 'request_sha256',
                     'input_manifest_sha256', 'termination_report_sha256',
                     'quarantine_sha256', 'provenance', 'manifest', 'content',
                     'byte_count', 'file_count', 'state', 'created_at', 'retained_byte_count', 'data_expired_at',
                     'build_request_witness')
            if any(getattr(original, name) != getattr(self, name) for name in names):
                raise ValidationError('Candidate bytes and their binding are immutable.')
            # Shared key rotation may resave identical plaintext.
        return super().save(*args, **kwargs)

    class Meta:
        indexes = [models.Index(fields=['created_at', 'id'],
            condition=models.Q(data_expired_at__isnull=True), name='assistant_generated_age_idx')]
        constraints = [models.UniqueConstraint(fields=["run"], name="assistant_candidate_run_unique")]
