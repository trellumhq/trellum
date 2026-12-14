"""Small durable result references and bounded, freshly authorized hydration."""
import json
import re

from django.core.exceptions import PermissionDenied
from django.urls import reverse

from . import analysis_results, authoring_access, work
from .analysis_models import AnalysisCandidate, AnalysisExecutionReceipt
from .candidate_access import verify_candidate_receipt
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
            receipt, binding = verify_candidate_receipt(
                candidate_id=row['pk'],
                run_id=row['run_id'],
                revision_id=row['revision_id'],
                kind=row['run__kind'],
                source_hash=row['revision__source_hash'],
                provenance=row['provenance'],
                input_hash=row['input_hash'],
                request_sha256=row['request_sha256'],
                input_manifest_sha256=row['input_manifest_sha256'],
                termination_report_sha256=row['termination_report_sha256'],
                quarantine_sha256=row['quarantine_sha256'],
                manifest=row['manifest'],
                byte_count=row['byte_count'],
                file_count=row['file_count'],
                record_receipt=record['receipt'],
                record_lease_token=record['lease_token'],
                record_input_hash=record['input_hash'],
            )
            if receipt is None or binding != ref['binding'] or row['run__input_revision_id'] != row['revision_id']:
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


def build_confirmation(toolbox, *, terminal=False):
    """Confirm only the report produced by this resume, after the last requested tool."""
    session = getattr(toolbox, 'session', None)
    delivery = getattr(session, '_private_result_delivery', None)
    if not getattr(toolbox, 'private_resume', False) or not delivery or delivery.get('kind') != 'report':
        return None
    state = session.state
    review = state.get('_answer_review')
    start = state.get('_turn_start')
    if not isinstance(start, int):
        start = review['start'] if isinstance(review, dict) and 'start' in review else 0
    entries = state['transcript']
    question = next((e.get('content') for e in reversed(entries)
                     if e.get('role') == 'user' and not e.get('_internal')), '')
    if not isinstance(question, str):
        return None
    # Short build commands are already complete. For richer requests wait for
    # the provider to finish, and leave analytical or additional tasks open.
    if not re.fullmatch(r'(?:please )?(?:re)?build (?:it|(?:this|that|the|my) (?:private )?(?:report|draft))[.!]?',
                        question.strip(), re.I):
        action = re.match(
            r"\s*(?:(?:please|can you|could you|would you|I (?:want|need) you to)\s+)*"
            r"(?:build|rebuild|create|make|turn|convert|rename|edit|update|add)\b", question, re.I)
        further_request = re.search(
            r"\b(?:then|also|separately|and)\s+(?:please\s+)?(?:tell|explain|show|calculate|compare|analy[sz]e|publish|share|send|create|make)\b"
            r"|[?].+|\b(?:why|how much|how many|what (?:is|was|are|were))\b", question, re.I)
        if not terminal or not action or further_request:
            return None
    tool = next((e for e in reversed(entries[start:]) if e.get('role') == 'tool' and not e.get('_internal')), {})
    if tool.get('name') != 'run_private_source' or tool.get('is_error') or tool.get('private_result') != delivery:
        return None
    args = tool.get('input') or {}
    ref = next((r for r in state.get('_private_results', []) if r['candidate'] == delivery['candidate']
                and r['kind'] == args.get('kind') == 'report' and r['work'] == args.get('work_id')
                and r['revision'] == args.get('revision_id')), None)
    if not ref:
        return None
    context = dict(studio=toolbox.studio, actor=toolbox.actor, session=session)
    from . import private_runs
    run = private_runs.status(ref['run'], **context)
    if (run['state'] != 'succeeded' or run['cancel_requested'] or run['kind'] != 'report'
            or run['revision_id'] != ref['revision'] or run['work_id'] != ref['work']):
        raise PermissionDenied(ERROR)
    check_history(**context)
    text = 'Built the private report.'
    if delivery.get('preparation'):
        from . import private_preview
        job = private_preview.status(delivery['preparation'], **context)
        if job['candidate'] != ref['candidate']:
            raise PermissionDenied(ERROR)
        if job['state'] in private_preview.ACTIVE:
            text += ' Its preview is preparing.'
        elif job['state'] == 'ready':
            text += ' Its preview is ready.'
        else:
            text += ' Its preview is unavailable.'
    elif delivery.get('status') == 'preview_unavailable':
        text += ' Its preview is unavailable.'
    else:
        return None
    if isinstance(review, dict):
        review.update(status='accepted', mode='action', evidence=[], clarification=None, charts=None)
    state.pop('_private_run_continuing', None)
    return text


def evidence(toolbox):
    """Transient evidence entries, never persisted as provider tool messages."""
    session = getattr(toolbox, 'session', None)
    if session is None:
        return []
    check_history(session, studio=toolbox.studio, actor=toolbox.actor)
    # Authorization above covers tombstones too; never hydrate erased bytes.
    candidates = AnalysisCandidate.objects.filter(
        pk__in=[r['candidate'] for r in session.state.get('_private_results', [])],
        data_expired_at__isnull=True)
    source_first = getattr(toolbox, 'workspace_source_first', False)
    eligible = {str(pk) for pk, pins in candidates.values_list('pk', 'provenance')
                if not source_first or not any(
                    pin['id'].startswith(('report:', 'report-source:', 'table:')) for pin in pins)}
    entries, size = [], 0
    for ref in reversed(session.state.get('_private_results', [])[-4:]):
        if ref['kind'] != 'analysis' or ref['candidate'] not in eligible:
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
