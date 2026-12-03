"""Atomic payload-only retention; identity and quarantine remain permanent."""
from django.db import transaction
from .models import Report
from .native_models import NativeReportArtifact
from .quarantine import admission_lock


def expire_native(report_id, now, cutoff, *, studio_id=None):
    if studio_id is None:
        initial = Report.objects.filter(pk=report_id, native_artifact__isnull=False).values('studio_id').first()
        if initial is None:
            return None
        studio_id = initial['studio_id']
    with transaction.atomic():
        admission_lock(studio_id)
        report = Report.objects.select_for_update().filter(pk=report_id).first()
        if report is None:
            return -1
        artifact = NativeReportArtifact.objects.select_for_update().get(report_id=report_id)
        if report.data_expired_at is not None or report.last_built_at is None or report.last_built_at >= cutoff:
            return -1
        size = artifact.byte_count
        NativeReportArtifact.objects.filter(report_id=report_id).update(content=None, byte_count=0)
        Report.objects.filter(pk=report_id).update(data_expired_at=now)
        return size
