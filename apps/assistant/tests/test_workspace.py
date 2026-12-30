"""Private full-studio Chat entry and bounded metadata history."""
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.accounts.models import ApiKey
from apps.assistant.models import AssistantSession
from apps.assistant import source_tools
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tools import AssistantToolbox

pytestmark = pytest.mark.django_db


def test_workspace_navigation_and_disabled_provider(login, viewer, org, studio_tree):
    base = f'/s/{org.slug}/{studio_tree.slug}'
    client = login(viewer)
    response = client.get(base + '/chat')
    assert response.status_code == 200
    assert response['Cache-Control'] == 'private, no-store'
    text = response.content.decode()
    assert text.index('>Portal</span>') < text.index('>AI workspace</span>')
    assert 'chatHistoryList' in text and 'data-console-nav-group="studio-settings"' not in text
    assert '>Reports</span>' in client.get(base + '/').content.decode()
    assert 'data-assistant-workspace' in text
    assert 'assistant-workspace.js' in text and '/api/assistant/widget.js' in text
    assert not AssistantSession.objects.exists()
    probe = client.get(base + '/api/assistant/available').json()
    assert not probe['available'] and probe['reason']
    assert 'assistant-workspace.js' not in client.get(base + '/').content.decode()


@pytest.mark.parametrize('suffix', ['/chat', '/api/assistant/history'])
def test_full_visibility_and_session_only_boundary(
    login, selected_viewer, viewer, make_user, other_org, org, studio_tree, suffix, client,
):
    path = f'/s/{org.slug}/{studio_tree.slug}' + suffix
    assert login(selected_viewer).get(path).status_code == 404
    outsider = make_user('outsider-chat@example.invalid', org=other_org)
    assert login(outsider).get(path).status_code == 404
    client.logout()
    assert client.get(path).status_code in (302, 401)
    _, secret = ApiKey.mint(user=viewer, org=org, name='chat-boundary', scopes=ApiKey.READ)
    assert client.get(path, HTTP_AUTHORIZATION=f'Bearer {secret}').status_code == 403


def test_history_private_full_scope_metadata_and_sql_bound(
    login, viewer, other_viewer, org, studio_tree, studio2, other_studio, report_row, prefix,
):
    for i in range(30):
        AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree,
            purpose='workspace', title=f'Question {i}',
            state={'transcript': [{'role': 'user', 'content': 'PRIVATE TRANSCRIPT'}]})
    AssistantSession.objects.create(user=other_viewer, org=org, studio=studio_tree, title='Other user')
    AssistantSession.objects.create(user=viewer, org=org, studio=studio2, title='Other studio')
    AssistantSession.objects.create(user=viewer, org=other_studio.org, studio=other_studio, title='Other org')
    AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree,
                                    scope='report', report=report_row, title='Report scope')
    client = login(viewer)
    client.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    with CaptureQueriesContext(connection) as queries:
        response = client.get(prefix + '/history')
    assert connection.vendor == 'postgresql'
    assert response['Cache-Control'] == 'private, no-store'
    data = response.json()
    assert len(data['sessions']) == 25 and data['num_pages'] == 2
    assert data['has_next'] and not data['has_previous']
    assert set(data['sessions'][0]) == {'id', 'title', 'scope', 'purpose', 'report', 'updated_at', 'working'}
    assert data['sessions'][0]['working'] is False
    assert data['sessions'][0]['purpose'] == 'workspace' and data['sessions'][0]['report'] is None
    assert b'PRIVATE TRANSCRIPT' not in response.content
    session_queries = [q['sql'] for q in queries if 'FROM "assistant_assistantsession"' in q['sql']]
    assert len(session_queries) == 2  # COUNT + one metadata SELECT, irrespective of row count.
    assert all('"assistant_assistantsession"."state"' not in q and 'alert_run' not in q for q in session_queries)
    assert 'LIMIT 25' in session_queries[-1]
    second = client.get(prefix + '/history?page=2').json()
    assert len(second['sessions']) == 5 and second['has_previous'] and not second['has_next']
    assert not {r['id'] for r in data['sessions']} & {r['id'] for r in second['sessions']}
    assert client.get(prefix + '/history?q=Question%2029').json()['sessions'][0]['title'] == 'Question 29'
    reopened = client.get(prefix + '/sessions/' + str(data['sessions'][0]['id']) + '?purpose=workspace').json()
    assert reopened['scope'] == 'full' and reopened['report'] is None
    for page in ['invalid', '9' * 100, '0', '-1']:
        assert client.get(prefix + '/history', {'page': page}).status_code == 200
    assert client.get(prefix + '/history', {'q': 'x' * 201}).status_code == 400
    assert client.get(prefix + '/history', {'q': '\x00'}).status_code == 400


def test_reopen_rechecks_source_history(source_context, login):
    studio, user, session, grant = source_context
    box = AssistantToolbox(studio, actor=user, session=session, role='org_admin')
    source_tools.execute(box, 'list_data_sources', {})
    session.save()
    base = f'/s/{studio.org.slug}/{studio.slug}/api/assistant'
    client = login(user)
    assert client.get(f'{base}/sessions/{session.pk}').status_code == 200
    grant.users.clear()
    response = client.get(f'{base}/sessions/{session.pk}')
    assert response.status_code == 403 and 'transcript' not in response.json()
    # History is metadata only; every actual reopen still checks evidence access.
    assert client.get(base + '/history').json()['sessions'][0]['id'] == session.pk


def test_workspace_actor_fence_does_not_submit_under_a_changed_account(
    login, viewer, other_viewer, prefix,
):
    client = login(other_viewer)
    headers = {'HTTP_X_TRELLUM_CHAT_ACTOR': str(viewer.pk)}
    assert client.get(prefix + '/history', **headers).status_code == 403
    response = client.post(prefix + '/sessions', **headers)
    assert response.status_code == 403 and 'account changed' in response.json()['error']
    assert not AssistantSession.objects.exists()
    assert client.get(prefix + '/history?purpose=workspace', HTTP_X_TRELLUM_CHAT_ACTOR=str(other_viewer.pk)).status_code == 200


@pytest.mark.django_db(transaction=True)
def test_stream_revocation_withholds_buffered_answer(source_context, login, monkeypatch):
    import json
    from apps.assistant import llm
    studio, user, session, grant = source_context
    source_tools.execute(AssistantToolbox(studio, actor=user, session=session, role='org_admin'),
                         'list_data_sources', {})
    session.save()
    def revoked_turn(config, state, message, **kwargs):
        yield {'type': 'text_delta', 'text': 'REVOKED RESULT MUST NOT BE DELIVERED'}
        grant.users.clear()
        yield {'type': 'done'}
    monkeypatch.setattr(llm, 'stream_turn', revoked_turn)
    response = login(user).post(
        f'/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message',
        data=json.dumps({'message': 'Read the source'}), content_type='application/json',
    )
    raw = b''.join(response.streaming_content)
    assert b'access_changed' in raw
    assert b'REVOKED RESULT' not in raw


def test_history_and_detail_report_in_flight_working_state(login, viewer, org, studio_tree, prefix):
    from datetime import timedelta
    from django.utils import timezone
    busy_chat = AssistantSession.objects.create(
        user=viewer, org=org, studio=studio_tree, purpose='workspace', title='Working chat',
        in_flight_until=timezone.now() + timedelta(seconds=120),
    )
    idle_chat = AssistantSession.objects.create(
        user=viewer, org=org, studio=studio_tree, purpose='workspace', title='Idle chat',
    )
    client = login(viewer)
    client.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    hist = client.get(prefix + '/history').json()['sessions']
    by_id = {row['id']: row for row in hist}
    assert by_id[busy_chat.pk]['working'] is True
    assert by_id[idle_chat.pk]['working'] is False
    assert client.get(f'{prefix}/sessions/{busy_chat.pk}').json()['in_flight'] is True
    assert client.get(f'{prefix}/sessions/{idle_chat.pk}').json()['in_flight'] is False


def test_history_ignores_unconfirmed_agent_run_and_terminal_source_query(
    login, viewer, org, studio_tree, prefix, assistant_config, monkeypatch,
):
    from trellum.data import assistant_query
    from apps.assistant import agent_runs, source_queries, work
    from apps.assistant.models import AgentRun, SourceQuery, SourceReadGrant
    from apps.datasources.models import DataSource
    from apps.assistant.tests.repository_fixtures import ready_repo
    ready_repo(studio_tree)

    chat = AssistantSession.objects.create(
        user=viewer, org=org, studio=studio_tree, purpose='workspace', title='Stuck candidate',
    )
    private_work, rev = work.create_work(
        studio=studio_tree, actor=viewer, session=chat,
        files=[{'path': 'reports/demo/analysis.py', 'content': 'print(1)\n'}],
    )
    run, _ = agent_runs.admit_run(
        private_work, rev, kind='analysis', idempotency_key='unconfirmed-run',
        studio=studio_tree, actor=viewer, session=chat,
    )
    AgentRun.objects.filter(pk=run.pk).update(state=AgentRun.UNCONFIRMED, finished_at=None)

    ds = DataSource.objects.create(
        studio=studio_tree, name='pg_hist', type='postgres',
        config={'host': 'db.internal', 'database': 'demo'}, credentials={},
    )
    grant = SourceReadGrant.objects.create(studio=studio_tree, datasource=ds, enabled=True, relations=['analytics.sales'])
    grant.users.add(viewer)
    monkeypatch.setattr(assistant_query, 'validate_query', lambda sql, relations: sql)
    job, _ = source_queries.admit(
        studio=studio_tree, actor=viewer, session=chat, grant_id=grant.pk,
        sql='SELECT 1 FROM analytics.sales', idempotency_key='terminal-query',
    )
    SourceQuery.objects.filter(pk=job.pk).update(state=SourceQuery.SUCCEEDED, finished_at=None)

    client = login(viewer)
    client.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    by_id = {row['id']: row for row in client.get(prefix + '/history').json()['sessions']}
    assert by_id[chat.pk]['working'] is False


def test_sessions_list_enforces_visible_reports_for_full_visibility_user(
    login, viewer, org, studio_tree, report_row, prefix, monkeypatch,
):
    from apps.assistant import views
    from apps.reports.models import Report

    full_chat = AssistantSession.objects.create(
        user=viewer, org=org, studio=studio_tree, scope=AssistantSession.SCOPE_FULL, title='Full chat',
    )
    AssistantSession.objects.create(
        user=viewer, org=org, studio=studio_tree, scope=AssistantSession.SCOPE_REPORT,
        report=report_row, title='Restricted report chat',
    )
    monkeypatch.setattr(views, 'visible_reports', lambda user, qs, request=None: Report.objects.none())
    ids = [s['id'] for s in login(viewer).get(f'{prefix}/sessions').json()['sessions']]
    assert ids == [full_chat.pk]


@pytest.mark.parametrize('suffix', ['/api/assistant/available', '/api/assistant/budget'])
def test_available_and_budget_reject_bearer_api_key(client, viewer, org, studio_tree, suffix):
    path = f'/s/{org.slug}/{studio_tree.slug}' + suffix
    _, secret = ApiKey.mint(user=viewer, org=org, name='chat-probe-key', scopes=ApiKey.READ)
    resp = client.get(path, HTTP_AUTHORIZATION=f'Bearer {secret}')
    assert resp.status_code == 403
    assert resp.json() == {'error': 'session_required'}
