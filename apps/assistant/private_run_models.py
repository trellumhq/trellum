"""Durable origin binding; provider private state stays in the conversation."""
from django.db import models, transaction
from django.core.exceptions import ValidationError


class PrivateRunContinuation(models.Model):
    run = models.OneToOneField('assistant.AgentRun', primary_key=True, on_delete=models.CASCADE)
    invocation = models.OneToOneField('assistant.PrivateInvocation', on_delete=models.CASCADE)
    provider_identity = models.CharField(max_length=64)
    consumed = models.BooleanField(default=False)

    @transaction.atomic
    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if (old.invocation_id != self.invocation_id or old.provider_identity != self.provider_identity
                    or old.consumed and not self.consumed):
                raise ValidationError('Private run origin and consumed continuation are immutable.')
        from .storage import record_receipt, model_payload, prepare_record
        if self._state.adding:
            prepare_record(self, self.invocation.session_id)
        super().save(*args, **kwargs)
        record_receipt(self, self.invocation.session_id, model_payload(self))
