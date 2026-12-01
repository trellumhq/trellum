"""Explicit local promotion of a previously validated, exactly published report.

No Git, provider, execution or rendering IO. Git intent expiry is independent
of the original immutable review deadline. No historical-success backfill.
"""
import json
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.db.models import Q, Sum, TextField, Value
from django.utils import timezone

from apps.core.audit import audit_system
from apps.reports import quarantine
from apps.reports.models import Report, SourceQuarantine
from apps.reports.native_models import NativeReportArtifact
from apps.studios.models import StudioRepo
from .models import AssistantSession
from . import output_evidence, source_review as reviews, work
from .native_activation_models import NativeActivationOperation as Operation, PrivatePublicationOutput as Output
from .publication_models import PublicationReceipt as Receipt
from .publisher_models import PublicationAttempt as Attempt

MAX_BYTES = 17 * 1024 * 1024


def _size(value):
    return len(json.dumps(value, ensure_ascii=True).encode())


def staging_envelope(result):
    from .document_models import PreparedDocumentPreview, RevisionCapture
    from .preview_models import PreparedPreview
    from apps.reports.native_metadata import project
    snap = result['snapshot']
    manifest_text = next(f['content'] for f in snap['files'] if f['path'] == snap['source_path'] + '/report.yaml')
    bound = snap['native_output']
    if snap.get('schema') == 5:
        from trellum.preview.analysis_document import validate_analysis_manifest
        try:
            config = validate_analysis_manifest(manifest_text, expected_slug=snap['slug'])
        except ValueError as exc:
            raise work.WorkError(str(exc)) from None
        project(config)
        output = PreparedDocumentPreview.objects.defer('content').get(pk=bound['output'])
        if (output.data_expired_at is not None
                or RevisionCapture.objects.filter(revision_id=output.revision_id, capture__data_expired_at__isnull=False).exists()):
            from .payload_tombstones import GeneratedDataExpired
            raise GeneratedDataExpired()
    else:
        from .analysis_controller import _validate_report_manifest
        project(_validate_report_manifest(manifest_text))
        output = PreparedPreview.objects.defer('content').select_related('candidate').defer('candidate__content', 'candidate__build_request_witness').get(pk=bound['output'])
        if output.data_expired_at is not None or output.candidate.data_expired_at is not None:
            from .payload_tombstones import GeneratedDataExpired
            raise GeneratedDataExpired()
    envelope = output.content
    if _size(envelope) != bound['byte_count'] or work.digest(envelope) != bound['content_digest']:
        raise work.WorkError('Validated report output changed.')
    return bound, envelope


def _seal_stage(intent, result, plan, prepared):
    """Bounded serialization/encryption before publisher mutation locks."""
    bound, envelope = prepared
    content = {'intent': intent.content, 'intent_digest': intent.digest,
        'plan': plan, 'review_digest': result['digest'], 'native_output': bound, 'envelope': envelope}
    size = _size(content)
    if size > MAX_BYTES:
        raise work.WorkLimitReached('Report staging exceeds its byte bound.')
    return {'bound': bound, 'review_digest': result['digest'], 'intent_digest': intent.digest,
        'size': size, 'digest': work.digest(content), 'plan_digest': work.digest(plan),
        'encrypted': Output._meta.get_field('content').get_prep_value(content)}


def stage_for_publication(intent, result, attempt, plan, ctx, prepared):
    """Trusted publisher preparation only; called before any write permit."""
    if (prepared['bound'] != result['snapshot']['native_output']
            or prepared['review_digest'] != result['digest'] or prepared['intent_digest'] != intent.digest
            or prepared['plan_digest'] != attempt.request_digest):
        raise work.WorkError('Validated report output changed.')
    # The publisher owns safety/work locks here. Recheck exact generation after
    # the envelope was sealed outside locks, before admitting another copy.
    bound = result['snapshot']['native_output']
    if result['snapshot'].get('schema') == 5:
        output_evidence.resolve_document(
            bound['revision'],
            bound['binding'],
            bound['renderer'],
            ctx,
            identifier=bound['output'],
            check_content=False,
        )
        work._quota(ctx['session'], ctx['studio'].org_id, prepared['size'])
        Output.objects.create(receipt_identity=attempt.receipt_identity, review_id=intent.review_id,
            audience=result['snapshot']['audience']['audience'],
            candidate_id=None, document_output_id=bound['output'],
            content=Value(prepared['encrypted'], output_field=TextField()), digest=prepared['digest'],
            byte_count=prepared['size'], retained_byte_count=prepared['size'], expires_at=reviews._row(intent.review_id, ctx).expires_at)
    else:
        output_evidence.resolve(bound['candidate'],
            result['snapshot']['revision'], bound['binding'],
            bound['renderer'], ctx,
            identifier=bound['output'], check_content=False)
        work._quota(ctx['session'], ctx['studio'].org_id, prepared['size'])
        Output.objects.create(receipt_identity=attempt.receipt_identity, review_id=intent.review_id,
            audience=result['snapshot']['audience']['audience'],
            candidate_id=prepared['bound']['candidate'],
            content=Value(prepared['encrypted'], output_field=TextField()), digest=prepared['digest'],
            byte_count=prepared['size'], retained_byte_count=prepared['size'], expires_at=reviews._row(intent.review_id, ctx).expires_at)


def staged_for_permit(identifier):
    """Inspect encrypted staged bytes outside the Git permit transaction."""
    row = Output.objects.get(pk=identifier)
    if row.data_expired_at is not None:
        from .payload_tombstones import GeneratedDataExpired
        raise GeneratedDataExpired()
    if not 0 < row.byte_count <= MAX_BYTES:
        raise work.WorkError('Staged report output exceeds its byte bound.')
    content = row.content
    bound = content['native_output']
    if (row.byte_count > MAX_BYTES or _size(content) != row.byte_count or work.digest(content) != row.digest
            or _size(content['envelope']) != bound['byte_count']
            or work.digest(content['envelope']) != bound['content_digest']):
        raise work.WorkError('Staged report output integrity check failed.')
    return {'digest': row.digest, 'intent': content['intent_digest'],
        'plan': work.digest(content['plan']), 'bound': bound}


def owned(identity, ctx):
    try:
        return Output.objects.select_related('review__revision').defer(
            'content', 'review__content', 'review__revision__content').get(receipt_identity=identity,
            review__work__studio=ctx['studio'], review__work__user=ctx['actor'],
            review__work__session=ctx['session'])
    except Output.DoesNotExist:
        raise PermissionDenied(work.DENIED) from None


def validate(row, ctx, renderer, *, prepared=None):
    """Fresh activation authority; deliberately no fresh absent-path predicate.

    Historical remote absence was consumed by this exact successful commit.
    Every current source, output, disclosure and authority binding is checked
    independently; publication validators retain their original semantics.
    """
    from .candidate_access import read_candidate
    from .build_evidence import candidate_evidence
    from .review_models import SourceDisclosureConfirmation
    from .remote_verification import stable_repository
    ctx = reviews._context(ctx)
    review = reviews._row(row.review_id, ctx)
    if row.expires_at != review.expires_at or row.expires_at <= timezone.now():
        raise work.WorkError('The original report review expired.')
    if row.data_expired_at is not None:
        from .payload_tombstones import GeneratedDataExpired
        raise GeneratedDataExpired()
    if not 0 < row.byte_count <= MAX_BYTES:
        raise work.WorkError('Staged report output exceeds its byte bound.')
    if prepared is not None and (row.digest, row.byte_count) != prepared[:2]:
        raise work.WorkError('Report promotion evidence changed.')
    payload = work.read_revision(review.work_id, review.revision_id, **ctx)
    content, snap = (prepared[2] if prepared is not None else row.content), review.content
    if (row.byte_count > MAX_BYTES or prepared is None and (_size(content) != row.byte_count or work.digest(content) != row.digest)
            or work.digest(snap) != review.digest or content['review_digest'] != review.digest):
        raise work.WorkError('Report promotion evidence changed.')
    if (snap.get('schema') not in (3, 5) or snap['author_authority'] != reviews.author_authority(ctx)
            or payload['source_hash'] != snap['source_hash'] or payload['files'] != snap['files']
            or work.WorkRevision.objects.filter(work_id=review.work_id, number__gt=row.review.revision.number).exists()):
        raise work.WorkError('Report source or author authority changed.')
    reviews._audience(snap['audience'])
    from . import publication_access
    publication_access.validate(snap['audience'], snap.get('audience_grant_bindings', []), ctx)
    if row.audience != snap['audience']['audience']:
        raise work.WorkError('The reviewed report audience changed.')
    approval = content['intent'].get('approval')
    if approval is None:
        consent = SourceDisclosureConfirmation.objects.filter(review=review).first()
        if consent is None or consent.binding != reviews.disclosure_binding(review, snap, ctx):
            raise work.WorkError('The exact report disclosure is no longer confirmed.')
    else:
        if approval.get('operation') != str(row.pk):
            raise work.WorkError('Publication approval identity changed.')
        from .publication_flows import validate_approval
        validate_approval(approval, {'id': str(review.pk), 'digest': review.digest,
            'snapshot': snap}, ctx)
    repo = (StudioRepo.objects.select_for_update(nowait=True) if connection.in_atomic_block else StudioRepo.objects).get(studio=ctx['studio'])
    if stable_repository(repo) != snap['destination']:
        raise work.WorkError('Report repository configuration changed.')
    bound = snap['native_output']
    if snap.get('schema') == 5:
        from . import document_captures, document_source
        ev_map = document_captures.materialize_for_revision(row.review.revision, **ctx, load_content=False)
        cap_pairs = [(stem, item['capture']) for stem, item in sorted(ev_map.items())]
        expected_caps = [
            (str(item['capture'].pk), stem, item['png_sha256'], item['sidecar_sha256'])
            for stem, item in sorted(ev_map.items())
        ]
        saved_caps = [
            (c['capture_id'], c['stem'], c['png_sha256'], c['sidecar_sha256'])
            for c in snap.get('evidence_captures', [])
        ]
        doc_binding = document_source.document_binding(payload['files'], captures=cap_pairs)
        if (snap['evidence'].get('build') != 'analysis_document_v1'
                or snap['evidence'].get('layout') != 'analysis_document_directory_v1'
                or expected_caps != saved_caps
                or doc_binding != snap['evidence'].get('binding')
                or content['native_output'] != bound
                or output_evidence.resolve_document(row.review.revision, bound['binding'], renderer, ctx,
                    identifier=bound['output'], check_content=prepared is None) != bound
                or (prepared is None and (_size(content['envelope']) != bound['byte_count']
                    or work.digest(content['envelope']) != bound['content_digest']))):
            raise work.WorkError('Validated analysis output is unavailable.')
    else:
        candidate, revision, _, binding, _ = read_candidate(snap['evidence']['candidate'], **ctx,
            max_bytes=16 * 1024 * 1024, kind='report')
        evidence = candidate_evidence(candidate, revision, ctx)
        if (not evidence or evidence.get('build') != 'native_preview_source_only'
                or evidence.get('extra_inputs') != 0 or evidence.get('layout') != 'preserved_report_directory_v1'
                or any(snap['evidence'].get(k) != v for k, v in evidence.items())
                or str(revision.pk) != snap['revision'] or binding != snap['evidence']['binding']):
            raise work.WorkError('Exact source-only report build is unavailable.')
        if (content['native_output'] != bound or output_evidence.resolve(candidate, revision, binding,
                renderer, ctx, identifier=bound['output'], check_content=prepared is None) != bound
                or prepared is None and (_size(content['envelope']) != bound['byte_count']
                    or work.digest(content['envelope']) != bound['content_digest'])):
            raise work.WorkError('Validated report output is unavailable.')
    intent, plan = content['intent'], content['plan']
    receipt = Receipt.objects.get(pk=row.pk)
    attempt = Attempt.objects.get(pk=row.pk)
    expected_intent = {'schema': 1, 'operation': str(row.pk), 'review': str(review.pk),
        'review_digest': review.digest, 'revision': snap['revision'], 'source_hash': snap['source_hash'],
        'manifest': snap['manifest'], 'destination': snap['destination'], 'expected_parent': snap['expected_base'],
        'audience': snap['audience'], 'candidate': snap['evidence'], 'native_output': bound,
        'quarantine': str(receipt.quarantine_identity), 'quarantine_generation': receipt.quarantine_generation}
    if approval is not None:
        expected_intent['approval'] = approval
    if (intent != expected_intent or work.digest(intent) != content['intent_digest']
            or receipt.intent_digest != content['intent_digest'] or receipt.review_digest != review.digest
            or receipt.manifest_digest != work.digest(snap['manifest']) or receipt.slug != snap['slug']
            or receipt.studio_identity != ctx['studio'].pk
            or receipt.repository_identity != snap['destination']['identity']
            or receipt.configuration_generation != snap['destination']['generation']
            or receipt.expected_parent != snap['expected_base']):
        raise work.WorkError('Publication receipt binding changed.')
    if (attempt.state != 'succeeded' or not attempt.permitted_at or not attempt.observed_at
            or not attempt.observed_commit or not attempt.observed_head
            or attempt.receipt_identity != receipt.pk or attempt.actor_identity != ctx['actor'].pk
            or attempt.studio_identity != receipt.studio_identity
            or attempt.intent_digest != receipt.intent_digest or work.digest(plan) != attempt.request_digest
            or any(getattr(attempt, k) != getattr(receipt, k) for k in ('repository_identity',
                'configuration_generation', 'expected_parent', 'quarantine_identity', 'quarantine_generation'))
            or any(plan[k] != getattr(attempt, k) for k in ('repository_node', 'repository_number',
                'ref_node', 'qualified_ref', 'expected_parent', 'expected_tree'))
            or plan['marker'] != str(attempt.marker)
            or attempt.qualified_ref != 'refs/heads/' + repo.branch
            or not SourceQuarantine.objects.filter(pk=receipt.quarantine_identity,
                generation=receipt.quarantine_generation, attempt_identity=attempt.pk,
                studio_identity=receipt.studio_identity, slug=receipt.slug,
                repository_identity=receipt.repository_identity, configuration_generation=receipt.configuration_generation,
                source_path=snap['source_path']).exists()):
        raise work.WorkError('Exact successful repository publication is unavailable.')
    return content, snap, attempt


def _audit(row, ctx):
    AssistantSession.objects.filter(pk=ctx["session"].pk).update(updated_at=timezone.now())
    if audit_system('assistant.work_changed', org=ctx['studio'].org,
            event='report_availability_' + row.state, operation_id=str(row.pk), user_id=ctx['actor'].pk,
            receipt_id=str(row.output_id), report_id=row.report_identity) is None:
        raise work.WorkError('Report availability acknowledgement failed.')


def admit(identity, *, browser, **kwargs):
    if connection.in_atomic_block:
        raise work.WorkError('Report availability admission must own its commit.')
    ctx = reviews._context(kwargs)
    renderer = output_evidence.renderer_identity()
    row = owned(identity, ctx)
    checked, _, _ = validate(row, ctx, renderer)
    prepared = (row.digest, row.byte_count, checked)
    with quarantine.safety_lock(ctx['studio'].pk), transaction.atomic():
        reviews._lock_scope()
        row = owned(identity, ctx)
        validate(row, ctx, renderer, prepared=prepared)
        old = Operation.objects.filter(output=row).first()
        if old:
            if old.login_digest != work.digest(browser):
                raise PermissionDenied(work.DENIED)
            return old
        deadline = row.expires_at
        approval = checked['intent'].get('approval')
        if approval is not None:
            from .disclosure_models import PublicationDisclosureIntent
            deadline = min(deadline, PublicationDisclosureIntent.objects.get(pk=row.pk).expires_at)
        op = Operation.objects.create(output=row, browser=browser, login_digest=work.digest(browser),
            evidence_digest=row.digest, expires_at=min(deadline, timezone.now() + timedelta(minutes=1)))
        from .publication_operations import browser_current
        browser_current(op, ctx)
        _audit(op, ctx)
        return op


def finalize(identifier):
    from .models import AssistantSession
    from .publication_operations import browser_current
    op = Operation.objects.select_related('output__review__work__studio__org', 'output__review__work__user').defer(
        'browser', 'output__content', 'output__review__content').get(pk=identifier)
    if op.state != 'accepted':
        return
    item = op.output.review.work
    ctx = dict(studio=item.studio, actor=item.user, session=AssistantSession.objects.defer('state').get(pk=item.session_id))
    renderer = output_evidence.renderer_identity()
    checked, _, _ = validate(op.output, ctx, renderer)
    prepared = (op.output.digest, op.output.byte_count, checked)
    encrypted = NativeReportArtifact._meta.get_field('content').get_prep_value(checked['envelope'])
    with quarantine.safety_lock(item.studio_id), transaction.atomic():
        reviews._lock_scope()
        content, snap, attempt = validate(owned(op.output_id, ctx), ctx, renderer, prepared=prepared)
        op = Operation.objects.select_for_update().get(pk=identifier)
        if op.state != 'accepted':
            return
        browser_current(op, reviews._context(ctx))
        if op.expires_at <= timezone.now() or op.evidence_digest != op.output.digest:
            raise work.WorkError('Report availability approval expired.')
        from apps.orgs import quotas
        cap = quotas.limit(item.studio.org, 'max_reports')
        if cap and Report.objects.filter(studio__org=item.studio.org).filter(
                Q(present_in_scan=True) | Q(archived_in_scan=True)).count() >= cap:
            raise work.WorkLimitReached('Organization report storage is full.')
        artifacts = NativeReportArtifact.objects.filter(report__studio=item.studio)
        total = artifacts.aggregate(n=Sum('byte_count'))['n'] or 0
        from .native_replacement_models import NativeReplacementOperation
        reserved = NativeReplacementOperation.objects.filter(studio_identity=item.studio_id, state='accepted').aggregate(n=Sum('reserved_bytes'))['n'] or 0
        if (artifacts.count() >= getattr(settings, 'TRELLUM_NATIVE_STUDIO_COUNT', 1024)
                or total + reserved + content['native_output']['byte_count'] > getattr(settings, 'TRELLUM_NATIVE_STUDIO_BYTES', 256 * 1024 * 1024)):
            raise work.WorkLimitReached('Studio report storage is full.')
        from apps.reports.scan import _priority
        from apps.reports.native_metadata import project
        manifest_text = next(f['content'] for f in snap['files'] if f['path'] == snap['source_path'] + '/report.yaml')
        if snap.get('schema') == 5:
            from trellum.preview.analysis_document import validate_analysis_manifest
            raw_cfg = validate_analysis_manifest(manifest_text, expected_slug=snap['slug'])
            config, availability = project(raw_cfg)
            from .document_models import PreparedDocumentPreview
            generated_at = PreparedDocumentPreview.objects.only('created_at').get(pk=content['native_output']['output']).created_at
            report_kind = Report.KIND_ANALYSIS
        else:
            from .analysis_controller import _validate_report_manifest
            config = _validate_report_manifest(manifest_text)
            config, availability = project(config)
            from .analysis_models import AnalysisCandidate
            generated_at = AnalysisCandidate.objects.only('created_at').get(pk=content['native_output']['candidate']).created_at
            report_kind = Report.KIND_REPORT
        from . import publication_access
        selected = publication_access.validate(snap['audience'], snap.get('audience_grant_bindings', []), ctx, lock=True)
        report = Report.objects.create(studio=item.studio, kind=report_kind, slug=snap['slug'], audience=snap['audience']['audience'],
            name=config.get('name', snap['slug']), description=config.get('description', ''),
            category=config.get('category', 'Uncategorized'), tags=config.get('tags') or [], priority=_priority(config),
            config=config, schedule_cron='', present_in_scan=not bool(config.get('hidden')),
            archived_in_scan=bool(config.get('hidden')), last_built_at=generated_at, **availability)
        publication_access.assign(report, selected)
        bound = content['native_output']
        NativeReportArtifact.objects.create(report=report, receipt_identity=op.output_id,
            renderer=bound['renderer'], content=Value(encrypted, output_field=TextField()), content_digest=bound['content_digest'],
            byte_count=bound['byte_count'], original_byte_count=bound['byte_count'], generated_at=generated_at, commit=attempt.observed_commit, tree=attempt.expected_tree,
            review_digest=content['review_digest'])
        op.state, op.report_identity = 'activated', report.pk
        op.save(update_fields=['state', 'report_identity'])
        _audit(op, ctx)


def read(identity, **kwargs):
    studio, actor, session = work.context(**kwargs)
    row = owned(identity, dict(studio=studio, actor=actor, session=session))
    op = Operation.objects.defer('browser').filter(output=row).first()
    return row, op


@transaction.atomic
def cancel(identity, **kwargs):
    reviews._lock_scope()
    studio, actor, session = work.context(**kwargs)
    row, op = read(identity, studio=studio, actor=actor, session=session)
    if op and op.state == 'activated':
        return False
    if op:
        Operation.objects.filter(pk=op.pk, state='accepted').update(state='cancelled')
    if audit_system('assistant.work_changed', org=studio.org,
            event='report_availability_cancelled', user_id=actor.pk,
            receipt_id=str(row.pk), operation_id=str(op.pk) if op else None) is None:
        raise work.WorkError('Report availability cancellation acknowledgement failed.')
    # Erase the envelope, never revoke a completed studio promotion.
    row.delete()
    return True


def process_next(*, pools=None):
    rows = Operation.objects.filter(state='accepted')
    if pools:
        rows = rows.filter(output__review__work__studio__pool__in=pools)
    for identifier in list(rows.order_by('created_at').values_list('pk', flat=True)[:2]):
        try:
            finalize(identifier)
        except (reviews.ReviewBusy, quarantine.QuarantineBusy):
            continue
        except (PermissionDenied, ValueError, IntegrityError, Output.DoesNotExist, StudioRepo.DoesNotExist):
            Operation.objects.filter(pk=identifier, state='accepted').update(state='refused')
        except Operation.DoesNotExist:
            pass


@transaction.atomic
def purge_expired(*, limit=100):
    reviews._lock_scope()
    ids = list(Output.objects.filter(expires_at__lte=timezone.now()).order_by('expires_at').values_list('pk', flat=True)[:max(1, min(limit, 100))])
    Output.objects.filter(pk__in=ids).only('pk').delete()
    return len(ids)
