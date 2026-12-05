"""Synthetic request/transport witnesses, never containment qualification."""
import copy
from dataclasses import replace
import json
import uuid

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection

from apps.assistant import agent_runs as runs, source_review as reviews, work
from apps.assistant.analysis_models import AnalysisCandidate, AnalysisExecutionReceipt as Record
from apps.assistant.analysis_controller import _request
from apps.assistant.analysis_receipts import decode, immutable
from apps.assistant.build_evidence import CONTRACT, verify, witness, witness_bytes
from apps.assistant.candidate_access import read_candidate
from apps.assistant.tests.test_analysis_controller import backend, ctx, source_context, succeeded_query  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate, installed_package  # noqa: F401
from apps.runner.analysis_backend import AnalysisError, Identity, Operation
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db(transaction=True)
@pytest.fixture(autouse=True)
def action_authority(assistant_config):
    assistant_config.actions_enabled = True
    assistant_config.save()


FILES = [{'path': 'reports/fresh/report.yaml', 'content': 'slug: fresh\nname: Synthetic\n'},
         {'path': 'reports/fresh/generator.py', 'content': 'from .nested.helper import TITLE\n'},
         {'path': 'reports/fresh/nested/helper.py', 'content': 'TITLE = "Synthetic helper"\n'}]


def admitted(ctx, backend, files=FILES, queries=()):
    w, r = work.create_work(files=files, source_query_ids=queries, **ctx)
    run, _ = runs.admit_run(w, r, kind='report', idempotency_key=str(uuid.uuid4()), **ctx)
    return w, r, run


def executed(ctx, backend, files=FILES, queries=()):
    w, r, run = admitted(ctx, backend, files, queries)
    assert backend[0].run_once(run, **ctx).code == 'succeeded'
    candidate = AnalysisCandidate.objects.get(run=run)
    return w, r, candidate


def review(ctx, w, r, candidate=None):
    StudioRepo.objects.get_or_create(studio=ctx['studio'], defaults={'repo_url': 'https://example.invalid/synthetic.git'})
    files = work.read_revision(w, r, **ctx)['files']
    return reviews.create_review(w, r, selected_paths=[f['path'] for f in files], slug='fresh',
        audience={'audience': 'private', 'grants': []}, candidate=candidate, **ctx)


def test_controller_request_adapter_and_encrypted_completed_witness(ctx, backend):
    w, r, run = admitted(ctx, backend)
    _, request, _ = _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
    assert request.operation is Operation.TRELLUM_BUILD_LAYOUT_V1
    assert request.report_directory == 'reports/fresh'
    assert [(f.path, f.data) for f in request.files] == [(f['path'], f['content'].encode()) for f in sorted(FILES, key=lambda f:f['path'])]
    assert request.sha256 != replace(request, report_directory='reports/other').sha256
    assert backend[0].run_once(run, **ctx).code == 'succeeded'
    candidate = AnalysisCandidate.objects.get(run=run)
    receipt = decode(Record.objects.get(pk=run.pk).receipt)
    assert receipt.execution_contract == CONTRACT
    assert candidate.byte_count == len(backend[1].output) + witness_bytes(candidate.content['build_request'])
    assert immutable(receipt) != immutable(replace(receipt, execution_contract=''))
    command = json.loads(next(c[2] for c in backend[1].calls if c[0][1].endswith('/command') and c[0][0] == 'POST'))
    assert command['argv'] == ['/opt/trellum/bin/python', '-I', '-m', 'trellum.preview.build',
                               '/analysis/input/reports/fresh', '--output', '/analysis/output/result.json']
    assert 'Synthetic helper' not in json.dumps(Record.objects.get(pk=run.pk).receipt)
    assert 'reports/fresh' not in json.dumps(Record.objects.get(pk=run.pk).receipt)
    with connection.cursor() as cursor:
        cursor.execute('SELECT content FROM assistant_analysiscandidate WHERE id=%s', [candidate.pk])
        raw = cursor.fetchone()[0]
    assert raw.startswith('enc$1$') and 'reports/fresh' not in raw
    row, _, _, _, payload = read_candidate(candidate, **ctx, content=True, max_bytes=2**20, kind='report')
    assert payload == backend[1].output
    snap = reviews.read_review(review(ctx, w, r, row), **ctx)['snapshot']
    assert snap['evidence']['build'] == 'native_preview_source_only'
    assert snap['evidence']['layout'] == 'preserved_report_directory_v1'
    assert snap['publishable'] is False


@pytest.mark.parametrize('change', ['path', 'hash', 'bytes', 'mixed', 'duplicate', 'order', 'operation', 'image', 'profile', 'directory', 'schema'])
def test_forged_or_malformed_private_witness_refuses(ctx, backend, change):
    _, r, candidate = executed(ctx, backend)
    receipt = decode(Record.objects.get(pk=candidate.run_id).receipt)
    value = copy.deepcopy(candidate.content['build_request'])
    if change == 'path': value['files'][0][0] = 'reports/other/generator.py'
    if change == 'hash': value['files'][0][1] = 'f' * 64
    if change == 'bytes': value['files'][0][2] += 1
    if change == 'mixed': value['files'].append(['reports/sibling/helper.py', 'a' * 64, 1])
    if change == 'duplicate': value['files'].append(value['files'][0])
    if change == 'order': value['files'].reverse()
    if change in ('operation', 'image', 'profile', 'directory'): value[change] = 'forged'
    if change == 'schema': value['schema'] = 2
    with pytest.raises(AnalysisError):
        verify(value, receipt, FILES)
    with pytest.raises(AnalysisError):
        verify(candidate.content['build_request'], replace(receipt, input_revision=uuid.uuid4()), FILES)


def test_snapshot_assistance_and_current_source_authority(source_context, backend, assistant_config):
    studio, actor, session, grant = source_context
    assistant_config.actions_enabled = True; assistant_config.save()
    ctx = dict(studio=studio, actor=actor, session=session)
    query = succeeded_query(ctx, grant)
    w, r, candidate = executed(ctx, backend, queries=[query.pk])
    row = review(ctx, w, r, candidate)
    evidence = reviews.read_review(row, **ctx)['snapshot']['evidence']
    assert evidence['build'] == 'native_preview_snapshot_assisted' and evidence['extra_inputs'] == 1
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        reviews.read_review(row, **ctx)
    with pytest.raises(PermissionDenied):
        read_candidate(candidate, **ctx, max_bytes=2**20)


def test_snapshot_presentation_is_bound_to_candidate_as_an_extra_input(ctx, backend, monkeypatch):
    from apps.assistant import table_reports
    from trellum.validation.private_preview import PRESENTATION_FILE

    snapshot = f"snapshots/{uuid.uuid4()}.json"
    monkeypatch.setattr(table_reports, 'mount_dataset', lambda *args, **kwargs: (
        snapshot, b'{"columns":["orders"],"rows":[[5]]}', b'{"events":[],"metrics":{}}',
    ))
    _, _, candidate = executed(ctx, backend)
    receipt = decode(Record.objects.get(pk=candidate.run_id).receipt)
    value = candidate.content['build_request']
    evidence = verify(value, receipt, FILES)
    assert evidence['build'] == 'native_preview_snapshot_assisted'
    assert evidence['extra_inputs'] == 2
    assert [f[0] for f in value['files'] if f[0].endswith('.json')] == [
        f'reports/fresh/{PRESENTATION_FILE}', snapshot,
    ]
    changed = copy.deepcopy(value)
    next(entry for entry in changed['files'] if entry[0].endswith(PRESENTATION_FILE))[1] = 'f' * 64
    with pytest.raises(AnalysisError):
        verify(changed, receipt, FILES)


def test_legacy_candidate_and_confirmed_review_cannot_upgrade(ctx, backend):
    w, r = work.create_work(files=FILES, **ctx)
    _, _, legacy = synthetic_candidate(ctx, revision=r, value=
        b'{"build":"native_preview_source_only","layout":"preserved_report_directory_v1"}')
    row = review(ctx, w, r, legacy)
    reviews.confirm_disclosure(row, displayed_digest=row.digest, **ctx)
    before = reviews.read_review(row, **ctx)
    assert before['confirmed'] and before['snapshot']['evidence']['build'] == 'exact_revision_only'
    run, _ = runs.admit_run(w, r, kind='report', idempotency_key='fresh-build', **ctx)
    assert backend[0].run_once(run, **ctx).code == 'succeeded'
    current = review(ctx, w, r, AnalysisCandidate.objects.get(run=run))
    assert current.digest != row.digest
    assert not reviews.read_review(current, **ctx)['confirmed']
    assert reviews.read_review(row, **ctx) == before
    # Missing descriptor safely decodes, and cannot attest preserved layout.
    stored = Record.objects.get(pk=legacy.run_id)
    value = dict(stored.receipt); value.pop('execution_contract')
    assert decode(value).execution_contract == ''


def test_changed_receipt_invalidates_existing_consent(ctx, backend):
    w, r, candidate = executed(ctx, backend)
    row = review(ctx, w, r, candidate)
    assert reviews.confirm_disclosure(row, displayed_digest=row.digest, **ctx)['confirmed']
    record = Record.objects.get(pk=candidate.run_id)
    changed = record.receipt | {'execution_contract': ''}
    Record.objects.filter(pk=record.pk).update(receipt=changed)
    result = reviews.read_review(row, **ctx)
    assert result['status'] == 'stale' and not result['confirmed']
    with pytest.raises(work.WorkError):
        reviews.confirm_disclosure(row, displayed_digest=row.digest, **ctx)


def test_witness_must_match_the_actual_request_and_revision(ctx, backend):
    w, r, candidate = executed(ctx, backend)
    receipt = decode(Record.objects.get(pk=candidate.run_id).receipt)
    _, request, _ = _request(candidate.run, receipt.identity, backend[0].config, (), ctx)
    assert witness(request, receipt) == candidate.content['build_request']
    with pytest.raises(AnalysisError):
        witness(replace(request, operation=Operation.TRELLUM_BUILD, report_directory=''), receipt)
    changed = [f | {'content': f['content'] + '# changed\n'} for f in FILES]
    with pytest.raises(AnalysisError):
        verify(candidate.content['build_request'], receipt, changed)
    r2 = work.append_revision(w, parent_revision=r, files=changed, **ctx)
    with pytest.raises(work.WorkError):
        review(ctx, w, r2, candidate)


@pytest.mark.parametrize('manifest,root', [('slug: alias\n', 'reports/fresh'),
    ('name: Historical\n', 'reports/fresh'), ('slug: fresh\n', 'private/fresh')])
def test_legacy_private_roots_and_mismatched_slug_keep_weaker_contract(ctx, backend, manifest, root):
    files = [dict(path=f['path'].replace('reports/fresh', root),
                  content=manifest if f['path'].endswith('report.yaml') else f['content']) for f in FILES]
    w, r, run = admitted(ctx, backend, files)
    _, request, _ = _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
    assert request.operation is Operation.TRELLUM_BUILD and request.report_directory == ''
    assert all(f.path.startswith('reports/report/') for f in request.files)
    assert backend[0].run_once(run, **ctx).code == 'succeeded'
    assert decode(Record.objects.get(pk=run.pk).receipt).execution_contract == ''
    assert type(AnalysisCandidate.objects.get(run=run).content) is list


@pytest.mark.heavy
def test_installed_fixed_build_at_request_directory_uses_relative_helper(ctx, backend, installed_package, tmp_path):
    # Only this checked-in synthetic fixture is run, never submitted user code.
    import subprocess
    from trellum.testing.test_preview_build import fixture
    from trellum.preview import validate_preview
    fixture_root = fixture(tmp_path / 'fixture')
    files = [{'path': 'reports/fresh/' + f.name, 'content': f.read_text()}
             for f in fixture_root.iterdir()]
    next(f for f in files if f['path'].endswith('report.yaml'))['content'] += 'slug: fresh\n'
    w, r, run = admitted(ctx, backend, files)
    _, request, _ = _request(run, Identity(run.pk, uuid.uuid4(), 1), backend[0].config, (), ctx)
    for item in request.files:
        target = tmp_path / 'input' / item.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.data)
    prefix, _ = installed_package
    output = tmp_path / 'result.json'
    result = subprocess.run([str(prefix / 'bin/python'), '-I', '-m', 'trellum.preview.build',
        str(tmp_path / 'input' / request.report_directory), '--output', str(output)],
        cwd=tmp_path, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode()
    doc = validate_preview(output.read_bytes())
    assert doc['sections'][0]['title'] == 'Relative helper'


@pytest.mark.parametrize('change', ['witness', 'legacy_envelope', 'receipt_descriptor'])
def test_forged_stored_evidence_never_gains_stronger_review(ctx, backend, change):
    w, r, candidate = executed(ctx, backend)
    if change == 'receipt_descriptor':
        record = Record.objects.get(pk=candidate.run_id)
        Record.objects.filter(pk=record.pk).update(receipt=record.receipt | {'execution_contract': 'unknown-v2'})
    else:
        content = copy.deepcopy(candidate.content)
        if change == 'witness': content['build_request']['files'][0][1] = '0' * 64
        if change == 'legacy_envelope': content = content['artifacts']
        # Simulate storage corruption, bypassing the immutable model deliberately.
        field = AnalysisCandidate._meta.get_field('content')
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_analysiscandidate SET content=%s WHERE id=%s',
                [field.get_db_prep_save(content, connection), candidate.pk])
    with pytest.raises(PermissionDenied):
        review(ctx, w, r, candidate)


def test_authorization_only_report_pin_is_source_only_and_evidence_erases(ctx, backend):
    from apps.assistant.authoring_access import report_pin
    from apps.reports.models import Report
    report = Report.objects.create(studio=ctx['studio'], slug='synthetic-origin')
    w, r = work.create_work(files=FILES, dependencies=[report_pin(report)], **ctx)
    run, _ = runs.admit_run(w, r, kind='report', idempotency_key='policy-only', **ctx)
    assert backend[0].run_once(run, **ctx).code == 'succeeded'
    candidate = AnalysisCandidate.objects.get(run=run)
    row = review(ctx, w, r, candidate)
    assert reviews.read_review(row, **ctx)['snapshot']['evidence']['build'] == 'native_preview_source_only'
    receipt = Record.objects.get(pk=run.pk).receipt
    assert receipt['execution_contract'] == CONTRACT and 'reports/' not in json.dumps(receipt)
    work.discard_work(w, **ctx)
    assert not AnalysisCandidate.objects.filter(pk=candidate.pk).exists()
    assert not Record.objects.filter(pk=run.pk).exists()  # terminal history has no cleanup purpose


def test_active_preserved_receipt_survives_erasure_for_cleanup_only(ctx, backend):
    from apps.assistant.models import AgentExecutionReservation
    w, r, run = admitted(ctx, backend)
    backend[2].confirm = False
    assert backend[0].run_once(run, **ctx).code == 'analysis_unconfirmed'
    work.discard_work(w, **ctx)
    assert not AnalysisCandidate.objects.filter(run_id=run.pk).exists()
    receipt = Record.objects.get(pk=run.pk).receipt
    assert receipt['execution_contract'] == CONTRACT and 'reports/' not in json.dumps(receipt)
    backend[2].confirm = True
    backend[0].conformance = None
    assert backend[0].recover()['confirmed'] == 1
    assert not AgentExecutionReservation.objects.filter(pk=run.pk).exists()


def test_witness_storage_is_charged_to_existing_private_quota(ctx, backend, settings):
    w, r, run = admitted(ctx, backend)
    # Source plus output alone would fit; the witness must be charged too.
    settings.TRELLUM_WORK_CHAT_BYTES = r.byte_count + len(backend[1].output)
    assert backend[0].run_once(run, **ctx).code == 'analysis_unconfirmed'
    assert not AnalysisCandidate.objects.filter(run=run).exists()


def test_preserved_report_history_remains_authorized_without_blob_loads(ctx, backend, login):
    from django.test.utils import CaptureQueriesContext
    from django.urls import reverse
    from apps.assistant import private_results

    _, _, candidate = executed(ctx, backend)
    row, revision, source, binding, _ = read_candidate(candidate, **ctx, max_bytes=2**20)
    private_results.remember(ctx['session'], private_results.reference(row, revision, source, binding))
    ctx['session'].save(update_fields=['state'])
    with CaptureQueriesContext(connection) as queries:
        private_results.check_history(ctx['session'], actor=ctx['actor'], studio=ctx['studio'])
    assert all('"content"' not in query['sql'] for query in queries)
    client = login(ctx['actor'])
    url = reverse('studio-assistant-session', kwargs=dict(org_slug=ctx['studio'].org.slug,
        studio_slug=ctx['studio'].slug, session_id=ctx['session'].pk))
    assert client.get(url).status_code == 200


@pytest.mark.parametrize('size', [0, -1, 65537])
def test_history_refuses_invalid_preserved_witness_accounting(ctx, backend, size):
    from apps.assistant import private_results

    _, _, candidate = executed(ctx, backend)
    row, revision, source, binding, _ = read_candidate(candidate, **ctx, max_bytes=2**20)
    private_results.remember(ctx['session'], private_results.reference(row, revision, source, binding))
    with connection.cursor() as cursor:
        cursor.execute('UPDATE assistant_analysiscandidate SET byte_count=%s WHERE id=%s',
            [candidate.manifest[0]['byte_count'] + size, candidate.pk])
    with pytest.raises(PermissionDenied):
        private_results.check_history(ctx['session'], actor=ctx['actor'], studio=ctx['studio'])


def test_expiry_retains_original_encrypted_input_witness(ctx, backend, monkeypatch):
    from datetime import timedelta
    from django.db import models
    from django.utils import timezone
    from apps.assistant import generated_data_retention as expiry, storage
    from apps.assistant.payload_tombstones import GeneratedDataExpired
    source, revision, candidate = executed(ctx, backend)
    witness = candidate.content['build_request']
    assert candidate.build_request_witness == witness
    with connection.cursor() as cursor:
        cursor.execute('SELECT build_request_witness FROM assistant_analysiscandidate WHERE id=%s', [candidate.pk])
        assert cursor.fetchone()[0].startswith('enc$1$')
    models.QuerySet.update(AnalysisCandidate.objects.filter(pk=candidate.pk), created_at=timezone.now() - timedelta(days=8))
    storage.release(ctx['session'], provider=True)
    policy = expiry.Policy('synthetic-witness', 7, timezone.now())
    monkeypatch.setattr(expiry, '_effective_policy', lambda org: policy)
    page = expiry.sweep_page(org_id=ctx['studio'].org_id)
    assert page['payload_rows'] == 1, page
    row = AnalysisCandidate.objects.get(pk=candidate.pk)
    assert row.content is None and row.build_request_witness == witness
    assert row.byte_count == candidate.byte_count and row.manifest == candidate.manifest
    with pytest.raises(GeneratedDataExpired):
        read_candidate(row, content=True, max_bytes=2**20, **ctx)


def test_legacy_contract_preserves_original_witness_before_expiry(ctx, backend, monkeypatch):
    from datetime import timedelta
    from django.db import models
    from django.utils import timezone
    from apps.assistant import generated_data_retention as expiry, storage
    _, _, candidate = executed(ctx, backend)
    models.QuerySet.update(AnalysisCandidate.objects.filter(pk=candidate.pk),
        created_at=timezone.now() - timedelta(days=8), build_request_witness=None)
    storage.release(ctx['session'], provider=True)
    # Keep the effective date fixed across the locked recheck.
    policy = expiry.Policy('synthetic-legacy', 7, timezone.now())
    monkeypatch.setattr(expiry, '_effective_policy', lambda org: policy)
    page = expiry.sweep_page(org_id=ctx['studio'].org_id)
    assert page['payload_rows'] == 1 and page['preserved_witnesses'] == 1, page
    row = AnalysisCandidate.objects.get(pk=candidate.pk)
    assert row.content is None and row.build_request_witness == candidate.content['build_request']
