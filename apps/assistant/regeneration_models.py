"""Owned replacement review orchestration; execution remains separately admitted."""
import uuid
from django.db import models
from django.core.exceptions import ValidationError


class PreparationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if set(kwargs) != {"state"} or kwargs["state"] not in ("cancelled", "needs_input"):
            raise ValidationError("Replacement preparation evidence is immutable.")
        return super().update(**kwargs)

    def bulk_update(self, *args, **kwargs):
        raise ValidationError("Replacement preparation evidence is immutable.")


class RegenerationPreparation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_import = models.ForeignKey('assistant.NativeSourceImport', on_delete=models.CASCADE)
    candidate = models.ForeignKey('assistant.AnalysisCandidate', on_delete=models.CASCADE)
    preview = models.ForeignKey('assistant.PreviewPreparation', on_delete=models.CASCADE)
    review = models.ForeignKey('assistant.SourceReview', null=True, on_delete=models.CASCADE)
    state = models.CharField(max_length=16, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)

    objects = PreparationQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if (any(getattr(old, key) != getattr(self, key) for key in
                    ('source_import_id', 'candidate_id', 'preview_id', 'created_at'))
                    or old.state != 'pending' and (old.state != self.state or old.review_id != self.review_id)):
                raise ValidationError('Replacement preparation evidence is immutable.')
        return super().save(*args, **kwargs)

    class Meta:
        indexes = [models.Index(fields=['state', 'created_at', 'id'], name='assistant_regen_review_queue')]
