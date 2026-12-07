# ruff: noqa: F401,F811
"""Owned browser adapters using synthetic source/controller/package authority."""
import uuid
from unittest.mock import patch
import pytest
from django.test import Client
from django.urls import reverse
from apps.assistant import regeneration, native_source, native_replacement, agent_runs, private_preview
from apps.assistant.analysis_models import AnalysisCandidate
from apps.assistant.models import AssistantSession
from apps.assistant.regeneration_models import RegenerationPreparation
from apps.assistant.native_replacement_models import NativeSourceImport, NativeReplacementOperation
from apps.assistant.publisher_models import PublicationAttempt
from apps.assistant.tests.test_native_replacement import (
    existing, imported, reviewed, proof, native, ctx, backend, fast_renderer, installed_package,
    trusted_install, action_authority, source_context, succeeded_query, FILES,
)

pytestmark = pytest.mark.django_db(transaction=True)


def url(context, name, **kwargs):
    return reverse(name, kwargs={'org_slug': context['studio'].org.slug, 'studio_slug': context['studio'].slug, **kwargs})


def client_for(context):
    client = Client(HTTP_X_TRELLUM_CHAT_PURPOSE="workspace")
    client.force_login(context['actor'])
    return client


def handoff(existing, client, operation=None):
    context, report, artifact = existing[:3]
    endpoint = url(context, 'assistant-regeneration-handoff', report_id=report.pk)
    body = {'operation_id': str(operation or uuid.uuid4()), 'expected_receipt': str(artifact.receipt_identity)}
    return endpoint, body, client.post(endpoint, body, content_type='application/json')


def test_handoff_idempotent_no_get_work_and_owned_status(existing, make_user, grant_studio):
    context = existing[0]
    other = make_user('fresh-developer@example.invalid', org=context['studio'].org)
    grant_studio(other, context['studio'], 'developer')
    current = context | {'actor': other}
    client = client_for(current)
    count = AssistantSession.objects.count()
    endpoint = url(context, 'assistant-regeneration-handoff', report_id=existing[1].pk)
    assert client.get(endpoint).status_code == 405
    assert AssistantSession.objects.count() == count and not NativeSourceImport.objects.exists()
    endpoint, body, response = handoff(existing, client)
    assert response.status_code == 202, response.content
    result = response.json()
    assert client.post(endpoint, body, content_type='application/json').json() == result
    assert NativeSourceImport.objects.count() == 1 and AssistantSession.objects.count() == count + 1
    session = AssistantSession.objects.get(pk=result['conversation'])
    assert session.user == other and session.state.get('transcript') == [] and session.purpose == 'workspace'
    with patch.object(native_source, 'run_once', side_effect=AssertionError('GET dispatch')):
        assert client.get(result['status_url']).json()['state'] == 'pending'
        lost = endpoint + '/' + body['operation_id']
        assert client.get(lost).json()['conversation'] == session.pk
    assert client_for(context).get(result['status_url']).status_code == 404
    assert client.post(result['status_url'] + '/cancel', {}, content_type='application/json').status_code == 200
    assert client.get(result['status_url']).json()['state'] == 'cancelled'
    assert not PublicationAttempt.objects.exists()


@pytest.mark.parametrize('boundary', ['csrf', 'viewer', 'receipt', 'source-sharing'])
def test_handoff_fences(existing, boundary, make_user, grant_studio, assistant_config):
    context = existing[0]
    client = client_for(context)
    if boundary == 'viewer':
        actor = make_user('viewer-regen@example.invalid', org=context['studio'].org)
        grant_studio(actor, context['studio'], 'viewer')
        client = client_for(context | {'actor': actor})
    elif boundary == 'csrf':
        secure = Client(enforce_csrf_checks=True); secure.cookies = client.cookies; client = secure
    elif boundary == 'source-sharing':
        assistant_config.share_report_source = False; assistant_config.save()
    endpoint = url(context, 'assistant-regeneration-handoff', report_id=existing[1].pk)
    body = {'operation_id': str(uuid.uuid4()), 'expected_receipt': str(uuid.uuid4() if boundary == 'receipt' else existing[2].receipt_identity)}
    conversations_before = set(AssistantSession.objects.values_list('pk', flat=True))
    assert client.post(endpoint, body, content_type='application/json').status_code in (403, 409)
    assert not NativeSourceImport.objects.exists()
    assert set(AssistantSession.objects.values_list('pk', flat=True)) == conversations_before


def test_pending_replacement_review_protects_published_generation(existing, backend, settings):
    from django.utils import timezone
    from apps.orgs.models import Organization
    from apps.orgs.generated_retention_guard import expire_report
    from apps.assistant.preview_models import PreviewReservation
    context, report = existing[:2]
    imported_row = imported(existing)
    revision = imported_row.work.revisions.get()
    run, _ = agent_runs.admit_run(imported_row.work_id, revision, kind='report', idempotency_key=str(uuid.uuid4()), **context)
    assert backend[0].run_once(run, **context).code == 'succeeded'
    candidate = AnalysisCandidate.objects.get(run=run)
    preparation = regeneration.prepare(imported_row.pk, candidate=candidate.pk, operation_id=uuid.uuid4(), **context)
    assert private_preview.run_once()
    assert not PreviewReservation.objects.filter(conversation_id=context['session'].pk).exists()
    settings.CLEANUP_ENABLED = True
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    Organization.objects.filter(pk=context['studio'].org_id).update(retention_built_days=7)
    with patch('apps.reports.native_delivery_retention.expire_native', return_value=123) as expire:
        assert expire_report(report, timezone.now()) is None
        expire.assert_not_called()
    regeneration.cancel(preparation.pk, **context)
    with patch('apps.reports.native_delivery_retention.expire_native', return_value=123) as expire:
        assert expire_report(report, timezone.now()) == 123
        expire.assert_called_once()


def test_owned_durable_preparation_review_and_explicit_replacement(existing, backend):
    context = existing[0]
    imported_row = imported(existing)
    revision = imported_row.work.revisions.get()
    run, _ = agent_runs.admit_run(imported_row.work_id, revision, kind='report', idempotency_key=str(uuid.uuid4()), **context)
    assert backend[0].run_once(run, **context).code == 'succeeded'
    candidate = AnalysisCandidate.objects.get(run=run)
    client = client_for(context)
    endpoint = url(context, 'assistant-regeneration-prepare', session_id=context['session'].pk, operation_id=imported_row.pk)
    body = {'candidate': str(candidate.pk), 'operation_id': str(uuid.uuid4())}
    response = client.post(endpoint, body, content_type='application/json')
    assert response.status_code == 202, response.content
    assert client.post(endpoint, body, content_type='application/json').json() == response.json()
    assert RegenerationPreparation.objects.count() == 1
    from apps.assistant.retention import _protection
    assert _protection(context['session']) == 'deferred_active'
    assert private_preview.run_once()
    regeneration.process_next()
    prepared = RegenerationPreparation.objects.get()
    assert prepared.state == 'done', prepared.state
    summary = url(context, 'assistant-source-review', session_id=context['session'].pk, review_id=prepared.review_id)
    review = client.get(summary).json()
    assert review['replacement'] and not review['publication_eligible'] and not review['replacement_eligible']
    tokens = [client.get(summary + '/files/' + str(i)).json()['view_token'] for i in range(len(review['files']))]
    confirmed = client.post(summary + '/confirm', {'action': 'confirm_repository_access', 'view_token': review['view_token'], 'files': tokens}, content_type='application/json')
    assert confirmed.status_code == 200, confirmed.content
    review = confirmed.json()
    assert review['replacement_eligible'] and not review['publication_eligible']
    operation = str(uuid.uuid4())
    body = {'action': 'use_repository_source_for_replacement', 'operation_id': operation, 'digest': review['digest'], 'view_token': review['replacement_token']}
    with patch('apps.assistant.publication_operations.browser_current'):
        admitted = client.post(summary + '/replace', body, content_type='application/json')
        assert admitted.status_code == 202, admitted.content
        assert NativeReplacementOperation.objects.count() == 1
        status = url(context, 'assistant-regeneration-replacement-status', session_id=context['session'].pk, operation_id=operation)
        with patch.object(native_replacement, 'finalize', side_effect=AssertionError('GET dispatched')):
            assert client.get(status).json()['state'] == 'accepted'
        regeneration.process_next()
        assert client.get(status).json()['state'] == 'replaced'
    assert not PublicationAttempt.objects.exists()


def test_expired_import_is_not_replayed_and_cancel_retains_slot(existing):
    from datetime import timedelta
    from django.utils import timezone
    from django.db import models
    context = existing[0]
    row = native_source.admit(existing[1].pk, expected_receipt=existing[2].receipt_identity, operation_id=uuid.uuid4(), **context)
    models.QuerySet.update(NativeSourceImport.objects.filter(pk=row.pk), accepted_until=timezone.now() - timedelta(seconds=1))
    with patch.object(native_source, 'run_once', wraps=native_source.run_once) as dispatched:
        regeneration.process_next()
        row.refresh_from_db()
        assert row.state == 'refused'
        regeneration.process_next()
        assert not dispatched.called


def test_private_context_retains_keep_and_requires_owner(existing, make_user, grant_studio):
    context, _, _, _, source = existing
    client = client_for(context)
    source.refresh_from_db()
    keep = (source.kept_revision_id, source.kept_preview_id)
    endpoint = url(context, 'assistant-private-regeneration-context', session_id=context['session'].pk, work_id=source.pk)
    response = client.get(endpoint)
    assert response.status_code == 200, response.content
    assert response.json()['context']['work_id'] == str(source.pk)
    assert 'current data' in response.json()['prompt']
    source.refresh_from_db()
    assert keep == (source.kept_revision_id, source.kept_preview_id)

    other = make_user('other-context@example.invalid', org=context['studio'].org)
    grant_studio(other, context['studio'], 'developer')
    assert client_for(context | {'actor': other}).get(endpoint).status_code == 404


def test_imported_private_context_does_not_strip_revoked_source(existing, assistant_config):
    context = existing[0]
    imported_row = imported(existing)
    client = client_for(context)
    endpoint = url(context, 'assistant-private-regeneration-context', session_id=context['session'].pk, work_id=imported_row.work_id)
    assert client.get(endpoint).status_code == 200
    assistant_config.share_report_source = False
    assistant_config.save()
    assert client.get(endpoint).status_code == 403
    assert imported_row.work.revisions.count() == 1


def test_runner_scope_and_registration_do_not_admit_execution(existing):
    context = existing[0]
    row = native_source.admit(existing[1].pk, expected_receipt=existing[2].receipt_identity, operation_id=uuid.uuid4(), **context)
    with patch.object(native_source, 'run_once', side_effect=AssertionError('Wrong runner pool')):
        assert not regeneration.process_next(pools=['different-pool'])
    row.refresh_from_db()
    assert row.state == 'pending'
    assert regeneration.start_for_worker(is_runner=False, pools=[]) is None
    with patch.object(regeneration, 'RegenerationThread') as thread:
        assert regeneration.start_for_worker(is_runner=True, pools=['standard']) is thread.return_value
        thread.return_value.start.assert_called_once_with()


def test_status_refuses_changed_source_access_without_dispatch(existing, assistant_config):
    context = existing[0]
    client = client_for(context)
    _, _, response = handoff(existing, client)
    assert response.status_code == 202
    assistant_config.share_report_source = False
    assistant_config.save()
    with patch.object(native_source, 'run_once', side_effect=AssertionError('GET dispatched')):
        assert client.get(response.json()['status_url']).status_code == 403
    assert NativeSourceImport.objects.get().state == 'pending'


@pytest.mark.parametrize('expired', [False, True])
def test_native_host_is_read_only_for_viewer(existing, make_user, grant_studio, expired):
    from django.utils import timezone
    context, report = existing[:2]
    if expired:
        type(report).objects.filter(pk=report.pk).update(data_expired_at=timezone.now())
    viewer = make_user('view-only-regeneration@example.invalid', org=context['studio'].org)
    grant_studio(viewer, context['studio'], 'viewer')
    client = client_for(context | {'actor': viewer})
    page = client.get(url(context, 'report-page', slug=report.slug))
    assert page.status_code == 200
    assert b'data-regenerate>' not in page.content
    if expired:
        assert b'Ask a studio developer.' in page.content
    assert not NativeSourceImport.objects.exists()
    private = url(context, 'assistant-private-regeneration-context', session_id=context['session'].pk, work_id=existing[4].pk)
    assert client.get(private).status_code == 403


@pytest.mark.parametrize('can_configure', [True, False])
@pytest.mark.parametrize('unavailable', ['missing', 'disabled', 'actions', 'source'])
def test_expired_native_host_explains_setup_without_admitting_work(existing, assistant_config, grant_studio, can_configure, unavailable):
    from django.utils import timezone
    from apps.core import roles
    from apps.orgs.models import OrgMembership
    context, report = existing[:2]
    type(report).objects.filter(pk=report.pk).update(data_expired_at=timezone.now())
    OrgMembership.objects.filter(user=context['actor'], org=context['studio'].org).update(
        role=roles.ORG_ADMIN if can_configure else roles.ORG_MEMBER)
    grant_studio(context['actor'], context['studio'], roles.DEVELOPER)
    if unavailable == 'missing':
        assistant_config.delete()
    else:
        field = {'disabled': 'enabled', 'actions': 'actions_enabled', 'source': 'share_report_source'}[unavailable]
        setattr(assistant_config, field, False)
        assistant_config.save(update_fields=[field])
    sessions_before = set(AssistantSession.objects.values_list('pk', flat=True))
    response = client_for(context).get(url(context, 'report-page', slug=report.slug))
    assert response.status_code == 200
    body = response.content.decode()
    expected = {'missing': 'not configured', 'disabled': 'disabled', 'actions': 'Report authoring is disabled',
                'source': 'Report source access is unavailable'}[unavailable]
    assert expected in body
    assert ('Open AI settings' in body) is can_configure
    assert 'data-regenerate>' not in body and 'Ask a studio developer.' not in body
    if not can_configure:
        assert 'organization admin' in body
    assert set(AssistantSession.objects.values_list('pk', flat=True)) == sessions_before
    assert not NativeSourceImport.objects.exists()


def test_kept_generation_prompt_names_original_source_without_moving_keep(existing, native):
    from apps.assistant import work
    from apps.assistant.preview_models import PreparedPreview
    context, _, _, _, source = existing
    old = source.revisions.get()
    preview = PreparedPreview.objects.get(candidate__run__work=source)
    private_preview.keep(preview.preparation_id, **context)
    files = [dict(item, content=item['content'] + '\n# Later source revision\n') for item in old.content]
    latest = work.append_revision(source, parent_revision=old, files=files, **context)
    endpoint = url(context, 'assistant-private-regeneration-context', session_id=context['session'].pk, work_id=source.pk)
    response = client_for(context).get(endpoint, {'preparation': str(preview.preparation_id)})
    assert response.status_code == 200, response.content
    result = response.json()
    assert result['source_revision'] == str(old.pk) and str(old.pk) in result['prompt']
    assert result['context']['revision'] == str(latest.pk)
    source.refresh_from_db()
    assert source.kept_revision_id == old.pk and source.kept_preview_id == preview.pk
    assert source.revisions.count() == 2


def test_runner_dispatch_page_is_bounded_to_two_admitted_imports(existing):
    context = existing[0]
    for _ in range(3):
        native_source.admit(existing[1].pk, expected_receipt=existing[2].receipt_identity, operation_id=uuid.uuid4(), **context)
    with patch.object(native_source, 'run_once', side_effect=lambda identifier, **kwargs: identifier) as dispatched:
        assert regeneration.process_next()
        assert dispatched.call_count == 2
    assert NativeSourceImport.objects.filter(state='pending').count() == 3


def test_prepare_queue_skips_waiting_previews_and_quarantine_busy_does_not_abort(existing, backend, settings):
    from apps.reports import quarantine
    settings.TRELLUM_WORK_CHAT_BYTES = 256 * 1024 * 1024
    settings.TRELLUM_WORK_ORG_BYTES = 512 * 1024 * 1024
    context = existing[0]
    imported_row = imported(existing)
    revision = imported_row.work.revisions.get()
    run1, _ = agent_runs.admit_run(imported_row.work_id, revision, kind='report', idempotency_key=str(uuid.uuid4()), **context)
    assert backend[0].run_once(run1, **context).code == 'succeeded'
    cand1 = AnalysisCandidate.objects.get(run=run1)
    # 2 oldest preparations are waiting on an 'accepted' preview.
    p1 = regeneration.prepare(imported_row.pk, candidate=cand1.pk, operation_id=uuid.uuid4(), **context)
    p2 = regeneration.prepare(imported_row.pk, candidate=cand1.pk, operation_id=uuid.uuid4(), **context)
    # 3rd preparation's preview is already 'ready' (on a separate session/candidate to avoid slot limit).
    other_session = AssistantSession.objects.create(user=context['actor'], org=context['studio'].org, studio=context['studio'], purpose='workspace')
    ctx2 = context | {'session': other_session}
    imp2 = imported(existing, ctx2)
    rev2 = imp2.work.revisions.get()
    run2, _ = agent_runs.admit_run(imp2.work_id, rev2, kind='report', idempotency_key=str(uuid.uuid4()), **ctx2)
    assert backend[0].run_once(run2, **ctx2).code == 'succeeded'
    cand2 = AnalysisCandidate.objects.get(run=run2)
    p3 = regeneration.prepare(imp2.pk, candidate=cand2.pk, operation_id=uuid.uuid4(), **ctx2)
    # Complete only p3's preview so p1 and p2 remain waiting ('accepted').
    from apps.assistant.preview_models import PreviewPreparation
    PreviewPreparation.objects.filter(pk__in=[p1.preview_id, p2.preview_id]).update(state='running')
    assert private_preview.run_once() is True
    p3.preview.refresh_from_db()
    assert p3.preview.state == 'ready'
    PreviewPreparation.objects.filter(pk__in=[p1.preview_id, p2.preview_id]).update(state='accepted')

    # Add a pending import whose run_once hits QuarantineBusy; must not abort prepare queue!
    blocked_import = native_source.admit(existing[1].pk, expected_receipt=existing[2].receipt_identity, operation_id=uuid.uuid4(), **context)
    with patch.object(native_source, 'run_once', side_effect=quarantine.QuarantineBusy('busy')):
        assert regeneration.process_next() is True
    p3.refresh_from_db()
    assert p3.state == 'done'
    assert NativeSourceImport.objects.get(pk=blocked_import.pk).state == 'pending'

    # HTTP import_cancel on a 'success' import preserves 'success'.
    resp = client_for(context).post(
        url(context, 'assistant-regeneration-import-cancel', session_id=context['session'].pk, operation_id=imported_row.pk),
        {}, content_type='application/json',
    )
    assert resp.status_code == 200 and resp.json()['state'] == 'success'
