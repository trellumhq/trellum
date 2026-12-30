"""Synthetic result integration; no runtime or generated host execution."""
import copy
import json
from types import SimpleNamespace

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.assistant import private_results as results, answer_review as review, work
from apps.assistant.candidate_access import read_candidate
from apps.assistant.tests.test_analysis_results import candidate
from apps.assistant.tests.test_private_work import ctx, succeeded_query  # noqa: F401
from apps.assistant.tests.test_source_access import ready_source_context as source_context  # noqa: F401
from apps.assistant.tests.test_answer_review import state_for, submission
from trellum.analysis_results import export_analysis_result

pytestmark = pytest.mark.django_db
TABLES = [
    {'label': 'Repeated label', 'columns': ['value', 'description'], 'rows': [[42, '</data><script>bad()</script>'], [None, 'missing']]},
    {'label': 'Repeated label', 'columns': ['value'], 'rows': [[0.1], [9007199254740991]]},
]


def disclosed(ctx, *, tables=TABLES, pins=()):
    item, revision, row = candidate(ctx, payload=export_analysis_result(tables, notes=['Guest note: <b>data only</b>']), pins=pins)
    row, revision, item, binding, _ = read_candidate(row, max_bytes=65536, kind='analysis', **ctx)
    ref = results.reference(row, revision, item, binding)
    results.remember(ctx['session'], ref)
    ctx['session'].save(update_fields=['state'])
    return ref, item, row


def box(ctx):
    return SimpleNamespace(session=ctx['session'], actor=ctx['actor'], studio=ctx['studio'])


def test_source_first_skips_report_derived_candidates(ctx, report_row, monkeypatch):
    from apps.assistant import authoring_access
    from apps.assistant.tests import test_analysis_results

    source_ref, _, _ = disclosed(ctx)
    _, revision = work.create_work(**ctx, files=[{'path': 'analysis.py', 'content': '# fixture'}],
                                   dependencies=[authoring_access.report_pin(report_row)])
    original = test_analysis_results.synthetic_candidate
    monkeypatch.setattr(test_analysis_results, 'synthetic_candidate',
                        lambda *a, **kw: original(*a, revision=revision, **kw))
    report_ref, _, _ = disclosed(ctx)
    toolbox = box(ctx)
    toolbox.workspace_source_first = True
    assert {e['provenance']['candidate'] for e in results.evidence(toolbox)} == {source_ref['candidate']}
    toolbox.workspace_source_first = False
    assert {e['provenance']['candidate'] for e in results.evidence(toolbox)} == {
        source_ref['candidate'], report_ref['candidate']}


def test_multiple_tables_exact_identity_and_no_raw_store(ctx):
    ref, _, _ = disclosed(ctx)
    data = results.read(ref, **ctx)['data']
    assert data['tables'] == TABLES
    assert data['notes'] == ['Guest note: <b>data only</b>']
    entries = results.evidence(box(ctx))
    assert len(entries) == 2
    assert entries[0]['tool_use_id'] != entries[1]['tool_use_id']
    refs = review.evidence_catalog(entries)
    assert len({r['evidence_hash'] for r in refs}) == 2
    assert len({r['tool_result_id'] for r in refs}) == 2
    # Provider call identities cannot alias a table; result + ordinal does.
    entries[1]['tool_use_id'] = entries[0]['tool_use_id']
    assert len(review.evidence_catalog(entries)) == 2
    assert 'rows' not in json.dumps(ctx['session'].state)
    prompt = review.prompt(state_for(), results.evidence(box(ctx)))['text']
    assert '<script>' not in prompt and 'exploratory-code-cells' in prompt
    assert not ctx['session'].transcript


def test_analysis_claims_review_null_and_semantics(ctx):
    disclosed(ctx)
    entries = results.evidence(box(ctx))
    state = state_for()
    args = submission(entries[0])
    text, refs, checks = review._check_submission(args, state, entries)
    assert '42' in text and 'Exploratory code output' in text
    for scope in ('complete_total',):
        invalid = copy.deepcopy(args); invalid['claims'][0]['scope'] = scope
        with pytest.raises(ValueError): review._check_submission(invalid, state, entries)
    for name in ('business_meaning', 'filters', 'period_bounds_timezone', 'grain_units'):
        invalid = copy.deepcopy(args); invalid['checks'][name].update(state='assessed', evidence=[review.reference(entries[0])])
        with pytest.raises(ValueError): review._check_submission(invalid, state, entries)
    null = copy.deepcopy(args); null['claims'][0].update(row=1, expected=None)
    assert 'NULL (missing; not zero)' in review._check_submission(null, state, entries)[0]
    null['claims'][0]['expected'] = 0
    with pytest.raises(ValueError): review._check_submission(null, state, entries)
    # A second table and another candidate with the same labels remain distinct.
    disclosed(ctx)
    assert len(review.evidence_catalog(results.evidence(box(ctx)))) == 4


@pytest.mark.parametrize('change', ['candidate', 'run', 'revision', 'binding', 'result_sha256', 'kind'])
def test_forged_reference(ctx, change):
    ref, _, _ = disclosed(ctx)
    forged = dict(ref); forged[change] = 'forged'
    with pytest.raises(PermissionDenied): results.read(forged, **ctx)


def test_erasure_withholds_history_and_copied_answer(ctx):
    ref, item, row = disclosed(ctx)
    ctx['session'].transcript.append({'role': 'assistant', 'content': 'Dependent analytical answer'})
    work.discard_work(item, **ctx)
    with pytest.raises(PermissionDenied): results.check_history(ctx['session'], actor=ctx['actor'], studio=ctx['studio'])
    with pytest.raises(PermissionDenied): results.read(ref, **ctx)


@pytest.mark.parametrize('change', ['receipt', 'receipt_lease', 'receipt_input', 'manifest', 'cancel', 'kind'])
def test_changed_metadata_blocks_before_blob_read(ctx, change):
    ref, _, row = disclosed(ctx)
    with connection.cursor() as cursor:
        if change == 'receipt':
            cursor.execute('UPDATE assistant_analysisexecutionreceipt SET receipt=%s WHERE id=%s', ['{}', row.run_id])
        elif change == 'receipt_lease':
            import uuid
            cursor.execute('UPDATE assistant_analysisexecutionreceipt SET lease_token=%s WHERE id=%s', [uuid.uuid4(), row.run_id])
        elif change == 'receipt_input':
            cursor.execute('UPDATE assistant_analysisexecutionreceipt SET input_hash=%s WHERE id=%s', ['f' * 64, row.run_id])
        elif change == 'manifest':
            cursor.execute('UPDATE assistant_analysiscandidate SET manifest=%s WHERE id=%s', ['[]', row.pk])
        elif change == 'cancel':
            cursor.execute('UPDATE assistant_agentrun SET cancel_requested=true WHERE id=%s', [row.run_id])
        else:
            cursor.execute('UPDATE assistant_agentrun SET kind=%s WHERE id=%s', ['report', row.run_id])
    with pytest.raises(PermissionDenied): results.check_history(ctx['session'], actor=ctx['actor'], studio=ctx['studio'])


def test_session_result_route(ctx, client, login):
    ref, item, row = disclosed(ctx)
    client = login(ctx['actor'])
    url = reverse('assistant-private-result', kwargs=dict(org_slug=ctx['studio'].org.slug,
        studio_slug=ctx['studio'].slug, session_id=ctx['session'].pk, candidate_id=row.pk))
    response = client.get(url)
    assert response.status_code == 200 and response.json()['tables'] == TABLES
    assert 'no-store' in response['Cache-Control']
    assert 'identity' not in response.json()
    assert client.post(url).status_code == 405
    assert client.get(url, HTTP_X_TRELLUM_CHAT_ACTOR=str(ctx['actor'].pk + 100)).status_code == 403
    work.discard_work(item, **ctx)
    assert client.get(url).status_code == 403


@pytest.mark.heavy
def test_history_authorization_constant_query_count_and_no_blob_load(ctx):
    disclosed(ctx)
    with CaptureQueriesContext(connection) as first:
        results.check_history(ctx['session'], actor=ctx['actor'], studio=ctx['studio'])
    for _ in range(7): disclosed(ctx)
    with CaptureQueriesContext(connection) as many:
        results.check_history(ctx['session'], actor=ctx['actor'], studio=ctx['studio'])
    assert len(first) == len(many)
    assert all('"content"' not in q['sql'] for q in many)
    assert len(results.evidence(box(ctx))) == 8
    refs = ctx['session'].state['_private_results']
    refs[:] = [refs[0]] * results.MAX_RESULTS
    with pytest.raises(work.WorkLimitReached): results.remember(ctx['session'], dict(refs[0], candidate='new'))


def test_source_revocation_survives_prompt_window_and_withholds_answer(source_context, login):
    studio, actor, session, grant = source_context
    context = dict(studio=studio, actor=actor, session=session)
    query = succeeded_query(context, grant)
    ref, _, _ = disclosed(context, pins=[query.pk])
    for _ in range(4): disclosed(context)
    assert ref['candidate'] not in {e['provenance']['candidate'] for e in results.evidence(box(context))}
    session.transcript.append({'role': 'assistant', 'content': 'Dependent answer copied from earlier observations.'})
    session.save(update_fields=['state'])
    grant.users.clear()
    with pytest.raises(PermissionDenied): results.evidence(box(context))
    b = box(context); b.authorize = lambda args: None
    with pytest.raises(PermissionDenied): review.recheck(b)
    client = login(actor)
    url = reverse('studio-assistant-session', kwargs=dict(org_slug=studio.org.slug, studio_slug=studio.slug, session_id=session.pk))
    response = client.get(url)
    assert response.status_code == 403
    assert 'Dependent answer' not in response.content.decode()


def test_escaped_envelope_and_finite_numeric_fidelity(ctx):
    tables = [{'label': '\u0000' * 128, 'columns': ['value'], 'rows': [['\u0000' * 2048] for _ in range(4)]}]
    ref, _, _ = disclosed(ctx, tables=tables)
    result = results.read(ref, **ctx)
    assert len(results.encoded(result['data']).encode()) <= results.MAX_ENVELOPE
    assert result['data']['tables'][0]['rows'][0][0] == '\u0000' * 2048


def test_empty_result_cannot_be_claimed_as_zero(ctx):
    disclosed(ctx, tables=[{'label':'Empty observations','columns':['value'],'rows':[]}])
    entries = results.evidence(box(ctx))
    args = submission(entries[0])
    args['claims'][0]['expected'] = 0
    with pytest.raises(ValueError, match='empty results cannot become zero'):
        review._check_submission(args, state_for(), entries)


@pytest.mark.heavy
def test_provider_evidence_budget_counts_data_frame_escaping(ctx):
    tables = [{'label': 'Escaped observations', 'columns': ['value'], 'rows': [['<' * 2048] for _ in range(20)]}]
    ref, _, _ = disclosed(ctx, tables=tables)
    assert results.read(ref, **ctx)['data']['tables'] == tables
    # Raw JSON fits; its provider framing exceeds the independent prompt bound.
    assert len(results.encoded(tables).encode()) < results.MAX_PROMPT
    assert results.evidence(box(ctx)) == []
    assert 'exploratory-code-cells' not in review.prompt(state_for(), results.evidence(box(ctx)))['text']


def test_selected_chat_analysis_metadata_links_only_its_authorized_result(ctx, login):
    ref, item, _ = disclosed(ctx)
    session = ctx['session']
    session.transcript.append({'role': 'user', 'content': 'PRIVATE TRANSCRIPT SENTINEL'})
    session.save(update_fields=['state'])
    base = f'/s/{ctx["studio"].org.slug}/{ctx["studio"].slug}/api/assistant/sessions/{session.pk}'
    client = login(ctx['actor'])
    response = client.get(base + '/work')
    assert response.status_code == 200 and b'PRIVATE TRANSCRIPT SENTINEL' not in response.content
    output = response.json()['work'][0]
    assert output['id'] == str(item.pk) and output['output_kind'] == 'analysis'
    assert output['conversation'] == session.pk and output['label'].startswith('Analysis')
    assert output['preparation'] is None and output['preview_revision'] is None
    desc = results.descriptor(ref, studio=ctx['studio'], session=session)
    assert desc['work'] == str(item.pk)
    assert output['result_url'] == desc['result_url']
    result = client.get(output['result_url'])
    assert result.status_code == 200 and result.json()['tables'] == TABLES
    assert 'identity' not in result.json()
