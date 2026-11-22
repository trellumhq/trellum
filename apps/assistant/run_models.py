"""Durable orchestration state and independent, non-content capacity records."""
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class AgentRun(models.Model):
    ACCEPTED, RUNNING, SUCCEEDED, FAILED, CANCELLED, UNCONFIRMED = (
        "accepted", "running", "succeeded", "failed", "cancelled", "unconfirmed",
    )
    STATES = tuple((s, s) for s in (ACCEPTED, RUNNING, SUCCEEDED, FAILED, CANCELLED, UNCONFIRMED))
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    work = models.ForeignKey("assistant.PrivateWork", on_delete=models.CASCADE, related_name="runs")
    input_revision = models.ForeignKey("assistant.WorkRevision", on_delete=models.RESTRICT, related_name="runs")
    output_revision = models.ForeignKey("assistant.WorkRevision", null=True, blank=True, on_delete=models.RESTRICT, related_name="output_runs")
    input_hash = models.CharField(max_length=64)
    session = models.ForeignKey("assistant.AssistantSession", on_delete=models.CASCADE, related_name="agent_runs")
    org = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="+")
    studio = models.ForeignKey("studios.Studio", on_delete=models.CASCADE, related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=24)
    idempotency_key = models.CharField(max_length=80)
    fingerprint = models.CharField(max_length=64)
    state = models.CharField(max_length=12, choices=STATES, default=ACCEPTED)
    accepted_at = models.DateTimeField(default=timezone.now)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)
    finished_at = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            names = ("work_id", "input_revision_id", "input_hash", "session_id", "org_id", "studio_id", "user_id", "kind", "idempotency_key", "fingerprint", "accepted_at")
            original = type(self).objects.filter(pk=self.pk).values(*names).get()
            if any(original[name] != getattr(self, name) for name in names):
                raise ValidationError("A run's identity and immutable input cannot change.")
        return super().save(*args, **kwargs)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "idempotency_key"], name="assistant_run_request_unique"),
            models.UniqueConstraint(fields=["session"], condition=models.Q(state__in=["accepted", "running", "unconfirmed"]), name="assistant_run_active_chat"),
        ]
        indexes = [models.Index(fields=["state", "accepted_at"], name="assistant_run_pending_idx"),
                   models.Index(fields=["state", "lease_expires_at"], name="assistant_run_lease_idx")]


class AgentExecutionReservation(models.Model):
    """No foreign keys, content or expiry. Deletion never proves a remote stop.

    Scope IDs are pseudonymous capacity handles, including after erasure.
    Only trusted termination confirmation releases a started reservation.
    """
    id = models.UUIDField(primary_key=True, editable=False)
    organization_id = models.BigIntegerField(db_index=True)
    studio_id = models.BigIntegerField(db_index=True)
    actor_id = models.BigIntegerField(db_index=True)
    conversation_id = models.BigIntegerField(unique=True)
    started = models.BooleanField(default=False)
    stop_requested = models.BooleanField(default=False)
    lease_token = models.UUIDField(null=True)
    created_at = models.DateTimeField(default=timezone.now)
