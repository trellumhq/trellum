"""Deletion guards and durable fences shared by ORM cascades and erasure."""
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from .models import AssistantSession
from .run_models import AgentExecutionReservation, AgentRun
from .work import KeptWorkError, lock_scope
from .work_models import PrivateWork
from .preview_models import PreviewPreparation, PreviewReservation
from .document_models import DocumentPreviewPreparation, WorkspaceCapture, RevisionCapture


@receiver(pre_delete, sender=PreviewPreparation)
def fence_deleted_preview(sender, instance, **kwargs):
    lock_scope()
    PreviewReservation.objects.filter(pk=instance.pk, started=False).delete()
    # Started capacity survives. The supervising worker sees the erased job,
    # terminates its process group and only then releases its exact reservation.


@receiver(pre_delete, sender=DocumentPreviewPreparation)
def fence_deleted_document_preview(sender, instance, **kwargs):
    lock_scope()
    PreviewReservation.objects.filter(pk=instance.pk, started=False).delete()


@receiver(pre_delete, sender=WorkspaceCapture)
def guard_bound_capture(sender, instance, origin=None, **kwargs):
    lock_scope()
    origin_model = getattr(origin, "model", type(origin))
    if origin_model is WorkspaceCapture and RevisionCapture.objects.filter(capture_id=instance.pk).exists():
        from django.core.exceptions import ValidationError
        raise ValidationError("Captures bound to saved analysis revisions cannot be deleted directly.")


@receiver(pre_delete, sender=AssistantSession)
def guard_kept_conversation(sender, instance, origin, **kwargs):
    lock_scope()
    from .storage import erased
    erased(instance.pk)
    origin_model = getattr(origin, "model", type(origin))
    # Account, studio and organization cascades are deliberate erasure. Direct
    # conversation deletion must first deliberately discard every kept work.
    if origin_model is AssistantSession and PrivateWork.objects.filter(session=instance, kept_revision__isnull=False).exists():
        raise KeptWorkError("This conversation contains kept work. Discard its kept work before deleting the conversation.")


@receiver(pre_delete, sender=AgentRun)
def fence_deleted_run(sender, instance, **kwargs):
    lock_scope()
    # Runs may disappear through any ORM cascade. A separate reservation is the
    # durable stop request and capacity record; it has no cascading foreign key.
    AgentExecutionReservation.objects.filter(pk=instance.pk, started=True).update(stop_requested=True)
    AgentExecutionReservation.objects.filter(pk=instance.pk, started=False).delete()
    # Historical receipts have no cleanup purpose once both content and the
    # independently held reservation are gone. Active receipts must survive.
    if not AgentExecutionReservation.objects.filter(pk=instance.pk).exists():
        from .analysis_models import AnalysisExecutionReceipt
        AnalysisExecutionReceipt.objects.filter(pk=instance.pk).delete()
    from apps.core.audit import audit_system
    # No FK to an organization being erased, and no content-bearing metadata.
    audit_system("assistant.run_changed", execution_id=str(instance.pk),
                 organization_id=instance.org_id, state="erased", event="content_erased")


from .publication_models import PublicationIntent  # noqa: E402


@receiver(pre_delete, sender=PublicationIntent)
def fence_deleted_publication(sender, instance, **kwargs):
    lock_scope()
    from .publisher_models import PublicationAttempt
    # A dispatched write cannot be recalled. Retain its permit and factual
    # outcome; the supervising worker stops best-effort on missing private data.
    PublicationAttempt.objects.filter(pk=instance.pk, permitted_at__isnull=True,
        state__in=('prepared', 'checking')).update(state='cancelled')
