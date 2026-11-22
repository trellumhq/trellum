"""Small bounded adapters over native import, preview and replacement services.

Never admits execution. Durable status reads do not dispatch or recover work.
"""
import logging
import threading
import uuid
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connections, transaction
from django.utils import timezone
from . import native_source, native_replacement, private_preview, review_preparation, source_review, work
from .models import AssistantSession
from .native_replacement_models import NativeSourceImport, NativeReplacementOperation
from .regeneration_models import RegenerationPreparation as Preparation

logger = logging.getLogger(__name__)
BATCH = 2


def context(session):
    return dict(session=session, studio=session.studio, actor=session.user)


def owned(identifier, ctx):
    try:
        return Preparation.objects.get(pk=identifier, source_import__session=ctx['session'])
    except Preparation.DoesNotExist:
        raise PermissionDenied(work.DENIED) from None


@transaction.atomic
def prepare(identifier, *, candidate, operation_id, **ctx):
    source_review._lock_scope()
    imported, _ = native_source.resolve(identifier, **ctx)
    operation_id = uuid.UUID(str(operation_id))
    old = Preparation.objects.filter(pk=operation_id).first()
    if old:
        old = owned(operation_id, ctx)
        if old.source_import_id != imported.pk or str(old.candidate_id) != str(candidate):
            raise work.WorkError('This preparation identity belongs to different inputs.')
        return old
    from .candidate_access import read_candidate
    selected = read_candidate(candidate, kind='report', max_bytes=16 * 1024 * 1024, **ctx)[0]
    if selected.run.work_id != imported.work_id:
        raise PermissionDenied(work.DENIED)
    if (Preparation.objects.filter(source_import__session=ctx['session']).count() >= 32
            or Preparation.objects.filter(source_import__session__org_id=ctx['studio'].org_id).count() >= 1024):
        raise work.WorkLimitReached('Replacement preparation capacity is occupied.')
    preview = private_preview.admit(candidate, idempotency_key='replacement:' + str(operation_id), **ctx)
    return Preparation.objects.create(id=operation_id, source_import=imported, candidate_id=candidate, preview=preview)


def read(identifier, **ctx):
    row = owned(identifier, ctx)
    # Resolve current source/access even after completion. Never renew evidence.
    native_source.resolve(row.source_import_id, **ctx)
    return {'operation_id': str(row.pk), 'state': row.state,
            'review_id': str(row.review_id) if row.review_id else None}


@transaction.atomic
def cancel(identifier, **ctx):
    source_review._lock_scope()
    row = owned(identifier, ctx)
    if row.state == 'pending':
        private_preview.cancel(row.preview_id, **ctx)
        Preparation.objects.filter(pk=row.pk, state='pending').update(state='cancelled')


def process_next(*, pools=None, shutdown=None):
    """Finite admitted queues, sharing existing remote recovery and process slots."""
    from . import remote_verification
    remote_verification.recover()
    worked = False
    queues = (
        (NativeSourceImport.objects.filter(state='pending'), 'session', 'import'),
        (Preparation.objects.filter(state='pending'), 'source_import__session', 'prepare'),
        (NativeReplacementOperation.objects.filter(state='accepted', expires_at__gt=timezone.now()), 'review__work__session', 'replace'),
    )
    for rows, relation, kind in queues:
        if pools:
            rows = rows.filter(**{relation + '__studio__pool__in': pools})
        order = ('expires_at', 'created_at', 'pk') if kind == 'replace' else ('created_at', 'pk')
        ids = list(rows.order_by(*order).values_list('pk', flat=True)[:BATCH])
        for identifier in ids:
            if shutdown is not None and shutdown.is_set():
                return worked
            try:
                row = rows.get(pk=identifier)
                session_id = (row.session_id if kind == 'import' else row.source_import.session_id
                              if kind == 'prepare' else row.review.work.session_id)
                session = AssistantSession.objects.defer('state').select_related('studio__org', 'user').get(pk=session_id)
                ctx = context(session)
                if kind == 'import':
                    worked = native_source.run_once(identifier, shutdown=shutdown, **ctx) is not None or worked
                elif kind == 'replace':
                    # Admission is explicit; status reads never call finalize.
                    if native_replacement.read(identifier, **ctx)['state'] == 'accepted':
                        native_replacement.finalize(identifier, **ctx)
                        worked = True
                else:
                    preview = private_preview.status(row.preview_id, **ctx)
                    if preview['state'] in ('accepted', 'running'):
                        continue
                    with transaction.atomic():
                        source_review._lock_scope()
                        row = Preparation.objects.select_for_update(nowait=True).get(pk=identifier)
                        if row.state != 'pending':
                            continue
                        if preview['state'] == 'ready':
                            review = review_preparation.prepare_replacement(row.source_import_id, candidate=row.candidate_id, **ctx)
                            row.review, row.state = review, 'done'
                        else:
                            row.state = 'needs_input'
                        row.save(update_fields=['review', 'state'])
                    worked = True
            except source_review.ReviewBusy:
                continue
            except (PermissionDenied, work.WorkError):
                # No replay of terminal imports or uncertain replacements; holds
                # remain in the backend. Preparation is local and owns no runtime.
                if kind == 'prepare':
                    with transaction.atomic():
                        source_review._lock_scope()
                        Preparation.objects.filter(pk=identifier, state='pending').update(state='needs_input')
            except (AssistantSession.DoesNotExist, rows.model.DoesNotExist):
                continue
    return worked


class RegenerationThread(threading.Thread):
    def __init__(self, pools):
        super().__init__(name='native-regeneration', daemon=True)
        self.pools, self.shutdown = pools, threading.Event()

    def stop(self):
        self.shutdown.set()
        self.join(timeout=30)
        if self.is_alive():
            logger.warning('Regeneration worker shutdown timed out; reservations retained')

    def run(self):
        try:
            while not self.shutdown.is_set():
                close_old_connections()
                try:
                    worked = process_next(pools=self.pools, shutdown=self.shutdown)
                except Exception:  # noqa: BLE001 - never log private exception bodies
                    worked = False
                finally:
                    connections.close_all()
                if not worked:
                    self.shutdown.wait(1)
        finally:
            connections.close_all()


def start_for_worker(*, is_runner, pools):
    if not is_runner:
        return None
    thread = RegenerationThread(pools)
    thread.start()
    return thread
