"""One bounded restartable unit per coordinator tick; no request dispatch."""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.assistant.retention import _limits
from apps.core.models import OpsState
from .models import Organization, GeneratedRetentionImpact


def tick():
    if not settings.CLEANUP_ENABLED:
        return
    now = timezone.now()
    with transaction.atomic():
        _limits()
        prior = OpsState.objects.select_for_update().filter(key='generated_retention_coordinator').first()
        phase = ((prior.payload.get('phase', 0) if prior else 0) + 1) % 3
        after = prior.payload.get('after_org', 0) if prior else 0
        OpsState.record('generated_retention_coordinator', phase=phase, after_org=after)
        expired = list(GeneratedRetentionImpact.objects.filter(expires_at__lt=now-timedelta(days=30))
            .exclude(state='scheduled').order_by('expires_at').values_list('pk', flat=True)[:100])
        GeneratedRetentionImpact.objects.filter(pk__in=expired).delete()
        due = Organization.objects.filter(generated_retention_due_at__lte=now).order_by(
            'generated_retention_due_at', 'pk').values_list('pk', flat=True).first() if phase == 1 else None
        job = GeneratedRetentionImpact.objects.filter(state__in=['accepted', 'running']).filter(
            Q(lease_until__isnull=True) | Q(lease_until__lte=now)).order_by('created_at', 'pk').values_list('pk', flat=True).first() if phase == 2 else None
        org = Organization.objects.filter(pk__gt=after, generated_retention_activation__isnull=False).order_by(
            'pk').values_list('pk', flat=True).first() if phase == 0 else None
    if due:
        from .generated_retention import activate
        activate(due)  # Promotion never calls cleanup.
    elif job:
        from .generated_retention_impact import tick as prepare
        prepare(job)
    elif phase == 0:
        if org:
            from apps.assistant.generated_data_retention import sweep_page
            sweep_page(org_id=org)
        with transaction.atomic():
            _limits()
            OpsState.record('generated_retention_coordinator', phase=phase, after_org=org or 0)
