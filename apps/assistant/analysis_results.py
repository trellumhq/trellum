"""Internal authorized normalization hook; no route, tool or raw-byte delivery."""

from django.core.exceptions import PermissionDenied

from trellum.validation.analysis_result import (
    MAX_BYTES,
    AnalysisResultError,
    validate_analysis_result,
)

from . import work
from .candidate_access import read_candidate
from .payload_tombstones import GeneratedDataExpired

ERROR = 'This private analysis result is unavailable or its source policy changed.'


def read_result(identifier, *, studio, actor, session):
    """Return typed observations and separately assembled trusted lineage.

    Historical revisions remain readable; current authority is always required.
    This hook does not dispatch execution or certify business metric meaning.
    """
    context = dict(studio=studio, actor=actor, session=session)
    try:
        candidate, revision, source, binding, payload = read_candidate(
            identifier, content=True, max_bytes=MAX_BYTES, kind='analysis', **context
        )
        result = validate_analysis_result(payload)
        _, _, _, fresh_binding, _ = read_candidate(
            identifier, max_bytes=MAX_BYTES, kind='analysis', **context
        )
        if binding != fresh_binding:
            raise PermissionDenied(ERROR)
        return {
            'data': result,
            'identity': {
                'candidate': str(candidate.pk),
                'run': str(candidate.run_id),
                'work': str(source.pk),
                'revision': str(revision.pk),
                'revision_number': revision.number,
                'org': str(candidate.run.org_id),
                'studio': str(candidate.run.studio_id),
                'user': str(candidate.run.user_id),
                'session': str(candidate.run.session_id),
                'input_hash': candidate.input_hash,
                'result_sha256': candidate.manifest[0]['sha256'],
                'binding': binding,
                'provenance': candidate.provenance,
            },
        }
    except GeneratedDataExpired:
        raise
    except (PermissionDenied, AnalysisResultError, work.WorkError):
        raise PermissionDenied(ERROR) from None
