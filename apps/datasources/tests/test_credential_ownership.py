"""Credential drafts and saves have one explicitly authorized owner."""
import pytest
from apps.core import roles
from apps.datasources.models import DataSource, RepoDataSource
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db

@pytest.fixture
def setup(org, studio, member):
    StudioMembership.objects.create(user=member, studio=studio, role=roles.ADMIN)
    decl = RepoDataSource.objects.create(studio=studio, name='warehouse', type='postgres', config={'host': 'repo-host'})
    shared = DataSource.objects.create(org=org, name=decl.name, type=decl.type, credentials={'user': 'shared-user', 'password': 'shared-secret'})
    return decl, shared

@pytest.mark.parametrize('action', ['configure', 'save', 'test_draft', 'remove_credentials'])
def test_forged_shared_target_never_falls_back(login, member, org, studio, setup, action):
    base = f'/s/{org.slug}/{studio.slug}/settings/datasources'
    url = base if action == 'configure' else base + '/warehouse/edit'
    response = login(member).post(url, {'action': action, 'name': 'warehouse', 'org_level': '1'}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 403
    assert not DataSource.objects.filter(studio=studio).exists()

@pytest.mark.parametrize('action', ['configure', 'save', 'test_draft'])
def test_first_local_blank_is_rejected(login, member, org, studio, setup, action, monkeypatch):
    monkeypatch.setattr('apps.datasources.views.run_state_check', lambda *a, **k: (True, 'ok'))
    base = f'/s/{org.slug}/{studio.slug}/settings/datasources'
    response = login(member).post(base if action == 'configure' else base + '/warehouse/edit', {'action': action, 'name': 'warehouse'}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 400
    assert not DataSource.objects.filter(studio=studio).exists()
    assert b'shared-secret' not in response.content

@pytest.mark.parametrize('forgery', [{'org_level': '1'}, {'scope': 'org'}])
@pytest.mark.parametrize('action', ['configure', 'save', 'test_draft', 'remove_credentials'])
def test_scope_forgery_cannot_change_existing_local(login, member, org, studio, setup, forgery, action):
    local = DataSource.objects.create(studio=studio, name='warehouse', type='postgres', credentials={'user': 'local-user', 'password': 'local-secret'})
    base = f'/s/{org.slug}/{studio.slug}/settings/datasources'
    response = login(member).post(base if action == 'configure' else base + '/warehouse/edit', {'action': action, 'name': local.name, **forgery}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 403
    local.refresh_from_db()
    assert local.credentials['password'] == 'local-secret'

@pytest.mark.parametrize('shared_target', [False, True])
def test_own_credentials_required_then_blanks_retain_same_owner(login, org_admin, org, studio, setup, shared_target):
    decl, shared = setup
    if shared_target:
        shared.delete()  # first shared row can be created from the declaration context
    url = f'/s/{org.slug}/{studio.slug}/settings/datasources/warehouse/edit'
    client = login(org_admin)
    target = {'org_level': '1'} if shared_target else {}
    response = client.post(url, {'action': 'save', 'user': 'own-user', 'password': 'own-secret', **target}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 200
    ds = DataSource.objects.get(org=org, name=decl.name) if shared_target else DataSource.objects.get(studio=studio, name=decl.name)
    assert ds.credentials == {'user': 'own-user', 'password': 'own-secret'}
    response = client.post(url, {'action': 'save', **target}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 200
    ds.refresh_from_db()
    assert ds.credentials == {'user': 'own-user', 'password': 'own-secret'}
    assert ds.config.get('host') is None  # declaration continues to own connection fields

@pytest.mark.parametrize('target_studio_fixture', ['studio2', 'other_studio'])
def test_other_studio_and_org_targets_denied(login, member, setup, request, target_studio_fixture):
    target = request.getfixturevalue(target_studio_fixture)
    RepoDataSource.objects.create(studio=target, name='warehouse', type='postgres', config={'host': 'other-host'})
    response = login(member).post(f'/s/{target.org.slug}/{target.slug}/settings/datasources/warehouse/edit', {'action': 'save', 'user': 'injected', 'password': 'injected'}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code in {403, 404}
    assert not DataSource.objects.filter(studio=target).exists()

@pytest.mark.parametrize('mode,creds', [('bearer', {'access_token': 'local-token'}), ('basic', {'user': 'local-user', 'password': 'local-password'}), ('none', {})])
def test_http_first_local_draft_and_save(login, member, org, studio, setup, monkeypatch, mode, creds):
    decl, shared = setup
    decl.type = 'http_api'
    decl.config = {'base_url': 'https://api.example.test/v1', 'auth_mode': mode}
    decl.save()
    shared.type = 'http_api'
    shared.credentials = {'access_token': 'shared-token', 'user': 'shared-user', 'password': 'shared-secret'}
    shared.save()
    from apps.datasources.status import binding_state
    from apps.datasources.testing import draft_revision
    def probe(candidate):
        assert candidate.credentials == (creds or {})
        assert candidate.config['base_url'] == decl.config['base_url']
        return True, 'ok'
    monkeypatch.setattr('apps.datasources.testing.test_datasource', probe)
    url = f'/s/{org.slug}/{studio.slug}/settings/datasources/warehouse/edit'
    client = login(member)
    response = client.post(url, {'action': 'test_draft', 'revision': draft_revision(binding_state(shared, studio)), **creds}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 200 and response.json()['ok']
    assert not DataSource.objects.filter(studio=studio).exists()
    response = client.post(url, {'action': 'save', **creds}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 200
    local = DataSource.objects.get(studio=studio, name=decl.name)
    assert (local.credentials or {}) == creds


def test_http_changed_endpoint_requires_fresh_credentials(login, member, org, studio, setup):
    decl, _ = setup
    decl.type = 'http_api'
    decl.config = {'base_url': 'https://new.example.test', 'auth_mode': 'bearer'}
    decl.save()
    DataSource.objects.create(studio=studio, name=decl.name, type='http_api', credentials={'access_token': 'old-token'}, config={'credential_binding': {'origin': 'https://old.example.test:443', 'auth_mode': 'bearer'}})
    response = login(member).post(f'/s/{org.slug}/{studio.slug}/settings/datasources/warehouse/edit', {'action': 'save'}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 400
    assert DataSource.objects.get(studio=studio).credentials['access_token'] == 'old-token'

@pytest.fixture
def action_request(rf, org, studio, member, setup):
    from apps.orgs.models import OrgAssistantConfig
    OrgAssistantConfig.objects.update_or_create(org=org, defaults={'actions_enabled': True})
    request = rf.post('/?purpose=portal')
    request.user, request.org, request.studio = member, org, studio
    from apps.core.request_access import request_org_access
    request.org_roles = request_org_access(request, org)
    return request

@pytest.mark.parametrize('change', ['declaration', 'local', 'shared'])
def test_assistant_freezes_target_before_approval(action_request, studio, setup, change):
    from apps.assistant import actions
    args = actions.describe(studio, 'configure_data_source', {'name': 'warehouse'})['arguments']
    decl, shared = setup
    if change == 'local':
        DataSource.objects.create(studio=studio, name=decl.name, type=decl.type, credentials={'user': 'own', 'password': 'own'})
    elif change == 'declaration':
        decl.config = {'host': 'changed'}
        decl.save()
    else:
        shared.credentials = {'user': 'rotated', 'password': 'rotated'}
        shared.save()
    with pytest.raises(actions.ActionFailed, match='changed'):
        actions.execute(action_request, 'configure_data_source', args, {'user': 'attempt', 'password': 'attempt'})
    if change != 'local':
        assert not DataSource.objects.filter(studio=studio).exists()


def test_assistant_shared_target_and_revoked_actor_rejected(action_request, studio, member, setup):
    from apps.assistant import actions
    args = actions.describe(studio, 'configure_data_source', {'name': 'warehouse', 'org_level': True})['arguments']
    with pytest.raises(actions.ActionFailed):
        actions.execute(action_request, 'configure_data_source', args, {'user': 'attempt', 'password': 'attempt'})
    args = actions.describe(studio, 'configure_data_source', {'name': 'warehouse'})['arguments']
    StudioMembership.objects.filter(studio=studio, user=member).update(role=roles.VIEWER)
    with pytest.raises(actions.ActionFailed):
        actions.execute(action_request, 'configure_data_source', args, {'user': 'attempt', 'password': 'attempt'})
    assert not DataSource.objects.filter(studio=studio).exists()


def test_saved_receipt_survives_later_authorization_loss(action_request, studio, member, setup, monkeypatch):
    from django.utils import timezone
    from apps.assistant import actions
    from apps.assistant.models import AssistantSession, ProposedAction
    args = actions.describe(studio, 'configure_data_source', {'name': 'warehouse'})['arguments']
    session = AssistantSession.objects.create(org=studio.org, studio=studio, user=member, purpose='portal')
    proposal = ProposedAction.objects.create(session=session, org=studio.org, studio=studio, user=member,
        tool='configure_data_source', arguments=args, required_role=roles.ADMIN,
        status='approved', expires_at=timezone.now() + ProposedAction.EXPIRY)
    original = actions._authorize_action
    count = 0
    def authorize(*a, **k):
        nonlocal count
        count += 1
        if count == 3:
            StudioMembership.objects.filter(studio=studio, user=member).update(role=roles.VIEWER)
        return original(*a, **k)
    monkeypatch.setattr(actions, '_authorize_action', authorize)
    monkeypatch.setattr('apps.datasources.views.run_state_check', lambda *a, **k: pytest.fail('must not probe after revocation'))
    with pytest.raises(actions.ActionFailed, match='Credentials saved; connection test is no longer authorized'):
        actions.execute(action_request, 'configure_data_source', args, {'user': 'own', 'password': 'own'}, receipt_protocol=True, proposal_id=proposal.pk)
    proposal.refresh_from_db()
    assert proposal.result == 'Credentials saved. Connection check outcome pending.'
    saved = DataSource.objects.get(studio=studio)
    assert saved.credentials['password'] == 'own'
    # A retry returns the committed fact even after revocation and revision change.
    assert actions.execute(action_request, 'configure_data_source', args, {}, receipt_protocol=True, proposal_id=proposal.pk) == proposal.result
    saved.refresh_from_db()
    assert saved.credentials['password'] == 'own'


def test_legacy_proposal_without_target_is_denied(action_request, studio, member, setup):
    from django.utils import timezone
    from apps.assistant import actions
    from apps.assistant.models import AssistantSession, ProposedAction
    args = {'name': 'warehouse', 'org_level': False}
    session = AssistantSession.objects.create(org=studio.org, studio=studio, user=member, purpose='portal')
    proposal = ProposedAction.objects.create(session=session, org=studio.org, studio=studio, user=member,
        tool='configure_data_source', arguments=args, required_role=roles.ADMIN,
        status='approved', expires_at=timezone.now() + ProposedAction.EXPIRY)
    with pytest.raises(actions.ActionFailed, match='changed'):
        actions.execute(action_request, 'configure_data_source', args, {'user': 'attempt', 'password': 'attempt'}, proposal_id=proposal.pk)
    assert not DataSource.objects.filter(studio=studio).exists()


def test_assistant_rechecks_initiating_key(action_request, studio, member, setup):
    from apps.accounts.models import ApiKey
    from apps.assistant import actions
    key, _ = ApiKey.mint(user=member, org=studio.org, name='test', scopes=ApiKey.READ_WRITE)
    action_request.api_key = key
    args = actions.describe(studio, 'configure_data_source', {'name': 'warehouse'})['arguments']
    key.revoke()
    with pytest.raises(actions.ActionFailed, match='write API key'):
        actions.execute(action_request, 'configure_data_source', args, {'user': 'attempt', 'password': 'attempt'})
    assert not DataSource.objects.filter(studio=studio).exists()

@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('failure', ['conflict', 'revoked'])
def test_upload_failure_restores_bytes_and_preserves_developer_boundary(login, member, studio_tree, monkeypatch, failure):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from apps.datasources.source_mutations import SourceBindingConflict
    StudioMembership.objects.create(user=member, studio=studio_tree, role=roles.DEVELOPER)
    source = DataSource.objects.create(studio=studio_tree, name='file', type='file', config={'path': 'data-sources/files/file.csv', 'upload': True})
    target = studio_tree.project_root / source.config['path']
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b'original')
    if failure == 'conflict':
        def fail(*a, **k):
            raise SourceBindingConflict('Source changed.')
        monkeypatch.setattr(DataSource, 'save', fail)
    else:
        from apps.datasources import views
        original = views._fresh_source_admin
        calls = 0
        def revoke(*a, **k):
            nonlocal calls
            calls += 1
            if calls == 2:
                StudioMembership.objects.filter(user=member, studio=studio_tree).update(role=roles.VIEWER)
            return original(*a, **k)
        monkeypatch.setattr(views, '_fresh_source_admin', revoke)
    response = login(member).post(f'/s/{studio_tree.org.slug}/{studio_tree.slug}/api/datasources/file/upload', {'file': SimpleUploadedFile('replacement.csv', b'replacement')})
    assert response.status_code == (409 if failure == 'conflict' else 403)
    source.refresh_from_db()
    assert target.read_bytes() == b'original'
    assert source.config['path'] == 'data-sources/files/file.csv'
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize('override,matching_type', [(None, True), (True, True), (None, False)])
def test_first_local_candidate_keeps_only_matching_connection_lifecycle(action_request, setup, studio, override, matching_type):
    from apps.datasources.views import credential_candidate
    decl, shared = setup
    shared.config = {'new_connection_per_query': False, 'host': 'shared-host'}
    if not matching_type:
        shared.type = 'mysql'
    shared.save()
    supplied = {'user': 'local-user', 'password': 'local-secret'}
    candidate = credential_candidate(action_request, decl, supplied, org_level=False,
                                     new_connection_per_query=override)
    expected = override if override is not None else False if matching_type else None
    assert candidate.config.get('new_connection_per_query') is expected
    assert 'host' not in candidate.config
    assert candidate.credentials == supplied
    assert not DataSource.objects.filter(studio=studio, name=decl.name).exists()
    shared.refresh_from_db()
    assert shared.credentials == {'user': 'shared-user', 'password': 'shared-secret'}
