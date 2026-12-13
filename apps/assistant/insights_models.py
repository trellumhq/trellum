"""Privacy-preserving AI assistant turn telemetry for organization insights."""
from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone


class AssistantTurnLog(models.Model):
    """Operational summary of one AI assistant turn, without prompts or answers.

    Records timing, token/cost totals, outcome, sanitized error classification,
    and tool names used so organization administrators can monitor adoption and
    diagnose failures without ever exposing private conversation content.
    """

    SUCCEEDED = "succeeded"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    ERROR = "error"
    OUTCOME_CHOICES = [
        (SUCCEEDED, "Succeeded"),
        (PAUSED, "Paused"),
        (CANCELLED, "Cancelled"),
        (ERROR, "Error"),
    ]

    org = models.ForeignKey(
        "orgs.Organization",
        on_delete=models.CASCADE,
        related_name="assistant_turn_logs",
        db_index=False,
    )
    studio = models.ForeignKey(
        "studios.Studio",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assistant_turn_logs",
        db_index=False,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assistant_turn_logs",
        db_index=False,
    )
    session = models.ForeignKey(
        "assistant.AssistantSession",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="turn_logs",
        db_index=False,
    )
    purpose = models.CharField(max_length=16, default="legacy")
    trigger = models.CharField(max_length=16, default="message")
    provider = models.CharField(max_length=32, blank=True, default="")
    model = models.CharField(max_length=120, blank=True, default="")
    runtime = models.CharField(max_length=16, null=True, blank=True)
    outcome = models.CharField(max_length=16, choices=OUTCOME_CHOICES, default=SUCCEEDED)
    response_mode = models.CharField(max_length=24, blank=True, default="")
    error_code = models.CharField(max_length=32, blank=True, default="")
    error_summary = models.CharField(max_length=240, blank=True, default="")
    request_id = models.CharField(max_length=64, blank=True, default="")
    duration_ms = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_tokens = models.PositiveIntegerField(default=0)
    cache_write_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=11, decimal_places=6, default=Decimal("0"))
    tool_calls = models.PositiveSmallIntegerField(default=0)
    tool_errors = models.PositiveSmallIntegerField(default=0)
    tool_names = models.JSONField(default=list, blank=True)
    review_rejections = models.PositiveSmallIntegerField(default=0)
    review_limited = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["org", "-created_at", "-id"], name="asst_turn_org_recent_idx"),
            models.Index(fields=["org", "outcome", "-created_at"], name="asst_turn_org_outcome_idx"),
            models.Index(fields=["org", "studio", "-created_at"], name="asst_turn_org_studio_idx"),
            models.Index(fields=["org", "user", "-created_at"], name="asst_turn_org_user_idx"),
            models.Index(fields=["created_at", "id"], name="asst_turn_created_idx"),
        ]

    def __str__(self) -> str:
        return f"AssistantTurnLog({self.pk}, org={self.org_id}, {self.outcome})"
