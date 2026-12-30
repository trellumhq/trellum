# ruff: noqa: F811, RUF059
"""Synthetic trusted boundaries; PostgreSQL atomicity, never qualification."""
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import (
    output_evidence,
    preview_process,
    private_preview,
    remote_verify_process,
    review_preparation,
    work,
)
from apps.assistant import publication_admission as admission
from apps.assistant import remote_verification as remote
from apps.assistant import source_review as reviews
from apps.assistant.models import (
    AssistantSession,
    PublicationIntent,
    PublicationReceipt,
    SourceReview,
)
from apps.assistant.preview_models import PreparedPreview, PreviewPreparation
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer,
    installed_package,
    trusted_install,
)
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.test_build_evidence import (  # noqa: F401
    FILES,
    action_authority,
    executed,
)
from apps.assistant.tests.test_private_work import ctx, succeeded_query  # noqa: F401
from apps.assistant.tests.test_remote_verification import PROOF
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.reports.models import SourceQuarantine
from apps.studios.models import StudioRepo
from trellum.preview import export_preview
from trellum.testing.test_native_preview import synthetic_context

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def native(ctx, backend, fast_renderer):
    backend[1].output = export_preview(synthetic_context())
    repo = ready_repo(studio=ctx['studio'], repo_url='https://github.com/owner/repository.git', branch='main', auth_method='none')
    source, revision, candidate = executed(ctx, backend)
    preparation = private_preview.admit(candidate, idempotency_key='native', **ctx)
    assert private_preview.run_once()
    preparation.refresh_from_db()
    assert preparation.state == 'ready', preparation.message
    return ctx, source, revision, candidate, repo, preparation


def make_review(native, *, confirm=True, candidate=True, verification=True):
    ctx, source, revision, selected, repo, preparation = native
    paths = [f['path'] for f in FILES]
    check = None
    if verification:
        check = remote.admit(source, revision, selected_paths=paths, slug='fresh', idempotency_key=str(uuid.uuid4()), **ctx)
        with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
            remote.run_once(check, **ctx)
    row = reviews.create_review(source, revision, selected_paths=paths, slug='fresh',
        candidate=selected if candidate else None, verification=check,
        audience={'audience': 'private', 'grants': []}, **ctx)
    if confirm:
        assert reviews.confirm_disclosure(row, displayed_digest=row.digest, **ctx)['confirmed']
    return row


def admit(native, row, identity=None, **ctx):
    return admission.admit(row, displayed_digest=row.digest, identity=identity or uuid.uuid4(), **(native[0] | ctx))


def test_disconnect_refuses_publication_admission_and_resumed_permit(native):
    ctx, _, _, _, repo, _ = native
    review = make_review(native)
    intent = admit(native, review)
    StudioRepo.objects.filter(pk=repo.pk).update(verified_generation=None)

    assert admission.status(intent.pk, **ctx)["state"] == "unavailable"
    with pytest.raises(work.WorkError, match="Connect and initialize"):
        admit(native, review)
    assert PublicationIntent.objects.count() == 1


def test_native_contract_and_immutable_encrypted_atomic_admission(native):
    row = make_review(native)
    ctx = native[0]
    result = reviews.read_review(row, **ctx)
    assert result['snapshot']['schema'] == 3 and result['native_output_validated']
    assert result['confirmed'] and not result['publishable']
    output = result['snapshot']['native_output']
    assert output['contract'] == output_evidence.CONTRACT
    assert output['content_digest'] == PreparedPreview.objects.get(pk=output['output']).content_digest
    assert not PublicationIntent.objects.exists() and not SourceQuarantine.objects.exists()
    identity = uuid.uuid4()
    intent = admit(native, row, identity)
    assert admit(native, row, identity).pk == intent.pk
    assert PublicationReceipt.objects.count() == SourceQuarantine.objects.count() == PublicationIntent.objects.count() == 1
    receipt = PublicationReceipt.objects.get(pk=intent.pk)
    assert receipt.expected_parent == PROOF['base']
    assert receipt.quarantine_identity == SourceQuarantine.objects.get().pk
    assert 'attempted_commit' not in intent.content
    assert admission.status(identity, **ctx)['state'] == 'admitted'
    with connection.cursor() as cursor:
        cursor.execute('SELECT content FROM assistant_publicationintent WHERE id=%s', [intent.pk])
        assert cursor.fetchone()[0].startswith('enc$1$')
    for operation in (lambda: PublicationIntent.objects.filter(pk=intent.pk).update(digest='0'*64),
                      lambda: PublicationReceipt.objects.filter(pk=intent.pk).delete(), receipt.delete, receipt.save):
        with pytest.raises(ValidationError):
            operation()


@pytest.mark.parametrize('change', ['output_digest', 'output_content', 'output_bytes', 'output_candidate', 'output_revision',
    'output_binding', 'legacy_metadata', 'ready_only', 'cancel', 'delete', 'renderer', 'source', 'candidate', 'provenance'])
def test_bound_native_evidence_refuses_tampering_and_change(native, monkeypatch, change):
    ctx, source, revision, candidate, repo, preparation = native
    row = make_review(native)
    output = PreparedPreview.objects.get(preparation=preparation)
    columns = {'output_digest': ('content_digest', '0'*64), 'output_binding': ('binding', '0'*64),
               'output_bytes': ('byte_count', output.byte_count + 1), 'legacy_metadata': ('validation_contract', None)}
    if change in columns:
        column, value = columns[change]
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE assistant_preparedpreview SET {column}=%s WHERE id=%s', [value, output.pk])
    elif change == 'output_content':
        field = PreparedPreview._meta.get_field('content')
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_preparedpreview SET content=%s WHERE id=%s', [field.get_prep_value({'protocol': 1}), output.pk])
    elif change in ('output_candidate', 'output_revision'):
        # Another actual authorized revision/candidate, not a client identity.
        from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
        _, other_revision, other_candidate = synthetic_candidate(ctx)
        column = 'candidate_id' if change == 'output_candidate' else 'revision_id'
        value = other_candidate.pk if change == 'output_candidate' else other_revision.pk
        with connection.cursor() as cursor:
            cursor.execute(f'UPDATE assistant_preparedpreview SET {column}=%s WHERE id=%s', [value, output.pk])
    elif change == 'ready_only': PreviewPreparation.objects.filter(pk=preparation.pk).update(finished_at=None)
    elif change == 'cancel': private_preview.cancel(preparation.pk, **ctx)
    elif change == 'delete': PreviewPreparation.objects.filter(pk=preparation.pk).delete()
    elif change == 'renderer': monkeypatch.setattr(preview_process, 'installation', lambda: type('Installed', (), {'fingerprint': '0'*64})())
    elif change == 'source': work.append_revision(source, parent_revision=revision, files=FILES, **ctx)
    elif change == 'candidate':
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_analysiscandidate SET termination_report_sha256=%s WHERE id=%s', ['0'*64, candidate.pk])
    else:
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_analysiscandidate SET provenance=%s WHERE id=%s', ['[]', candidate.pk])
        # Empty lineage is valid for this synthetic source, so corrupt its source identity too.
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_workrevision SET source_hash=%s WHERE id=%s', ['0'*64, revision.pk])
    with pytest.raises((PermissionDenied, work.WorkError, ValueError)):
        admit(native, row)
    assert not PublicationIntent.objects.exists() and not PublicationReceipt.objects.exists() and not SourceQuarantine.objects.exists()


def test_legacy_review_and_consent_never_upgrade(native):
    ctx = native[0]
    old = make_review(native, candidate=False)
    before = reviews.read_review(old, **ctx)
    assert before['snapshot']['schema'] == 2 and before['confirmed']
    new = make_review(native)
    assert reviews.read_review(new, **ctx)['native_output_validated']
    assert reviews.read_review(old, **ctx) == before
    with pytest.raises(work.WorkError): admit(native, old)
    # New review of legacy prepared rows stays honestly unverified.
    with connection.cursor() as cursor:
        cursor.execute('UPDATE assistant_preparedpreview SET validation_contract=NULL, content_digest=NULL')
    missing = make_review(native)
    assert reviews.read_review(missing, **ctx)['snapshot']['schema'] == 2
    with pytest.raises(work.WorkError): admit(native, missing)


@pytest.mark.parametrize('change', ['consent', 'proof', 'config', 'config_back', 'actions', 'actor', 'chat', 'digest', 'missing_remote'])
def test_exact_current_authority_and_remote_contract(native, assistant_config, member, change):
    row = make_review(native, confirm=change != 'consent', verification=change != 'missing_remote')
    ctx, source, revision, candidate, repo, prep = native
    altered = {}
    if change == 'proof': remote.Verification.objects.all().update(fresh_until=timezone.now())
    elif change in ('config', 'config_back'):
        StudioRepo.objects.filter(pk=repo.pk).update(branch='other')
        if change == 'config_back': StudioRepo.objects.filter(pk=repo.pk).update(branch='main')
    elif change == 'actions': assistant_config.actions_enabled = False; assistant_config.save()
    elif change == 'actor': altered['actor'] = member
    elif change == 'chat': altered['session'] = AssistantSession.objects.create(user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])
    elif change == 'digest': row.digest = '0'*64
    with pytest.raises((PermissionDenied, work.WorkError)):
        admit(native, row, **altered)
    assert not PublicationReceipt.objects.exists() and not SourceQuarantine.objects.exists()


@pytest.mark.parametrize('failure', ['audit', 'quarantine_audit', 'receipt', 'intent', 'bytes', 'quota'])
def test_all_new_records_rollback_together(native, monkeypatch, failure):
    row = make_review(native)
    if failure == 'audit': monkeypatch.setattr(admission, 'audit_system', lambda *a, **k: None)
    elif failure == 'quarantine_audit': monkeypatch.setattr('apps.core.audit.audit_system', lambda *a, **k: None)
    elif failure in ('receipt', 'intent'):
        model = PublicationReceipt if failure == 'receipt' else PublicationIntent
        monkeypatch.setattr(model.objects, 'create', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('synthetic persistence failure')))
    elif failure == 'bytes': monkeypatch.setattr(admission, 'MAX_BYTES', 1)
    else: monkeypatch.setattr(admission, 'MAX_PENDING', 0)
    with pytest.raises((work.WorkError, ValueError, RuntimeError)):
        admit(native, row)
    assert not PublicationIntent.objects.exists() and not PublicationReceipt.objects.exists() and not SourceQuarantine.objects.exists()


@pytest.mark.parametrize('event', ['cancel', 'expire', 'review', 'work', 'session', 'account', 'tenant', 'repository'])
def test_permanent_receipt_fence_cannot_revive_erased_approval(native, event):
    row = make_review(native)
    ctx, source, revision, candidate, repo, prep = native
    intent = admit(native, row)
    receipt = PublicationReceipt.objects.get(pk=intent.pk)
    if event == 'cancel': admission.cancel(intent.pk, **ctx)
    elif event == 'expire':
        with patch('django.utils.timezone.now', return_value=timezone.now()+timedelta(minutes=6)):
            assert admission.status(intent.pk, **ctx)['state'] == 'expired'
            assert admission.purge_expired() == 1
    elif event == 'review': reviews.cancel_review(row, **ctx)
    elif event == 'work': work.discard_work(source, **ctx)
    elif event == 'session': ctx['session'].delete()
    elif event == 'account': ctx['actor'].delete()
    elif event == 'tenant': ctx['studio'].org.delete()
    else:
        repo.delete()
        ready_repo(studio=ctx['studio'], repo_url='https://github.com/owner/repository.git', branch='main', auth_method='none')
    assert PublicationReceipt.objects.get(pk=intent.pk).intent_digest == receipt.intent_digest
    assert SourceQuarantine.objects.filter(pk=receipt.quarantine_identity).exists()
    assert not any(f.is_relation for f in PublicationReceipt._meta.fields)
    with pytest.raises((PermissionDenied, work.WorkError, StudioRepo.DoesNotExist)):
        admit(native, row, intent.pk)
    assert PublicationReceipt.objects.count() == 1


def test_identity_conflicts_scope_and_outer_transaction(native):
    row = make_review(native)
    intent = admit(native, row)
    with pytest.raises(work.WorkError): admit(native, row)
    other = make_review(native)
    with pytest.raises(work.WorkError): admit(native, other, intent.pk)
    with pytest.raises(work.WorkError), transaction.atomic(): admit(native, row, intent.pk)
    admission.cancel(intent.pk, **native[0])
    with pytest.raises(PermissionDenied): admission.status(intent.pk, **native[0])
    with pytest.raises(PermissionDenied): admit(native, row, intent.pk)


def test_automatic_review_waits_for_exact_durable_preparation(native):
    ctx, source, revision, candidate, repo, prep = native
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    preview_id = operation.request['preview_preparation']
    assert preview_id and preview_id != str(prep.pk)
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        review_preparation.process_next()
    operation.refresh_from_db()
    assert operation.state == 'pending' and not SourceReview.objects.exists()
    assert private_preview.run_once()
    review_preparation.complete(operation.pk, **ctx)
    operation.refresh_from_db()
    result = reviews.read_review(operation.review_id, **ctx)
    assert result['snapshot']['native_output']['preparation'] == preview_id
    assert result['native_output_validated'] and not result['confirmed'] and not result['publishable']
    assert not PublicationReceipt.objects.exists() and not SourceQuarantine.objects.exists()


def test_snapshot_assisted_validation_stays_private(source_context, backend, assistant_config, fast_renderer):
    studio, actor, session, grant = source_context
    ctx = {'studio': studio, 'actor': actor, 'session': session}
    query = succeeded_query(ctx, grant)
    backend[1].output = export_preview(synthetic_context())
    repo = ready_repo(studio=studio, repo_url='https://github.com/owner/repository.git', auth_method='none')
    source, revision, candidate = executed(ctx, backend, queries=[query.pk])
    prep = private_preview.admit(candidate, idempotency_key='assisted', **ctx)
    private_preview.run_once()
    native = ctx, source, revision, candidate, repo, prep
    row = make_review(native)
    current = reviews.read_review(row, **ctx)
    assert current['native_output_validated'] and current['confirmed']
    assert current['snapshot']['evidence']['build'] == 'native_preview_snapshot_assisted'
    with pytest.raises(work.WorkError): admit(native, row)
    grant.users.clear()
    with pytest.raises(PermissionDenied): reviews.read_review(row, **ctx)
    assert not PublicationReceipt.objects.exists()


def test_later_output_cannot_change_confirmed_snapshot(native):
    row = make_review(native)
    before = reviews.read_review(row, **native[0])
    job = private_preview.admit(native[3], idempotency_key='later-output', **native[0])
    private_preview.run_once()
    after = reviews.read_review(row, **native[0])
    assert before == after and before['confirmed']
    new = make_review(native)
    assert new.digest != row.digest
    assert new.content['native_output']['preparation'] == str(job.pk)


def test_no_existing_adapter_imports_or_invokes_admission():
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[3]
    for area in ('apps/assistant', 'apps/runner'):
        for path in (root / area).rglob('*.py'):
            if 'tests' in path.parts or path.name in ('publication_admission.py', 'publisher.py'):
                continue
            if path.name in ('publication_flows.py', 'publication_flow_views.py', 'disclosure_approval.py'):
                tree = ast.parse(path.read_text())
                calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                         and ast.unparse(node.func) in ('admission.admit', 'admission._admit')]
                assert len(calls) == (1 if path.name == 'publication_flows.py' else 0)
                if calls:
                    publish = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'publish')
                    assert calls[0] in list(ast.walk(publish))
                    assert ast.unparse(calls[0].func) == 'admission._admit'
                    assert {'_browser', '_approval', '_approve'} <= {kw.arg for kw in calls[0].keywords}
                if path.name == 'publication_flow_views.py':
                    publish = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'publish')
                    decorators = {ast.unparse(node) for node in publish.decorator_list}
                    assert {'require_POST', '_session_only', '_private', 'require_studio_role(roles.DEVELOPER)'} <= decorators
                    assert sum(isinstance(node, ast.Call) and ast.unparse(node.func) == 'flows.publish'
                               for node in ast.walk(tree)) == 1
                if path.name == 'disclosure_approval.py':
                    imports = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                               and node.module == 'publication_admission']
                    assert len(imports) == 1 and [alias.name for alias in imports[0].names] == ['_identity']
                continue
            if path.name in ('publication_views.py', 'publication_operations.py'):
                tree = ast.parse(path.read_text())
                calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                         and ast.unparse(node.func) == 'admission.admit']
                assert len(calls) == (1 if path.name == 'publication_views.py' else 0)
                if calls:
                    publish = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'publish')
                    assert calls[0] in list(ast.walk(publish))
                    assert any(isinstance(node, ast.Name) and node.id == 'require_POST' for node in publish.decorator_list)
                continue
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    assert 'publication_admission' not in ast.unparse(node), str(path)


@pytest.mark.heavy
@pytest.mark.parametrize('competitor', ['copy', 'claim', 'admission'])
def test_session_locks_cover_actual_outer_commit(native, monkeypatch, competitor):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections

    from apps.reports import quarantine
    from apps.runner.gitsync import studio_sync_lock
    row = make_review(native)
    ctx = native[0]
    identity = uuid.uuid4()
    committing, release = Event(), Event()
    def first():
        db = connections['default']
        actual_commit = db.commit
        def held_commit():
            committing.set()
            assert release.wait(15), 'test did not release commit'
            actual_commit()
        db.commit = held_commit
        try:
            return admit(native, row, identity).pk
        finally:
            db.commit = actual_commit
            db.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first)
        try:
            assert committing.wait(15), 'admission never reached commit'
            # Uncommitted intent/fence are invisible, but both session locks hold.
            assert not PublicationReceipt.objects.exists() and not SourceQuarantine.objects.exists()
            with studio_sync_lock(ctx['studio'].pk) as acquired:
                assert not acquired
            if competitor == 'copy':
                with pytest.raises(quarantine.QuarantineBusy), quarantine.safety_lock(ctx['studio'].pk):
                    pytest.fail('copy entered before admission commit')
            elif competitor == 'claim':
                with pytest.raises(quarantine.QuarantineBusy), transaction.atomic():
                    quarantine.admission_lock(ctx['studio'].pk)
            else:
                with pytest.raises(quarantine.QuarantineBusy):
                    admit(native, row)
            # Other studios retain their ordinary admission lock.
            with transaction.atomic():
                quarantine.admission_lock(ctx['studio'].pk + 100000)
        finally:
            release.set()
        assert future.result(timeout=15) == identity
    assert PublicationReceipt.objects.count() == SourceQuarantine.objects.count() == 1
    with pytest.raises((work.WorkError, ValueError)):
        admit(native, row)
    with pytest.raises(PermissionDenied): quarantine.deny(ctx['studio'], 'fresh')
    quarantine.deny(ctx['studio'], 'ordinary')


@pytest.mark.parametrize('verified_remote', [False, True])
def test_historical_candidate_reviews_keep_exact_schema_and_consent(native, verified_remote):
    ctx, _source, _revision, candidate, _repo, prep = native
    PreviewPreparation.objects.filter(pk=prep.pk).delete()
    old = make_review(native, verification=verified_remote)
    before = reviews.read_review(old, **ctx)
    assert before['snapshot']['schema'] == (2 if verified_remote else 1)
    assert before['snapshot']['evidence']['build'] == 'native_preview_source_only'
    newprep = private_preview.admit(candidate, idempotency_key='new-validation', **ctx)
    assert private_preview.run_once()
    newer = make_review(native, verification=verified_remote)
    assert newer.content['schema'] == 3
    assert newer.content['native_output']['preparation'] == str(newprep.pk)
    assert reviews.read_review(old, **ctx) == before
    with pytest.raises(work.WorkError): admit(native, old)


def test_output_serialization_and_hashing_precede_mutation_locks(native, monkeypatch):
    original = work.digest
    checked = []
    def digest(value):
        if isinstance(value, dict) and 'html' in value:
            assert not connection.in_atomic_block
            checked.append(True)
        return original(value)
    monkeypatch.setattr(work, 'digest', digest)
    job = private_preview.admit(native[3], idempotency_key='hash-before-lock', **native[0])
    private_preview.run_once()
    assert PreparedPreview.objects.filter(preparation=job).exists()
    row = make_review(native)
    admit(native, row)
    assert len(checked) >= 3


def test_source_only_inherited_report_authority_is_rechecked(ctx, backend, fast_renderer):
    from apps.assistant import agent_runs
    from apps.assistant.analysis_models import AnalysisCandidate
    from apps.assistant.authoring_access import report_pin
    from apps.reports.models import Report
    origin = Report.objects.create(studio=ctx['studio'], slug='ordinary-origin')
    backend[1].output = export_preview(synthetic_context())
    source, revision = work.create_work(files=FILES, dependencies=[report_pin(origin)], **ctx)
    run, _ = agent_runs.admit_run(source, revision, kind='report', idempotency_key='inherited', **ctx)
    assert backend[0].run_once(run, **ctx).code == 'succeeded'
    candidate = AnalysisCandidate.objects.get(run=run)
    repo = ready_repo(studio=ctx['studio'], repo_url='https://github.com/owner/repository.git', auth_method='none')
    prep = private_preview.admit(candidate, idempotency_key='inherited-native', **ctx)
    private_preview.run_once()
    native = ctx, source, revision, candidate, repo, prep
    row = make_review(native)
    intent = admit(native, row)
    origin.delete()
    with pytest.raises(PermissionDenied): admission.status(intent.pk, **ctx)
    with pytest.raises(PermissionDenied): admit(native, row, intent.pk)
    assert PublicationReceipt.objects.filter(pk=intent.pk).exists() and SourceQuarantine.objects.exists()


def test_unreadable_output_is_reviewable_without_validation(native):
    with connection.cursor() as cursor:
        cursor.execute('UPDATE assistant_preparedpreview SET content=%s', ['enc$1$invalid'])
    row = make_review(native)
    result = reviews.read_review(row, **native[0])
    assert result['confirmed'] and not result['native_output_validated']
    assert result['snapshot']['schema'] == 2
    with pytest.raises(work.WorkError): admit(native, row)


@pytest.mark.parametrize('column,value', [('expected_parent', '0'*40), ('manifest_digest', '0'*64),
    ('configuration_generation', 999), ('quarantine_generation', 999)])
def test_receipt_binding_corruption_never_reports_current_admission(native, column, value):
    row = make_review(native)
    intent = admit(native, row)
    with connection.cursor() as cursor:
        cursor.execute(f'UPDATE assistant_publicationreceipt SET {column}=%s WHERE id=%s', [value, intent.pk])
    assert admission.status(intent.pk, **native[0])['state'] == 'unavailable'
    with pytest.raises(work.WorkError): admit(native, row, intent.pk)
    assert PublicationReceipt.objects.count() == SourceQuarantine.objects.count() == 1


def test_automatic_failed_exact_preparation_keeps_review_unverified(native, monkeypatch):
    ctx, source, revision, _candidate, _repo, _prep = native
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    def failed(*args, **kwargs):
        raise preview_process.PreviewUnavailable('Synthetic unsupported native content.')
    monkeypatch.setattr(preview_process, 'render', failed)
    assert private_preview.run_once()
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        review_preparation.process_next()
    operation.refresh_from_db()
    assert operation.state == 'done'
    result = reviews.read_review(operation.review_id, **ctx)
    assert result['snapshot']['schema'] == 2 and not result['native_output_validated']
    assert result['snapshot']['evidence']['build'] == 'native_preview_source_only'
    assert not result['publishable'] and not PublicationReceipt.objects.exists()


def test_automatic_review_rechecks_output_when_preparation_finishes_during_resolution(native):
    ctx, source, revision, _candidate, _repo, _existing = native
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    preview_id = operation.request['preview_preparation']
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        remote.run_once(operation.verification_id, **ctx)
    resolve = output_evidence.for_candidate

    def finish_after_read(*args, **kwargs):
        result = resolve(*args, **kwargs)
        assert result is None
        assert private_preview.run_once()
        assert PreviewPreparation.objects.get(pk=preview_id).state == 'ready'
        return result

    with patch.object(output_evidence, 'for_candidate', side_effect=finish_after_read):
        review_preparation.complete(operation.pk, **ctx)
    operation.refresh_from_db()
    assert operation.state == 'pending' and operation.review_id is None
    review_preparation.complete(operation.pk, **ctx)
    operation.refresh_from_db()
    result = reviews.read_review(operation.review_id, **ctx)
    assert operation.state == 'done' and result['native_output_validated']
    assert result['snapshot']['native_output']['preparation'] == preview_id


def test_automatic_review_finishes_without_validation_when_ready_output_is_invalid(native):
    ctx, source, revision, _candidate, _repo, _existing = native
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    preview_id = operation.request['preview_preparation']
    assert private_preview.run_once()
    output = PreparedPreview.objects.get(preparation_id=preview_id)
    with connection.cursor() as cursor:
        cursor.execute('UPDATE assistant_preparedpreview SET content=%s WHERE id=%s', ['enc$1$invalid', output.pk])
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        assert review_preparation.process_next()
    operation.refresh_from_db()
    assert operation.state == 'done'
    result = reviews.read_review(operation.review_id, **ctx)
    assert not result['native_output_validated'] and not result['publishable']
    assert result['snapshot']['schema'] == 2


def test_review_cancellation_removes_only_its_queued_preview(native):
    from apps.assistant.preview_models import PreviewReservation
    ctx, source, revision, _candidate, _repo, existing = native
    private_preview.keep(existing.pk, **ctx)
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    preview_id = operation.request['preview_preparation']
    assert PreviewReservation.objects.filter(pk=preview_id, started=False).exists()
    review_preparation.cancel(operation.pk, **ctx)
    assert PreviewPreparation.objects.get(pk=preview_id).state == 'cancelled'
    assert not PreviewReservation.objects.filter(pk=preview_id).exists()
    assert not private_preview.run_once()
    assert private_preview.deliver(existing.pk, **ctx)['preparation'] == str(existing.pk)
    source.refresh_from_db()
    assert source.kept_preview_id == PreparedPreview.objects.get(preparation=existing).pk


@pytest.mark.parametrize('failure', ['collision', 'authority'])
def test_failed_review_cancels_pending_preview_without_new_authority(native, assistant_config, failure):
    from apps.assistant.preview_models import PreviewReservation
    ctx, source, revision, _candidate, _repo, existing = native
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    preview_id = operation.request['preview_preparation']
    if failure == 'authority':
        assistant_config.actions_enabled = False
        assistant_config.save()
    with patch.object(remote_verify_process, 'run', return_value={'state': 'collision'}) as verifier:
        assert review_preparation.process_next()
    assert verifier.call_count == (0 if failure == 'authority' else 1)
    operation.refresh_from_db()
    assert operation.state == ('stale' if failure == 'authority' else 'collision')
    assert PreviewPreparation.objects.get(pk=preview_id).state == 'cancelled'
    assert not PreviewReservation.objects.filter(pk=preview_id).exists()
    assert PreviewPreparation.objects.get(pk=existing.pk).state == 'ready'


def test_corrupt_review_binding_cannot_cancel_preview_or_prevent_review_erasure(native):
    ctx, source, revision, _candidate, _repo, existing = native
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    preview_id = operation.request['preview_preparation']
    with connection.cursor() as cursor:
        cursor.execute('UPDATE assistant_reviewpreparation SET digest=%s WHERE id=%s', ['0'*64, operation.pk])
    with patch.object(remote_verify_process, 'run', side_effect=AssertionError('No verification with a corrupt binding')):
        assert review_preparation.process_next()
    operation.refresh_from_db()
    assert operation.state == 'stale'
    review_preparation.cancel(operation.pk, **ctx)
    operation.refresh_from_db()
    assert operation.state == 'cancelled'
    assert PreviewPreparation.objects.get(pk=preview_id).state == 'accepted'
    assert PreviewPreparation.objects.get(pk=existing.pk).state == 'ready'


@pytest.mark.parametrize('reaped', [False, True])
def test_review_cancellation_fences_running_preview_until_exact_stop(native, monkeypatch, reaped):
    from apps.assistant.preview_models import PreviewReservation
    from trellum.preview.worker import prepare
    ctx, source, revision, _candidate, _repo, existing = native
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    preview_id = operation.request['preview_preparation']

    def render(payload, installed, *, alive, supervision, max_output):
        supervision.may_be_running = True
        review_preparation.cancel(operation.pk, **ctx)
        assert PreviewReservation.objects.filter(pk=preview_id, started=True).exists()
        assert not alive()
        supervision.may_be_running = not reaped  # Synthetic exact-stop authority.
        return prepare(payload)  # A late successful result must still be refused.

    monkeypatch.setattr(preview_process, 'render', render)
    assert private_preview.run_once()
    assert PreviewPreparation.objects.get(pk=preview_id).state == 'cancelled'
    assert not PreparedPreview.objects.filter(preparation_id=preview_id).exists()
    assert PreviewReservation.objects.filter(pk=preview_id).exists() is (not reaped)
    assert PreviewPreparation.objects.get(pk=existing.pk).state == 'ready'


@pytest.mark.parametrize('erase_review', [False, True])
def test_review_erasure_preserves_finished_private_preview_after_source_revocation(
        source_context, backend, assistant_config, fast_renderer, erase_review):
    studio, actor, session, grant = source_context
    ctx = {'studio': studio, 'actor': actor, 'session': session}
    query = succeeded_query(ctx, grant)
    backend[1].output = export_preview(synthetic_context())
    ready_repo(studio=studio, repo_url='https://github.com/owner/repository.git', auth_method='none')
    source, revision, candidate = executed(ctx, backend, queries=[query.pk])
    operation = review_preparation.admit(source, revision, audience='private', identity=uuid.uuid4(), **ctx)
    preview_id = operation.request['preview_preparation']
    assert private_preview.run_once()
    with patch.object(remote_verify_process, 'run', return_value={'state': 'success', 'proof': PROOF}):
        review_preparation.process_next()
    operation.refresh_from_db()
    assert operation.review_id is not None
    grant.users.clear()
    assistant_config.actions_enabled = False
    assistant_config.save()
    if erase_review:
        reviews.cancel_review(operation.review_id, **ctx)
    else:
        review_preparation.cancel(operation.pk, **ctx)
    assert PreviewPreparation.objects.get(pk=preview_id).state == 'ready'
    assert not SourceReview.objects.filter(pk=operation.review_id).exists()
    assert work.PrivateWork.objects.filter(pk=source.pk).exists()
