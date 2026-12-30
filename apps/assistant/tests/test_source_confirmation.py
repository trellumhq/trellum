"""Cookie-only exact-review consent; synthetic source is never executed."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import source_review as reviews, work
from apps.assistant.models import AssistantSession, SourceDisclosureConfirmation, SourceReview
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_review import setup_review, create, FILES  # noqa: F401
from apps.reports.models import SourceQuarantine
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db


def url(ctx, name='assistant-source-review', **kwargs):
    return reverse(name, kwargs={'org_slug': ctx['studio'].org.slug, 'studio_slug': ctx['studio'].slug,
        'session_id': ctx['session'].pk, **kwargs})


def viewed(client, ctx, row):
    summary = client.get(url(ctx, review_id=row.pk))
    assert summary.status_code == 200, summary.content
    j = summary.json()
    tokens = []
    for i in range(len(j['files'])):
        response = client.get(url(ctx, 'assistant-source-review-file', review_id=row.pk, index=i))
        assert response.status_code == 200
        tokens.append(response.json()['view_token'])
    return {'action': 'confirm_repository_access', 'view_token': j['view_token'], 'files': tokens}


def post(client, ctx, row, body):
    return client.post(url(ctx, 'assistant-source-review-confirm', review_id=row.pk), body, content_type='application/json')


def test_exact_view_binding_durable_idempotent_and_recovery(setup_review, login):
    ctx, repo, w, r = setup_review
    before_sha = repo.last_synced_sha
    client = login(ctx['actor']); row = create(setup_review)
    body = viewed(client, ctx, row)
    original = row.content
    with patch.object(reviews, 'audit_system', wraps=reviews.audit_system) as audit:
        # Discarding an acknowledgement leaves an authoritative read available.
        assert post(client, ctx, row, body).status_code == 200
        assert client.get(url(ctx, review_id=row.pk)).json()['confirmed']
        assert post(client, ctx, row, body).json()['confirmed']
        assert audit.call_count == 1
    assert SourceDisclosureConfirmation.objects.count() == 1
    row.refresh_from_db(); assert row.content == original
    assert not SourceQuarantine.objects.exists()
    repo.refresh_from_db()
    assert repo.remote_sha == '' and repo.last_synced_sha == before_sha
    response = client.get(url(ctx, review_id=row.pk))
    assert response['Cache-Control'] == 'private, no-store'
    assert response['X-Content-Type-Options'] == 'nosniff'
    assert not response.json()['publishable']


@pytest.mark.parametrize('tamper', ['digest', 'summary', 'files', 'order', 'action', 'boolean', 'login'])
def test_requires_exact_summary_all_files_and_login(setup_review, login, tamper):
    ctx, repo, w, r = setup_review; row = create(setup_review)
    client = login(ctx['actor']); body = viewed(client, ctx, row)
    if tamper in ('digest', 'summary'): body['view_token'] += 'x'
    if tamper == 'files': body['files'] = body['files'][:1]
    if tamper == 'order': body['files'].reverse()
    if tamper == 'action': body['action'] = 'publish'
    if tamper == 'boolean': body = {'confirmed': True}
    if tamper == 'login':
        client.logout(); client = login(ctx['actor'])
    assert post(client, ctx, row, body).status_code in (403, 409)
    assert not SourceDisclosureConfirmation.objects.exists()


@pytest.mark.parametrize('change', ['revision', 'config', 'changed_back', 'head', 'actions', 'expiry', 'cancel', 'chat', 'actor', 'studio'])
def test_effective_confirmation_rechecks_current_authority(setup_review, login, member, studio2, change):
    ctx, repo, w, r = setup_review; row = create(setup_review)
    client = login(ctx['actor']); body = viewed(client, ctx, row)
    assert post(client, ctx, row, body).json()['confirmed']
    if change == 'revision': work.append_revision(w, parent_revision=r, files=FILES, **ctx)
    if change in ('config', 'changed_back'):
        StudioRepo.objects.filter(pk=repo.pk).update(branch='changed')
        if change == 'changed_back': StudioRepo.objects.filter(pk=repo.pk).update(branch=repo.branch)
    if change == 'head': StudioRepo.objects.filter(pk=repo.pk).update(remote_sha='a' * 40)
    if change == 'actions':
        from apps.orgs.models import OrgAssistantConfig
        OrgAssistantConfig.objects.filter(org=ctx['studio'].org).update(actions_enabled=False)
    if change == 'cancel': reviews.cancel_review(row, **ctx)
    if change == 'expiry':
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_sourcereview SET expires_at=%s WHERE id=%s', [timezone.now() - timedelta(seconds=1), row.pk])
    if change == 'chat': ctx = ctx | {'session': AssistantSession.objects.create(user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])}
    if change == 'actor': client = login(member)
    if change == 'studio': ctx = ctx | {'studio': studio2}
    with patch('apps.assistant.source_review.timezone.now', return_value=timezone.now()):
        response = client.get(url(ctx, review_id=row.pk))
        assert response.status_code != 200 or not response.json()['confirmed']
        assert post(client, ctx, row, body).status_code in (403, 404, 409)


def test_view_expiry_bounds_no_urls_and_erasure(setup_review, login):
    ctx, repo, w, r = setup_review
    ready_repo(ctx['studio'], repo_url='https://secret:password@example.invalid/token/path?token=secret#secret')
    row = create(setup_review); client = login(ctx['actor']); body = viewed(client, ctx, row)
    summary = client.get(url(ctx, review_id=row.pk))
    assert all(v not in summary.content.decode() for v in ('password', 'token/path', '?token=', 'https://'))
    with patch('django.core.signing.time.time', return_value=__import__('time').time() + 1000):
        assert post(client, ctx, row, body).status_code == 403
    assert post(client, ctx, row, {'x': 'x' * (128 * 1024)}).status_code == 409
    assert client.post(url(ctx, 'assistant-source-review-confirm', review_id=row.pk), '[]', content_type='application/json').status_code == 409
    assert client.get(url(ctx, 'assistant-source-review-confirm', review_id=row.pk)).status_code == 405
    assert post(client, ctx, row, body).status_code == 200
    work.discard_work(w, **ctx)
    assert not SourceReview.objects.exists() and not SourceDisclosureConfirmation.objects.exists()


def test_inherited_revocation_invalidates_confirmed_read_and_write(source_context, assistant_config, login):
    from apps.assistant.tests.test_private_work import succeeded_query
    studio, actor, session, grant = source_context
    assistant_config.actions_enabled = True; assistant_config.save()
    ctx = dict(studio=studio, actor=actor, session=session)
    ready_repo(studio=studio, repo_url='https://example.invalid/reports.git')
    query = succeeded_query(ctx, grant)
    w, r = work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    row = reviews.create_review(w, r, selected_paths=[f['path'] for f in FILES], slug='fresh', audience={'audience': 'studio', 'grants': []}, **ctx)
    client = login(actor); body = viewed(client, ctx, row)
    assert post(client, ctx, row, body).json()['confirmed']
    grant.users.clear()
    assert client.get(url(ctx, review_id=row.pk)).status_code == 403
    assert client.get(url(ctx, 'assistant-source-review-work-status', work_id=w.pk)).status_code == 403
    assert post(client, ctx, row, body).status_code == 403
    assert client.post(url(ctx, 'assistant-source-review-cancel', review_id=row.pk), {}, content_type='application/json').json()['erased']
    assert not SourceDisclosureConfirmation.objects.exists()


def test_cookie_csrf_actor_header_and_api_key_cannot_bypass(setup_review, login):
    from django.test import Client, RequestFactory
    from apps.assistant import review_views
    ctx, repo, w, r = setup_review; row = create(setup_review)
    client = login(ctx['actor']); body = viewed(client, ctx, row)
    strict = Client(enforce_csrf_checks=True); strict.cookies = client.cookies
    assert post(strict, ctx, row, body).status_code == 403
    assert client.post(url(ctx, 'assistant-source-review-confirm', review_id=row.pk), body, content_type='application/json', HTTP_X_TRELLUM_CHAT_ACTOR='999999').status_code == 403
    # Shared session guard rejects API-key identities even with a valid cookie.
    request = RequestFactory().post('/'); request.api_key = object(); request.user = ctx['actor']
    for view in (review_views.create, review_views.summary, review_views.work_status, review_views.file_text, review_views.confirm, review_views.cancel, review_views.operation_status, review_views.operation_cancel):
        assert view.__wrapped__.__wrapped__.__wrapped__(request).status_code == 403
    from apps.assistant import mcp
    assert 'confirm_repository_access' not in mcp._BY_NAME
    assert not any('disclosure' in name or 'source_review' in name for name in mcp._BY_NAME)
    assert not SourceDisclosureConfirmation.objects.exists()


def test_audit_failure_rolls_back_consent(setup_review, login):
    ctx, repo, w, r = setup_review; row = create(setup_review)
    client = login(ctx['actor']); body = viewed(client, ctx, row)
    with patch.object(reviews, 'audit_system', return_value=None):
        assert post(client, ctx, row, body).status_code == 409
    assert not SourceDisclosureConfirmation.objects.exists()


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_concurrent_cookie_confirmation_records_one_event(setup_review, login):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.db import connections
    from django.test import Client
    from apps.core.models import AuditLog
    ctx, repo, w, r = setup_review; row = create(setup_review)
    client = login(ctx['actor']); body = viewed(client, ctx, row)
    gate = Barrier(2)
    def submit(_):
        try:
            own = Client(**client.defaults); own.cookies = client.cookies.copy()
            gate.wait(timeout=10)
            return post(own, ctx, row, body).status_code
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(submit, range(2)))
    assert all(code in (200, 409) for code in codes) and 200 in codes
    assert client.get(url(ctx, review_id=row.pk)).json()['confirmed']
    assert SourceDisclosureConfirmation.objects.count() == 1
    assert AuditLog.objects.filter(metadata__event='source_disclosure_confirmed').count() == 1


def test_permission_change_tamper_and_no_external_side_effects(setup_review, login):
    from apps.orgs.models import OrgMembership
    from apps.studios.models import StudioMembership
    from apps.assistant.models import AgentRun
    from apps.reports.models import Report
    from django.db import connection
    ctx, repo, w, r = setup_review; row = create(setup_review)
    client = login(ctx['actor']); body = viewed(client, ctx, row)
    with patch('subprocess.Popen', side_effect=AssertionError('No process allowed')), patch('apps.reports.quarantine._install_new_target', side_effect=AssertionError('No fence admission')):
        assert post(client, ctx, row, body).json()['confirmed']
    assert not SourceQuarantine.objects.exists() and not AgentRun.objects.exists() and not Report.objects.exists()
    # Still an authorized developer, but the original permission context changed.
    OrgMembership.objects.filter(user=ctx['actor'], org=ctx['studio'].org).update(role='member')
    StudioMembership.objects.create(user=ctx['actor'], studio=ctx['studio'], role='developer')
    result = client.get(url(ctx, review_id=row.pk)).json()
    assert not result['confirmed'] and 'author_authority_changed' in result['reasons']
    assert post(client, ctx, row, body).status_code == 409
    with connection.cursor() as cursor:
        cursor.execute('UPDATE assistant_sourcereview SET digest=%s WHERE id=%s', ['0' * 64, row.pk])
    assert client.get(url(ctx, review_id=row.pk)).status_code == 409


def test_create_schema_and_file_response_bounds(setup_review, login):
    import uuid
    ctx, repo, w, r = setup_review; client = login(ctx['actor'])
    response = client.post(url(ctx, 'assistant-source-review-create', work_id=w.pk), {
        'revision': str(r.pk), 'audience': 'studio', 'operation_id': str(uuid.uuid4())}, content_type='application/json')
    assert response.status_code == 202
    result = response.json(); assert result['audience'] == 'studio' and result['remote_state'] == 'unsupported'
    assert len(response.content) <= 4096 and 'source' not in result and 'snapshot' not in result
    # Legacy source-only reviews remain readable with their original disclosure contract.
    row = create(setup_review)
    response = client.get(url(ctx, 'assistant-source-review-file', review_id=row.pk, index=0))
    assert response.status_code == 200 and len(response.content) <= 13 * work.MAX_FILE_BYTES + 512 * 1024
    assert client.get(url(ctx, 'assistant-source-review-file', review_id=row.pk, index=9999)).status_code == 409
    for body in ({'revision': str(r.pk), 'audience': 'public', 'operation_id': str(uuid.uuid4())},
                 {'revision': str(r.pk), 'audience': 'studio', 'tested': True}):
        assert client.post(url(ctx, 'assistant-source-review-create', work_id=w.pk), body, content_type='application/json').status_code == 409


def test_operator_impersonation_cannot_confirm(setup_review, login, superuser):
    from apps.core.impersonation import SESSION_OPERATOR_ID, SESSION_EXPIRES_AT
    ctx, repo, w, r = setup_review; row = create(setup_review)
    client = login(ctx['actor']); body = viewed(client, ctx, row)
    # Mark the browser as impersonated without changing the author identity.
    session = client.session; session[SESSION_OPERATOR_ID] = superuser.pk
    session[SESSION_EXPIRES_AT] = (timezone.now() + timedelta(minutes=10)).isoformat(); session.save()
    for endpoint in (url(ctx, review_id=row.pk),
                     url(ctx, 'assistant-source-review-file', review_id=row.pk, index=0),
                     url(ctx, 'assistant-source-review-work-status', work_id=w.pk)):
        assert client.get(endpoint).status_code == 403
    assert client.post(url(ctx, 'assistant-source-review-create', work_id=w.pk),
        {'revision': str(r.pk), 'audience': 'private'}, content_type='application/json').status_code == 403
    assert client.post(url(ctx, 'assistant-source-review-cancel', review_id=row.pk), {}, content_type='application/json').status_code == 403
    assert post(client, ctx, row, body).status_code == 403
    assert not SourceDisclosureConfirmation.objects.exists()


def test_work_status_is_metadata_only_and_reconciles_erasure(setup_review, login, member):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    ctx, repo, w, r = setup_review; row = create(setup_review)
    client = login(ctx['actor'])
    endpoint = url(ctx, 'assistant-source-review-work-status', work_id=w.pk)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(endpoint, {'review': str(row.pk)})
    assert response.status_code == 200 and len(response.content) <= 2048
    assert response.json() == {'publication_operation_id': None, 'operation_ids': [], 'work': str(w.pk), 'latest_revision': str(r.pk),
        'latest_review': str(row.pk), 'review_exists': True}
    assert not any('"content"' in query['sql'] for query in queries)
    assert response['Cache-Control'] == 'private, no-store'
    reviews.cancel_review(row, **ctx)
    assert client.get(endpoint, {'review': str(row.pk)}).json()['review_exists'] is False
    assert client.get(endpoint).json()['latest_review'] is None
    latest = work.append_revision(w, parent_revision=r, files=FILES, **ctx)
    assert client.get(endpoint).json()['latest_revision'] == str(latest.pk)
    for params in ({'review': 'invalid'}, {'review': '0' * 100}, {'unknown': '1'}, {'review': [str(row.pk), str(row.pk)]}):
        assert client.get(endpoint, params).status_code == 409
    assert login(member).get(endpoint).status_code == 404
    other = AssistantSession.objects.create(user=ctx['actor'], org=ctx['studio'].org,
        studio=ctx['studio'], purpose='workspace')
    client = login(ctx['actor'])
    assert client.get(url(ctx | {'session': other}, 'assistant-source-review-work-status', work_id=w.pk)).status_code == 403
