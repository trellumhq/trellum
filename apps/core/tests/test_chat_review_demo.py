"""Guards for the explicit disposable scenario; never enables a live backend."""
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from django.core.exceptions import ImproperlyConfigured
from apps.core.demo_chat import data, scenario
from apps.assistant.tests.test_publication_admission import (  # noqa: F401
    ctx, installed_package, trusted_install,
)


def test_normal_settings_cannot_activate_simulation():
    with pytest.raises(ImproperlyConfigured, match='isolated review profile'):
        scenario.profile_guard()
    with pytest.raises(ImproperlyConfigured, match='isolated review profile'):
        scenario._install_receipt_decoder()


@pytest.mark.parametrize('project,db_name,accepted', [
    ('trellum-chat314-review', 'trellum_chat314_review', True),
    ('trellum-chat315-review', 'trellum_chat315_review', True),
    ('trellum-chat315-review', 'trellum_chat314_review', False),
    ('trellum-chat314-review', 'trellum_chat315_review', False),
    ('trellum-chat315-live-review', 'trellum_chat315_live_review', False),
    ('ordinary', 'ordinary', False),
])
def test_review_profiles_require_their_own_database(monkeypatch, project, db_name, accepted):
    monkeypatch.setattr(scenario, 'settings', SimpleNamespace(
        SETTINGS_MODULE='trellum_portal.settings.chat_review', DATA_DIR=Path('/data')))
    monkeypatch.setenv('TRELLUM_CHAT_REVIEW', project)
    monkeypatch.setenv('TRELLUM_DEMO_PROJECT', project)
    monkeypatch.setattr(scenario, 'connection', SimpleNamespace(settings_dict={'NAME': db_name, 'HOST': 'db'}))
    if accepted:
        scenario.profile_guard()
        monkeypatch.setenv('TRELLUM_DEMO_PROJECT', 'different')
    with pytest.raises(ImproperlyConfigured, match='isolated review profile'):
        scenario.profile_guard()


def test_simulation_app_is_absent_from_normal_settings(settings):
    assert 'apps.core.demo_chat.apps.ChatReviewConfig' not in settings.INSTALLED_APPS
    from apps.assistant import llm, analysis_receipts, preview_process
    assert llm.stream_turn is not scenario.stream
    assert analysis_receipts.decode.__module__ == 'apps.assistant.analysis_receipts'
    assert preview_process.render.__module__ == 'apps.assistant.preview_process'


def test_fixed_warehouse_totals_and_inline_tables_agree():
    frame = data.sales()
    assert len(frame) == 3600 and int(frame.revenue.sum()) == 864420 and int(frame.late.sum()) == 400
    tables = data.tables(frame)
    assert sum(row[1] for row in tables[0]['rows']) == len(frame)
    assert sum(row[2] for row in tables[0]['rows']) == sum(row[2] for row in tables[1]['rows']) == int(frame.revenue.sum())
    from trellum.preview import export_preview, validate_preview
    document = validate_preview(export_preview(data.context('Regional sales')))
    assert 'SIMULATION' in document['subtitle']


def test_publication_source_uses_same_fixed_layout_and_data():
    import inspect
    files = scenario.report_files('sales-example', 'Regional sales', north=True)
    by_name = {Path(f['path']).name: f['content'] for f in files}
    assert by_name['layout.py'] == inspect.getsource(data.compose)
    assert inspect.getsource(data.sales) in by_name['sample_data.py']
    assert "frame.region == 'North'" in by_name['generator.py']
    assert 'class SampleReport(BaseReport)' in by_name['generator.py']


def test_unsupported_code_and_external_requests_cannot_create_work(monkeypatch):
    session = SimpleNamespace(transcript=[], purpose='workspace')
    ctx = dict(session=session)
    monkeypatch.setattr(scenario, 'scoped', lambda box: ctx)
    from apps.assistant import turns
    monkeypatch.setattr(turns, 'checkpoint', lambda session: None)
    monkeypatch.setattr(scenario, 'candidate', lambda *a, **k: pytest.fail('Unexpected fixture admission'))
    for message in ('import os; print(sales)', 'SELECT revenue FROM customer', 'Deploy https://example.com/sales', 'write a poem'):
        events = list(scenario.stream(None, {}, message, toolbox=None))
        assert [e['type'] for e in events] == ['text_delta', 'done']
        assert 'unsupported' in events[0]['text'] and 'SIMULATION' in events[0]['text']


@pytest.mark.parametrize('purpose', ['report_qa', 'portal', None])
def test_nonworkspace_scenarios_never_admit_private_work(monkeypatch, purpose):
    from apps.assistant import turns
    session = SimpleNamespace(transcript=[], purpose=purpose)
    monkeypatch.setattr(scenario, 'scoped', lambda box: {'session': session})
    monkeypatch.setattr(turns, 'checkpoint', lambda session: None)
    monkeypatch.setattr(scenario, 'candidate', lambda *a, **k: pytest.fail('Private work outside Workspace'))
    for message in ('Create a sales report', 'Compare regional sales and channels'):
        events = list(scenario.stream(None, {}, message, toolbox=None))
        assert [e['type'] for e in events] == ['text_delta', 'done']
        assert 'SIMULATION' in events[0]['text']
        assert 'Workspace' in events[0]['text']


@pytest.mark.django_db
def test_seed_creates_workspace_welcome_without_relabeling_legacy(settings, monkeypatch, tmp_path):
    from apps.core.demo_chat.management.commands import chat_review
    from apps.assistant.models import AssistantSession
    settings.DATA_DIR = tmp_path
    monkeypatch.setattr(scenario, 'profile_guard', lambda: None)
    monkeypatch.setattr(chat_review, 'profile_guard', lambda: None)
    chat_review.Command().seed()
    sessions = list(AssistantSession.objects.all())
    assert len(sessions) == 2
    assert all(s.purpose == 'workspace' and not s.authoring_context['blocked'] for s in sessions)
    first = sessions[0]
    from apps.studios.repository_readiness import repository_ready
    assert repository_ready(first.studio)
    legacy = AssistantSession.objects.create(user=first.user, org=first.org, studio=first.studio,
        state={'transcript': [{'role': 'user', 'content': 'Historical conversation'}]})
    chat_review.Command().seed()
    legacy.refresh_from_db()
    assert legacy.purpose is None and legacy.transcript[0]['content'] == 'Historical conversation'
    assert AssistantSession.objects.count() == 3


def test_compose_is_dedicated_no_runner_socket_or_inherited_environment():
    import yaml
    root = Path(__file__).resolve().parents[3]
    compose = yaml.safe_load((root / 'scripts/demo/compose.chat-review.yml').read_text())
    assert set(compose['services']) == {'db', 'web', 'migrate', 'review-worker'}
    assert compose['networks']['review']['internal']
    assert compose['networks']['ingress']['driver_opts']['com.docker.network.bridge.enable_ip_masquerade'] == 'false'
    assert 'ingress' not in compose['services']['review-worker']['networks']
    assert 'ingress' not in compose['services']['db']['networks']
    assert '/var/run/docker.sock' not in json.dumps(compose)
    assert compose['services']['web']['env_file'] == '${TRELLUM_DEMO_ENV_FILE}'


@pytest.mark.django_db(transaction=True)
def test_review_worker_prepares_retention_without_activating_or_deleting(org, org_admin, login, settings, monkeypatch):
    from datetime import timedelta
    from unittest.mock import patch
    from apps.core.demo_chat.management.commands import chat_review
    from apps.assistant import private_preview, review_preparation, publication_operations, native_activation
    from apps.orgs import generated_retention, generated_retention_coordinator
    from apps.orgs.models import GeneratedRetentionImpact
    from apps.assistant import generated_data_retention

    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    client = login(org_admin)
    response = client.post(f'/orgs/{org.slug}/settings/generated-retention/change',
        {'retention_built_days': '7', 'retention_version': '0'}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 202
    job = GeneratedRetentionImpact.objects.get(org=org)

    class ThreeTicks:
        remaining = 3

        def is_set(self):
            return self.remaining == 0

        def set(self):
            self.remaining = 0

        def wait(self, _):
            self.remaining -= 1

    monkeypatch.setattr(chat_review, 'guard', lambda: None)
    monkeypatch.setattr(chat_review, 'threading', SimpleNamespace(Event=ThreeTicks))
    monkeypatch.setattr(chat_review, 'signal', SimpleNamespace(SIGTERM=15, SIGINT=2, signal=lambda *a: None))
    for module, method in ((private_preview, 'run_once'), (review_preparation, 'process_next'),
                           (publication_operations, 'process_next'), (native_activation, 'process_next')):
        monkeypatch.setattr(module, method, lambda: None)
    for module, method in ((generated_retention, 'activate'), (generated_retention_coordinator, 'tick'),
                           (generated_data_retention, 'sweep_page')):
        monkeypatch.setattr(module, method, lambda *a, **kw: pytest.fail('Review worker must not activate or clean data'))

    chat_review.Command().worker()
    assert client.get(response.json()['status_url']).json()['state'] == 'ready'
    assert client.post(f'/orgs/{org.slug}/settings/generated-retention/confirm',
        {'impact_id': str(job.pk), 'retention_version': '0', 'acknowledge_partial': 'on'},
        HTTP_X_TRELLUM_FORM='1').status_code == 200
    with patch('django.utils.timezone.now', return_value=job.effective_at + timedelta(seconds=1)):
        chat_review.Command().worker()
    org.refresh_from_db()
    assert org.pending_generated_retention and org.generated_retention_activation is None
    assert org.retention_built_days is None


@pytest.mark.django_db(transaction=True)
def test_scenario_persists_real_private_results_and_denies_other_user(studio, org_admin, member, monkeypatch):
    from apps.assistant.tests.repository_fixtures import ready_repo
    ready_repo(studio)
    from apps.assistant import (
        analysis_receipts, analysis_candidates, analysis_controller,
        candidate_access, private_results, turns,
    )
    from apps.assistant.models import AssistantSession
    from apps.assistant.analysis_models import AnalysisExecutionReceipt
    from django.core.exceptions import PermissionDenied
    from apps.core.request_access import actor_studio_access
    assert actor_studio_access(org_admin, studio).role == 'admin'
    from apps.orgs.models import OrgAssistantConfig
    OrgAssistantConfig.objects.create(org=studio.org, enabled=True, actions_enabled=True, provider='openai', model='synthetic', api_key='synthetic')
    session = AssistantSession.objects.create(studio=studio, org=studio.org, user=org_admin, purpose='workspace')
    assert turns.claim(session, 300)
    ctx = dict(studio=studio, actor=org_admin, session=session)
    monkeypatch.setattr(scenario, 'guard', lambda: None)  # only this test DB, never startup
    monkeypatch.setattr(scenario, 'profile_guard', lambda: None)
    monkeypatch.setattr(scenario, 'scoped', lambda toolbox: ctx)
    original = analysis_receipts.decode
    consumers = (analysis_receipts, analysis_candidates, analysis_controller,
                 candidate_access)
    # Preload every consumer, then exercise the actual startup binding. Register
    # the originals for restoration so this profile never leaks into other tests.
    for consumer in consumers:
        assert consumer.decode is original
        monkeypatch.setattr(consumer, 'decode', original)
    scenario._install_receipt_decoder()
    events = list(scenario.stream(None, session.state, 'Compare regional sales and channels', toolbox=None))
    assert events[0]['type'] == 'private_result'
    assert '864,420' in events[1]['text']
    turns.checkpoint(session, release=True)
    restored = AssistantSession.objects.get(pk=session.pk)
    ref = restored.state['_private_results'][0]
    result = private_results.read(ref, studio=studio, actor=org_admin, session=restored)
    assert len(result['data']['tables']) == 2
    assert restored.transcript[-1]['content'] == events[1]['text']
    with pytest.raises(PermissionDenied):
        private_results.read(ref, studio=studio, actor=member, session=restored)
    other = AssistantSession.objects.create(studio=studio, org=studio.org, user=org_admin)
    with pytest.raises(PermissionDenied):
        private_results.read(ref, studio=studio, actor=org_admin, session=other)
    encoded = AnalysisExecutionReceipt.objects.get().receipt
    ordinary = {key: value for key, value in encoded.items() if key != '_chat_review314'}
    for consumer in consumers:
        assert consumer.decode(encoded) == original(ordinary)
        with pytest.raises(PermissionDenied, match='marked synthetic receipts'):
            consumer.decode(ordinary)
        with pytest.raises(PermissionDenied, match='marked synthetic receipts'):
            consumer.decode(encoded | {'_chat_review314': 'wrong-profile'})
    with pytest.raises(TypeError, match='_chat_review314'):
        original(encoded)


@pytest.fixture
def synthetic_publication_native(ctx, trusted_install, monkeypatch):
    from apps.assistant import (
        analysis_receipts, analysis_candidates, analysis_controller,
        candidate_access, preview_process, turns,
    )
    from apps.assistant.analysis_models import AnalysisCandidate
    from apps.assistant.models import WorkRevision
    from apps.studios.models import StudioRepo
    from trellum.preview import export_preview
    from apps.orgs.models import OrgAssistantConfig
    OrgAssistantConfig.objects.create(org=ctx['studio'].org, enabled=True, actions_enabled=True,
                                      provider='openai', model='SIMULATION', api_key=scenario.MARKER)
    monkeypatch.setattr(scenario, 'guard', lambda: None)
    monkeypatch.setattr(scenario, 'profile_guard', lambda: None)
    monkeypatch.setattr(preview_process, '_command', scenario._preview_command)
    original = analysis_receipts.decode
    for consumer in (analysis_receipts, analysis_candidates, analysis_controller, candidate_access):
        monkeypatch.setattr(consumer, 'decode', original)
    scenario._install_receipt_decoder()
    assert turns.claim(ctx['session'], 300)
    ref, _ = scenario.candidate(ctx, 'report', export_preview(data.context('SIMULATION · Regional sales')),
                               scenario.report_files('fresh', 'SIMULATION · Regional sales'))
    turns.checkpoint(ctx['session'], release=True)
    revision = WorkRevision.objects.get(pk=ref['revision'])
    candidate = AnalysisCandidate.objects.get(revision=revision)
    repo = StudioRepo.objects.create(studio=ctx['studio'], repo_url='https://github.com/trellum-chat314-synthetic/never-publish.git',
                                    branch='main', auth_method='https_token', token=scenario.MARKER)
    return ctx, revision.work, revision, candidate, repo, None


@pytest.mark.django_db(transaction=True)
def test_synthetic_external_seams_complete_real_combined_flow(synthetic_publication_native, login, monkeypatch, settings):
    """Profile transports fabricate external evidence; HTTP/services are genuine."""
    import uuid
    from apps.assistant import remote_verify_process, publisher_process
    from apps.assistant.models import SourceDisclosureConfirmation
    from apps.assistant.publication_operation_models import PublicationOperation
    from apps.reports.native_models import NativeReportArtifact
    from apps.studios.models import StudioRepo
    from apps.core.demo_chat.management.commands import chat_review
    ctx, source, revision, _, repo, _ = synthetic_publication_native
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    StudioRepo.objects.filter(pk=repo.pk).update(
        repo_url='https://github.com/trellum-chat314-synthetic/never-publish.git',
        auth_method='https_token', token=scenario.MARKER)
    # Never install global adapters or relax production guards. Substitute the
    # disposable marker checks only inside this isolated test database.
    monkeypatch.setattr(scenario, 'guard', lambda: None)
    monkeypatch.setattr(chat_review, 'guard', lambda: None)
    monkeypatch.setattr(remote_verify_process, 'run', scenario.remote)
    monkeypatch.setattr(publisher_process, 'run', scenario.publish)
    client = login(ctx['actor'])
    studio = ctx['studio']
    api = f'/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{ctx["session"].pk}'
    response = client.post(api + f'/work/{source.pk}/review', {
        'revision': str(revision.pk), 'audience': 'private', 'operation_id': str(uuid.uuid4())}, content_type='application/json')
    assert response.status_code == 202, response.content
    command = chat_review.Command()
    review_url = api + '/review-operations/' + response.json()['operation_id']
    # The first tick handles the pane preview and verifies the destination.
    # The next tick renders the distinct preview bound to this review.
    command.publication_tick()
    waiting = client.get(review_url).json()
    assert (waiting['state'], waiting['remote_state']) == ('pending', 'success'), waiting
    command.publication_tick()
    review = client.get(review_url).json()
    assert review['state'] == 'done', review
    disclosure = client.get(api + '/reviews/' + review['review_id'] + '/disclosure').json()
    assert disclosure['dispatch_available']
    response = client.post(disclosure['publish_url'], {
        'operation_id': str(uuid.uuid4()), 'approval_token': disclosure['approval_token'],
        'policy': disclosure['policy'], 'acknowledged': True}, content_type='application/json')
    assert response.status_code == 202, response.content
    assert not SourceDisclosureConfirmation.objects.exists()
    assert not NativeReportArtifact.objects.exists()
    command.publication_tick()
    status = client.get(response.json()['status_url']).json()
    assert status['live'] and status['repository_saved'], status
    command.publication_tick()
    assert PublicationOperation.objects.count() == NativeReportArtifact.objects.count() == 1
    assert client.get(status['availability']['report_url']).status_code == 200


@pytest.mark.parametrize('transport', [scenario.remote, scenario.publish])
def test_synthetic_transports_reject_real_credentials(monkeypatch, transport):
    from django.core.exceptions import PermissionDenied
    monkeypatch.setattr(scenario, 'guard', lambda: None)
    with pytest.raises(PermissionDenied):
        transport({'token': 'not-the-synthetic-marker', 'url': 'https://github.com/example/real.git'}, alive=lambda: True)


def test_synthetic_report_and_sharing_help_are_explicitly_labeled(monkeypatch):
    from apps.assistant import turns
    session = SimpleNamespace(transcript=[], purpose='workspace')
    monkeypatch.setattr(scenario, 'scoped', lambda box: {'session': session})
    monkeypatch.setattr(turns, 'checkpoint', lambda session: None)
    captured = []
    def candidate(ctx, kind, payload, files, **kw):
        captured.append(payload)
        return {'work': 'synthetic'}, {'status': 'preview_preparing'}
    monkeypatch.setattr(scenario, 'candidate', candidate)
    events = list(scenario.stream(None, {}, 'Create a sales report', toolbox=None))
    assert 'SIMULATION' in events[1]['text'] and 'technical code is optional' in events[1]['text']
    assert 'SIMULATION' in captured[0].decode()
    assert 'exact-file review' not in events[1]['text']
    assert '“Report published” means SIMULATION only' in scenario.HELP
