"""Bounded private mutation acknowledgements; no source or provider secrets."""
from django.db import models, transaction
from django.core.exceptions import ValidationError


class InvocationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Private invocation results are immutable.")

    def bulk_update(self, *args, **kwargs):
        raise ValidationError("Private invocation results are immutable.")


class PrivateInvocation(models.Model):
    session = models.ForeignKey("assistant.AssistantSession", on_delete=models.CASCADE, related_name="private_invocations")
    generation = models.UUIDField()
    response_identity = models.CharField(max_length=64)
    call_identity = models.CharField(max_length=200)
    argument_hash = models.CharField(max_length=64)
    expected_revision = models.UUIDField(null=True)
    tool = models.CharField(max_length=64)
    result = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    objects = InvocationQuerySet.as_manager()

    @transaction.atomic
    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Private invocation results are immutable.")
        from .storage import record_receipt, model_payload, prepare_record
        prepare_record(self, self.session_id)
        super().save(*args, **kwargs)
        record_receipt(self, self.session_id, model_payload(self))

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["session", "generation", "response_identity", "call_identity"],
            name="assistant_private_invocation_identity")]
