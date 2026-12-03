"""Explicit review intents, fixed read-only verification, and local completion."""
import logging
import threading
import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, close_old_connections, connections, transaction
from django.db.models import CharField, Exists, OuterRef, Q, Value
from django.db.models.functions import Cast, Concat
from django.utils import timezone

from apps.core.audit import audit_system

from . import remote_verification as remote
from . import source_review as reviews
from . import work
from .analysis_models import AnalysisCandidate
from .models import AssistantSession
from .review_preparation_models import ReviewPreparation as Preparation

BATCH = 2
SHUTDOWN_WAIT = 30
logger = logging.getLogger(__name__)


def _candidate(source, revision):
    return AnalysisCandidate.objects.filter(revision=revision, run__work=source, run__kind='report').order_by(
        '-created_at', '-pk').values_list('pk', flat=True).first()


def _candidate_binding(candidate, ctx):
    if candidate is None:
        return None
    from .candidate_access import read_candidate
    return read_candidate(candidate, **ctx, max_bytes=16 * 1024 * 1024, kind='report')[3]


def _row(identifier, ctx):
    try:
        return Preparation.objects.get(pk=getattr(identifier, 'pk', identifier), work__studio=ctx['studio'],
            work__user=ctx['actor'], work__session=ctx['session'])
    except (Preparation.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(work.DENIED) from None


def _doc_binding(source, revision, ctx):
    from . import document_captures, document_source
    from .document_models import RevisionCapture
    payload = work.read_revision(source, revision, **ctx)
    ev_map = document_captures.materialize_for_revision(revision, **ctx, load_content=False)
    cap_pairs = [(stem, item['capture']) for stem, item in sorted(ev_map.items())]
    document_source.validate_analysis_document(payload['files'], captures=cap_pairs)
    return document_source.document_binding(payload['files'], captures=cap_pairs)


def _current(row, ctx):
    from . import publication_access
    publication_access.validate(row.request['audience'], row.request.get('audience_grant_bindings', []), ctx)
    verification = remote._row(row.verification_id, ctx)
    remote._current(verification, ctx)
    if row.request['verification_digest'] != verification.digest or work.digest(row.request) != row.digest:
        raise work.WorkError('Review verification binding changed.')
    if row.request.get('source_kind') == 'analysis_document':
        if _doc_binding(row.work_id, row.revision_id, ctx) != row.request.get('document_binding'):
            raise work.WorkError('The analysis document or attached evidence changed.')
        return
    if row.request['candidate'] != str(_candidate(row.work_id, row.revision_id)):
        raise work.WorkError('The selected candidate changed.')
    candidate = None if row.request['candidate'] == 'None' else row.request['candidate']
    if _candidate_binding(candidate, ctx) != row.request['candidate_binding']:
        raise work.WorkError('The candidate evidence changed.')


def _audit(source, event, **metadata):
    AssistantSession.objects.filter(pk=source.session_id).update(updated_at=timezone.now())
    if audit_system('assistant.work_changed', org=source.org, work_id=str(source.pk),
            conversation_id=source.session_id, user_id=source.user_id, event=event, **metadata) is None:
        raise work.WorkError('Review operation could not be recorded.')


def _transition(row, state, review=None):
    if state not in ('pending', 'done'):
        _cancel_pending_preview(row)
    if row.state == state and row.review_id == getattr(review, 'pk', row.review_id):
        return
    Preparation.objects.filter(pk=row.pk).update(state=state, **({'review': review} if review else {}))
    _audit(row.work, 'source_review_operation_changed', operation_id=str(row.pk), state=state)


def _cancel_pending_preview(row):
    """Cancel only this review's unfinished job, including after revocation.

    The caller already owns the private mutation lock and the review operation.
    No source access or new execution authority is needed to stop its work.
    Completed previews and Keep pins remain independent private artifacts.
    """
    from . import document_preview, private_preview
    from .document_models import DocumentPreviewPreparation
    from .preview_models import PreviewPreparation
    request = row.request
    if work.digest(request) != row.digest:
        return  # A corrupt binding cannot authorize cancellation of another job.
    doc_prep_id = request.get('document_preview_preparation')
    if doc_prep_id is not None:
        doc_job = DocumentPreviewPreparation.objects.filter(
            pk=doc_prep_id,
            idempotency_key='review:' + str(row.pk),
            revision_id=row.revision_id,
            revision__work_id=row.work_id,
            state__in=document_preview.ACTIVE,
        ).first()
        if doc_job:
            document_preview._cancel_job(doc_job)
        return
    identifier = request.get('preview_preparation')
    if identifier is None:
        return
    job = PreviewPreparation.objects.filter(pk=identifier,
        idempotency_key='review:' + str(row.pk), candidate_id=request['candidate'],
        candidate__revision_id=row.revision_id, candidate__run__work_id=row.work_id,
        state__in=private_preview.ACTIVE).first()
    if job:
        private_preview._cancel_job(job)


def admit(source, revision, *, audience, identity, **kwargs):
    from .output_evidence import renderer_identity
    return _admit(source, revision, audience=audience, identity=identity, renderer=renderer_identity(), **kwargs)


@transaction.atomic
def _admit(source, revision, *, audience, identity, renderer, **kwargs):
    reviews._lock_scope()
    ctx = reviews._context(kwargs)
    try:
        identity = uuid.UUID(str(identity))
    except (ValueError, TypeError, AttributeError):
        raise work.WorkError('Provide a bounded review operation identity.') from None
    source = work._work(source, ctx['studio'], ctx['actor'], ctx['session'])
    revision = work._revision(revision, source)
    from . import publication_access
    audience = publication_access.normalize(audience, legacy=True)
    audience_bindings = publication_access.bindings(audience, ctx, lock=True)
    old = Preparation.objects.filter(pk=identity).first()
    if old:
        old = _row(identity, ctx)
        if old.work_id != source.pk or old.revision_id != revision.pk or old.request['audience'] != audience:
            raise work.WorkError('This review identity already belongs to different inputs.')
        return old
    payload = work.read_revision(source, revision, **ctx)
    paths = [f['path'] for f in payload['files']]
    roots = {p.split('/')[1] for p in paths if p.startswith('reports/') and len(p.split('/')) >= 3}
    if len(roots) != 1 or revision.source_kind not in ('report', 'analysis_document'):
        raise work.WorkError('Review requires a complete reports/<slug> directory.')
    slug = roots.pop()
    verification = remote.admit(source, revision, selected_paths=paths, slug=slug,
        idempotency_key='review:' + str(identity), **ctx)
    if revision.source_kind == 'analysis_document':
        from . import document_preview
        doc_binding = _doc_binding(source, revision, ctx)
        prep = None
        if renderer is not None:
            try:
                prep = document_preview._admit(source.pk, revision.pk,
                    idempotency_key='review:' + str(identity), renderer=renderer, **ctx)
            except work.WorkLimitReached:
                pass
        request = {
            'source_kind': 'analysis_document',
            'document_preview_preparation': str(prep.pk) if prep else None,
            'document_binding': doc_binding,
            'audience': audience,
            'candidate': 'None',
            'candidate_binding': None,
            'verification_digest': verification.digest,
        }
    else:
        candidate = _candidate(source, revision)
        preparation = None
        if candidate is not None and renderer is not None:
            from . import private_preview
            try:
                preparation = private_preview._admit(candidate, idempotency_key='review:' + str(identity),
                    renderer=renderer, **ctx)
            except work.WorkLimitReached:
                pass  # Source review remains available without native validation.
        request = {'preview_preparation': str(preparation.pk) if preparation else None,
            'audience': audience, 'candidate': str(candidate),
            'candidate_binding': _candidate_binding(candidate, ctx), 'verification_digest': verification.digest}
    if audience_bindings:
        request['audience_grant_bindings'] = audience_bindings
    row = Preparation.objects.create(id=identity, work=source, revision=revision,
        verification=verification, request=request, digest=work.digest(request))
    _audit(source, 'source_review_operation_admitted', operation_id=str(row.pk))
    return row


def read(identifier, **kwargs):
    ctx = reviews._context(kwargs)
    row = _row(identifier, ctx)
    state = row.state
    check = remote.read(row.verification_id, **ctx)
    try:
        _current(row, ctx)
    except work.WorkError:
        if state != 'cancelled':
            state = 'stale'
    if state == 'pending' and check['state'] not in ('pending', 'running', 'success'):
        state = check['state']
    if state == 'done' and check['state'] != 'success':
        state = 'stale'
    reasons = {
        'collision': 'A report already exists at this repository path. Choose a different report slug before publishing.',
        'unsupported': 'This repository configuration does not support the read-only check.',
        'failure': 'The repository check failed or expired before completion.',
        'stale': 'The report source, destination, or access changed; check the report again.',
        'cancelled': 'Check cancelled. Your report and chat are kept.',
    }
    return {'operation_id': str(row.pk), 'state': state, 'remote_state': check['state'],
        'reason': reasons.get(state, ''),
        'fresh_until': check['fresh_until'], 'review_id': str(row.review_id) if row.review_id else None,
        'revision': str(row.revision_id), 'audience': row.request['audience']['audience'],
        'audience_grants': row.request['audience']['grants'], 'publishable': False}


@transaction.atomic
def cancel(identifier, **kwargs):
    reviews._lock_scope()
    studio, actor, session = work.context(**kwargs)
    ctx = {'studio': studio, 'actor': actor, 'session': session}
    row = _row(identifier, ctx)
    remote.cancel(row.verification_id, **ctx)
    _transition(row, 'cancelled')
    if row.review_id:
        reviews.cancel_review(row.review_id, **ctx)


def complete(identifier, **kwargs):
    from .output_evidence import for_candidate, for_document, renderer_identity
    renderer = renderer_identity()
    ctx = reviews._context(kwargs)
    row = _row(identifier, ctx)
    if row.request.get('source_kind') == 'analysis_document':
        doc_prep_id = row.request.get('document_preview_preparation')
        doc_prep_state = None
        if doc_prep_id:
            from .document_models import DocumentPreviewPreparation
            doc_prep_state = DocumentPreviewPreparation.objects.filter(pk=doc_prep_id).values_list('state', flat=True).first()
        output = for_document(row.revision_id, renderer, ctx, preparation=doc_prep_id)
        return _complete(identifier, renderer=renderer, native_output=None, document_output=output,
                         preview_state=doc_prep_state, **kwargs)
    candidate = None if row.request['candidate'] == 'None' else row.request['candidate']
    preview_id, preview_state = row.request.get('preview_preparation'), None
    if preview_id:
        from .preview_models import PreviewPreparation
        preview_state = PreviewPreparation.objects.filter(pk=preview_id).values_list('state', flat=True).first()
    output = for_candidate(candidate, renderer, ctx, preparation=preview_id)
    return _complete(identifier, renderer=renderer, native_output=output, preview_state=preview_state, **kwargs)


@transaction.atomic
def _complete(identifier, *, renderer, native_output, preview_state, document_output=None, **kwargs):
    reviews._lock_scope()
    ctx = reviews._context(kwargs)
    row = _row(identifier, ctx)
    if row.state != 'pending':
        return
    _current(row, ctx)
    verification = remote._row(row.verification_id, ctx)
    check = remote.read(verification, **ctx)
    if check['state'] in ('pending', 'running'):
        return
    if check['state'] != 'success':
        _transition(row, check['state'])
        return
    if row.request.get('source_kind') == 'analysis_document':
        doc_prep_id = row.request.get('document_preview_preparation')
        if doc_prep_id:
            from .document_models import DocumentPreviewPreparation
            doc_prep = DocumentPreviewPreparation.objects.filter(pk=doc_prep_id).first()
            if doc_prep and doc_prep.state in ('accepted', 'running'):
                return
            if doc_prep and doc_prep.state == 'ready' and preview_state != 'ready' and document_output is None:
                return
        saved = verification.request
        review = reviews._create_review(row.work_id, row.revision_id, selected_paths=saved['selection'],
            slug=saved['slug'], audience=row.request['audience'],
            audience_grant_bindings=row.request.get('audience_grant_bindings', []),
            verification=row.verification_id, renderer=renderer,
            preparation=doc_prep_id, document_output=document_output, **ctx)
        _transition(row, 'done', review)
        return
    preview_id = row.request.get('preview_preparation')
    if preview_id:
        from .preview_models import PreviewPreparation
        preview = PreviewPreparation.objects.filter(pk=preview_id).first()
        if preview and preview.state in ('accepted', 'running'):
            return  # Existing bounded preview worker owns native preparation.
        if preview and preview.state == 'ready' and preview_state != 'ready' and native_output is None:
            # Rendering finished during the unlocked output preflight. Re-read
            # next pass; already-ready invalid output still stays unverified.
            return
    saved = verification.request
    review = reviews._create_review(row.work_id, row.revision_id, selected_paths=saved['selection'],
        slug=saved['slug'], audience=row.request['audience'],
        audience_grant_bindings=row.request.get('audience_grant_bindings', []),
        candidate=None if row.request['candidate'] == 'None' else row.request['candidate'],
        verification=row.verification_id, renderer=renderer, preparation=preview_id, native_output=native_output, **ctx)
    _transition(row, 'done', review)


def process_next(*, pools=None, shutdown=None):
    """Only explicitly admitted operations; no arbitrary internal verifier rows."""
    remote.recover()
    from apps.reports import quarantine
    from .document_models import DocumentPreviewPreparation
    from .preview_models import PreviewPreparation
    active_key = Concat(Value('review:'), Cast(OuterRef('pk'), output_field=CharField()))
    active_preview = PreviewPreparation.objects.filter(
        candidate__revision_id=OuterRef('revision_id'), idempotency_key=active_key, state__in=('accepted', 'running'))
    active_doc = DocumentPreviewPreparation.objects.filter(
        revision_id=OuterRef('revision_id'), idempotency_key=active_key, state__in=('accepted', 'running'))
    rows = (Preparation.objects.filter(state='pending')
            .exclude(verification__state='running')
            .exclude(Q(verification__state='success') & (Exists(active_preview) | Exists(active_doc))))
    if pools:
        rows = rows.filter(work__studio__pool__in=pools)
    ids = list(rows.order_by('created_at', 'pk').values_list('pk', flat=True)[:BATCH])
    worked = False
    for identifier in ids:
        if shutdown is not None and shutdown.is_set():
            break
        try:
            row = Preparation.objects.select_related('work__studio__org', 'work__user').get(pk=identifier)
            from .models import AssistantSession
            session = AssistantSession.objects.defer('state').get(pk=row.work.session_id)
            ctx = reviews._context({'studio': row.work.studio, 'actor': row.work.user, 'session': session})
            _current(row, ctx)
            attempted = remote.run_once(row.verification_id, shutdown=shutdown, **ctx)
            complete(identifier, **ctx)
            worked = worked or attempted is not None or not Preparation.objects.filter(pk=identifier, state='pending').exists()
        except (reviews.ReviewBusy, quarantine.QuarantineBusy, OperationalError):
            continue  # Local contention never cancels another worker's operation.
        except Preparation.DoesNotExist:
            continue  # Private erasure is final.
        except (PermissionDenied, work.WorkError, remote.Refused):
            try:
                with transaction.atomic():
                    reviews._lock_scope()
                    row = Preparation.objects.filter(pk=identifier, state='pending').first()
                    if row:
                        remote.Verification.objects.filter(pk=row.verification_id).exclude(state='cancelled').update(state='stale', proof=None)
                        _transition(row, 'stale')
                        worked = True
            except (reviews.ReviewBusy, OperationalError):
                continue
    return worked


class ReviewThread(threading.Thread):
    def __init__(self, pools, *, name='source-review-preparation', tick=None, timeout=None):
        super().__init__(name=name, daemon=True)
        self.pools, self.shutdown = pools, threading.Event()
        self._tick, self._timeout = tick or process_next, timeout

    def stop(self):
        self.shutdown.set()
        # A stalled authority/database read must not block worker shutdown forever.
        # Only run_once after kill/reap, or bounded recovery, can release capacity.
        self.join(timeout=SHUTDOWN_WAIT if self._timeout is None else self._timeout)
        if self.is_alive():
            logger.warning('%s worker shutdown timed out; reservations retained', self.name)

    def run(self):
        try:
            while not self.shutdown.is_set():
                close_old_connections()
                try:
                    worked = bool(self._tick(pools=self.pools, shutdown=self.shutdown))
                except Exception:  # noqa: BLE001 - retain leases, sanitize private failures
                    worked = False  # Never log private exception bodies or replay claims.
                finally:
                    connections.close_all()
                if not worked:
                    self.shutdown.wait(1)
        finally:
            connections.close_all()


def start_for_worker(*, is_runner, pools):
    if not is_runner:
        return None
    thread = ReviewThread(pools)
    thread.start()
    return thread


def prepare_replacement(source_import, *, candidate, **kwargs):
    """Prepare exact existing-source review from an already built candidate.

    No model, query, execution, Git write or implicit approval. Uses the same
    installed-package native-output authority and exact-file consent service.
    """
    from .source_review import create_replacement_review
    return create_replacement_review(source_import, candidate=candidate, **kwargs)
