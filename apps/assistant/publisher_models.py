"""Erasable immutable wire plan and independent permanent publication facts."""
from django.core.exceptions import ValidationError
from django.db import models

from apps.core.crypto import EncryptedJSONField
from .review_models import ImmutableReviewQuerySet


class PublicationPlan(models.Model):
    intent = models.OneToOneField('assistant.PublicationIntent', primary_key=True,
        on_delete=models.CASCADE, related_name='publisher_plan')
    content = EncryptedJSONField()
    digest = models.CharField(max_length=64)
    byte_count = models.PositiveIntegerField()
    objects = ImmutableReviewQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Publication plans are immutable.')
        return super().save(*args, **kwargs)


IDENTITY = {'id', 'receipt_identity', 'studio_identity', 'actor_identity', 'repository_identity',
    'configuration_generation', 'repository_node', 'repository_number', 'ref_node', 'qualified_ref',
    'expected_parent', 'expected_tree', 'request_digest', 'intent_digest', 'marker',
    'quarantine_identity', 'quarantine_generation', 'created_at'}


class AttemptQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if IDENTITY.intersection(kwargs):
            raise ValidationError('Publication request identity is immutable.')
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, **kwargs):
        if IDENTITY.intersection(fields):
            raise ValidationError('Publication request identity is immutable.')
        return super().bulk_update(objs, fields, **kwargs)

    def delete(self):
        raise ValidationError('Publication attempts are permanent.')


class PublicationAttempt(models.Model):
    # Deliberately no FK: neither approval, source nor credentials survive erasure.
    id = models.UUIDField(primary_key=True, editable=False)
    receipt_identity = models.UUIDField(unique=True)
    studio_identity = models.PositiveBigIntegerField()
    actor_identity = models.PositiveBigIntegerField()
    repository_identity = models.CharField(max_length=64)
    configuration_generation = models.PositiveBigIntegerField()
    repository_node = models.CharField(max_length=200)
    repository_number = models.PositiveBigIntegerField()
    ref_node = models.CharField(max_length=200)
    qualified_ref = models.CharField(max_length=111)
    expected_parent = models.CharField(max_length=40)
    expected_tree = models.CharField(max_length=40)
    request_digest = models.CharField(max_length=64)
    intent_digest = models.CharField(max_length=64)
    marker = models.UUIDField(unique=True)
    quarantine_identity = models.UUIDField()
    quarantine_generation = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    state = models.CharField(max_length=16, default='prepared', db_index=True)
    worker = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    permitted_at = models.DateTimeField(null=True)
    observed_commit = models.CharField(max_length=40, null=True)
    observed_head = models.CharField(max_length=40, null=True)
    observed_at = models.DateTimeField(null=True)
    objects = AttemptQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if any(getattr(old, n) != getattr(self, n) for n in IDENTITY):
                raise ValidationError('Publication request identity is immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Publication attempts are permanent.')


class PublicationSlot(models.Model):
    # Held until supervisor kill/reap, independent of content and lease expiry.
    slot = models.PositiveSmallIntegerField(primary_key=True)
    operation = models.UUIDField()
    worker = models.UUIDField()
    deadline = models.DateTimeField()
    process_active = models.BooleanField(default=False)
