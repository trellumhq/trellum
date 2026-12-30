"""Atomic local admission. No transport, dispatch or activation.

An intent is not standing write authority. A future writer must resolve current
private approval again; neither permanent receipt nor quarantine can revive it.
"""
import json
import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.core.audit import audit_system
from apps.reports import quarantine
from apps.studios.models import StudioRepo

from . import output_evidence, work
from . import source_review as reviews
from .publication_models import PublicationIntent as Intent
from .publication_models import PublicationReceipt as Receipt

MAX_BYTES = 128 * 1024
MAX_PENDING = 8
MAX_ORG_PENDING = 64
LIFETIME = timedelta(minutes=5)


def _identity(value):
    if not isinstance(value, uuid.UUID) and (not isinstance(value, str) or len(value) > 36):
        raise work.WorkError('Provide an exact publication operation identity.')
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise work.WorkError('Provide an exact publication operation identity.') from None


def _intent(identifier, ctx):
    try:
        return Intent.objects.defer('content').get(pk=identifier, review__work__studio=ctx['studio'],
            review__work__user=ctx['actor'], review__work__session=ctx['session'])
    except Intent.DoesNotExist:
        raise PermissionDenied(work.DENIED) from None


def _eligible(review, digest, renderer, ctx, approval=None, *, validate=True):
    work.require_repository(ctx["studio"])
    result = reviews.read_review(review, renderer=renderer, **ctx)
    snap = result['snapshot']
    schema = snap.get('schema')
    is_report = (
        schema == 3
        and snap['evidence'].get('build') == 'native_preview_source_only'
        and snap['evidence'].get('layout') == 'preserved_report_directory_v1'
        and snap['evidence'].get('extra_inputs') == 0
    )
    is_analysis = (
        schema == 5
        and snap['evidence'].get('build') == 'analysis_document_v1'
        and snap['evidence'].get('layout') == 'analysis_document_directory_v1'
        and snap.get('native_output', {}).get('contract') == output_evidence.DOCUMENT_CONTRACT
    )
    if (result['digest'] != digest or (not result['confirmed'] if approval is None else False) or not result['remote_base_verified']
            or not result['native_output_validated'] or not (is_report or is_analysis)):
        raise work.WorkError('Publication requires current confirmed source-only native validation and repository evidence.')
    reviews._audience(snap['audience'])
    if approval is not None and snap['audience']['audience'] == 'private':
        from apps.core.report_access import selected_report_access_ready
        if not selected_report_access_ready():
            raise work.WorkError('Private report access requires configured scoped report access.')
    if approval is not None and validate:
        from .publication_flows import validate_approval
        validate_approval(approval, result, ctx)
    return result


def admit(review, *, displayed_digest, identity, _browser=None, **kwargs):
    return _admit(review, displayed_digest=displayed_digest, identity=identity,
        _browser=_browser, **kwargs)


def _admit(review, *, displayed_digest, identity, _browser=None, _approval=None,
           _approve=None, **kwargs):
    """Internal caller or trusted explicit browser Publish adapter only.

    Own the outer transaction: Git sync -> studio safety -> private mutation ->
    repository row. Filesystem inspection precedes the DB transaction. Session
    locks enclose its commit, including audit acknowledgement.
    """
    if connection.in_atomic_block:
        raise work.WorkError('Publication admission must own its outer commit.')
    identity = _identity(identity)
    renderer = output_evidence.renderer_identity()
    ctx = reviews._context(kwargs)
    initial = _eligible(review, displayed_digest, renderer, ctx, _approval, validate=_approve is None)
    snap = initial['snapshot']
    with quarantine.installation_lock(ctx['studio']):
        repo = StudioRepo.objects.get(studio=ctx['studio'])
        # An exact prior operation does no new filesystem admission work.
        if not Receipt.objects.filter(pk=identity).exists():
            quarantine._inspect_new_target(ctx['studio'], snap['slug'], repo)
        with transaction.atomic():
            reviews._lock_scope()
            repo = StudioRepo.objects.select_for_update(nowait=True).get(studio=ctx['studio'])
            if _browser is not None:
                from .publisher import _credential
                _credential(repo)
            approved = _approve() if _approve is not None else None
            current = _eligible(review, displayed_digest, renderer, ctx, _approval, validate=_approve is None)
            if current['snapshot'] != snap:
                raise work.WorkError('Publication inputs changed.')
            old = Receipt.objects.filter(pk=identity).first()
            if old:
                intent = _intent(identity, ctx)
                if (intent.review_id != _identity(review.pk if hasattr(review, 'pk') else review)
                        or old.review_digest != displayed_digest):
                    raise work.WorkError('Publication identity belongs to different inputs.')
                _current(intent, renderer, ctx)
                if _browser is not None:
                    from .publication_operations import existing
                    existing(identity, review, displayed_digest, _browser, ctx)
                return intent
            # A permanent receipt prohibits identity reuse after private erasure.
            if Receipt.objects.filter(studio_identity=ctx['studio'].pk, slug=snap['slug']).exists():
                raise work.WorkError('This destination already has a recorded publication operation.')
            if Intent.objects.filter(pk=identity).exists():
                raise PermissionDenied(work.DENIED)
            now = timezone.now()
            for rows, ceiling in (
                (Intent.objects.filter(review__work__session=ctx['session']), 32),
                (Intent.objects.filter(review__work__org_id=ctx['studio'].org_id), 1024),
                (Intent.objects.filter(review__work__session=ctx['session'], expires_at__gt=now), MAX_PENDING),
                (Intent.objects.filter(review__work__org_id=ctx['studio'].org_id, expires_at__gt=now), MAX_ORG_PENDING),
            ):
                stats = rows.aggregate(count=Count('pk'), size=Sum('byte_count'))
                if stats['count'] >= ceiling or (stats['size'] or 0) + MAX_BYTES > ceiling * MAX_BYTES:
                    raise work.WorkLimitReached('Private publication admission capacity is occupied.')
            dest = snap['destination']
            fence = quarantine._install_locked(studio=ctx['studio'], slug=snap['slug'],
                repository_identity=dest['identity'], configuration_generation=dest['generation'],
                source_path=snap['source_path'], attempt_identity=identity)
            content = {'schema': 1, 'operation': str(identity), 'review': current['id'],
                'review_digest': displayed_digest, 'revision': snap['revision'], 'source_hash': snap['source_hash'],
                'manifest': snap['manifest'], 'destination': dest, 'expected_parent': snap['expected_base'],
                'audience': snap['audience'], 'candidate': snap['evidence'], 'native_output': snap['native_output'],
                'quarantine': str(fence.pk), 'quarantine_generation': fence.generation}
            if _approval is not None:
                content['approval'] = _approval
            size = len(json.dumps(content, ensure_ascii=True).encode())
            if size > MAX_BYTES:
                raise work.WorkLimitReached('Private publication intent exceeds its byte bound.')
            deadline = min(now + LIFETIME, reviews._row(review, ctx).expires_at)
            if approved is not None:
                deadline = min(deadline, approved.expires_at)
            intent = Intent.objects.create(id=identity, review_id=current['id'], content=content,
                digest=work.digest(content), byte_count=size, expires_at=deadline)
            Receipt.objects.create(id=identity, studio_identity=ctx['studio'].pk, slug=snap['slug'],
                repository_identity=dest['identity'], configuration_generation=dest['generation'],
                intent_digest=intent.digest, review_digest=displayed_digest,
                manifest_digest=work.digest(snap['manifest']), expected_parent=snap['expected_base'],
                quarantine_identity=fence.pk, quarantine_generation=fence.generation)
            if audit_system('assistant.work_changed', org=ctx['studio'].org,
                    event='publication_admitted', operation_id=str(identity), digest=intent.digest) is None:
                raise work.WorkError('Publication admission acknowledgement failed.')
            if _browser is not None:
                from .publication_operations import enqueue
                enqueue(intent, current, ctx, _browser)
            if _approval is not None:
                _current(intent, renderer, ctx)
            return intent


def _current(intent, renderer, ctx):
    if intent.expires_at <= timezone.now():
        raise work.WorkError('Publication intent expired.')
    content = intent.content
    if 'approval' in content and content['approval'].get('operation') != str(intent.pk):
        raise work.WorkError('Publication approval identity changed.')
    if (intent.byte_count > MAX_BYTES or len(json.dumps(content, ensure_ascii=True).encode()) != intent.byte_count
            or work.digest(content) != intent.digest):
        raise work.WorkError('Publication intent integrity check failed.')
    result = _eligible(intent.review_id, content['review_digest'], renderer, ctx, content.get('approval'))
    receipt = Receipt.objects.get(pk=intent.pk)
    from apps.reports.models import SourceQuarantine
    dest = content['destination']
    if (receipt.intent_digest != intent.digest or receipt.review_digest != result['digest']
            or receipt.expected_parent != content['expected_parent']
            or receipt.manifest_digest != work.digest(content['manifest'])
            or receipt.repository_identity != dest['identity']
            or receipt.configuration_generation != dest['generation']
            or str(receipt.quarantine_identity) != content['quarantine']
            or receipt.quarantine_generation != content['quarantine_generation']
            or not SourceQuarantine.objects.filter(pk=receipt.quarantine_identity,
                generation=receipt.quarantine_generation, attempt_identity=intent.pk,
                studio_identity=ctx['studio'].pk, slug=receipt.slug,
                repository_identity=dest['identity'], configuration_generation=dest['generation'],
                source_path=result['snapshot']['source_path']).exists()):
        raise work.WorkError('Publication safety binding changed.')
    return result


def status(identity, **kwargs):
    ctx = reviews._context(kwargs)
    intent = _intent(_identity(identity), ctx)
    try:
        _current(intent, output_evidence.renderer_identity(), ctx)
        state = 'admitted'
    except work.WorkError:
        state = 'expired' if intent.expires_at <= timezone.now() else 'unavailable'
    return {'operation_id': str(intent.pk), 'state': state, 'expires_at': intent.expires_at.isoformat(),
            'publishable': False}


@transaction.atomic
def cancel(identity, **kwargs):
    # Erasure is available after source/action revocation; receipt/fence remain.
    reviews._lock_scope()
    studio, actor, session = work.context(**kwargs)
    intent = _intent(_identity(identity), {'studio': studio, 'actor': actor, 'session': session})
    if audit_system('assistant.work_changed', org=studio.org, event='publication_cancelled',
                    operation_id=str(intent.pk)) is None:
        raise work.WorkError('Publication cancellation acknowledgement failed.')
    from .native_activation_models import PrivatePublicationOutput
    PrivatePublicationOutput.objects.filter(pk=intent.pk).delete()
    intent.delete()


@transaction.atomic
def purge_expired(*, limit=100):
    reviews._lock_scope()
    ids = list(Intent.objects.filter(expires_at__lte=timezone.now()).order_by('expires_at').values_list(
        'pk', flat=True)[:max(1, min(int(limit), 100))])
    Intent.objects.filter(pk__in=ids).delete()
    return len(ids)
