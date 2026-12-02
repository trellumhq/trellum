"""Shared metadata-first candidate authority and immutable binding checks."""

import base64
import hashlib
import re

from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError

from apps.runner.analysis_backend import AnalysisError

from . import work
from .analysis_models import AnalysisCandidate, AnalysisExecutionReceipt
from .analysis_receipts import decode
from .authoring_access import merge
from .build_evidence import stored_size_matches
from .run_models import AgentRun

ERROR = 'This private candidate is unavailable or its source policy changed.'


def _check(condition):
    if not condition:
        raise PermissionDenied(ERROR)


def verify_candidate_receipt(
    *,
    candidate_id,
    run_id,
    revision_id,
    kind,
    source_hash,
    provenance,
    input_hash,
    request_sha256,
    input_manifest_sha256,
    termination_report_sha256,
    quarantine_sha256,
    manifest,
    byte_count,
    file_count,
    record_receipt,
    record_lease_token,
    record_input_hash,
    max_bytes=None,
):
    from apps.runner.analysis_backend import digest

    receipt = decode(record_receipt)
    if not (
        receipt.phase.value == 'terminated'
        and type(receipt.exit_code) is int
        and receipt.exit_code == 0
        and receipt.identity.execution_id == run_id
        and receipt.identity.attempt_id == record_lease_token
        and type(receipt.identity.fence) is int
        and receipt.identity.fence == 1
        and record_input_hash == input_hash
        and receipt.input_revision == revision_id
        and receipt.sandbox_id is not None
        and receipt.request_sha256 == request_sha256
        and receipt.content_hash == input_manifest_sha256
        and 'destroy' in receipt.mutations
        and receipt.stop_requested_at is not None
        and len(manifest) == 1
        and file_count == 1
    ):
        return None, None
    entry = manifest[0]
    if not (
        set(entry) == {'path', 'media_type', 'sha256', 'byte_count'}
        and entry['path'] == 'result.json'
        and entry['media_type'] == 'application/json'
        and type(entry['byte_count']) is int
        and (0 < entry['byte_count'] <= max_bytes if max_bytes is not None else entry['byte_count'] > 0)
        and stored_size_matches(byte_count, entry['byte_count'], contract=receipt.execution_contract, kind=kind)
        and re.fullmatch('[a-f0-9]{64}', entry['sha256']) is not None
        and re.fullmatch('[a-f0-9]{64}', termination_report_sha256) is not None
    ):
        return None, None
    quarantine = digest(
        (
            receipt.request_sha256,
            receipt.sandbox_id,
            [(entry['path'], entry['media_type'], entry['sha256'], entry['byte_count'])],
        )
    )
    if quarantine != quarantine_sha256:
        return None, None
    binding = work.digest(
        {
            'candidate': str(candidate_id),
            'run': str(run_id),
            'revision': str(revision_id),
            'source': source_hash,
            'provenance': provenance,
            'manifest': manifest,
            'request': request_sha256,
            'input_manifest': input_manifest_sha256,
            'termination': termination_report_sha256,
            'quarantine': quarantine_sha256,
            'receipt': record_receipt,
        }
    )
    return receipt, binding


def read_candidate(identifier, *, studio, actor, session, content=False, max_bytes, kind=None):
    current, user, conversation = work.context(studio=studio, actor=actor, session=session)
    try:
        candidate = (
            AnalysisCandidate.objects.defer('content')
            .select_related('run')
            .get(
                pk=getattr(identifier, 'pk', identifier),
                run__studio=current,
                run__org_id=current.org_id,
                run__user=user,
                run__session=conversation,
            )
        )
    except (AnalysisCandidate.DoesNotExist, ValueError, TypeError, ValidationError):
        raise PermissionDenied(ERROR) from None
    _check(kind is None or candidate.run.kind == kind)
    source = work._work(candidate.run.work_id, current, user, conversation)
    revision = work._revision(candidate.revision_id, source)
    run = candidate.run
    _check(
        candidate.state == 'candidate_unservable'
        and run.state == AgentRun.SUCCEEDED
        and not run.cancel_requested
        and run.input_revision_id == revision.pk
        and run.input_hash == revision.source_hash == candidate.input_hash
    )
    pins = work.provenance_for(
        (), inherited=candidate.provenance, studio=current, actor=user, session=conversation
    )
    _check(pins == candidate.provenance and all(p in pins for p in merge(revision.provenance)))
    try:
        record = AnalysisExecutionReceipt.objects.get(pk=run.pk)
        receipt, binding = verify_candidate_receipt(
            candidate_id=candidate.pk,
            run_id=run.pk,
            revision_id=revision.pk,
            kind=run.kind,
            source_hash=revision.source_hash,
            provenance=pins,
            input_hash=candidate.input_hash,
            request_sha256=candidate.request_sha256,
            input_manifest_sha256=candidate.input_manifest_sha256,
            termination_report_sha256=candidate.termination_report_sha256,
            quarantine_sha256=candidate.quarantine_sha256,
            manifest=candidate.manifest,
            byte_count=candidate.byte_count,
            file_count=candidate.file_count,
            record_receipt=record.receipt,
            record_lease_token=record.lease_token,
            record_input_hash=record.input_hash,
            max_bytes=max_bytes,
        )
        _check(receipt is not None)
        manifest = candidate.manifest[0]
    except (
        AnalysisExecutionReceipt.DoesNotExist,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        AnalysisError,
    ):
        raise PermissionDenied(ERROR) from None
    if receipt.execution_contract and candidate.data_expired_at is None:
        try:
            from .build_evidence import candidate_evidence
            candidate_evidence(candidate, revision, dict(studio=current, actor=user, session=conversation))
        except (AnalysisError, KeyError, TypeError, ValueError, ImproperlyConfigured):
            raise PermissionDenied(ERROR) from None
    payload = None
    if content:
        if candidate.data_expired_at is not None:
            from .payload_tombstones import GeneratedDataExpired
            raise GeneratedDataExpired()
        try:
            blobs = candidate.content  # first decrypt only after all current checks
            if receipt.execution_contract:
                blobs = blobs['artifacts']
            _check(
                type(blobs) is list
                and len(blobs) == 1
                and type(blobs[0]) is str
                and len(blobs[0]) <= ((max_bytes + 2) // 3) * 4
            )
            payload = base64.b64decode(blobs[0], validate=True)
            _check(
                len(payload) == manifest['byte_count']
                and hashlib.sha256(payload).hexdigest() == manifest['sha256']
            )
        except (ValueError, TypeError, ImproperlyConfigured, AnalysisCandidate.DoesNotExist):
            raise PermissionDenied(ERROR) from None
    return candidate, revision, source, binding, payload
