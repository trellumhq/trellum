"""Durable metadata-only pages; estimates never decrypt payload or execute cleanup."""
from time import monotonic

from django.db.models import Exists, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce

from apps.assistant.retention_impact import run_impact_tick
from .generated_retention import _binding
from .models import GeneratedRetentionImpact


def _process_generated_page(job, start):
    rows = list(_rows(job)[:101])
    summary = dict(job.summary)
    for row in rows[:100]:
        summary['identities'] = summary.get('identities', 0) + 1
        category = ('report_generations', 'private_families', 'query_results')[job.phase]
        summary[category] = summary.get(category, 0) + 1
        # Availability/recipe/protection must be checked again by the expiry service.
        summary['unknown_reconstruction'] = summary.get('unknown_reconstruction', 0) + 1
        if row['clock'] is None:
            summary['unknown_age'] = summary.get('unknown_age', 0) + 1
        if row['bytes'] is None:
            summary['unknown_bytes'] = summary.get('unknown_bytes', 0) + 1
        else:
            summary['known_logical_bytes'] = summary.get('known_logical_bytes', 0) + row['bytes']
        if row['kept']:
            summary['kept_previews'] = summary.get('kept_previews', 0) + 1
        category = 'known_deferred' if row['busy'] else 'protection_not_evaluated'
        summary[category] = summary.get(category, 0) + 1
        job.after_id = str(row['pk'])
    job.examined += min(len(rows), 100)
    job.summary = summary
    if len(rows) <= 100:
        job.phase += 1
        job.after_id = ''
        if job.phase == 3:
            job.state = 'ready'
    job.elapsed_ms += max(1, int((monotonic() - start) * 1000))
    if job.state != 'ready' and (job.examined >= 10000 or job.elapsed_ms >= 30000):
        job.state, job.partial = 'ready', True


def tick(identity):
    run_impact_tick(identity, model=GeneratedRetentionImpact, binding_fn=_binding, process_page=_process_generated_page)


def _rows(job):
    from django.db.models import BigIntegerField, BooleanField, F, Q, Value
    from apps.reports.models import Report
    from apps.reports.native_models import NativeReportArtifact
    from apps.assistant.analysis_models import AnalysisCandidate
    from apps.assistant.preview_models import PreparedPreview
    from apps.assistant.native_activation_models import PrivatePublicationOutput
    from apps.assistant.source_models import SourceQuery
    from apps.assistant.work_models import PrivateWork
    if job.phase == 0:
        rows = Report.objects.filter(studio__org_id=job.org_id, data_expired_at__isnull=True)
        size = NativeReportArtifact.objects.filter(report_id=OuterRef('pk')).values('byte_count')[:1]
        rows = rows.annotate(clock=F('last_built_at'), bytes=Subquery(size), kept=Value(False, output_field=BooleanField()))
    elif job.phase == 1:
        rows = AnalysisCandidate.objects.filter(run__org_id=job.org_id, data_expired_at__isnull=True)
        def copies(model):
            return model.objects.filter(candidate_id=OuterRef('pk')).order_by().values('candidate_id').annotate(
                n=Sum(Coalesce('retained_byte_count', 'byte_count'))).values('n')[:1]
        rows = rows.annotate(clock=F('created_at'),
            bytes=Coalesce('retained_byte_count', 'byte_count') +
                  Coalesce(Subquery(copies(PreparedPreview)), Value(0), output_field=BigIntegerField()) +
                  Coalesce(Subquery(copies(PrivatePublicationOutput)), Value(0), output_field=BigIntegerField()),
            kept=Exists(PrivateWork.objects.filter(kept_preview__candidate_id=OuterRef('pk'))))
    else:
        rows = SourceQuery.objects.filter(org_id=job.org_id, state='succeeded', result_expired_at__isnull=True).annotate(
            clock=F('finished_at'), bytes=F('result_byte_count'), kept=Value(False, output_field=BooleanField()))
    if job.phase == 0:
        from apps.runner.models import Run
        rows = rows.annotate(busy=Exists(Run.objects.filter(report_id=OuterRef('pk'), status__in=Run.ACTIVE_STATUSES)))
    else:
        from apps.assistant.run_models import AgentExecutionReservation
        from apps.assistant.preview_models import PreviewReservation
        from apps.assistant.storage_models import ChatStorageReservation
        session = 'run__session_id' if job.phase == 1 else 'session_id'
        rows = rows.annotate(busy=(
            Exists(AgentExecutionReservation.objects.filter(conversation_id=OuterRef(session))) |
            Exists(PreviewReservation.objects.filter(conversation_id=OuterRef(session))) |
            Exists(ChatStorageReservation.objects.filter(session_id=OuterRef(session)))))
    rows = rows.filter(Q(clock__lt=job.cutoff) | Q(clock__isnull=True))
    if job.after_id:
        rows = rows.filter(pk__gt=job.after_id)
    return rows.order_by('pk').values('pk', 'clock', 'bytes', 'kept', 'busy')
