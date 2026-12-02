"""Trusted cookie-session review UI; never an agent approval interface."""
import difflib
import json
import uuid
from functools import wraps
from time import monotonic, sleep

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.db.models import Case, IntegerField, When
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from apps.core import roles
from apps.core.permissions import require_studio_role
from apps.studios.models import StudioRepo

from . import review_preparation as preparation
from . import source_review as reviews
from . import work
from .preview_views import _context as _preview_context
from .preview_views import _private
from .views import _session_only

SALT = 'assistant.exact-source-review.v1'
VIEW_TTL = 15 * 60
MAX_BODY = 128 * 1024
BUSY_RETRIES = 10
BUSY_RETRY_DELAY = 0.05
BUSY_RETRY_WINDOW = 1.0


def _retry_local_contention(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        deadline = monotonic() + BUSY_RETRY_WINDOW
        for attempt in range(BUSY_RETRIES + 1):
            try:
                return view(*args, **kwargs)
            except reviews.ReviewBusy:
                # These handlers perform only local atomic mutations. This
                # specific exception leaves their transaction rolled back;
                # never retry unknown outcomes, other errors or external IO.
                remaining = deadline - monotonic()
                if attempt == BUSY_RETRIES or remaining <= 0:
                    raise
                sleep(min(BUSY_RETRY_DELAY, remaining))
                if monotonic() >= deadline:
                    raise
    return wrapped


def _context(request, session_id):
    from apps.core.impersonation import is_impersonating
    if is_impersonating(request):
        raise PermissionDenied('Open private source review from your own signed-in session.')
    return _preview_context(request, session_id)


def _body(request, keys):
    try:
        declared_size = int(request.META.get('CONTENT_LENGTH') or 0)
    except (ValueError, TypeError):
        raise work.WorkError('Invalid review request size.') from None
    if declared_size > MAX_BODY or request.content_type != 'application/json' or len(request.body) > MAX_BODY:
        raise work.WorkError('Provide a bounded JSON review request.')
    try:
        body = json.loads(request.body)
    except (ValueError, UnicodeError):
        raise work.WorkError('Invalid review request.') from None
    if type(body) is not dict or set(body) != set(keys):
        raise work.WorkError('Invalid review request fields.')
    return body


def _binding(request, result, part):
    if not request.session.session_key:
        raise PermissionDenied(work.DENIED)
    return {'id': result['id'], 'digest': result['digest'], 'actor': request.user.pk,
            'chat': request.resolver_match.kwargs['session_id'], 'studio': request.studio.pk,
            'login': work.digest(request.session.session_key), 'part': part}


def _token(request, result, part):
    return signing.dumps(_binding(request, result, part), salt=SALT, compress=True)


def _verify(request, result, token, part):
    try:
        if type(token) is not str or len(token) > 2048:
            raise signing.BadSignature()
        value = signing.loads(token, salt=SALT, max_age=VIEW_TTL)
        if value != _binding(request, result, part):
            raise signing.BadSignature()
    except signing.BadSignature:
        raise PermissionDenied('Review the exact files in this signed-in session before confirming.') from None


def _response(payload, limit=256 * 1024):
    response = JsonResponse(payload)
    if len(response.content) > limit:
        raise work.WorkError('Review response exceeds its byte bound.')
    return response


def _summary(request, result):
    from django.urls import reverse
    from .publication_views import eligibility
    from .regeneration_views import eligibility as replacement_eligibility
    snap = result['snapshot']
    session_id = request.resolver_match.kwargs['session_id']
    evidence_captures = []
    for item in snap.get('evidence_captures', []):
        cap = dict(item)
        cap['image_url'] = reverse('assistant-document-capture-image', kwargs={
            'org_slug': request.studio.org.slug,
            'studio_slug': request.studio.slug,
            'session_id': session_id,
            'capture_id': cap['capture_id'],
        })
        evidence_captures.append(cap)
    return {key: result[key] for key in ('id', 'digest', 'status', 'reasons', 'expires_at', 'confirmed', 'confirmed_at', 'publishable', 'remote_base_verified', 'native_output_validated')} | {
        'revision': snap['revision'],
        'latest_revision': str(work.WorkRevision.objects.filter(work__source_reviews__pk=result['id']).order_by('-number').values_list('pk', flat=True).first()),
        'files': snap['manifest'], 'destination': snap['destination'].get('label', 'Earlier repository review; renew to display destination'),
        'branch': snap['destination']['branch'], 'path': snap['source_path'],
        'content_kind': snap.get('content_kind', 'report'),
        'document_format': snap.get('document_format'),
        'evidence_captures': evidence_captures,
        'audience': snap['audience']['audience'], 'audience_grants': [str(pk) for pk in snap['audience']['grants']], 'evidence': {k: snap['evidence'][k] for k in ('build', 'layout', 'remote_base', 'activation')},
        'view_token': _token(request, result, 'summary') if result['status'] != 'stale' else None} | eligibility(request, result) | replacement_eligibility(request, result)


@_private
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
@_retry_local_contention
def create(request, org_slug, studio_slug, session_id, work_id):
    ctx = _context(request, session_id)
    body = _body(request, ('revision', 'audience', 'operation_id'))
    try:
        operation = preparation.admit(work_id, body['revision'], audience=body['audience'],
            identity=body['operation_id'], **ctx)
    except StudioRepo.DoesNotExist:
        raise work.WorkError('Configure a studio repository before reviewing publication.') from None
    except OperationalError:
        raise work.WorkError('Review admission is unavailable. No request was repeated.') from None
    response = _response(_operation(request, operation.pk, ctx))
    response.status_code = 202
    return response


def _operation(request, identifier, ctx):
    from django.urls import reverse
    result = preparation.read(identifier, **ctx)
    result['audience_grants'] = [str(pk) for pk in result['audience_grants']]
    result['status_url'] = reverse('assistant-source-review-operation', kwargs={
        'org_slug': request.studio.org.slug, 'studio_slug': request.studio.slug,
        'session_id': ctx['session'].pk, 'operation_id': result['operation_id']})
    return result


@_private
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def operation_status(request, org_slug, studio_slug, session_id, operation_id):
    return _response(_operation(request, operation_id, _context(request, session_id)), limit=4096)


@_private
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
@_retry_local_contention
def operation_cancel(request, org_slug, studio_slug, session_id, operation_id):
    _body(request, ())
    preparation.cancel(operation_id, **_context(request, session_id))
    return JsonResponse({'cancelled': True})



@_private
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def summary(request, org_slug, studio_slug, session_id, review_id):
    return _response(_summary(request, reviews.read_review(review_id, **_context(request, session_id))))


@_private
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def work_status(request, org_slug, studio_slug, session_id, work_id):
    """Bounded metadata for one authorized work item, including erased reviews."""
    if set(request.GET) - {'review', 'operation'} or any(len(request.GET.getlist(k)) > 1 for k in ('review', 'operation')):
        raise work.WorkError('Invalid review status request.')
    target = request.GET.get('review')
    if target is not None:
        if len(target) > 36:
            raise work.WorkError('Invalid review identity.')
        try:
            target = uuid.UUID(target)
        except (ValueError, TypeError):
            raise work.WorkError('Invalid review identity.') from None
    current, actor, session = work.context(**_context(request, session_id))
    ctx = dict(studio=current, actor=actor, session=session)
    source = work._work(work_id, current, actor, session)
    latest = work.WorkRevision.objects.filter(work=source).order_by('-number').only('pk', 'source_kind', 'provenance').first()
    if latest is None or latest.source_kind not in ('report', 'analysis_document'):
        raise work.WorkError('Report or analysis source is unavailable.')
    work.provenance_for((), inherited=latest.provenance, **ctx)
    rows = reviews.SourceReview.objects.filter(work=source)
    latest_review = rows.order_by('-created_at', '-pk').values_list('pk', flat=True).first()
    operations = preparation.Preparation.objects.filter(work=source)
    operation = request.GET.get('operation')
    if operation is not None:
        try:
            operation = uuid.UUID(operation)
        except (ValueError, TypeError):
            raise work.WorkError('Invalid review operation identity.') from None
        operations = operations.filter(pk=operation)
    pending_first = Case(When(state='pending', then=0), default=1, output_field=IntegerField())
    operation_ids = [str(value) for value in operations.order_by(pending_first, '-created_at', '-pk').values_list('pk', flat=True)[:32]]
    from .regeneration_models import RegenerationPreparation
    replacement_preparations = RegenerationPreparation.objects.filter(source_import__work=source)
    if operation is not None:
        replacement_preparations = replacement_preparations.filter(pk=operation)
    operation_ids += [str(value) for value in replacement_preparations.order_by(pending_first, '-created_at', '-pk').values_list('pk', flat=True)[:32]]
    from .publication_operation_models import PublicationOperation
    from .native_replacement_models import NativeSourceImport, NativeReplacementOperation
    native_import_id = NativeSourceImport.objects.filter(work=source).values_list('pk', flat=True).first()
    replacement_id = NativeReplacementOperation.objects.filter(review__work=source).order_by('-created_at', '-pk').values_list('pk', flat=True).first()
    publication_id = PublicationOperation.objects.filter(work=source).order_by('-created_at', '-pk').values_list('pk', flat=True).first()
    native_status = {'native_import_id': str(native_import_id),
        'replacement_operation_id': str(replacement_id) if replacement_id else None} if native_import_id else {}
    return _response(native_status | {'publication_operation_id': str(publication_id) if publication_id else None, 'operation_ids': operation_ids, 'work': str(source.pk), 'latest_revision': str(latest.pk),
        'latest_review': str(latest_review) if latest_review else None,
        'review_exists': rows.filter(pk=target).exists() if target is not None else None}, limit=4096)


@_private
@require_studio_role(roles.DEVELOPER)
@require_GET
@_session_only
def file_text(request, org_slug, studio_slug, session_id, review_id, index):
    ctx = _context(request, session_id)
    result = reviews.read_review(review_id, **ctx)
    snap = result['snapshot']
    files, manifest = snap['files'], snap['manifest']
    if 0 <= index < len(files):
        item = files[index]
    elif 0 <= index < len(manifest) and manifest[index].get('capture_id') and not manifest[index].get('binary'):
        entry = manifest[index]
        from . import document_captures
        rev = reviews._row(review_id, ctx).revision
        ev_map = document_captures.materialize_for_revision(rev, **ctx, load_content=True)
        matched = next(
            (v for v in ev_map.values()
             if str(v['capture'].pk) == entry['capture_id']
             and f"reports/{snap['slug']}/evidence/{v['stem']}.json" == entry['path']
             and v['sidecar_sha256'] == entry['sha256']),
            None,
        )
        if matched is None:
            raise work.WorkError('Selected file is unavailable.')
        item = {'path': entry['path'], 'content': matched['sidecar_json']}
    else:
        raise work.WorkError('Selected file is unavailable.')
    diff = ''.join(difflib.unified_diff([], item['content'].splitlines(keepends=True),
                   fromfile='/dev/null', tofile=item['path']))
    if result['snapshot'].get('schema') == 4:
        diff = ''  # Exact existing repository bytes; no additions or Git write.
    if len(diff.encode()) > reviews.MAX_DIFF_BYTES:
        raise work.WorkError('Selected diff exceeds its bound.')
    if len(item['content'].encode()) > work.MAX_FILE_BYTES:
        raise work.WorkError('Selected file exceeds its byte bound.')
    return _response({'path': item['path'], 'source': item['content'], 'diff': diff,
                         'view_ttl_seconds': VIEW_TTL,
                         'view_token': _token(request, result, index) if result['status'] != 'stale' else None},
                     limit=13 * work.MAX_FILE_BYTES + 512 * 1024)


@_private
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
@_retry_local_contention
def confirm(request, org_slug, studio_slug, session_id, review_id):
    ctx = _context(request, session_id)
    body = _body(request, ('action', 'view_token', 'files'))
    if body['action'] != 'confirm_repository_access' or type(body['files']) is not list:
        raise work.WorkError('Explicit repository access confirmation is required.')
    # The same serialization scope is held across token checks, current authority
    # and durable audit/consent. The snapshot itself is never changed.
    from django.db import transaction
    with transaction.atomic():
        reviews._lock_scope()
        # Serialize destination changes with confirmation. No external IO.
        try:
            list(StudioRepo.objects.select_for_update(nowait=True).filter(studio=ctx['studio']).values_list('pk', flat=True))
        except OperationalError:
            raise work.WorkError('Repository configuration is busy; confirmation was not saved.') from None
        result = reviews.read_review(review_id, **ctx)
        _verify(request, result, body['view_token'], 'summary')
        if len(body['files']) != len(result['snapshot']['files']):
            raise PermissionDenied('Review every selected file before confirming repository access.')
        for index, token in enumerate(body['files']):
            _verify(request, result, token, index)
        result = reviews.confirm_disclosure(review_id, displayed_digest=result['digest'], **ctx)
    return _response(_summary(request, result))


@_private
@require_studio_role(roles.DEVELOPER)
@require_POST
@_session_only
@_retry_local_contention
def cancel(request, org_slug, studio_slug, session_id, review_id):
    ctx = _context(request, session_id)
    _body(request, ())
    reviews.cancel_review(review_id, **ctx)
    return JsonResponse({'erased': True})
