"""Metadata-only, durable preparation for a future inactivity policy."""
import uuid
from django.conf import settings
from django.db import models


class RetentionImpact(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    org = models.ForeignKey('orgs.Organization', on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    proposed_days = models.IntegerField(null=True)
    policy_version = models.PositiveBigIntegerField()
    old_days = models.IntegerField()
    operator_days = models.IntegerField()
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    effective_at = models.DateTimeField()
    cutoff = models.DateTimeField()
    high = models.BigIntegerField()
    after_id = models.BigIntegerField(default=0)
    after_at = models.DateTimeField(null=True)
    state = models.CharField(max_length=16, default='accepted', db_index=True)
    examined = models.PositiveIntegerField(default=0)
    elapsed_ms = models.PositiveIntegerField(default=0)
    summary = models.JSONField(default=dict)
    lease_until = models.DateTimeField(null=True)
    partial = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=['state', 'created_at'], name='assistant_impact_queue_idx'),
            models.Index(fields=['org', 'expires_at'], name='assistant_impact_org_ttl_idx')]
