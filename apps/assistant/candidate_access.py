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
        receipt = decode(record.receipt)
        _check(
            receipt.phase.value == 'terminated'
            and type(receipt.exit_code) is int
            and receipt.exit_code == 0
            and receipt.identity.execution_id == run.pk
            and receipt.identity.attempt_id == record.lease_token
            and type(receipt.identity.fence) is int
            and receipt.identity.fence == 1
            and record.input_hash == candidate.input_hash
            and receipt.input_revision == revision.pk
            and receipt.sandbox_id is not None
            and receipt.request_sha256 == candidate.request_sha256
            and receipt.content_hash == candidate.input_manifest_sha256
            and 'destroy' in receipt.mutations
            and receipt.stop_requested_at is not None
        )
        _check(len(candidate.manifest) == 1 and candidate.file_count == 1)
        manifest = candidate.manifest[0]
        _check(
            set(manifest) == {'path', 'media_type', 'sha256', 'byte_count'}
            and manifest['path'] == 'result.json'
            and manifest['media_type'] == 'application/json'
            and type(manifest['byte_count']) is int
            and 0 < manifest['byte_count'] <= max_bytes
            and stored_size_matches(candidate.byte_count, manifest['byte_count'],
                                    contract=receipt.execution_contract, kind=run.kind)
            and re.fullmatch('[a-f0-9]{64}', manifest['sha256']) is not None
            and re.fullmatch('[a-f0-9]{64}', candidate.termination_report_sha256) is not None
        )
        from apps.runner.analysis_backend import digest

        quarantine = digest(
            (
                receipt.request_sha256,
                receipt.sandbox_id,
                [
                    (
                        manifest['path'],
                        manifest['media_type'],
                        manifest['sha256'],
                        manifest['byte_count'],
                    )
                ],
            )
        )
        _check(quarantine == candidate.quarantine_sha256)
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
    binding = work.digest(
        {
            'candidate': str(candidate.pk),
            'run': str(run.pk),
            'revision': str(revision.pk),
            'source': revision.source_hash,
            'provenance': pins,
            'manifest': candidate.manifest,
            'request': candidate.request_sha256,
            'input_manifest': candidate.input_manifest_sha256,
            'termination': candidate.termination_report_sha256,
            'quarantine': candidate.quarantine_sha256,
            'receipt': record.receipt,
        }
    )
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
