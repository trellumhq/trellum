"""Versioned browser disclosure approval; never legacy file-inspection consent."""
from django.core.exceptions import ValidationError
from django.db import models
from .review_models import ImmutableReviewQuerySet


class PublicationDisclosureIntent(models.Model):
    """Immutable approval of saving and availability, without dispatch authority."""
    id = models.UUIDField(primary_key=True, editable=False)
    review = models.ForeignKey('assistant.SourceReview', on_delete=models.CASCADE, related_name='+')
    policy = models.CharField(max_length=64)
    binding = models.CharField(max_length=64)
    login_digest = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    objects = ImmutableReviewQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Publication disclosure intents are immutable.')
        return super().save(*args, **kwargs)
