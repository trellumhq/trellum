"""Private request witnesses, copied by the controller, never by guest output.

Only the operation identifier survives in independent cleanup receipts. Paths
and input manifests stay in private encrypted candidate metadata; their original
witness survives generated-output expiry and is erased with private work.
"""
import hashlib
import json
import re

from django.core.exceptions import ImproperlyConfigured, PermissionDenied

from apps.runner.analysis_backend import AnalysisError, Code, Limits, Operation, digest, is_hash, require
from apps.runner.analysis_artifacts import _paths, relative_path, validate_request
from trellum.validation.private_preview import PRESENTATION_FILE

CONTRACT = Operation.TRELLUM_BUILD_LAYOUT_V1.value
# Profile-specific bounds are enforced by the adapter; witnesses use the hard
# request ceilings so a stricter default cannot reinterpret a completed request.
WITNESS_LIMITS = Limits(files=256, depth=16, file_bytes=8 * 1024 * 1024, total_bytes=32 * 1024 * 1024)
MAX_WITNESS_BYTES = 64 * 1024


def stored_size_matches(stored_bytes, artifact_bytes, *, contract, kind):
    """Check bounded accounting without decrypting history's private blobs.

    Content reads separately verify the exact witness size and request binding.
    """
    if type(stored_bytes) is not int or type(artifact_bytes) is not int or artifact_bytes <= 0:
        return False
    if contract == CONTRACT:
        return kind == 'report' and 0 < stored_bytes - artifact_bytes <= MAX_WITNESS_BYTES
    return contract == '' and stored_bytes == artifact_bytes


def witness_bytes(value):
    size = len(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode())
    require(size <= MAX_WITNESS_BYTES, Code.LIMIT)
    return size


def witness(request, receipt):
    validate_request(request, WITNESS_LIMITS)
    require(request.operation is Operation.TRELLUM_BUILD_LAYOUT_V1
            and receipt.execution_contract == CONTRACT
            and request.sha256 == receipt.request_sha256
            and request.identity == receipt.identity
            and request.input_revision == receipt.input_revision
            and request.content_hash == receipt.content_hash, Code.STALE)
    value = {'schema': 1, 'directory': request.report_directory,
            'operation': request.operation.value, 'image': request.image,
            'profile': request.profile_id,
            'files': [[f.path, f.sha256, len(f.data)] for f in request.files]}
    witness_bytes(value)
    return value


def verify(value, receipt, files):
    """Recompute the executed request identity and compare every selected byte.

    Snapshot bytes are deliberately absent. Their mounted path/hash/byte count
    are bound by the actual request hash, and always weaken source-only evidence.
    """
    require(type(value) is dict and set(value) == {
        'schema', 'directory', 'operation', 'image', 'profile', 'files'}, Code.STALE)
    require(type(value['schema']) is int and value['schema'] == 1 and value['operation'] == receipt.execution_contract == CONTRACT, Code.STALE)
    require(type(value['image']) is str and len(value['image']) <= 320
            and type(value['profile']) is str and len(value['profile']) <= 128, Code.STALE)
    limits = WITNESS_LIMITS
    root = relative_path(value['directory'], limits)
    require(re.fullmatch(r'reports/[a-z0-9][a-z0-9-]{0,99}', root) is not None, Code.STALE)
    manifest = value['files']
    require(type(manifest) is list and 2 <= len(manifest) <= limits.files, Code.STALE)
    for entry in manifest:
        require(type(entry) is list and len(entry) == 3, Code.STALE)
        path, sha, size = entry
        require(type(path) is str and is_hash(sha) and type(size) is int
                and 0 <= size <= limits.file_bytes, Code.STALE)
    _paths([f[0] for f in manifest], limits)
    require(manifest == sorted(manifest) and sum(f[2] for f in manifest) <= limits.total_bytes, Code.STALE)
    source = sorted([[f['path'], hashlib.sha256(f['content'].encode()).hexdigest(),
                      len(f['content'].encode())] for f in files])
    presentation_path = root + '/' + PRESENTATION_FILE
    presentation = [f for f in manifest if f[0] == presentation_path]
    selected = [f for f in manifest if f[0].startswith(root + '/') and f[0] != presentation_path]
    snapshots = [f for f in manifest if not f[0].startswith(root + '/')]
    require(selected == source and {root + '/generator.py', root + '/report.yaml'} <= {f[0] for f in source}, Code.STALE)
    from .analysis_controller import MAX_SNAPSHOTS, MAX_SNAPSHOT_BYTES
    require(all(re.fullmatch(r'snapshots/[a-f0-9-]{36}\.json', f[0]) for f in snapshots), Code.STALE)
    require(not presentation or (snapshots and 0 < presentation[0][2] <= 64 * 1024), Code.STALE)
    extras = snapshots + presentation
    require(len(snapshots) <= MAX_SNAPSHOTS and sum(f[2] for f in extras) <= MAX_SNAPSHOT_BYTES, Code.STALE)
    require(digest(manifest) == receipt.content_hash, Code.STALE)
    identity = {'execution': str(receipt.identity.execution_id), 'attempt': str(receipt.identity.attempt_id),
                'fence': receipt.identity.fence, 'revision': str(receipt.input_revision),
                'content': digest(manifest), 'image': value['image'], 'profile': value['profile'],
                'operation': CONTRACT, 'outputs': [('result.json', 'application/json')],
                'report_directory': root}
    require(digest(identity) == receipt.request_sha256, Code.STALE)
    return {'build': 'native_preview_snapshot_assisted' if extras else 'native_preview_source_only',
            'layout': 'preserved_report_directory_v1', 'operation': CONTRACT,
            'input_manifest': receipt.content_hash, 'source_manifest': digest(source),
            'source_path': root, 'extra_inputs': len(extras)}


def candidate_evidence(candidate, revision, ctx):
    from . import work
    from .analysis_models import AnalysisExecutionReceipt
    from .analysis_receipts import decode
    if candidate.data_expired_at is not None:
        from .payload_tombstones import GeneratedDataExpired
        raise GeneratedDataExpired()
    try:
        receipt = decode(AnalysisExecutionReceipt.objects.get(pk=candidate.run_id).receipt)
        if not receipt.execution_contract:
            return None  # No current-code inference can upgrade a historical run.
        payload = candidate.content
        require(type(payload) is dict and set(payload) == {'artifacts', 'build_request'}, Code.STALE)
        source = work.read_revision(candidate.run.work_id, revision.pk, **ctx)
        result = verify(payload['build_request'], receipt, source['files'])
        require(candidate.byte_count == candidate.manifest[0]['byte_count']
                + witness_bytes(payload['build_request']), Code.STALE)
        return result
    except (AnalysisExecutionReceipt.DoesNotExist, AnalysisError, KeyError, TypeError,
            ValueError, AttributeError, ImproperlyConfigured):
        raise PermissionDenied('This private build evidence is unavailable.') from None
