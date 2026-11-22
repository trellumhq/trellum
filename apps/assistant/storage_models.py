"""Logical chat accounting, separate from physical database allocation."""
from django.db import models


class ChatStorageLedger(models.Model):
    # Scalar identities deliberately survive organization/session erasure while
    # an admitted operation still has an uncertain outcome.
    organization_id = models.BigIntegerField(primary_key=True)
    ordinary_bytes = models.PositiveBigIntegerField(default=0)
    recovery_bytes = models.PositiveBigIntegerField(default=0)
    ordinary_reserved = models.PositiveBigIntegerField(default=0)
    recovery_reserved = models.PositiveBigIntegerField(default=0)
    complete = models.BooleanField(default=False)
    cursor = models.PositiveBigIntegerField(default=0)
    receipt_cursor = models.JSONField(default=dict)


class ChatStorageReservation(models.Model):
    organization_id = models.BigIntegerField(db_index=True)
    session_id = models.BigIntegerField(db_index=True)
    key = models.CharField(max_length=64)
    binding = models.CharField(max_length=64)
    ordinary_bytes = models.PositiveBigIntegerField(default=0)
    recovery_bytes = models.PositiveBigIntegerField(default=0)
    recovery_capacity = models.PositiveBigIntegerField(default=0)
    call_id = models.CharField(max_length=200, blank=True)
    response_identity = models.CharField(max_length=64, blank=True)
    generation = models.UUIDField(null=True)
    # No expiry: time passing is not proof that a side effect stopped.
    class Meta:
        constraints = [models.UniqueConstraint(fields=['session_id', 'key'], name='assistant_storage_reservation_key')]


class ChatStorageRecord(models.Model):
    """Measurement of a durable receipt; no content is duplicated here."""
    organization_id = models.BigIntegerField(db_index=True)
    session_id = models.BigIntegerField(db_index=True)
    kind = models.CharField(max_length=32)
    identity = models.CharField(max_length=64)
    logical_bytes = models.PositiveBigIntegerField(default=0)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['kind', 'identity'], name='assistant_storage_record_key')]
