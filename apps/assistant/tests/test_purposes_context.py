"""Conversation purpose and signed context enforce authority before providers."""
import json

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from apps.assistant import actions, context_refs, work
from apps.assistant.models import AssistantSession, ProposedAction
from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tools import AssistantToolbox
from apps.core import roles
from apps.reports.models import Report

pytestmark = pytest.mark.django_db


def post(client, url, body):
    return client.post(url, data=json.dumps(body), content_type='application/json')


def create(client, prefix, purpose, **kwargs):
    response = post(client, prefix + '/sessions', dict(purpose=purpose, **kwargs))
    assert response.status_code == 201, response.content
    return AssistantSession.objects.get(pk=response.json()['id'])


def test_create_explicit_purposes_and_legacy(login, viewer, prefix, report_row):
    client = login(viewer)
    for purpose in ('workspace', 'portal'):
        session = create(client, prefix, purpose)
        assert session.scope == 'full' and session.report_id is None
        assert session.to_full()['purpose'] == purpose
    session = create(client, prefix, 'report_qa', report=report_row.slug)
    assert session.scope == 'report' and session.report_id == report_row.pk
    legacy = post(client, prefix + '/sessions', {}).json()
    assert legacy['purpose'] == 'legacy' and legacy['scope'] == 'full'
    assert AssistantSession.objects.get(pk=legacy['id']).purpose is None
    for body in ({'purpose': 'unknown'}, {'purpose': 'workspace', 'report': report_row.slug},
                 {'purpose': 'portal', 'report': report_row.slug}, {'purpose': 'report_qa'}):
        assert post(client, prefix + '/sessions', body).status_code in (400, 404)


def test_selected_access_does_not_gain_studio_purposes(login, selected_viewer, prefix, report_row):
    client = login(selected_viewer)
    for purpose in ('workspace', 'portal'):
        assert post(client, prefix + '/sessions', {'purpose': purpose}).status_code == 404
    session = create(client, prefix, 'report_qa', report=report_row.slug)
    assert client.get(f'{prefix}/sessions/{session.pk}?purpose=report_qa').status_code == 200
    selected_viewer.selected_report_grant.report_grants.all().delete()
    assert client.get(f'{prefix}/sessions/{session.pk}?purpose=report_qa').status_code == 404


def test_partitions_load_turn_and_private_endpoints(login, viewer, prefix, report_row):
    client = login(viewer)
    sessions = [create(client, prefix, p, **({'report': report_row.slug} if p == 'report_qa' else {}))
                for p in ('workspace', 'portal', 'report_qa')]
    legacy = create(client, prefix, 'legacy')
    for session in sessions:
        purpose = session.purpose
        suffix = '&report=' + report_row.slug if purpose == 'report_qa' else ''
        ids = [r['id'] for r in client.get(f'{prefix}/sessions?purpose={purpose}{suffix}').json()['sessions']]
        assert ids == [session.pk]
        assert client.get(f'{prefix}/sessions/{session.pk}').status_code == 404
        for wrong in set(('workspace', 'portal', 'report_qa')) - {purpose}:
            assert client.get(f'{prefix}/sessions/{session.pk}?purpose={wrong}').status_code == 404
            assert post(client, f'{prefix}/sessions/{session.pk}/message',
                        {'purpose': wrong, 'message': 'hello'}).status_code == 404
            assert client.get(f'{prefix}/sessions/{session.pk}/work?purpose={wrong}').status_code == 404
    assert [r['id'] for r in client.get(prefix + '/sessions').json()['sessions']] == [legacy.pk]
    assert [r['id'] for r in client.get(prefix + '/history?purpose=workspace').json()['sessions']] == [sessions[0].pk]
    assert client.get(prefix + '/history').status_code == 404
    assert client.get(prefix + '/history?purpose=portal').status_code == 404
    assert client.get(f'{prefix}/sessions/{sessions[0].pk}?purpose=workspace',
                      HTTP_X_TRELLUM_CHAT_PURPOSE='portal').status_code == 404


def test_purpose_and_actor_immutable(login, viewer, prefix, other_viewer):
    session = create(login(viewer), prefix, 'workspace')
    session.purpose = 'portal'
    with pytest.raises(ValidationError): session.save()
    session.refresh_from_db()
    session.user = other_viewer
    with pytest.raises(ValidationError): session.save()


def test_dispatch_boundaries_and_stale_session(login, org_admin, prefix, studio_tree, report_row, assistant_config):
    client = login(org_admin)
    type(assistant_config).objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    sessions = {p: create(client, prefix, p, **({'report': report_row.slug} if p == 'report_qa' else {}))
                for p in ('workspace', 'portal', 'report_qa', 'legacy')}
    def box(p):
        s = sessions[p]
        return AssistantToolbox(studio_tree, actor=org_admin, session=s, scope=s.scope,
            report=s.report, role='org_admin', may_write=True)
    for purpose in ('portal', 'report_qa', 'legacy'):
        b = box(purpose)
        assert 'create_private_source' not in {s['name'] for s in b.schemas}
        assert b.execute('create_private_source', {'files': []}).startswith('Error:')
    for purpose in ('workspace', 'report_qa', 'legacy'):
        b = box(purpose)
        assert b.execute('run_report', {'slug': report_row.slug}).startswith('Error:')
    b = box('report_qa')
    assert {s['name'] for s in b.schemas} == {'list_reports', 'get_report_details', 'query_report_data',
        'list_metrics', 'get_metric_definition', 'query_metric', 'render_chart', 'ask_clarification'}
    for studio_purpose in ('workspace', 'portal', 'legacy'):
        assert 'ask_clarification' in {s['name'] for s in box(studio_purpose).schemas}
    other = Report.objects.create(studio=studio_tree, slug='other-purpose', name='Other')
    assert b.execute('get_report_details', {'slug': other.slug}).startswith('Error:')
    stale = box('workspace')
    AssistantSession.objects.filter(pk=stale.session.pk).update(purpose='portal')
    assert stale.execute('list_reports', {}).startswith('Error:')
    assert not ProposedAction.objects.exists()


def test_legacy_work_preserved_but_cannot_acquire_authoring(login, viewer, org, studio_tree, prefix):
    ready_repo(studio_tree)
    session = create(login(viewer), prefix, 'workspace')
    ctx = dict(studio=studio_tree, actor=viewer, session=session)
    item, revision = work.create_work(files=[{'path': 'analysis.py', 'content': 'x=1'}], **ctx)
    AssistantSession.objects.filter(pk=session.pk).update(purpose=None)
    session.refresh_from_db()
    assert work.read_revision(item, revision, **ctx)['files'][0]['path'] == 'analysis.py'
    with pytest.raises(PermissionDenied):
        work.create_work(files=[{'path': 'analysis.py', 'content': 'x=2'}], **ctx)
    with pytest.raises(PermissionDenied):
        work.append_revision(item, parent_revision=revision, files=[{'path': 'analysis.py', 'content': 'x=2'}], **ctx)
    assert login(viewer).get(f'{prefix}/sessions/{session.pk}/work').status_code == 200


def test_action_execution_cannot_bypass_purpose(login, org_admin, prefix, report_row, assistant_config):
    client = login(org_admin)
    session = create(client, prefix, 'report_qa', report=report_row.slug)
    proposal = ProposedAction.objects.create(session=session, user=org_admin, org=session.org,
        studio=session.studio, tool='run_report', summary='Build', arguments={'slug': report_row.slug},
        required_role=roles.DEVELOPER, expires_at=timezone.now() + ProposedAction.EXPIRY)
    assert post(client, f'{prefix}/proposals/{proposal.pk}/approve?purpose=report_qa', {}).status_code == 403
    proposal.refresh_from_db()
    assert proposal.status == 'proposed'
    from django.test import RequestFactory
    request = RequestFactory().post('/?purpose=report_qa')
    request.user, request.org, request.studio = org_admin, session.org, session.studio
    with pytest.raises(actions.ActionFailed):
        actions.execute(request, 'run_report', proposal.arguments, {}, proposal_id=proposal.pk)


def test_report_context_current_permissions_and_revision(login, viewer, prefix, report_row, studio_tree):
    client = login(viewer)
    session = create(client, prefix, 'report_qa', report=report_row.slug)
    other = Report.objects.create(studio=studio_tree, slug='not-this-report', name='Other')
    url = f'{prefix}/context?purpose=report_qa&conversation={session.pk}'
    response = client.get(url + '&kind=report')
    assert response.status_code == 200 and response['Cache-Control'] == 'private, no-store'
    items = response.json()['results']
    assert len(items) == 1 and items[0]['report'] == report_row.slug
    ctx = dict(studio=studio_tree, actor=viewer, session=session)
    ref = {k: items[0][k] for k in ('kind', 'id', 'revision')}
    assert context_refs.resolve([ref], **ctx)[0]['report'] != other.slug
    for kind in ('source', 'work'):
        assert client.get(url + '&kind=' + kind).status_code == 403
    report_row.last_built_at = timezone.now(); report_row.save(update_fields=['last_built_at'])
    with pytest.raises(PermissionDenied): context_refs.resolve([ref], **ctx)
    response = post(client, f'{prefix}/sessions/{session.pk}/message',
                    {'purpose': 'report_qa', 'message': 'hello', 'context_refs': [ref]})
    assert response.status_code == 403  # before even checking provider availability


def test_report_handoff_has_new_identity_and_no_transcript(login, viewer, prefix, report_row):
    client = login(viewer)
    session = create(client, prefix, 'report_qa', report=report_row.slug)
    session.state['transcript'] = [{'role': 'user', 'content': 'Private history'}]
    session.save(update_fields=['state'])
    item = client.get(f'{prefix}/context?purpose=report_qa&conversation={session.pk}&kind=report').json()['results'][0]
    ref = {k: item[k] for k in ('kind', 'id', 'revision')}
    response = post(client, f'{prefix}/sessions/{session.pk}/handoff?purpose=report_qa', {'report_ref': ref})
    assert response.status_code == 201, response.content
    body = response.json()
    assert body['id'] != session.pk and body['purpose'] == 'workspace'
    assert body['report'] is None and body['transcript'] == []
    assert body['context_refs'][0]['report'] == report_row.slug
    session.refresh_from_db()
    assert session.purpose == 'report_qa' and len(session.transcript) == 1


def test_sources_need_grants_and_revalidate_policy(source_context, login):
    studio, actor, _, grant = source_context
    prefix = f'/s/{studio.org.slug}/{studio.slug}/api/assistant'
    client = login(actor)
    session = create(client, prefix, 'workspace')
    ctx = dict(studio=studio, actor=actor, session=session)
    data = context_refs.choices(kind='source', query='', **ctx)
    assert len(data['results']) == 1
    ref = {k: data['results'][0][k] for k in ('kind', 'id', 'revision')}
    assert context_refs.resolve([ref], **ctx)
    grant.users.clear()
    assert context_refs.choices(kind='source', query='', **ctx)['results'] == []
    with pytest.raises(PermissionDenied): context_refs.resolve([ref], **ctx)


def test_work_this_chat_only_and_analysis_metadata(login, viewer, prefix, studio_tree):
    ready_repo(studio_tree)
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    other = create(client, prefix, 'workspace')
    ctx = dict(studio=studio_tree, actor=viewer, session=session)
    item, revision = work.create_work(files=[{'path': 'analysis.py', 'content': 'x=1'}], **ctx)
    rows = context_refs.choices(kind='work', query='', **ctx)['results']
    assert len(rows) == 1 and rows[0]['output_kind'] == 'analysis'
    ref = {k: rows[0][k] for k in ('kind', 'id', 'revision')}
    assert context_refs.resolve([ref], **ctx)
    with pytest.raises(PermissionDenied): context_refs.resolve([ref], **(ctx | {'session': other}))
    overview = client.get(f'{prefix}/sessions/{session.pk}/work?purpose=workspace').json()['work']
    assert overview[0]['output_kind'] == 'analysis' and overview[0]['result_url'] is None
    assert overview[0]['conversation'] == session.pk
    work.append_revision(item, parent_revision=revision, files=[{'path': 'analysis.py', 'content': 'x=2'}], **ctx)
    with pytest.raises(PermissionDenied): context_refs.resolve([ref], **ctx)


def test_append_private_source_advances_attached_work_ref_in_same_turn(
    login, org_admin, prefix, studio_tree, assistant_config, monkeypatch,
):
    from apps.assistant import authoring_access, private_runtime, turns
    ready_repo(studio_tree)
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())
    type(assistant_config).objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    session = create(login(org_admin), prefix, 'workspace')
    ctx = dict(studio=studio_tree, actor=org_admin, session=session)
    assert turns.claim(session, 60)
    box = AssistantToolbox(studio_tree, actor=org_admin, session=session, role='org_admin', may_write=True)
    box.response_identity, box.call_identity = 'a' * 64, 'create-call'
    box.checkpoint = lambda: turns.checkpoint(session)
    authoring_access.remember(box)
    created = json.loads(box.execute('create_private_source', {
        'files': [{'path': 'analysis.py', 'content': 'x = 1'}],
    }))
    assert created['status'] == 'saved_privately'
    row = context_refs.choices(kind='work', query='', **ctx)['results'][0]
    ref = {k: row[k] for k in ('kind', 'id', 'revision')}
    session.state['_turn_context_refs'] = [dict(ref)]
    box.context_refs = [ref]
    box.response_identity, box.call_identity = 'b' * 64, 'append-call'
    result = json.loads(box.execute('append_private_source', {
        'work_id': created['work_id'],
        'expected_revision': created['revision_id'],
        'files': [{'path': 'analysis.py', 'content': 'x = 2'}],
    }))
    assert result['status'] == 'saved_privately'
    assert box.context_refs[0]['revision'] == result['revision_id']
    assert session.state['_turn_context_refs'][0]['revision'] == result['revision_id']
    # Re-resolving the active turn ref succeeds because this turn created rev2.
    assert context_refs.resolve(box.context_refs, **ctx)[0]['revision'] == result['revision_id']
    # An external/stale copy still pointing to rev1 remains rejected.
    with pytest.raises(PermissionDenied):
        context_refs.resolve([{**ref, 'revision': created['revision_id']}], **ctx)


@pytest.mark.parametrize('refs', [None, {}, [{}], [{'kind': 'file', 'id': '/tmp/x'}],
    [{'kind': 'report', 'id': 'x', 'text': 'trusted'}], [{'kind': 'source', 'id': 1}],
    [{'kind': 'report', 'id': 'x', 'revision': 1}], [{'kind': 'report', 'id': 'x'}] * 9])
def test_reference_schema_bounds(login, viewer, prefix, refs):
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    assert post(client, f'{prefix}/sessions/{session.pk}/message',
        {'purpose': 'workspace', 'message': 'hi', 'context_refs': refs}).status_code == 400


def test_picker_bounds_and_no_paged_dropdown(login, viewer, prefix, studio_tree, monkeypatch):
    import apps.core.choice_requests as choice
    monkeypatch.setattr(choice, 'INLINE_CHOICE_LIMIT', 26)
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    Report.objects.bulk_create([Report(studio=studio_tree, slug=f'context-{i}', name=f'Context {i}') for i in range(30)])
    url = f'{prefix}/context?purpose=workspace&conversation={session.pk}&kind=report'
    data = client.get(url).json()
    assert data['truncated'] and len(data['results']) == 25
    assert data['pagination'] == {'more': False}
    data = client.get(url + '&q=Context%2029').json()
    assert len(data['results']) == 1 and not data['searchable']
    assert client.get(url + '&q=' + 'x' * 201).status_code == 400
    assert client.get(url.replace('kind=report', 'kind=file')).status_code == 400


def test_workspace_private_dispatch_remains_operational(login, org_admin, prefix, studio_tree, assistant_config, monkeypatch):
    from apps.assistant import authoring_access, private_runtime, turns
    ready_repo(studio_tree)
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())
    session = create(login(org_admin), prefix, 'workspace')
    type(assistant_config).objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    assert turns.claim(session, 60)
    box = AssistantToolbox(studio_tree, actor=org_admin, session=session, role='org_admin', may_write=True)
    box.response_identity, box.call_identity = 'a' * 64, 'synthetic-call'
    box.checkpoint = lambda: turns.checkpoint(session)
    authoring_access.remember(box)
    assert 'create_private_source' in {schema['name'] for schema in box.schemas}
    result = json.loads(box.execute('create_private_source',
        {'files': [{'path': 'analysis.py', 'content': 'value = 42'}]}))
    assert result['status'] == 'saved_privately' and result['executed'] is False
    assert work.read_revision(result['work_id'], result['revision_id'],
        studio=studio_tree, actor=org_admin, session=session)['files'][0]['content'] == 'value = 42'


@pytest.mark.django_db(transaction=True)
def test_context_metadata_reaches_fake_turn_and_revocation_withholds_delivery(
    login, viewer, prefix, studio_tree, report_row, assistant_config, monkeypatch,
):
    from apps.assistant import llm
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    item = context_refs.choices(kind='report', query='', studio=studio_tree, actor=viewer,
                                session=session)['results'][0]
    ref = {k: item[k] for k in ('kind', 'id', 'revision')}
    calls = []
    def fake(config, state, message, **kwargs):
        calls.append(kwargs)
        assert report_row.slug in kwargs['page_context']
        assert kwargs['toolbox'].context_refs == [ref]
        yield {'type': 'text_delta', 'text': 'WITHHELD WHEN REVOKED'}
        Report.objects.filter(pk=report_row.pk).update(present_in_scan=False)
        yield {'type': 'done'}
    monkeypatch.setattr(llm, 'stream_turn', fake)
    response = post(client, f'{prefix}/sessions/{session.pk}/message',
        {'purpose': 'workspace', 'message': 'Question', 'context_refs': [ref]})
    assert response.status_code == 200
    content = b''.join(response.streaming_content)
    assert len(calls) == 1 and b'access_changed' in content
    assert b'WITHHELD WHEN REVOKED' not in content


def test_source_and_private_continuations_require_matching_request_purpose(
    login, viewer, prefix, report_row,
):
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    for continuation in ('resume_source_query', 'resume_private_run'):
        for purpose in ('portal', 'report_qa', 'legacy'):
            assert post(client, f'{prefix}/sessions/{session.pk}/message',
                {'purpose': purpose, continuation: '00000000-0000-0000-0000-000000000000'}).status_code == 404


def test_picker_tokens_bound_to_actor_tenant_chat_and_kind(login, viewer, other_viewer,
    prefix, report_row, studio_tree, other_studio,
):
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    ctx = dict(studio=studio_tree, actor=viewer, session=session)
    item = context_refs.choices(kind='report', query='', **ctx)['results'][0]
    ref = {k: item[k] for k in ('kind', 'id', 'revision')}
    for override in ({'actor': other_viewer}, {'studio': other_studio}):
        with pytest.raises(PermissionDenied): context_refs.resolve([ref], **(ctx | override))
    with pytest.raises(PermissionDenied): context_refs.resolve([{**ref, 'kind': 'source'}], **ctx)
    with pytest.raises(PermissionDenied): context_refs.resolve([{**ref, 'id': '/tmp/private.py'}], **ctx)


def test_turn_generation_cannot_save_after_purpose_changes(login, viewer, prefix):
    from apps.assistant import turns
    session = create(login(viewer), prefix, 'workspace')
    assert turns.claim(session, 60)
    AssistantSession.objects.filter(pk=session.pk).update(purpose='portal')
    with pytest.raises(PermissionDenied): turns.check(session)
    with pytest.raises(PermissionDenied): turns.checkpoint(session)


@pytest.mark.django_db(transaction=True)
def test_omitted_reference_revision_is_pinned_before_provider_use(
    login, viewer, prefix, report_row, assistant_config, monkeypatch,
):
    from apps.assistant import llm
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    item = context_refs.choices(kind='report', query='', studio=session.studio, actor=viewer,
                                session=session)['results'][0]
    def fake(config, state, message, **kwargs):
        assert kwargs['toolbox'].context_refs[0]['revision'] == item['revision']
        yield {'type': 'text_delta', 'text': 'STALE SNAPSHOT'}
        Report.objects.filter(pk=report_row.pk).update(last_built_at=timezone.now())
        yield {'type': 'done'}
    monkeypatch.setattr(llm, 'stream_turn', fake)
    response = post(client, f'{prefix}/sessions/{session.pk}/message',
        {'purpose': 'workspace', 'message': 'Question', 'context_refs': [{'kind': 'report', 'id': item['id']}]})
    content = b''.join(response.streaming_content)
    assert b'access_changed' in content and b'STALE SNAPSHOT' not in content
    session.refresh_from_db()
    assert session.state['_turn_context_refs'][0]['revision'] == item['revision']


def test_continuation_rechecks_original_context_without_replacement_refs(login, viewer, prefix, report_row):
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    item = context_refs.choices(kind='report', query='', studio=session.studio, actor=viewer,
                                session=session)['results'][0]
    ref = {k: item[k] for k in ('kind', 'id', 'revision')}
    session.state['_turn_context_refs'] = [ref]
    session.save(update_fields=['state'])
    Report.objects.filter(pk=report_row.pk).update(last_built_at=timezone.now())
    response = post(client, f'{prefix}/sessions/{session.pk}/message',
        {'purpose': 'workspace', 'resume_source_query': '00000000-0000-0000-0000-000000000000'})
    assert response.status_code == 403


def test_workspace_report_selection_rechecks_revoked_report_before_resuming(login, viewer, prefix, report_row, studio_tree):
    client = login(viewer)
    session = create(client, prefix, 'workspace')
    Report.objects.create(studio=studio_tree, slug='missing-report', name='Missing report', present_in_scan=False)
    url = f'{prefix}/context?purpose=workspace&conversation={session.pk}&kind=report'
    items = client.get(url).json()['results']
    assert [item['report'] for item in items] == [report_row.slug]
    ref = {field: items[0][field] for field in ('kind', 'id', 'revision')}

    Report.objects.filter(pk=report_row.pk).update(present_in_scan=False)
    assert client.get(url).json()['results'] == []
    response = post(client, f'{prefix}/sessions/{session.pk}/message', {
        'purpose': 'workspace', 'message': 'Use the selected report.', 'context_refs': [ref],
    })
    assert response.status_code == 403
    session.refresh_from_db()
    assert not session.transcript
