"""Versioned save-and-activate orchestration over the single-attempt publisher."""
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from . import disclosure_approval as disclosure, publication_admission as admission
from . import publication_operations as operations, source_review as reviews, work
from .disclosure_models import PublicationDisclosureIntent as Approval
from .native_activation_models import NativeActivationOperation


def validate_approval(evidence, result, ctx):
    """Only this exact version grants both actions; legacy evidence is untouched."""
    if type(evidence) is not dict or set(evidence) != {'policy', 'binding', 'operation', 'browser'}:
        raise PermissionDenied(work.DENIED)
    if evidence['policy'] != disclosure.POLICY:
        raise PermissionDenied(work.DENIED)
    row = Approval.objects.filter(pk=admission._identity(evidence['operation']),
        review_id=result['id']).first()
    if (row is None or row.expires_at <= timezone.now() or row.policy != disclosure.POLICY
            or row.binding != evidence['binding'] or row.login_digest != work.digest(evidence['browser'])
            or disclosure.binding(result, ctx, evidence['browser']) != row.binding):
        raise PermissionDenied(work.DENIED)
    if result['snapshot']['audience']['audience'] == 'private':
        from apps.core.report_access import selected_report_access_ready
        if not selected_report_access_ready():
            raise work.WorkError('Private report access requires configured scoped report access.')
    disclosure._browser_current(evidence['browser'], ctx)
    operation = operations.owned(row.pk, ctx)
    if (operation.policy != disclosure.POLICY or operation.review_digest != result['digest']
            or str(operation.review_identity) != result['id'] or operation.state == 'cancelled'
            or operation.login_digest != work.digest({'session': evidence['browser']})):
        raise PermissionDenied(work.DENIED)


def publish(review, *, identity, token, acknowledged, policy, browser, **kwargs):
    ctx = reviews._context(kwargs)
    identity = admission._identity(identity)
    # Exact response-loss recovery does not renew expired approval or write again.
    old = operations.Operation.objects.filter(pk=identity).first()
    if old is not None:
        if old.policy != disclosure.POLICY:
            raise PermissionDenied(work.DENIED)
        if acknowledged is not True or policy != disclosure.POLICY:
            raise PermissionDenied(work.DENIED)
        operations.existing(identity, review, old.review_digest, {'session': browser}, ctx)
        disclosure._browser_current(browser, ctx)
        try:
            signed = signing.loads(token, salt=disclosure.SALT, max_age=disclosure.TOKEN_TTL)
            approved = Approval.objects.get(pk=identity)
            if signed != {'review': str(review), 'digest': old.review_digest,
                    'policy': policy, 'binding': approved.binding}:
                raise signing.BadSignature()
        except (signing.BadSignature, Approval.DoesNotExist, TypeError):
            raise PermissionDenied(work.DENIED) from None
        return old
    from .output_evidence import renderer_identity
    renderer = renderer_identity()
    summary = disclosure.summary(review, browser=browser, **ctx)
    evidence = {'policy': policy, 'binding': signing.loads(summary['approval_token'],
        salt=disclosure.SALT)['binding'], 'operation': str(identity), 'browser': browser}
    def approve():
        return disclosure._approve(review, identity=identity, token=token,
            acknowledged=acknowledged, policy=policy, browser=browser, renderer=renderer, **ctx)
    admission._admit(review, displayed_digest=summary['digest'], identity=identity,
        _browser={'session': browser}, _approval=evidence, _approve=approve, **ctx)
    return operations.owned(identity, ctx)


def register_saved(identifier):
    """Publisher outbox: called under its outcome transaction/private lock.

    Confirmed Git evidence and this continuation commit together. The existing
    queue index bounds restart discovery without scanning historical successes.
    """
    operations.Operation.objects.filter(pk=identifier, policy=disclosure.POLICY).exclude(
        state='cancelled').update(state='continuing', next_at=timezone.now())


def continue_activation(row, ctx):
    """Success is the durable outbox; retry local admission, never Git."""
    if row.policy != disclosure.POLICY or not Approval.objects.filter(pk=row.pk).exists():
        return  # Historical Git publication does not imply activation consent.
    if row.state == 'cancelled':
        return
    from apps.studios.models import StudioRepo
    from . import native_activation
    try:
        native_activation.admit(row.pk, browser=row.browser, **ctx)
    except reviews.ReviewBusy:
        raise
    except (PermissionDenied, work.WorkError, native_activation.Output.DoesNotExist, StudioRepo.DoesNotExist):
        # Retain exact saved evidence; no renewed deadline or promise of recovery.
        operations.Operation.objects.filter(pk=row.pk).exclude(state='cancelled').update(state='saved')


def read(identity, **kwargs):
    ctx = dict(zip(('studio', 'actor', 'session'), work.context(**kwargs)))
    row = operations.owned(identity, ctx)
    if row.policy != disclosure.POLICY:
        raise PermissionDenied(work.DENIED)
    from .publisher_models import PublicationAttempt
    attempt = PublicationAttempt.objects.filter(pk=row.pk).first()
    saved = bool(attempt and attempt.state == 'succeeded' and attempt.permitted_at
        and attempt.observed_at and attempt.observed_commit and attempt.observed_head)
    if saved and row.state not in ('continuing', 'succeeded', 'saved', 'cancelled'):
        # Re-read row after confirmed attempt so a poll racing with register_saved
        # cannot combine a pre-save row.state with a post-save attempt and op=None.
        row = operations.owned(identity, ctx)
    result = operations._read(row, attempt)
    op = NativeActivationOperation.objects.filter(output_id=row.pk).first()
    state = result['state']
    if saved:
        state = ('activating' if not result['cancel_requested'] and (
            row.state == 'continuing' or op and op.state == 'accepted') else 'saved')
    elif attempt and attempt.permitted_at:
        state = 'unconfirmed' if state not in ('publishing',) else state
    elif state not in ('queued', 'checking', 'publishing', 'refused', 'expired', 'cancelled'):
        state = 'refused'
    return {k: result[k] for k in ('operation_id', 'review_id', 'work', 'cancel_requested', 'reconciling')} | {
        'state': state, 'repository_saved': saved, 'live': False, 'availability': None}


def current(work_id, **kwargs):
    ctx = dict(zip(('studio', 'actor', 'session'), work.context(**kwargs)))
    work._work(work_id, ctx['studio'], ctx['actor'], ctx['session'])
    row = operations.Operation.objects.filter(work_id=work_id, work__studio=ctx['studio'],
        work__user=ctx['actor'], work__session=ctx['session'],
        policy=disclosure.POLICY).order_by('-created_at', '-pk').values_list('pk', flat=True).first()
    return read(row, **ctx) if row else None
