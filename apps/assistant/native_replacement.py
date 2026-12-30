"""Local-only replacement of a native delivery slot after fresh exact consent.

No Git write or PublicationAttempt, runner, renderer or network IO occurs here.
Preparation validates installed-package output through existing review services.
"""
import uuid
from datetime import timedelta
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection, models, transaction
from django.db.models import Sum, TextField, Value
from django.utils import timezone
from apps.core.audit import audit_system
from apps.reports import quarantine
from apps.reports.models import Report
from apps.reports.native_models import NativeReportArtifact as Artifact, NativeReportArtifactHistory as History, NativeReplacementReceipt as Receipt
from . import native_source, output_evidence, source_review as reviews, work
from .native_replacement_models import NativeReplacementOperation as Operation


def _owned(identifier, ctx):
    try:
        return Operation.objects.select_related('review').get(pk=identifier,
            review__work__user=ctx['actor'], review__work__studio=ctx['studio'], review__work__session=ctx['session'])
    except (Operation.DoesNotExist, ValueError, TypeError):
        raise PermissionDenied(work.DENIED) from None


def _audit(row, ctx):
    if audit_system('assistant.work_changed', org=ctx['studio'].org,
                    event='native_replacement_' + row.state, operation_id=str(row.pk),
                    user_id=ctx['actor'].pk, conversation_id=ctx['session'].pk,
                    review_id=str(row.review_id)) is None:
        raise work.WorkError('Native replacement acknowledgement failed.')


def _checked(identifier, ctx, renderer):
    work.require_repository(ctx['studio'])
    result = reviews.read_review(identifier, renderer=renderer, **ctx)
    snap = result['snapshot']
    if (snap.get('schema') != 4 or result['status'] == 'stale' or not result['confirmed']
            or snap['evidence'].get('build') != 'native_preview_source_only'
            or snap['evidence'].get('extra_inputs') != 0
            or snap['evidence'].get('layout') != 'preserved_report_directory_v1'):
        raise work.WorkError('Fresh unchanged repository source, validated output and exact-file confirmation are required.')
    return result


def admit(review, *, displayed_digest, operation_id, browser, **kwargs):
    """Browser-authorized explicit replacement approval, separate from Git.

    The caller must be session-only/CSRF protected and supply the existing
    server-issued exact-summary/file tokens to confirm_disclosure first.
    """
    if connection.in_atomic_block:
        raise work.WorkError('Native replacement admission must own its commit.')
    ctx = reviews._context(kwargs)
    identifier = uuid.UUID(str(operation_id))
    renderer = output_evidence.renderer_identity()
    from .publication_operations import browser_current
    with quarantine.safety_lock(ctx['studio'].pk), transaction.atomic():
        native_source.lock_scope()
        from .models import AssistantSession
        AssistantSession.objects.select_for_update(nowait=True).get(pk=ctx['session'].pk)
        old = Operation.objects.filter(pk=identifier).first()
        if old:
            old = _owned(identifier, ctx)
            if (str(old.review_id) != str(getattr(review, 'pk', review)) or old.review_digest != displayed_digest
                    or old.login_digest != work.digest(browser)):
                raise PermissionDenied(work.DENIED)
            browser_current(old, ctx)
            return old
        if Receipt.objects.filter(operation_identity=identifier).exists():
            raise PermissionDenied(work.DENIED)
        result = _checked(review, ctx, renderer)
        if result['digest'] != displayed_digest:
            raise work.WorkError('The displayed replacement review changed.')
        for rows, cap in ((Operation.objects.filter(review__work__session=ctx['session']), 32),
                          (Operation.objects.filter(review__work__org_id=ctx['studio'].org_id), 1024)):
            if rows.count() >= cap:
                raise work.WorkLimitReached('Native replacement capacity is occupied.')
        size = result['snapshot']['native_output']['byte_count']
        Operation.objects.filter(studio_identity=ctx['studio'].pk, state='accepted',
                                 expires_at__lte=timezone.now()).update(state='expired')
        total = Artifact.objects.filter(report__studio=ctx['studio']).aggregate(n=Sum('byte_count'))['n'] or 0
        reserved = Operation.objects.filter(studio_identity=ctx['studio'].pk, state='accepted',
                                            expires_at__gt=timezone.now()).aggregate(n=Sum('reserved_bytes'))['n'] or 0
        if total + reserved + size > getattr(settings, 'TRELLUM_NATIVE_STUDIO_BYTES', 256 * 1024 * 1024):
            raise work.WorkLimitReached('Studio report storage is full.')
        row = Operation.objects.create(id=identifier, studio_identity=ctx['studio'].pk, reserved_bytes=size, review_id=result['id'], browser=browser,
            login_digest=work.digest(browser), review_digest=result['digest'],
            expires_at=min(reviews._row(review, ctx).expires_at, timezone.now() + timedelta(minutes=1)))
        browser_current(row, ctx)
        _audit(row, ctx)
        return row


def finalize(identifier, **kwargs):
    """One DB-only attempt. Terminal status is the lost-response authority.

    Order: studio safety -> shared work -> conversation -> authority policy
    -> report -> repository -> artifact -> operation. The safety lock is also held by native expiry.
    """
    if connection.in_atomic_block:
        raise work.WorkError('Native replacement finalization must own its commit.')
    ctx = reviews._context(kwargs)
    row = _owned(identifier, ctx)
    if row.state != 'accepted':
        return read(identifier, **kwargs)
    renderer = output_evidence.renderer_identity()
    # Bounded payload validation/encryption outside mutation locks. Recheck
    # immutable identities, availability, policy and consent before slot update.
    result = _checked(row.review_id, ctx, renderer)
    snap, bound = result['snapshot'], result['snapshot']['native_output']
    from .preview_models import PreparedPreview
    try:
        output = PreparedPreview.objects.get(pk=bound['output'])
    except PreparedPreview.DoesNotExist:
        raise work.WorkError('Validated native output was erased; replacement needs input.') from None
    envelope = output.content
    from .native_activation import _size
    if _size(envelope) != bound['byte_count'] or work.digest(envelope) != bound['content_digest']:
        raise work.WorkError('Validated native output changed.')
    encrypted = Artifact._meta.get_field('content').get_prep_value(envelope)
    with quarantine.safety_lock(ctx['studio'].pk), transaction.atomic():
        native_source.lock_scope()
        from .models import AssistantSession
        AssistantSession.objects.select_for_update(nowait=True).get(pk=ctx['session'].pk)
        row = _owned(identifier, ctx)
        if row.state != 'accepted':
            return read(identifier, **kwargs)
        from .publication_operations import browser_current
        browser_current(row, ctx)
        if row.expires_at <= timezone.now() or row.review_digest != result['digest']:
            raise work.WorkError('Replacement approval expired or changed.')
        current = _checked(row.review_id, ctx, renderer)
        if current['digest'] != result['digest']:
            raise work.WorkError('Replacement review changed.')
        expected = snap['replacement']['request']
        report, artifact, _, actual = native_source.target(expected['report'], ctx, locked=True)
        artifact = Artifact.objects.select_for_update(nowait=True).defer('content').get(report=report)
        row = Operation.objects.select_for_update(nowait=True).get(pk=row.pk)
        if row.state != 'accepted':
            return read(identifier, **kwargs)
        if actual != expected:
            raise work.WorkError('Native generation or access changed; replacement conflicts.')
        # Both old and new bytes exist at admission. No speculative release or
        # native-count increment; current prepared payload remains quota charged.
        total = Artifact.objects.filter(report__studio=ctx['studio']).aggregate(n=Sum('byte_count'))['n'] or 0
        reserved = Operation.objects.filter(studio_identity=ctx['studio'].pk, state='accepted',
                                            expires_at__gt=timezone.now()).aggregate(n=Sum('reserved_bytes'))['n'] or 0
        if total + reserved > getattr(settings, 'TRELLUM_NATIVE_STUDIO_BYTES', 256 * 1024 * 1024):
            raise work.WorkLimitReached('Studio report storage is full.')
        from .analysis_models import AnalysisCandidate
        try:
            candidate = AnalysisCandidate.objects.get(pk=bound['candidate'], data_expired_at__isnull=True)
        except AnalysisCandidate.DoesNotExist:
            raise work.WorkError('Candidate output is unavailable.') from None
        generated_at = candidate.created_at
        if generated_at > timezone.now():
            raise work.WorkError('Native generation clock is invalid.')
        old = dict(report_identity=report.pk, receipt_identity=artifact.receipt_identity,
            content_digest=artifact.content_digest, renderer=artifact.renderer, commit=artifact.commit,
            tree=artifact.tree, review_digest=artifact.review_digest,
            generated_at=artifact.generated_at, activated_at=artifact.activated_at,
            expired_at=report.data_expired_at,
            original_byte_count=artifact.original_byte_count if artifact.original_byte_count is not None else artifact.byte_count or None)
        History.objects.create(**old)
        receipt_id, activated_at = uuid.uuid4(), timezone.now()
        proof = snap['replacement']['proof']
        Receipt.objects.create(report_identity=report.pk, receipt_identity=receipt_id,
            operation_identity=row.pk, previous_receipt_identity=artifact.receipt_identity,
            previous_content_digest=artifact.content_digest, studio_identity=ctx['studio'].pk,
            quarantine_identity=expected['quarantine'], quarantine_generation=expected['quarantine_generation'],
            repository_identity=expected['destination']['identity'], configuration_generation=expected['destination']['generation'],
            content_digest=bound['content_digest'], renderer=bound['renderer'], commit=proof['commit'], tree=proof['tree'],
            review_digest=row.review_digest, source_hash=snap['source_hash'], manifest_digest=work.digest(proof['manifest']),
            access_digest=expected['access'], generated_at=generated_at, activated_at=activated_at,
            original_byte_count=bound['byte_count'])
        # Narrow internal transition. Ordinary artifact save/update stays frozen.
        rows = Artifact.objects.filter(report_id=report.pk, receipt_identity=artifact.receipt_identity,
                                       content_digest=artifact.content_digest)
        if models.QuerySet.update(rows, receipt_identity=receipt_id, content=Value(encrypted, output_field=TextField()),
                content_digest=bound['content_digest'], byte_count=bound['byte_count'], original_byte_count=bound['byte_count'],
                renderer=bound['renderer'], commit=proof['commit'], tree=proof['tree'], review_digest=row.review_digest,
                activated_at=activated_at, generated_at=generated_at) != 1:
            raise work.WorkError('Native report generation changed.')
        Report.objects.filter(pk=report.pk).update(last_built_at=generated_at, data_expired_at=None)
        row.state = 'replaced'
        row.save(update_fields=['state'])
        _audit(row, ctx)
    return read(identifier, **kwargs)


def read(identifier, **kwargs):
    studio, actor, session = work.context(**kwargs)
    ctx = dict(studio=studio, actor=actor, session=session)
    row = _owned(identifier, ctx)
    receipt = Receipt.objects.filter(operation_identity=row.pk).first()
    # Local reconciliation is read-only and does not re-admit, query or render.
    state = 'replaced' if receipt else ('needs_input' if row.state == 'replaced' else row.state)
    if state == 'accepted' and row.expires_at <= timezone.now():
        state = 'expired'
    elif state == 'accepted':
        try:
            current_ctx = reviews._context(ctx)
            snap = row.review.content
            if work.digest(snap) != row.review_digest:
                raise work.WorkError('Replacement review changed.')
            native_source.resolve(snap['replacement']['import'], **current_ctx)
            consent = reviews.SourceDisclosureConfirmation.objects.filter(review_id=row.review_id).first()
            if consent is None or consent.binding != reviews.disclosure_binding(row.review, snap, current_ctx):
                state = 'needs_input'
        except PermissionDenied:
            state = 'revoked_access'
        except (work.WorkError, KeyError, TypeError):
            state = 'needs_input'
    return {'operation_id': str(row.pk), 'state': state,
            'receipt': str(receipt.receipt_identity) if receipt else None,
            'report': receipt.report_identity if receipt else None, 'git_write': False}


@transaction.atomic
def cancel(identifier, **kwargs):
    native_source.lock_scope()
    studio, actor, session = work.context(**kwargs)
    ctx = dict(studio=studio, actor=actor, session=session)
    row = _owned(identifier, ctx)
    row = Operation.objects.select_for_update(nowait=True).get(pk=row.pk)
    if row.state == 'accepted':
        row.state = 'cancelled'
        row.save(update_fields=['state'])
        _audit(row, ctx)
    return read(identifier, **kwargs)


@transaction.atomic
def purge_expired(*, limit=100):
    native_source.lock_scope()
    now = timezone.now()
    ids = list(Operation.objects.filter(state='accepted', expires_at__lte=now)
               .order_by('expires_at', 'created_at', 'pk')
               .values_list('pk', flat=True)[:max(1, min(int(limit), 100))])
    if not ids:
        return 0
    return Operation.objects.filter(pk__in=ids, state='accepted', expires_at__lte=now).update(state='expired')
