"""Explicit browser queue, local recovery and bounded publisher orchestration."""
import importlib
import uuid
from types import SimpleNamespace
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import OperationalError, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from apps.core.audit import audit_system
from apps.reports import quarantine
from apps.studios.models import StudioRepo

from .models import AssistantSession

from . import publication_admission as admission, publisher, source_review as reviews, work
from .publication_operation_models import PublicationOperation as Operation
from .publisher_models import PublicationAttempt as Attempt

ACTIVE = ('queued', 'checking', 'publishing', 'unconfirmed', 'continuing')
BATCH = 2
LEASE = timedelta(minutes=3)
MAX_CHECKS = 8


def owned(identifier, ctx):
    try:
        return Operation.objects.defer('browser').select_related('work').get(pk=admission._identity(identifier),
            work__studio=ctx['studio'], work__user=ctx['actor'], work__session=ctx['session'])
    except Operation.DoesNotExist:
        raise PermissionDenied(work.DENIED) from None


def existing(identity, review, digest, browser, ctx):
    row = owned(identity, ctx)
    if (row.review_identity != admission._identity(getattr(review, 'pk', review))
            or row.review_digest != digest or row.login_digest != work.digest(browser)):
        raise PermissionDenied(work.DENIED)
    return row


def enqueue(intent, result, ctx, browser):
    # Called only within admission's outer transaction and session safety locks.
    from django.db.models import Count
    for rows, maximum in ((Operation.objects.filter(work__session=ctx['session']), 32),
                          (Operation.objects.filter(work__org_id=ctx['studio'].org_id), 1024)):
        if rows.aggregate(n=Count('pk'))['n'] >= maximum:
            raise work.WorkLimitReached('Private publication operation capacity is occupied.')
    AssistantSession.objects.filter(pk=ctx["session"].pk).update(updated_at=timezone.now())
    Operation.objects.create(id=intent.pk, work_id=reviews._row(intent.review_id, ctx).work_id,
        review_id=intent.review_id, review_identity=intent.review_id, review_digest=result['digest'], policy=intent.content.get('approval', {}).get('policy'),
        login_digest=work.digest(browser), browser=browser, expires_at=intent.expires_at, next_at=timezone.now())


def browser_current(row, ctx):
    store = importlib.import_module(settings.SESSION_ENGINE).SessionStore
    key = row.browser.get('session')
    if type(key) is not str or work.digest({'session': key}) != row.login_digest:
        raise PermissionDenied(work.DENIED)
    data = store(session_key=key).load()
    if (str(data.get('_auth_user_id')) != str(ctx['actor'].pk)
            or data.get('_auth_user_backend') not in settings.AUTHENTICATION_BACKENDS
            or not constant_time_compare(data.get('_auth_user_hash', ''), ctx['actor'].get_session_auth_hash())):
        raise PermissionDenied(work.DENIED)
    from apps.accounts import mfa, session_policy
    from apps.core.impersonation import SESSION_OPERATOR_ID
    login_at, seen = data.get('sp_login_at'), data.get('sp_last_seen')
    if (data.get(SESSION_OPERATOR_ID) or type(login_at) is not int or type(seen) is not int
            or session_policy.SessionSecurityMiddleware._expiry_reason(
                session_policy._load_policy(), ctx['actor'], data, login_at, seen, session_policy._now())
            or mfa.enrollment_required(SimpleNamespace(session=data), ctx['actor'])):
        raise PermissionDenied(work.DENIED)


def current_for_engine(identifier, ctx):
    row = Operation.objects.filter(pk=identifier).first()
    if row is not None:
        owned(identifier, ctx)
        if row.state not in ACTIVE or row.review_id is None:
            raise PermissionDenied(work.DENIED)
        browser_current(row, ctx)


def _read(row, attempt):
    state = row.state
    if attempt:
        state = attempt.state
        if state in ('checking', 'dispatching') and attempt.lease_until <= timezone.now():
            state = 'unconfirmed' if attempt.permitted_at else 'refused'
        if not attempt.permitted_at and row.expires_at <= timezone.now() and state == 'prepared':
            state = 'expired'
        state = {'prepared': 'checking', 'dispatching': 'publishing'}.get(state, state)
        if row.state == 'cancelled' and not attempt.permitted_at:
            state = 'cancelled'
    elif state in ('queued', 'checking') and (row.expires_at <= timezone.now() or row.review_id is None):
        state = 'expired'
    return {'operation_id': str(row.pk), 'work': str(row.work_id), 'review_id': str(row.review_identity),
        'state': state, 'repository_commit': attempt.observed_commit if attempt else None,
        'live': False, 'cancel_requested': row.state == 'cancelled',
        'reconciling': state == 'unconfirmed' and row.checks < MAX_CHECKS and row.state in ACTIVE}


def read(identifier, **kwargs):
    # Ownership/fresh access, not expired disclosure, authorizes this local read.
    studio, actor, session = work.context(**kwargs)
    row = owned(identifier, dict(studio=studio, actor=actor, session=session))
    attempt = Attempt.objects.filter(pk=row.pk).first()
    return _read(row, attempt)


@transaction.atomic
def cancel(identifier, **kwargs):
    reviews._lock_scope()
    studio, actor, session = work.context(**kwargs)
    ctx = dict(studio=studio, actor=actor, session=session)
    row = owned(identifier, ctx)
    # Cancellation does not need source policy, action policy or active consent.
    if admission.Intent.objects.filter(pk=row.pk).exists():
        admission.cancel(row.pk, **ctx)
    from .native_activation_models import PrivatePublicationOutput
    PrivatePublicationOutput.objects.filter(pk=row.pk).delete()
    Operation.objects.filter(pk=row.pk).update(state='cancelled', worker=None, lease_until=None)
    if audit_system('assistant.work_changed', org=studio.org, event='publication_stop_requested', operation_id=str(row.pk)) is None:
        raise work.WorkError('Publication stop acknowledgement failed.')


@transaction.atomic
def _claim(identifier):
    reviews._lock_scope()
    now = timezone.now()
    row = Operation.objects.select_for_update().filter(pk=identifier, state__in=(*ACTIVE, 'succeeded'),
        next_at__lte=now).first()
    if row is None or row.lease_until and row.lease_until > now:
        return None
    worker = uuid.uuid4()
    Operation.objects.filter(pk=row.pk).update(worker=worker, lease_until=now + LEASE,
        state='checking' if row.state == 'queued' else row.state, next_at=now + LEASE)
    return worker


@transaction.atomic
def _finish(identifier, worker, state, *, checks=None):
    reviews._lock_scope()
    values = dict(state=state, worker=None, lease_until=None)
    if checks is not None:
        values['checks'] = checks
    values['next_at'] = timezone.now() + (timedelta() if state == 'continuing'
        else timedelta(seconds=min(300, 5 * 2 ** min(checks or 0, 6))))
    Operation.objects.filter(pk=identifier, worker=worker).exclude(state='cancelled').update(**values)


def process_next(*, pools=None, shutdown=None):
    scoped = Operation.objects.all()
    if pools:
        scoped = scoped.filter(work__studio__pool__in=pools)
    publisher.recover(limit=BATCH, identities=scoped.values_list('pk', flat=True))
    now = timezone.now()
    rows = scoped.filter(state__in=ACTIVE, next_at__lte=now)
    ids = list(rows.order_by('next_at', 'created_at', 'pk').values_list('pk', flat=True)[:BATCH])
    worked = False
    for identifier in ids:
        if shutdown is not None and shutdown.is_set():
            break
        worker = None
        try:
            worker = _claim(identifier)
            if worker is None:
                continue
            row = Operation.objects.select_related('work__studio__org', 'work__user').get(pk=identifier)
            from .models import AssistantSession
            session = AssistantSession.objects.defer('state').get(pk=row.work.session_id)
            ctx = dict(studio=row.work.studio, actor=row.work.user, session=session)
            attempt = Attempt.objects.filter(pk=identifier).first()
            if attempt and attempt.state == 'succeeded':
                from .publication_flows import continue_activation
                continue_activation(row, ctx)
                _finish(identifier, worker, 'saved' if Operation.objects.get(pk=identifier).state == 'saved' else 'succeeded')
                continue
            if attempt and attempt.permitted_at:
                # Fresh action and destination policy, never reconstruct approval.
                ctx = reviews._context(ctx)
                browser_current(row, ctx)
                if row.checks < MAX_CHECKS:
                    publisher.reconcile(identifier, **ctx)
                state = Attempt.objects.get(pk=identifier).state
                if state == 'succeeded' and Operation.objects.get(pk=identifier).state == 'continuing':
                    state = 'continuing'
                checks = row.checks + 1
                _finish(identifier, worker, state if state in ('succeeded', 'continuing') or checks < MAX_CHECKS else 'unconfirmed_done', checks=checks)
                continue
            if row.expires_at <= now or row.review_id is None:
                _finish(identifier, worker, 'expired')
                continue
            ctx = reviews._context(ctx)
            browser_current(row, ctx)
            publisher.prepare(identifier, **ctx)
            if shutdown is None or not shutdown.is_set():
                publisher.run_once(identifier, shutdown=shutdown, **ctx)
            attempt = Attempt.objects.filter(pk=identifier).first()
            if attempt and attempt.state == 'succeeded':
                from .publication_flows import continue_activation
                continue_activation(row, ctx)
            state = ('saved' if Operation.objects.get(pk=identifier).state == 'saved'
                else attempt.state if attempt else 'queued')
            _finish(identifier, worker, {'prepared': 'queued', 'dispatching': 'publishing'}.get(state, state))
            worked = True
        except (reviews.ReviewBusy, work.WorkLimitReached, quarantine.QuarantineBusy, OperationalError):
            if worker:
                attempt = Attempt.objects.filter(pk=identifier).first()
                retry_state = ('continuing' if attempt and attempt.state == 'succeeded'
                               else 'unconfirmed' if attempt and attempt.permitted_at
                               else 'queued')
                _finish(identifier, worker, retry_state)
        except Operation.DoesNotExist:
            pass  # Private erasure is final; independent slots are untouched.
        except (PermissionDenied, work.WorkError, publisher.Refused, admission.Intent.DoesNotExist, StudioRepo.DoesNotExist):
            if worker:
                attempt = Attempt.objects.filter(pk=identifier).first()
                if attempt and attempt.state == 'succeeded':
                    saved = Operation.objects.filter(pk=identifier).values_list('policy', flat=True).first()
                    from . import disclosure_approval as disclosure
                    terminal = 'saved' if saved == disclosure.POLICY else 'succeeded'
                else:
                    terminal = 'unconfirmed_done' if attempt and attempt.permitted_at else 'refused'
                _finish(identifier, worker, terminal)
    return worked


def _publication_tick(*, pools, shutdown):
    worked = process_next(pools=pools, shutdown=shutdown)
    from . import native_activation
    native_activation.process_next(pools=pools)
    native_activation.purge_expired(limit=2)
    return worked


def start_for_worker(*, is_runner, pools):
    if not is_runner:
        return None
    from .review_preparation import ReviewThread
    thread = ReviewThread(pools, name='private-publication', tick=_publication_tick)
    thread.start()
    return thread
