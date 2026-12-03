"""Versioned disclosure approval consumed by trusted combined admission.

The browser approves the exact report and repository disclosure. Opening code
is optional. These records do not satisfy legacy exact-file review consent.
"""
from datetime import timedelta
from types import SimpleNamespace

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.core.audit import audit_system
from apps.studios.models import StudioRepo
from . import source_review as reviews, work
from .disclosure_models import PublicationDisclosureIntent as Intent
from .publication_admission import _identity

POLICY = 'report-repository-disclosure-save-and-activate-v1'
SALT = 'assistant.publication-disclosure-approval.v1'
TOKEN_TTL = 15 * 60
LIFETIME = timedelta(minutes=5)
NOTICE = ('Publishing saves the report files to the studio’s repository and makes the '
          'report available to your chosen portal audience. Everyone with repository access '
          'can read the saved files and any included data, regardless of portal access. '
          'Your chat stays private.')


def _browser_current(browser, ctx):
    if type(browser) is not str or not browser or len(browser) > 64:
        raise PermissionDenied(work.DENIED)
    from .publication_operations import browser_current
    browser_current(SimpleNamespace(browser={'session': browser},
        login_digest=work.digest({'session': browser})), ctx)


def binding(result, ctx, browser):
    if type(browser) is not str or not browser or len(browser) > 64:
        raise PermissionDenied(work.DENIED)
    row = reviews._row(result['id'], ctx)
    return work.digest({'policy': POLICY, 'notice': NOTICE,
        'review_binding': reviews.disclosure_binding(row, result['snapshot'], ctx),
        'browser': work.digest(browser), 'actions': ['save_to_git', 'activate_in_portal']})


def summary(identifier, *, browser, _allow_stale=False, **kwargs):
    ctx = reviews._context(kwargs)
    _browser_current(browser, ctx)
    result = reviews.read_review(identifier, **ctx)
    if result['status'] == 'stale' and not _allow_stale:
        raise work.WorkError('The approved report changed; renew its review.')
    snap = result['snapshot']
    value = {'review': result['id'], 'digest': result['digest'], 'policy': POLICY,
             'binding': binding(result, ctx, browser)}
    return {'review_id': result['id'], 'digest': result['digest'], 'policy': POLICY,
        'notice': NOTICE, 'destination': snap['destination'].get('label'),
        'branch': snap['destination']['branch'], 'path': snap['source_path'],
        'content_kind': snap.get('content_kind', 'report'),
        'document_format': snap.get('document_format'),
        'evidence_captures': snap.get('evidence_captures', []),
        'audience': snap['audience'], 'expires_at': result['expires_at'],
        'approval_token': signing.dumps(value, salt=SALT, compress=True),
        'dispatch_available': False}


def approve(identifier, *, identity, token, acknowledged, policy, browser, **kwargs):
    from .output_evidence import renderer_identity
    return _approve(identifier, identity=identity, token=token, acknowledged=acknowledged,
        policy=policy, browser=browser, renderer=renderer_identity(), **kwargs)


def _approve(identifier, *, identity, token, acknowledged, policy, browser, renderer, **kwargs):
    if acknowledged is not True or policy != POLICY:
        raise work.WorkError('Explicit approval of the current disclosure policy is required.')
    identity = _identity(identity)
    ctx = reviews._context(kwargs)
    # Trusted combined admission passes the renderer inspected before locks.
    reviews.read_review(identifier, renderer=renderer, **ctx)
    with transaction.atomic():
        reviews._lock_scope()
        list(StudioRepo.objects.select_for_update(nowait=True).filter(studio=ctx['studio']))
        _browser_current(browser, ctx)
        result = reviews.read_review(identifier, renderer=renderer, **ctx)
        if result['status'] == 'stale':
            raise work.WorkError('The approved report changed; renew its review.')
        exact = binding(result, ctx, browser)
        try:
            if type(token) is not str or len(token) > 2048:
                raise signing.BadSignature()
            expected = {'review': result['id'], 'digest': result['digest'], 'policy': POLICY, 'binding': exact}
            if signing.loads(token, salt=SALT, max_age=TOKEN_TTL) != expected:
                raise signing.BadSignature()
        except signing.BadSignature:
            raise PermissionDenied(work.DENIED) from None
        old = Intent.objects.filter(pk=identity).first()
        if old:
            if (str(old.review_id) != result['id'] or old.binding != exact
                    or old.policy != POLICY or old.login_digest != work.digest(browser)):
                raise PermissionDenied(work.DENIED)
            if old.expires_at <= timezone.now():
                raise work.WorkError('Publication disclosure intent expired.')
            return old
        for rows, maximum in ((Intent.objects.filter(review__work__session=ctx['session']), 32),
                              (Intent.objects.filter(review__work__org_id=ctx['studio'].org_id), 1024)):
            if rows.count() >= maximum:
                raise work.WorkLimitReached('Publication disclosure intent capacity is occupied.')
        row = Intent(id=identity, review_id=result['id'], policy=POLICY, binding=exact,
            login_digest=work.digest(browser), expires_at=min(timezone.now() + LIFETIME,
                reviews._row(identifier, ctx).expires_at))
        from . import storage
        storage.reserve(ctx['session'], key='disclosure-approval:' + str(identity),
            binding=[POLICY, str(identity), exact], recovery=8192,
            call_id='disclosure-approval:' + str(identity))
        row.save(force_insert=True)
        storage.record_receipt(row, ctx['session'].pk, storage.model_payload(row))
        if audit_system('assistant.work_changed', org=ctx['studio'].org,
                event='publication_disclosure_intent_approved', operation_id=str(row.pk),
                policy=POLICY, binding=exact, user_id=ctx['actor'].pk) is None:
            raise work.WorkError('Disclosure approval acknowledgement failed.')
        storage.release(ctx['session'])
        return row


def current(identifier, *, browser, **kwargs):
    """Read current approval; this read grants no Git or activation permit."""
    ctx = reviews._context(kwargs)
    try:
        row = Intent.objects.get(pk=_identity(identifier), review__work__session=ctx['session'],
            review__work__studio=ctx['studio'], review__work__user=ctx['actor'])
    except Intent.DoesNotExist:
        raise PermissionDenied(work.DENIED) from None
    if row.expires_at <= timezone.now():
        raise work.WorkError('Publication disclosure intent expired.')
    _browser_current(browser, ctx)
    result = reviews.read_review(row.review_id, **ctx)
    if (result['status'] == 'stale' or row.policy != POLICY or row.binding != binding(result, ctx, browser)
            or row.login_digest != work.digest(browser)):
        raise PermissionDenied(work.DENIED)
    return row


@transaction.atomic
def cancel(identifier, **kwargs):
    # Removing authority prevents later use; erasure never implies Git rollback.
    reviews._lock_scope()
    studio, actor, session = work.context(**kwargs)
    rows = Intent.objects.filter(pk=_identity(identifier), review__work__studio=studio,
        review__work__user=actor, review__work__session=session)
    if not rows.exists():
        raise PermissionDenied(work.DENIED)
    if audit_system('assistant.work_changed', org=studio.org,
            event='publication_disclosure_intent_cancelled', operation_id=str(identifier)) is None:
        raise work.WorkError('Disclosure cancellation acknowledgement failed.')
    rows.delete()
