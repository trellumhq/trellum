"""Bounded private generated-payload expiry under explicit effective policy.

Legacy settings alone never activate private expiry.
No execution/publication reservation is ever released by this module.
"""
from dataclasses import dataclass
from datetime import timedelta
import json
from time import monotonic

from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.models import OpsState
from apps.orgs.models import Organization
from apps.reports import quarantine
from . import retention, work
from .analysis_models import AnalysisCandidate
from .models import AssistantSession
from .native_activation_models import PrivatePublicationOutput
from .preview_models import PreparedPreview
from .review_models import SourceReview
from .source_models import SourceQuery
from .storage import StorageError
from .work_models import WorkRevision

MAX_IDENTITIES = 100
MAX_FAMILY_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class Policy:
    """An explicitly activated revision, never inferred from legacy built days."""
    revision: str
    days: int
    effective_at: object

    def identity(self):
        if (not isinstance(self.revision, str) or not self.revision or len(self.revision) > 128
                or type(self.days) is not int or not 0 < self.days <= 36500
                or not timezone.is_aware(self.effective_at)):
            raise ValueError('Invalid generated-data activation policy.')
        return work.digest([self.revision, self.days, self.effective_at.isoformat()])


def _effective_policy(organization):
    from django.conf import settings
    from apps.orgs.generated_retention import active_revision
    if not settings.CLEANUP_ENABLED:
        return None
    value = active_revision(organization)
    if not value or not value['days']:
        return None
    return Policy(str(value['revision']), value['days'],
                  timezone.datetime.fromisoformat(value['effective_at']))


def result_size(result):
    return len(json.dumps(result, sort_keys=True, ensure_ascii=True,
                          allow_nan=False, separators=(',', ':')).encode())


class Deferred(Exception):
    def __init__(self, reason):
        self.reason = reason


def _preserve(session, *, work_id=None, dry_run=False):
    """Bounded legacy recipe capture before any erasure; failure rolls back all."""
    from .query_recipes import capture
    revisions = WorkRevision.objects.filter(work__session=session)
    if work_id is not None:
        revisions = revisions.filter(work_id=work_id)
    rows = list(revisions.defer('content').select_related('work').order_by('pk')[:101])
    if len(rows) > MAX_IDENTITIES:
        raise Deferred('deferred_oversized')
    from .authoring_access import merge
    grouped = {}
    for revision in rows:
        _, pins = grouped.get(revision.work_id, (revision.work, []))
        grouped[revision.work_id] = (revision.work, merge(pins, revision.provenance,
                                                       limit=work.MAX_PROVENANCE))
    # Older controllers could carry actual mounted query pins on a candidate
    # beyond its source revision. Preserve those receipts/recipes too, without
    # decrypting candidates or scanning an unbounded session graph.
    candidates = list(AnalysisCandidate.objects.filter(run__work_id__in=grouped,
        run__session=session).order_by('pk').values('run__work_id', 'provenance')[:101])
    if len(candidates) > MAX_IDENTITIES:
        raise Deferred('deferred_oversized')
    for candidate in candidates:
        source, pins = grouped[candidate['run__work_id']]
        grouped[source.pk] = (source, merge(pins, candidate['provenance'], limit=work.MAX_PROVENANCE))
    added_bytes = added_records = 0
    for source, pins in grouped.values():
        size, count = capture(source, pins,
            studio=session.studio, actor=session.user, session=session, dry_run=dry_run)
        added_bytes += size
        added_records += count
    if dry_run and added_records:
        work._quota(session, session.org_id, added_bytes, added_records=added_records)


def _family(candidate, session, now, *, dry_run):
    from .run_models import AgentRun
    # A candidate's created_at is its fenced successful admission clock. Never
    # substitute preparation, Keep, staging, reading or activation timestamps.
    if candidate.run.state != AgentRun.SUCCEEDED or candidate.run.finished_at is None:
        raise Deferred('deferred_unknown_age')
    from .analysis_models import AnalysisExecutionReceipt
    from .analysis_receipts import decode
    from apps.runner.analysis_backend import AnalysisError
    try:
        record = AnalysisExecutionReceipt.objects.get(pk=candidate.run_id)
        receipt = decode(record.receipt)
        if (receipt.phase.value != 'terminated' or receipt.exit_code != 0
                or receipt.identity.execution_id != candidate.run_id
                or receipt.identity.attempt_id != record.lease_token
                or receipt.stop_requested_at is None or 'destroy' not in receipt.mutations):
            raise Deferred('deferred_evidence')
        needs_witness = receipt.execution_contract and not AnalysisCandidate.objects.filter(
            pk=candidate.pk, build_request_witness__isnull=False).exists()
    except (AnalysisExecutionReceipt.DoesNotExist, AnalysisError, KeyError, TypeError, ValueError):
        raise Deferred('deferred_evidence') from None
    # Legacy stages have no metadata binding. Do not decrypt review/source
    # graphs to guess a family; a later bounded reconciliation must bind them.
    if PrivatePublicationOutput.objects.filter(review__work_id=candidate.run.work_id,
            candidate__isnull=True, data_expired_at__isnull=True).exists():
        raise Deferred('deferred_unknown_family')
    if SourceReview.objects.filter(work_id=candidate.run.work_id, expires_at__gt=now).exists():
        raise Deferred('deferred_active')
    outputs = list(PreparedPreview.objects.select_for_update().defer('content').filter(
        candidate=candidate).order_by('pk')[:101])
    stages = list(PrivatePublicationOutput.objects.select_for_update().filter(
        candidate=candidate).order_by('pk')[:101])
    if len(outputs) + len(stages) + 1 > MAX_IDENTITIES:
        raise Deferred('deferred_oversized')
    rows = [candidate, *outputs, *stages]
    size = sum(r.byte_count if r.retained_byte_count is None else r.retained_byte_count for r in rows)
    if size > MAX_FAMILY_BYTES:
        raise Deferred('deferred_oversized')
    _preserve(session, work_id=candidate.run.work_id, dry_run=dry_run)
    if needs_witness:
        # Reconcile one bounded legacy candidate, not its encrypted copy graph.
        # Existing verification proves the exact executed input/source witness
        # before the only original envelope is cleared. Failed verification
        # rolls recipe capture and every family mutation back together.
        from django.db.models.expressions import RawSQL
        from .candidate_access import read_candidate
        from .preview_process import MAX_INPUT
        stored = AnalysisCandidate.objects.filter(pk=candidate.pk).annotate(
            n=RawSQL('octet_length(content)', [])).values_list('n', flat=True).get()
        if stored is None or stored > MAX_FAMILY_BYTES * 2:
            raise Deferred('deferred_oversized')
        verified, *_ = read_candidate(candidate.pk, studio=session.studio, actor=session.user,
            session=session, max_bytes=MAX_INPUT, kind='report')
        witness = verified.content['build_request']
        if not dry_run:
            AnalysisCandidate.objects.all()._retain_build_witness(identity=candidate.pk,
                request_sha256=candidate.request_sha256, witness=witness)
    if not dry_run:
        for row in rows:
            type(row).objects.all()._erase_generated_payload(identity=row.pk, expired_at=now)
    return dict(payload_families=1, payload_rows=sum(r.data_expired_at is None for r in rows),
                logical_retained_bytes_removed=size, preserved_witnesses=int(bool(needs_witness)))


def _query(row, session, now, *, dry_run):
    from .source_queries import _current_grant, MAX_RESULT_BYTES, MAX_SQL_BYTES
    from .query_recipes import snapshot_bytes
    from django.db.models.expressions import RawSQL
    size_on_disk = SourceQuery.objects.filter(pk=row.pk).annotate(
        size=RawSQL('octet_length(result::text) + octet_length(sql)', [])).values_list('size', flat=True).get()
    if size_on_disk > MAX_RESULT_BYTES * 2 + MAX_SQL_BYTES:
        raise Deferred('deferred_oversized')
    _current_grant(row)
    if not row.result:
        raise Deferred('deferred_unknown_payload')
    snapshot_bytes(row.result)  # bounded shape/bytes; no {} as successful result
    digest, size = work.digest(row.result), result_size(row.result)
    if (row.result_digest not in (None, digest) or row.result_byte_count not in (None, size)):
        raise Deferred('deferred_evidence')
    # Measured legacy receipts can need a few additional metadata bytes. There
    # are no held storage allowances after our protection checks, so a positive
    # delta must defer rather than consume someone else's closure capacity.
    from .storage import FRAME_BYTES, serialized
    from .storage_models import ChatStorageRecord
    before = dict(result=row.result, result_expired_at=None,
                  result_digest=row.result_digest, result_byte_count=row.result_byte_count)
    after = dict(result={}, result_expired_at=str(now), result_digest=digest, result_byte_count=size)
    receipt_nodes = max(65536, FRAME_BYTES // 2)
    if (len(serialized(after, nodes=receipt_nodes)) > len(serialized(before, nodes=receipt_nodes))
            and ChatStorageRecord.objects.filter(kind='sourcequery', identity=str(row.pk)).exists()):
        raise Deferred('deferred_storage')
    _preserve(session, dry_run=dry_run)
    if not dry_run:
        SourceQuery.objects.all()._erase_generated_result(identity=row.pk, expired_at=now,
                                                     digest=digest, byte_count=size)
    return dict(query_results=1, logical_retained_bytes_removed=size)


def _capture_family(capture, session, now, *, dry_run):
    from .document_models import PreparedDocumentPreview, RevisionCapture, WorkspaceCapture
    if capture.state != 'ready' or capture.finished_at is None:
        raise Deferred('deferred_unknown_age')
    rev_ids = list(RevisionCapture.objects.filter(capture_id=capture.pk).values_list('revision_id', flat=True)[:101])
    if len(rev_ids) > MAX_IDENTITIES:
        raise Deferred('deferred_oversized')
    work_ids = list(WorkRevision.objects.filter(pk__in=rev_ids).values_list('work_id', flat=True).distinct()[:101])
    if SourceReview.objects.filter(work_id__in=work_ids, expires_at__gt=now).exists():
        raise Deferred('deferred_active')
    outputs = list(PreparedDocumentPreview.objects.select_for_update().defer('content').filter(
        revision_id__in=rev_ids).order_by('pk')[:101])
    stages = list(PrivatePublicationOutput.objects.select_for_update().filter(
        document_output_id__in=[o.pk for o in outputs]).order_by('pk')[:101])
    if len(outputs) + len(stages) + 1 > MAX_IDENTITIES:
        raise Deferred('deferred_oversized')
    size = (capture.byte_count if capture.retained_byte_count is None else capture.retained_byte_count) + sum(
        r.byte_count if r.retained_byte_count is None else r.retained_byte_count for r in [*outputs, *stages]
    )
    if size > MAX_FAMILY_BYTES:
        raise Deferred('deferred_oversized')
    _preserve(session, dry_run=dry_run)
    if not dry_run:
        removed_rows = 0
        if capture.data_expired_at is None:
            removed_rows += WorkspaceCapture.objects.all()._erase_generated_payload(identity=capture.pk, expired_at=now)
        for row in [*outputs, *stages]:
            if row.data_expired_at is None:
                removed_rows += type(row).objects.all()._erase_generated_payload(identity=row.pk, expired_at=now)
    else:
        removed_rows = sum(r.data_expired_at is None for r in [capture, *outputs, *stages])
    return dict(payload_families=1, payload_rows=removed_rows, logical_retained_bytes_removed=size)


def _doc_preview_family(output, session, now, *, dry_run):
    from .document_models import PreparedDocumentPreview
    if SourceReview.objects.filter(work_id=output.revision.work_id, expires_at__gt=now).exists():
        raise Deferred('deferred_active')
    stages = list(PrivatePublicationOutput.objects.select_for_update().filter(
        document_output_id=output.pk).order_by('pk')[:101])
    if len(stages) + 1 > MAX_IDENTITIES:
        raise Deferred('deferred_oversized')
    rows = [output, *stages]
    size = sum(r.byte_count if r.retained_byte_count is None else r.retained_byte_count for r in rows)
    if size > MAX_FAMILY_BYTES:
        raise Deferred('deferred_oversized')
    _preserve(session, work_id=output.revision.work_id, dry_run=dry_run)
    if not dry_run:
        for row in rows:
            type(row).objects.all()._erase_generated_payload(identity=row.pk, expired_at=now)
    return dict(payload_families=1, payload_rows=sum(r.data_expired_at is None for r in rows),
                logical_retained_bytes_removed=size)


def _one(kind, identity, *, org_id, policy_id, end, dry_run):
    from .document_models import PreparedDocumentPreview, WorkspaceCapture
    if kind == 'candidate':
        model = AnalysisCandidate
    elif kind == 'capture':
        model = WorkspaceCapture
    elif kind == 'document_preview':
        model = PreparedDocumentPreview
    else:
        model = SourceQuery
    # Only scalar metadata before the safety/work locks; re-read exact identity
    # under those locks before inspecting bytes or authorizing any mutation.
    with transaction.atomic(), retention._budget(end):
        retention._limits()
        if kind == 'candidate':
            fields = ['run__studio_id', 'run__session_id']
        elif kind == 'capture':
            fields = ['session__studio_id', 'session_id']
        elif kind == 'document_preview':
            fields = ['revision__work__studio_id', 'revision__work__session_id']
        else:
            fields = ['studio_id', 'session_id']
        scope = model.objects.filter(pk=identity).values(*fields).first()
    if scope is None:
        return {'already_empty': 1}
    if kind == 'candidate':
        studio_id, session_id = scope['run__studio_id'], scope['run__session_id']
    elif kind == 'capture':
        studio_id, session_id = scope['session__studio_id'], scope['session_id']
    elif kind == 'document_preview':
        studio_id, session_id = scope['revision__work__studio_id'], scope['revision__work__session_id']
    else:
        studio_id, session_id = scope['studio_id'], scope['session_id']
    with quarantine.safety_lock(studio_id), transaction.atomic(), retention._budget(end):
        retention._limits()
        if not retention._try_scope():
            raise Deferred('deferred_busy')
        session = AssistantSession.objects.select_for_update(nowait=True, of=('self',)).defer('state', 'authoring_context').select_related('studio', 'user').get(pk=session_id, org_id=org_id)
        org = Organization.objects.select_for_update(nowait=True).get(pk=org_id)
        policy = _effective_policy(org)
        now = timezone.now()
        if policy is None or policy.identity() != policy_id or policy.effective_at > now:
            raise Deferred('stale_policy')
        reason = retention._protection(session)
        if reason:
            raise Deferred(reason)
        # All capacity holds participate, including not-yet-started and storage
        # reservations. A clock never confirms termination or frees capacity.
        from .run_models import AgentExecutionReservation
        from .preview_models import PreviewReservation
        from .storage_models import ChatStorageReservation
        if (AgentExecutionReservation.objects.filter(conversation_id=session.pk).exists()
                or PreviewReservation.objects.filter(conversation_id=session.pk).exists()
                or ChatStorageReservation.objects.filter(session_id=session.pk).exists()):
            raise Deferred('deferred_uncertain')
        if kind == 'candidate':
            row = model.objects.select_for_update(nowait=True, of=('self',)).defer('content').select_related('run').get(pk=identity, run__org_id=org_id)
            expired, generated = row.data_expired_at, row.created_at
        elif kind == 'capture':
            row = model.objects.select_for_update(nowait=True, of=('self',)).defer('payload', 'origin_facts').get(pk=identity, session__org_id=org_id)
            expired, generated = row.data_expired_at, row.created_at
            if row.state in ('accepted', 'running', 'unconfirmed'):
                raise Deferred('deferred_uncertain')
        elif kind == 'document_preview':
            row = model.objects.select_for_update(nowait=True, of=('self',)).defer('content').select_related('revision').get(pk=identity, revision__work__org_id=org_id)
            expired, generated = row.data_expired_at, row.created_at
        else:
            row = model.objects.select_for_update(nowait=True, of=('self',)).defer('result', 'sql').select_related('studio', 'user').get(pk=identity, org_id=org_id)
            row.session = session
            expired, generated = row.result_expired_at, row.finished_at
            if row.state != SourceQuery.SUCCEEDED:
                raise Deferred('deferred_uncertain')
        if expired is not None:
            return {'already_empty': 1}
        if generated is None:
            raise Deferred('deferred_unknown_age')
        if generated >= now - timedelta(days=policy.days):
            return {'renewed': 1}
        if kind == 'candidate':
            result = _family(row, session, now, dry_run=dry_run)
        elif kind == 'capture':
            result = _capture_family(row, session, now, dry_run=dry_run)
        elif kind == 'document_preview':
            result = _doc_preview_family(row, session, now, dry_run=dry_run)
        else:
            result = _query(row, session, now, dry_run=dry_run)
        if dry_run:
            transaction.set_rollback(True)  # recipe validation/capture has no writes in a dry run
        return result


def sweep_page(*, org_id, max_identities=100, budget_seconds=2, dry_run=False):
    """One persisted keyset page. Deferred identities are revisited next pass.

    No callers may provide an age, stale selected rows or activation override.
    Policy identity is rechecked with its organization row locked per family.
    Completed/disabled policies reset the cursor; lowering also restarts it.
    Counters overlap and measure logical payload bytes, never physical storage.
    """
    if (type(max_identities) is not int or not 1 <= max_identities <= MAX_IDENTITIES
            or not 0 < budget_seconds <= 2 or connection.vendor != 'postgresql'):
        raise ValueError('Use PostgreSQL with at most 100 identities and two seconds.')
    end = monotonic() + budget_seconds
    counts = dict(scanned=0, payload_families=0, payload_rows=0, query_results=0,
                  logical_retained_bytes_removed=0, complete=False, dry_run=dry_run)
    key = 'generated_data_expiry:' + str(int(org_id))
    with transaction.atomic(), retention._budget(end):
        retention._limits()
        org = Organization.objects.get(pk=org_id)
        policy = _effective_policy(org)
        if policy is None or policy.effective_at > timezone.now():
            return {**counts, 'inactive': True}
        policy_id = policy.identity()
        state = OpsState.objects.filter(pk=key).first()
        prior = state.payload if state else {}
        cursor = prior.get('cursor') if prior.get('policy') == policy_id else None
        from .document_models import PreparedDocumentPreview, WorkspaceCapture
        kind = cursor['kind'] if cursor else 'candidate'
        if kind == 'candidate':
            model, clock = AnalysisCandidate, 'created_at'
            filters = dict(run__org_id=org_id, data_expired_at__isnull=True)
        elif kind == 'capture':
            model, clock = WorkspaceCapture, 'created_at'
            filters = dict(session__org_id=org_id, data_expired_at__isnull=True, state='ready')
        elif kind == 'document_preview':
            model, clock = PreparedDocumentPreview, 'created_at'
            filters = dict(revision__work__org_id=org_id, data_expired_at__isnull=True)
        else:
            model = SourceQuery
            clock = 'accepted_at' if kind == 'unknown_query' else 'finished_at'
            filters = dict(org_id=org_id, result_expired_at__isnull=True, state='succeeded')
        rows = model.objects.filter(**filters)
        if kind == 'unknown_query':
            rows = rows.filter(finished_at__isnull=True)
        else:
            rows = rows.filter(**{clock + '__lt': timezone.now() - timedelta(days=policy.days)})
        if cursor and cursor.get('at'):
            at = timezone.datetime.fromisoformat(cursor['at'])
            rows = rows.filter(Q(**{clock + '__gt': at}) | Q(**{clock: at, 'pk__gt': cursor['id']}))
        selected = list(rows.order_by(clock, 'pk').values_list(clock, 'pk')[:max_identities])
    after = cursor
    for generated, identity in selected:
        if monotonic() >= end:
            break
        try:
            outcome = _one(kind, identity, org_id=org_id, policy_id=policy_id, end=end, dry_run=dry_run)
        except Deferred as exc:
            outcome = {exc.reason: 1}
        except StorageError:
            outcome = {'deferred_storage': 1}
        except ObjectDoesNotExist:
            outcome = {'already_empty': 1}
        except (PermissionDenied, work.WorkError):
            outcome = {'deferred_recipe_or_access': 1}
        except DatabaseError as exc:
            code = getattr(exc.__cause__, 'sqlstate', None) or getattr(exc.__cause__, 'pgcode', None)
            if code not in ('55P03', '57014', '40P01'):
                raise
            outcome = {'deferred_busy': 1}
        except quarantine.QuarantineBusy:
            outcome = {'deferred_busy': 1}
        except retention.MaintenanceDeadline:
            outcome = {'deferred_budget': 1}
        counts['scanned'] += 1
        for name, value in outcome.items():
            counts[name] = counts.get(name, 0) + value
        after = dict(kind=kind, at=generated.isoformat(), id=str(identity))
        if outcome.get('stale_policy'):
            after = None
            break
    if not selected:
        next_kind = {'candidate': 'query', 'query': 'unknown_query', 'unknown_query': 'capture', 'capture': 'document_preview', 'document_preview': None}[kind]
        after = dict(kind=next_kind, at=None, id=None) if next_kind is not None else None
        counts['complete'] = next_kind is None
    counts['cursor'] = after
    if not dry_run:
        # A failed checkpoint can cause an idempotent replay, never falsely
        # advance past uncommitted erasure. Concurrent pages are harmless.
        with transaction.atomic():
            retention._limits()
            totals = prior.get('pass_totals', {}) if cursor else {}
            totals = {**totals}
            for name, value in counts.items():
                if type(value) is int:
                    totals[name] = totals.get(name, 0) + value
            OpsState.record(key, ok=not any(value for name, value in totals.items()
                if name.startswith(('deferred_', 'stale_policy'))),
                policy=policy_id, pass_totals=totals, **counts)
    return counts
