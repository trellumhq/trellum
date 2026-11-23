"""Small durable result references and bounded, freshly authorized hydration."""
import json

from django.core.exceptions import PermissionDenied
from django.urls import reverse

from . import analysis_results, authoring_access, work
from .analysis_models import AnalysisCandidate, AnalysisExecutionReceipt
from .analysis_receipts import decode
from .build_evidence import stored_size_matches
from apps.runner.analysis_backend import AnalysisError

MAX_RESULTS = 32
MAX_ENVELOPE = 400000  # includes JSON escaping of the 64 KiB typed document
MAX_PROMPT = 192000
ERROR = 'Private result access changed. Start a new conversation with current permissions.'


def encoded(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':'))


def reference(candidate, revision, source, binding):
    return dict(candidate=str(candidate.pk), run=str(candidate.run_id), work=str(source.pk),
                revision=str(revision.pk), kind=candidate.run.kind, binding=binding,
                result_sha256=candidate.manifest[0]['sha256'])


def remember(session, ref):
    refs = session.state.setdefault('_private_results', [])
    if ref in refs:
        return
    if len(refs) >= MAX_RESULTS:
        raise work.WorkLimitReached('This conversation reached its private result limit. Start a new conversation.')
    refs.append(ref)


def check_history(session, *, studio, actor):
    """Bulk metadata authorization; dependencies survive the visible prompt window.

    No encrypted candidate content is loaded while authorizing history. Full
    receipt/content checks occur again at hydration, never from display caches.
    """
    refs = session.state.get('_private_results', [])
    if not refs:
        return
    if not isinstance(refs, list) or len(refs) > MAX_RESULTS:
        raise PermissionDenied(ERROR)
    work.context(studio=studio, actor=actor, session=session)
    try:
        ids = [r['candidate'] for r in refs]
        rows = list(AnalysisCandidate.objects.filter(pk__in=ids, run__session=session,
            run__studio=studio, run__org_id=studio.org_id, run__user=actor,
            run__state='succeeded', run__cancel_requested=False, state='candidate_unservable')
            .values('pk', 'run_id', 'revision_id', 'run__work_id', 'run__kind', 'manifest',
                    'provenance', 'input_hash', 'revision__source_hash', 'run__input_hash',
                    'request_sha256', 'input_manifest_sha256', 'termination_report_sha256',
                    'quarantine_sha256', 'byte_count', 'file_count', 'run__input_revision_id'))
        by_id = {str(r['pk']): r for r in rows}
        receipts = {str(r['pk']): r for r in AnalysisExecutionReceipt.objects.filter(
            pk__in=[r['run_id'] for r in rows]).values('pk', 'receipt', 'lease_token', 'input_hash')}
        pins = []
        for ref in refs:
            row = by_id[ref['candidate']]
            if (ref['run'] != str(row['run_id']) or ref['work'] != str(row['run__work_id'])
                    or ref['revision'] != str(row['revision_id']) or ref['kind'] != row['run__kind']
                    or ref['result_sha256'] != row['manifest'][0]['sha256']
                    or row['input_hash'] != row['revision__source_hash']
                    or row['input_hash'] != row['run__input_hash']):
                raise PermissionDenied(ERROR)
            record = receipts[str(row['run_id'])]
            receipt = decode(record['receipt'])
            if not (receipt.phase.value == 'terminated' and type(receipt.exit_code) is int and receipt.exit_code == 0
                    and receipt.identity.execution_id == row['run_id']
                    and receipt.identity.attempt_id == record['lease_token']
                    and type(receipt.identity.fence) is int and receipt.identity.fence == 1
                    and record['input_hash'] == row['input_hash'] and receipt.input_revision == row['revision_id']
                    and receipt.sandbox_id is not None and receipt.request_sha256 == row['request_sha256']
                    and receipt.content_hash == row['input_manifest_sha256']
                    and 'destroy' in receipt.mutations and receipt.stop_requested_at is not None):
                raise PermissionDenied(ERROR)
            binding = work.digest({'candidate': str(row['pk']), 'run': str(row['run_id']),
                'revision': str(row['revision_id']), 'source': row['revision__source_hash'],
                'provenance': row['provenance'], 'manifest': row['manifest'],
                'request': row['request_sha256'], 'input_manifest': row['input_manifest_sha256'],
                'termination': row['termination_report_sha256'], 'quarantine': row['quarantine_sha256'],
                'receipt': record['receipt']})
            if (binding != ref['binding'] or row['file_count'] != 1
                    or not stored_size_matches(row['byte_count'], row['manifest'][0]['byte_count'],
                                               contract=receipt.execution_contract, kind=row['run__kind'])
                    or row['run__input_revision_id'] != row['revision_id']):
                raise PermissionDenied(ERROR)
            pins.extend(row['provenance'])
        authoring_access.authorize(authoring_access.merge(pins, limit=MAX_RESULTS * authoring_access.MAX_PINS),
                                  studio=studio, actor=actor, session=session,
                                  limit=MAX_RESULTS * authoring_access.MAX_PINS)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, AnalysisError):
        raise PermissionDenied(ERROR) from None


def read(ref, **context):
    if ref.get('kind') != 'analysis':
        raise PermissionDenied(ERROR)
    from .payload_tombstones import GeneratedDataExpired
    try:
        result = analysis_results.read_result(ref['candidate'], **context)
    except GeneratedDataExpired:
        from .candidate_access import read_candidate
        candidate, revision, source, binding, _ = read_candidate(ref['candidate'],
            max_bytes=analysis_results.MAX_BYTES, kind='analysis', **context)
        current = reference(candidate, revision, source, binding)
        if current != ref:
            raise PermissionDenied(ERROR) from None
        raise
    ident = result['identity']
    if any(ref[k] != ident[k] for k in ('candidate', 'run', 'work', 'revision', 'binding', 'result_sha256')):
        raise PermissionDenied(ERROR)
    if len(encoded(result['data']).encode()) > MAX_ENVELOPE:
        raise PermissionDenied(ERROR)
    return result


def descriptor(ref, *, studio, session):
    return {'candidate': ref['candidate'], 'work': ref['work'], 'kind': ref['kind'],
            'result_url': reverse('assistant-private-result', kwargs={
                'org_slug': studio.org.slug, 'studio_slug': studio.slug,
                'session_id': session.pk, 'candidate_id': ref['candidate']})}


def evidence(toolbox):
    """Transient evidence entries, never persisted as provider tool messages."""
    session = getattr(toolbox, 'session', None)
    if session is None:
        return []
    check_history(session, studio=toolbox.studio, actor=toolbox.actor)
    # Authorization above covers tombstones too; never hydrate erased bytes.
    expired = set(str(pk) for pk in AnalysisCandidate.objects.filter(
        pk__in=[r['candidate'] for r in session.state.get('_private_results', [])],
        data_expired_at__isnull=False).values_list('pk', flat=True))
    entries, size = [], 0
    for ref in reversed(session.state.get('_private_results', [])[-4:]):
        if ref['kind'] != 'analysis' or ref['candidate'] in expired:
            continue
        result = read(ref, studio=toolbox.studio, actor=toolbox.actor, session=session)
        batch = []
        for ordinal, table in enumerate(result['data']['tables']):
            identity = work.digest([ref, ordinal])
            prov = dict(**{k: v for k, v in ref.items() if k != 'kind'},
                schema_version=1, status='answered', kind='analysis_result',
                assurance='Exploratory code output', table_ordinal=ordinal,
                label=table['label'], columns=table['columns'], rows=table['rows'],
                truncated=False)
            batch.append(dict(role='tool', name='private_analysis_table', tool_use_id='analysis:' + identity,
                              provenance=prov))
        # The provider receives escaped data-frame text. Count that expansion,
        # plus conservative table-reference metadata, before admitting a batch.
        escaped = encoded(batch).replace('&', '\\u0026').replace('<', '\\u003c').replace('>', '\\u003e')
        cost = len(escaped.encode()) + 512 * len(batch)
        if size + cost > MAX_PROMPT:
            break
        size += cost
        entries.extend(batch)
    return entries
