"""Exact-field, monotonic erasure seam; ordinary mutation stays immutable."""
from django.core.exceptions import ValidationError
from django.db import connection, models, transaction

from .work_models import RevisionQuerySet
from .work import WorkError


class GeneratedDataExpired(WorkError):
    """Current authority succeeded, but this generation no longer has bytes."""

    def __init__(self):
        super().__init__('Generated data expired. Your source is saved.')


class PayloadQuerySet(RevisionQuerySet):
    @transaction.atomic
    def bulk_create(self, objs, **kwargs):
        from .work import lock_scope
        lock_scope()
        if kwargs.get('update_conflicts'):
            raise ValidationError('Generated payloads cannot be replaced by an upsert.')
        if self.model._meta.model_name in ('preparedpreview', 'privatepublicationoutput'):
            objs = list(objs)
            if len(objs) > 100:
                raise ValidationError('Generated copy admission needs a bounded batch.')
            from .analysis_models import AnalysisCandidate
            if AnalysisCandidate.objects.filter(pk__in=[o.candidate_id for o in objs],
                    data_expired_at__isnull=False).exists():
                raise GeneratedDataExpired()
        return super().bulk_create(objs, **kwargs)

    def _erase_generated_payload(self, *, identity, expired_at):
        # Only the retention service calls this after policy, family and lock
        # checks. No caller-supplied field list, expressions or refill path.
        if expired_at is None or not connection.in_atomic_block:
            raise ValidationError('An erasure needs its factual timestamp.')
        rows = self.filter(pk=identity, data_expired_at__isnull=True)
        return models.QuerySet.update(rows, content=None, retained_byte_count=0,
                                      data_expired_at=expired_at)
