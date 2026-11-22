"""Fence each ordinary/native generation against concurrent policy writes.

An organization policy lock spans existing storage expiry IO. The global Chat
lock ends before IO, so other work can proceed. No capacity hold is released.
"""
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.utils import timezone


def expire_report(report, now):
    from apps.assistant.retention import _limits, _try_scope
    from apps.reports import quarantine
    from apps.reports.models import Report
    from apps.reports.native_models import NativeReportArtifact
    from apps.reports.native_delivery_retention import expire_native
    from apps.reports.source_summary import begin_expiry, finish_expiry
    from apps.core.retention import built_window
    from apps.core import storage
    from .models import Organization
    from .generated_retention import POLICY_LOCK_NAMESPACE
    if not settings.CLEANUP_ENABLED:
        return None
    try:
        with quarantine.safety_lock(report.studio_id):
            acquired = False
            org_id = report.studio.org_id
            try:
                with transaction.atomic():
                    _limits()
                    if not _try_scope():
                        return None
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_try_advisory_lock(%s, %s)', [POLICY_LOCK_NAMESPACE, org_id])
                        acquired = cursor.fetchone()[0]
                    if not acquired:
                        return None
                    org = Organization.objects.get(pk=org_id)
                    days = built_window(org)
                    if not days:
                        return None
                    cutoff = now - timedelta(days=days)
                    current = Report.objects.select_for_update(nowait=True, no_key=True).filter(pk=report.pk, studio_id=report.studio_id, data_expired_at__isnull=True,
                        last_built_at__lt=cutoff).first()
                    if current is None:
                        return None
                    native = NativeReportArtifact.objects.filter(report_id=report.pk).exists()
                    if native:
                        from apps.assistant.native_replacement_models import NativeSourceImport, NativeReplacementOperation
                        from apps.assistant.remote_verify_models import RemoteVerificationSlot
                        from apps.assistant.models import AssistantSession
                        from apps.assistant.review_models import SourceReview
                        from apps.assistant.native_activation_models import NativeActivationOperation
                        from apps.assistant.regeneration_models import RegenerationPreparation
                        from apps.assistant.run_models import AgentExecutionReservation
                        from apps.assistant.preview_models import PreviewReservation
                        from apps.assistant.storage_models import ChatStorageReservation
                        sessions = AssistantSession.objects.filter(studio_id=report.studio_id).values('pk')
                        imports = NativeSourceImport.objects.filter(session__studio_id=report.studio_id)
                        # No scalar report binding for imports: conservatively
                        # defer the studio, without decrypting private evidence.
                        if (AgentExecutionReservation.objects.filter(conversation_id__in=sessions).exists()
                                or PreviewReservation.objects.filter(conversation_id__in=sessions).exists()
                                or ChatStorageReservation.objects.filter(session_id__in=sessions).exists()
                                or imports.filter(state__in=['pending', 'running']).exists()
                                or RegenerationPreparation.objects.filter(source_import__session_id__in=sessions, state='pending').exists()
                                or RemoteVerificationSlot.objects.filter(verification__in=imports.values('pk')).exists()
                                or SourceReview.objects.filter(work__session_id__in=sessions, expires_at__gt=timezone.now()).exists()
                                or NativeActivationOperation.objects.filter(output__review__work__session_id__in=sessions, state='accepted').exists()
                                or NativeReplacementOperation.objects.filter(studio_identity=report.studio_id, state='accepted').exists()):
                            return None
                        removed = expire_native(report.pk, now, cutoff, studio_id=report.studio_id)
                        return removed if removed is not None and removed >= 0 else None
                    operation = begin_expiry(report.pk)
                    if operation is None:
                        return None
                try:
                    removed = storage.delete_output(report.studio, report.slug)
                except Exception:
                    finish_expiry(report.pk, operation)
                    raise
                finish_expiry(report.pk, operation, expired_at=now)
                return removed
            finally:
                if acquired:
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [POLICY_LOCK_NAMESPACE, org_id])
    except quarantine.QuarantineBusy:
        return None
    except DatabaseError as exc:
        code = getattr(exc.__cause__, 'sqlstate', None) or getattr(exc.__cause__, 'pgcode', None)
        if code in ('55P03', '57014', '40P01'):
            return None
        raise
