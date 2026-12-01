"""Private, review-bounded promotion evidence, independent of Git intent purge."""
import uuid

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from apps.core.crypto import EncryptedJSONField
from .payload_tombstones import PayloadQuerySet


class StagedPayloadQuerySet(PayloadQuerySet):
    def delete(self):
        # Existing deliberate review/intent expiry may remove staging records;
        # candidate and prepared rows keep their stricter work-discard rule.
        return models.QuerySet.delete(self)


class StagedOutputManager(models.Manager.from_queryset(StagedPayloadQuerySet)):
    def get_queryset(self):
        # Erasure collectors and status reads need identities, never a decoded
        # copy of every bounded report document in the batch.
        return super().get_queryset().defer('content')


class PrivatePublicationOutput(models.Model):
    receipt_identity = models.UUIDField(primary_key=True)
    review = models.ForeignKey('assistant.SourceReview', on_delete=models.CASCADE, related_name='+')
    audience = models.CharField(max_length=16)
    content = EncryptedJSONField(null=True)
    digest = models.CharField(max_length=64)
    byte_count = models.PositiveIntegerField()
    retained_byte_count = models.PositiveIntegerField(null=True)
    data_expired_at = models.DateTimeField(null=True)
    candidate = models.ForeignKey(
        "assistant.AnalysisCandidate", null=True, db_index=False,
        on_delete=models.CASCADE, related_name="staged_outputs")
    document_output = models.ForeignKey(
        "assistant.PreparedDocumentPreview", null=True, db_index=False,
        on_delete=models.CASCADE, related_name="staged_outputs")
    expires_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    objects = StagedOutputManager()

    class Meta:
        base_manager_name = 'objects'
        indexes = [
            models.Index(fields=['candidate'], name='assistant_staged_candidate_idx'),
            models.Index(fields=['document_output'], name='assistant_staged_doc_out_idx'),
        ]

    @transaction.atomic
    def save(self, *args, **kwargs):
        from .work import lock_scope
        lock_scope()
        if self._state.adding and self.candidate_id is not None:
            from .analysis_models import AnalysisCandidate
            if AnalysisCandidate.objects.filter(pk=self.candidate_id, data_expired_at__isnull=False).exists():
                from .payload_tombstones import GeneratedDataExpired
                raise GeneratedDataExpired()
        if self._state.adding and self.document_output_id is not None:
            from .document_models import PreparedDocumentPreview
            if PreparedDocumentPreview.objects.filter(pk=self.document_output_id, data_expired_at__isnull=False).exists():
                from .payload_tombstones import GeneratedDataExpired
                raise GeneratedDataExpired()
        if self._state.adding:
            kwargs['force_insert'] = True
        if not self._state.adding:
            raise ValidationError('Staged publication output is immutable.')
        return super().save(*args, **kwargs)


IDENTITY = {'id', 'output_id', 'login_digest', 'browser', 'evidence_digest', 'expires_at', 'created_at'}


class OperationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if set(kwargs) != {'state'} or kwargs['state'] not in ('refused', 'cancelled'):
            raise ValidationError('Report availability identity is immutable.')
        return super().update(**kwargs)

    def bulk_update(self, *args, **kwargs):
        raise ValidationError('Report availability identity is immutable.')


class NativeActivationOperation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    output = models.OneToOneField(PrivatePublicationOutput, on_delete=models.CASCADE, related_name='+')
    login_digest = models.CharField(max_length=64)
    browser = EncryptedJSONField()
    evidence_digest = models.CharField(max_length=64)
    state = models.CharField(max_length=16, default='accepted', db_index=True)
    report_identity = models.PositiveBigIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    objects = OperationQuerySet.as_manager()

    class Meta:
        indexes = [models.Index(fields=['state', 'created_at', 'id'], name='assistant_activation_queue')]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if (any(getattr(old, name) != getattr(self, name) for name in IDENTITY)
                    or old.state != 'accepted'):
                raise ValidationError('Report availability identity and terminal outcome are immutable.')
        return super().save(*args, **kwargs)


@receiver(pre_delete, sender=PrivatePublicationOutput)
def serialize_output_erasure(sender, instance, **kwargs):
    from .work import lock_scope
    lock_scope()
