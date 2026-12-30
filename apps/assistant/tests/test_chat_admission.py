"""Synthetic PostgreSQL admission, independent settings and owned erasure."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
import uuid

import pytest
from django.db import close_old_connections, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant.admission import admit, ChatLimitReached
from apps.assistant.models import AssistantSession, LlmUsage
from apps.assistant import work
from apps.orgs.models import Organization, OrgMembership
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db


def post(client, url, body=None, key=None):
    return client.post(url, data=json.dumps(body or {}), content_type='application/json',
        **({'HTTP_IDEMPOTENCY_KEY': key} if key else {}))


def test_default_and_all_scopes_overcap(login, viewer, other_viewer, org, studio_tree, studio2, prefix):
    org.chat_limit = 2
    org.save(update_fields=['chat_limit'])
    AssistantSession.objects.create(org=org, studio=studio2, user=viewer, title='Elsewhere')
    AssistantSession.objects.create(org=org, studio=studio_tree, user=viewer, purpose='portal')
    AssistantSession.objects.create(org=org, studio=studio_tree, user=other_viewer)
    client = login(viewer)
    result = post(client, prefix + '/sessions', {'purpose': 'workspace'})
    assert result.status_code == 409
    assert result.json()['code'] == 'chat_limit_reached'
    assert (result.json()['count'], result.json()['cap']) == (2, 2)
    org.chat_limit = 1
    org.save(update_fields=['chat_limit'])
    assert post(client, prefix + '/sessions').json()['count'] == 2
    assert AssistantSession.objects.filter(user=viewer).count() == 2
    assert login(other_viewer).post(prefix + '/sessions').status_code == 409


def test_lost_creation_response_and_invalid_key(login, viewer, org, prefix):
    client = login(viewer)
    org.chat_limit = 1
    org.save(update_fields=['chat_limit'])
    first = post(client, prefix + '/sessions', {'purpose': 'workspace'}, 'synthetic-key-12345')
    replay = post(client, prefix + '/sessions', {'purpose': 'workspace'}, 'synthetic-key-12345')
    assert (first.status_code, replay.status_code) == (201, 200)
    assert first.json()['id'] == replay.json()['id']
    assert AssistantSession.objects.filter(user=viewer).count() == 1
    assert post(client, prefix + '/sessions', key='bad').status_code == 400
    assert post(client, prefix + '/sessions', key='x' * 81).status_code == 400


def test_current_access_rechecked_on_replay(login, viewer, prefix, studio_tree):
    client = login(viewer)
    assert post(client, prefix + '/sessions', {'purpose': 'workspace'}, 'synthetic-key-12345').status_code == 201
    StudioMembership.objects.filter(user=viewer, studio=studio_tree).delete()
    assert post(client, prefix + '/sessions', {'purpose': 'workspace'}, 'synthetic-key-12345').status_code == 404
    assert AssistantSession.objects.filter(user=viewer).count() == 1


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_n_minus_one_race(viewer, org, studio_tree):
    org.chat_limit = 2
    org.save(update_fields=['chat_limit'])
    AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
    barrier = Barrier(2)
    def create(index):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            request = SimpleNamespace(user=viewer, org=org, studio=studio_tree)
            try:
                row, _ = admit(request, key=f'race-{index}', purpose='workspace', scope='full')
                return row.pk
            except ChatLimitReached:
                return 'limit'
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(create, [1, 2]))
    assert outcomes.count('limit') == 1
    assert AssistantSession.objects.filter(user=viewer, org=org).count() == 2


def test_independent_storage_settings(login, org_admin, org, make_assistant_config):
    client = login(org_admin)
    url = f'/orgs/{org.slug}/settings/assistant'
    # Saving with no provider configuration is permitted.
    response = client.post(url, {'section': 'storage', 'chat_limit': '3', 'storage_revision': '200'}, HTTP_X_TRELLUM_FORM='1')
    assert response.status_code == 200, response.content
    from apps.orgs.models import OrgAssistantConfig
    assert not OrgAssistantConfig.objects.filter(org=org).exists()
    cfg = make_assistant_config(org)
    before = OrgAssistantConfig.objects.filter(pk=cfg.pk).values().get()
    for bad in ('0', '-1', '', 'x', '10001', '1.5'):
        assert client.post(url, {'section': 'storage', 'chat_limit': bad, 'storage_revision': '3'}, HTTP_X_TRELLUM_FORM='1').status_code == 400
    assert client.post(url, {'section': 'storage', 'chat_limit': '4', 'storage_revision': '3'}, HTTP_X_TRELLUM_FORM='1').status_code == 200
    assert client.post(url, {'section': 'storage', 'chat_limit': '5', 'storage_revision': '3'}, HTTP_X_TRELLUM_FORM='1').status_code == 400
    assert OrgAssistantConfig.objects.filter(pk=cfg.pk).values().get() == before
    assert client.get(url).status_code == 200


def test_settings_member_denied(login, viewer, org):
    assert login(viewer).post(f'/orgs/{org.slug}/settings/assistant', {'section': 'storage', 'chat_limit': 1, 'storage_revision': 200}).status_code == 403


def test_owned_metadata_redacts_before_search_and_erasure(login, viewer, other_viewer, org, studio_tree):
    mine = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree, title='Restricted title', state={'transcript': [{'content': 'secret transcript'}]})
    theirs = AssistantSession.objects.create(user=other_viewer, org=org, studio=studio_tree, title='Other person')
    StudioMembership.objects.filter(user=viewer, studio=studio_tree).delete()
    client = login(viewer)
    url = f'/orgs/{org.slug}/my-chats'
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url)
    assert response.status_code == 200, response.content
    assert 'Restricted title' not in response.content.decode()
    assert 'secret transcript' not in response.content.decode()
    assert 'Other person' not in response.content.decode()
    assert 'access unavailable' in response.content.decode()
    assert 'Restricted title' not in client.get(url + '?q=Restricted').content.decode()
    assert 'No matching chats' in client.get(url + '?q=Restricted').content.decode()
    assert all('"assistant_assistantsession"."state"' not in query['sql'] for query in queries)
    delete_url = f'{url}/{mine.pk}/delete'
    assert client.post(delete_url, {'confirm': 'delete'}).status_code == 409
    review = client.get(delete_url).context['review']
    assert client.get(f'{url}/{theirs.pk}/delete').status_code == 404
    assert client.post(delete_url, {'review': review, 'confirm': 'delete'}).status_code == 302
    assert not AssistantSession.objects.filter(pk=mine.pk).exists()
    assert AssistantSession.objects.filter(pk=theirs.pk).exists()


def test_kept_review_change_and_independent_reservations(login, org_admin, org, studio_tree):
    row = AssistantSession.objects.create(user=org_admin, org=org, studio=studio_tree, purpose='workspace')
    ctx = {'session': row, 'studio': studio_tree, 'actor': org_admin}
    ready_repo(studio_tree)
    w, revision = work.create_work(**ctx, files=[{'path': 'analysis.py', 'content': 'print(1)'}])
    client = login(org_admin)
    url = f'/orgs/{org.slug}/my-chats/{row.pk}/delete'
    before_keep = client.get(url).context['review']
    work.keep_revision(w, revision, **ctx)
    assert client.post(url, {'review': before_keep, 'confirm': 'delete'}).status_code == 409
    review = client.get(url).context['review']
    assert client.post(url, {'review': review, 'confirm': 'delete'}).status_code == 409
    from apps.assistant.run_models import AgentExecutionReservation
    reservation = AgentExecutionReservation.objects.create(id=uuid.uuid4(), organization_id=org.pk,
        studio_id=studio_tree.pk, actor_id=org_admin.pk, conversation_id=row.pk, started=True)
    LlmUsage.add_cost(org, org_admin, '0.1')
    assert client.post(url, {'review': review, 'confirm': 'delete', 'discard_kept': 'discard'}).status_code == 302
    assert AgentExecutionReservation.objects.filter(pk=reservation.pk).exists()
    assert LlmUsage.month_total(org) > 0


def test_changed_chat_or_membership_invalidates_review(login, viewer, org, studio_tree):
    row = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
    client = login(viewer)
    url = f'/orgs/{org.slug}/my-chats/{row.pk}/delete'
    review = client.get(url).context['review']
    AssistantSession.objects.filter(pk=row.pk).update(updated_at=timezone.now())
    assert client.post(url, {'review': review, 'confirm': 'delete'}).status_code == 409
    OrgMembership.objects.filter(user=viewer, org=org).delete()
    assert client.post(url, {'review': review, 'confirm': 'delete'}).status_code == 404
    assert AssistantSession.objects.filter(pk=row.pk).exists()


@pytest.mark.heavy
@pytest.mark.parametrize('oversized', ['graph', 'bytes'])
def test_owned_erasure_refuses_oversized_graph_before_collection(login, viewer, org, studio_tree, monkeypatch, oversized):
    from apps.assistant import retention
    from apps.assistant.models import ProposedAction
    row = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
    if oversized == 'graph':
        ProposedAction.objects.bulk_create([ProposedAction(session=row, user=viewer,
            org=org, studio=studio_tree, tool='synthetic', summary='synthetic',
            expires_at=timezone.now() + timedelta(days=1)) for _ in range(512)])
    else:
        monkeypatch.setattr(retention, 'MAX_GRAPH_STORAGE_BYTES', 64)
        AssistantSession.objects.filter(pk=row.pk).update(state={'synthetic': 'x' * 1000})
    client = login(viewer)
    url = f'/orgs/{org.slug}/my-chats/{row.pk}/delete'
    review = client.get(url).context['review']
    response = client.post(url, {'review': review, 'confirm': 'delete'})
    assert response.status_code == 409
    assert 'too large' in response.content.decode()
    assert AssistantSession.objects.filter(pk=row.pk).exists()
    if oversized == 'graph':
        assert ProposedAction.objects.filter(session=row).count() == 512


@pytest.mark.heavy
def test_owned_erasure_database_deadline_rolls_back_deleted_content(login, viewer, org, studio_tree, monkeypatch):
    from apps.assistant import history_management
    from apps.core.models import AuditLog
    row = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
    client = login(viewer)
    url = f'/orgs/{org.slug}/my-chats/{row.pk}/delete'
    review = client.get(url).context['review']
    original_audit = history_management.audit
    before = AuditLog.objects.count()

    def slow_audit(*args, **kwargs):
        original_audit(*args, **kwargs)
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_sleep(2)')

    monkeypatch.setattr(history_management, 'audit', slow_audit)
    response = client.post(url, {'review': review, 'confirm': 'delete'})
    assert response.status_code == 503
    assert 'Nothing was deleted.' in response.content.decode()
    assert AssistantSession.objects.filter(pk=row.pk).exists()
    assert AuditLog.objects.count() == before


def test_handoff_reconciliation_and_cap(login, viewer, org, studio_tree, prefix, report_row):
    client = login(viewer)
    source = post(client, prefix + '/sessions', {'purpose': 'report_qa', 'report': report_row.slug}).json()['id']
    ref = client.get(f'{prefix}/context?purpose=report_qa&conversation={source}&kind=report').json()['results'][0]
    payload = {'report_ref': {name: ref[name] for name in ('kind', 'id', 'revision')}}
    url = f'{prefix}/sessions/{source}/handoff?purpose=report_qa'
    org.chat_limit = 1
    org.save(update_fields=['chat_limit'])
    assert post(client, url, payload).json()['code'] == 'chat_limit_reached'
    org.chat_limit = 2
    org.save(update_fields=['chat_limit'])
    first = post(client, url, payload)
    replay = post(client, url, payload)
    assert (first.status_code, replay.status_code) == (201, 200)
    assert first.json()['id'] == replay.json()['id']
    assert first.json()['transcript'] == []
    assert AssistantSession.objects.filter(user=viewer).count() == 2


@pytest.mark.heavy
def test_management_sql_page_bound(login, viewer, org, studio_tree):
    client = login(viewer)
    url = f'/orgs/{org.slug}/my-chats'
    counts = []
    for size in (30, 230):
        existing = AssistantSession.objects.filter(user=viewer).count()
        AssistantSession.objects.bulk_create([AssistantSession(user=viewer, org=org, studio=studio_tree,
            title=f'Synthetic {index}', state={'transcript': ['large private state'] * 1000}) for index in range(existing, size)])
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url)
        assert response.status_code == 200
        assert len(response.context['page'].object_list) == 25
        assert len(response.content) < 60000
        assert all('"assistant_assistantsession"."state"' not in query['sql'] for query in queries)
        counts.append(len(queries))
    assert counts[1] <= counts[0]


def test_reused_creation_key_cannot_change_scope(login, viewer, prefix):
    client = login(viewer)
    key = 'scope-locked-creation-key'
    assert post(client, prefix + '/sessions', {'purpose': 'workspace'}, key).status_code == 201
    assert post(client, prefix + '/sessions', {'purpose': 'portal'}, key).status_code == 400
    assert AssistantSession.objects.filter(user=viewer).count() == 1


def test_other_organization_and_user_cannot_manage_owned_row(login, viewer, org, studio_tree, make_user):
    other_org = Organization.objects.create(slug='synthetic-other', name='Other')
    outsider = make_user('outsider@example.invalid', org=other_org)
    row = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
    assert login(outsider).get(f'/orgs/{org.slug}/my-chats').status_code == 404
    assert login(outsider).get(f'/orgs/{org.slug}/my-chats/{row.pk}/delete').status_code == 404
    assert str(row.pk) not in login(viewer).get(f'/orgs/{other_org.slug}/my-chats').content.decode()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_same_key_concurrent_reconciliation(viewer, org, studio_tree):
    barrier = Barrier(2)
    def create(_):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            row, created = admit(SimpleNamespace(user=viewer, org=org, studio=studio_tree),
                key='same-creation-key', purpose='workspace', scope='full')
            return row.pk, created
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(create, [1, 2]))
    assert len({item[0] for item in outcomes}) == 1
    assert sorted(item[1] for item in outcomes) == [False, True]
    assert AssistantSession.objects.filter(user=viewer).count() == 1


def test_protected_context_metadata_never_discloses_title_or_search(login, viewer, org, studio_tree):
    row = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree,
        purpose='workspace', title='Previously disclosed source value',
        authoring_context={'version': 1, 'pins': [{'id': 'grant:123', 'policy': 'old'}], 'blocked': ''})
    client = login(viewer)
    url = f'/orgs/{org.slug}/my-chats'
    response = client.get(url)
    assert 'Previously disclosed source value' not in response.content.decode()
    assert 'protected context' in response.content.decode()
    assert 'No matching chats' in client.get(url + '?q=Previously').content.decode()
    assert 'Previously disclosed source value' not in client.get(f'{url}/{row.pk}/delete').content.decode()


def test_missing_confirmation_invalid_search_and_csrf(login, viewer, org, studio_tree):
    from django.test import Client
    row = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
    client = login(viewer)
    url = f'/orgs/{org.slug}/my-chats'
    assert client.get(url + '?q=' + 'x' * 201).status_code == 400
    assert client.get(url + '?q=%00').status_code == 400
    review_url = f'{url}/{row.pk}/delete'
    review = client.get(review_url).context['review']
    assert client.post(review_url, {'review': review}).status_code == 409
    secure = Client(enforce_csrf_checks=True)
    secure.force_login(viewer)
    assert secure.post(review_url, {'review': review, 'confirm': 'delete'}).status_code == 403
    assert AssistantSession.objects.filter(pk=row.pk).exists()


def test_default_cap_is_bounded_and_no_provider_setup(login, viewer, org, prefix):
    from apps.assistant.admission import effective_cap
    assert effective_cap(org) == 200
    assert post(login(viewer), prefix + '/sessions', {'purpose': 'workspace'}).status_code == 201
    from django.db import IntegrityError, transaction
    for value in (0, 10001):
        with pytest.raises(IntegrityError), transaction.atomic():
            Organization.objects.filter(pk=org.pk).update(chat_limit=value)


def test_erase_audit_failure_rolls_back_content(login, viewer, org, studio_tree, monkeypatch):
    row = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
    client = login(viewer)
    url = f'/orgs/{org.slug}/my-chats/{row.pk}/delete'
    review = client.get(url).context['review']
    monkeypatch.setattr('apps.assistant.history_management.audit', lambda *a, **k: None)
    assert client.post(url, {'review': review, 'confirm': 'delete'}).status_code == 503
    assert AssistantSession.objects.filter(pk=row.pk).exists()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_keep_winning_reviewed_deletion_race(login, org_admin, org, studio_tree, monkeypatch):
    from threading import Event
    from django.db import transaction
    from django.test import Client
    from apps.assistant import history_management
    row = AssistantSession.objects.create(user=org_admin, org=org, studio=studio_tree, purpose='workspace')
    ctx = {'session': row, 'studio': studio_tree, 'actor': org_admin}
    ready_repo(studio_tree)
    item, revision = work.create_work(**ctx, files=[{'path': 'analysis.py', 'content': 'print(1)'}])
    client = login(org_admin)
    url = f'/orgs/{org.slug}/my-chats/{row.pk}/delete'
    review = client.get(url).context['review']
    entered = Event()
    real_lock = history_management.lock_scope
    def observed_lock():
        entered.set()
        real_lock()
    monkeypatch.setattr(history_management, 'lock_scope', observed_lock)
    def erase():
        close_old_connections()
        try:
            worker = Client()
            worker.cookies = client.cookies.copy()
            return worker.post(url, {'review': review, 'confirm': 'delete'}).status_code
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            work.lock_scope()
            pending = pool.submit(erase)
            assert entered.wait(10)
            work.keep_revision(item, revision, **ctx)
        assert pending.result(timeout=15) == 409
    assert AssistantSession.objects.filter(pk=row.pk).exists()
    item.refresh_from_db()
    assert item.kept_revision_id == revision.pk
