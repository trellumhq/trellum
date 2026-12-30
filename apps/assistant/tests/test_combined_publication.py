# ruff: noqa: F401,F811
"""Real admission, publisher and activation with only external transport replaced."""
import copy
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client
from django.utils import timezone

from apps.assistant import disclosure_approval as approval, publication_flows as combined
from apps.assistant import native_activation as activation, publication_operations as worker
from apps.assistant import publisher_process, work
from apps.assistant.models import PublicationDisclosureIntent, SourceDisclosureConfirmation
from apps.assistant.publication_models import PublicationIntent, PublicationReceipt
from apps.assistant.publication_operation_models import PublicationOperation
from apps.assistant.publisher_models import PublicationAttempt, PublicationSlot
from apps.assistant.native_activation_models import NativeActivationOperation
from apps.assistant.storage_models import ChatStorageRecord
from apps.assistant.tests.test_publication_flow import (
    native, make_review, backend, ctx, fast_renderer, installed_package,
    trusted_install, action_authority, source_context, succeeded_query,
)
from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant.tests.test_source_confirmation import url
from apps.assistant.tests.test_publisher import successful
from apps.assistant.tests.test_publication_git import base
from apps.assistant.tests.test_remote_verification import PROOF
from apps.reports.models import Report, SourceQuarantine
from apps.reports.native_models import NativeReportArtifact
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def ready(native, login, monkeypatch, settings):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    ctx, source, revision, candidate, repo, preparation = native
    repo = ready_repo(ctx['studio'], auth_method='https_token', token='synthetic-token')
    root, reports = base()
    with patch.dict(PROOF, root_tree=root['sha'], reports_tree=reports['sha']):
        review = make_review(native, confirm=False)
    client = login(ctx['actor'])
    calls = []
    def transport(value, *, alive):
        assert not connection.in_atomic_block and alive()
        calls.append(copy.deepcopy(value))
        if value['mode'] == 'observe':
            return {'state': 'success', 'proof': {'repository_node': 'R_12', 'repository_number': 12,
                'ref_node': 'REF_12_main', 'qualified_ref': 'refs/heads/main', 'expected_parent': PROOF['base'],
                'root': root, 'reports': reports}}
        return successful(value['request'])
    monkeypatch.setattr(publisher_process, 'run', transport)
    response = client.get(url(ctx, 'assistant-publication-disclosure', review_id=review.pk))
    assert response.status_code == 200, response.content
    summary = response.json()
    assert summary['dispatch_available'], summary
    body = {'operation_id': str(uuid.uuid4()), 'approval_token': summary['approval_token'],
        'policy': summary['policy'], 'acknowledged': True}
    return ctx, source, review, client, body, calls, transport


def post(ready, **changes):
    ctx, _, review, client, body, *_ = ready
    return client.post(url(ctx, 'assistant-publish-report', review_id=review.pk), body | changes,
        content_type='application/json')


def discover(ready):
    ctx, source, _, client, *_ = ready
    return client.get(url(ctx, 'assistant-work-publication-flow', work_id=source.pk))


def test_atomic_real_dispatch_activation_and_lost_response(ready):
    ctx, _, review, client, body, calls, _ = ready
    first = post(ready)
    assert first.status_code == 202, first.content
    result = first.json()
    assert result['state'] == 'queued' and not result['repository_saved'] and not calls
    assert not SourceDisclosureConfirmation.objects.exists()
    assert PublicationDisclosureIntent.objects.count() == PublicationIntent.objects.count() == PublicationOperation.objects.count() == 1
    assert post(ready).json() == result
    assert discover(ready).json()['operation']['operation_id'] == body['operation_id']
    assert worker.process_next()
    saved = client.get(result['status_url']).json()
    assert saved['repository_saved'] and saved['state'] == 'activating' and not saved['live']
    assert NativeActivationOperation.objects.count() == 1
    activation.finalize(NativeActivationOperation.objects.get().pk)
    activation.process_next()
    live = client.get(result['status_url']).json()
    assert live['state'] == 'succeeded' and live['live'] and live['repository_saved']
    assert client.get(live['availability']['report_url']).status_code == 200
    assert [c['mode'] for c in calls] == ['observe', 'observe', 'publish']
    assert post(ready).status_code == 202
    worker.process_next(); activation.process_next()
    assert len(calls) == 3 and Report.objects.filter(slug='fresh').count() == 1


def test_restart_after_git_success_before_continuation(ready):
    ctx, _, _, client, body, calls, _ = ready
    status = post(ready).json()['status_url']
    # Simulate process death after exact Git outcome was durably recorded.
    with patch.object(combined, 'continue_activation', side_effect=SystemExit):
        with pytest.raises(SystemExit): worker.process_next()
    assert PublicationAttempt.objects.get().state == 'succeeded'
    assert not NativeActivationOperation.objects.exists()
    PublicationOperation.objects.update(lease_until=timezone.now()-timedelta(seconds=1), next_at=timezone.now())
    worker.process_next(); activation.process_next()
    assert client.get(status).json()['live']
    assert [c['mode'] for c in calls].count('publish') == 1


@pytest.mark.parametrize('failure', ['queue', 'audit'])
def test_approval_admission_and_storage_rollback(ready, monkeypatch, failure):
    if failure == 'queue':
        monkeypatch.setattr(worker, 'enqueue', lambda *a: (_ for _ in ()).throw(work.WorkError('queue unavailable')))
    else:
        monkeypatch.setattr('apps.assistant.publication_admission.audit_system', lambda *a, **k: None)
    assert post(ready).status_code == 409
    assert not any(m.objects.exists() for m in (PublicationDisclosureIntent, PublicationOperation,
        PublicationIntent, PublicationReceipt, SourceQuarantine))
    assert not ChatStorageRecord.objects.filter(kind='publicationdisclosureintent').exists()
    assert not ready[5]


@pytest.mark.parametrize('change', ['token', 'ack', 'policy', 'source', 'config', 'session', 'expiry', 'authority'])
def test_changed_inputs_fail_before_dispatch(ready, change):
    ctx, source, review, client, body, calls, _ = ready
    changes = {}
    if change == 'token': changes['approval_token'] = body['approval_token'] + 'x'
    if change == 'ack': changes['acknowledged'] = 1
    if change == 'policy': changes['policy'] = 'legacy'
    if change == 'source': work.append_revision(source, parent_revision=review.revision_id, files=review.content['files'], **ctx)
    if change == 'config': StudioRepo.objects.filter(studio=ctx['studio']).update(branch='other')
    if change == 'session': client.logout(); client.force_login(ctx['actor'])
    if change == 'authority':
        from apps.orgs.models import OrgAssistantConfig
        OrgAssistantConfig.objects.filter(org=ctx['studio'].org).update(actions_enabled=False)
    if change == 'expiry':
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_sourcereview SET expires_at=%s WHERE id=%s',
                [timezone.now()-timedelta(seconds=1), review.pk])
    assert post(ready, **changes).status_code in (403, 409)
    assert not PublicationOperation.objects.exists() and not calls


@pytest.mark.parametrize('when', ['queued', 'writing', 'saved', 'activated'])
def test_cancel_boundaries_keep_factual_save_and_live(ready, monkeypatch, when):
    ctx, _, _, client, body, calls, transport = ready
    result = post(ready).json()
    def cancel():
        return client.post(result['cancel_url'], {}, content_type='application/json')
    if when == 'queued':
        assert cancel().status_code == 200
    if when == 'writing':
        def during(value, *, alive):
            if value['mode'] == 'publish':
                assert cancel().status_code == 200
                calls.append(copy.deepcopy(value))
                return successful(value['request'])
            return transport(value, alive=alive)
        monkeypatch.setattr(publisher_process, 'run', during)
    worker.process_next()
    if when == 'saved': assert cancel().status_code == 200
    activation.process_next()
    if when == 'activated': assert cancel().status_code == 200
    final = client.get(result['status_url']).json()
    assert final['cancel_requested']
    assert final['repository_saved'] == (when != 'queued')
    assert final['live'] == (when == 'activated')
    assert final['state'] == ('cancelled' if when == 'queued' else 'succeeded' if when == 'activated' else 'saved')
    assert [c['mode'] for c in calls].count('publish') == (when != 'queued')


def test_unknown_write_never_replayed_and_discoverable(ready, monkeypatch):
    ctx, _, _, client, body, calls, transport = ready
    result = post(ready).json()
    def lost(value, *, alive):
        if value['mode'] == 'publish':
            calls.append(copy.deepcopy(value))
            return {'state': 'unknown'}
        if value['mode'] == 'reconcile':
            calls.append(copy.deepcopy(value))
            return {'state': 'success', 'proof': {'commit': None}}
        return transport(value, alive=alive)
    monkeypatch.setattr(publisher_process, 'run', lost)
    worker.process_next()
    assert client.get(result['status_url']).json()['state'] == 'unconfirmed'
    PublicationOperation.objects.update(next_at=timezone.now())
    worker.process_next()
    assert [c['mode'] for c in calls].count('publish') == 1
    assert discover(ready).json()['operation']['state'] == 'unconfirmed'
    assert not NativeActivationOperation.objects.exists()


def test_saved_only_after_authority_expires(ready):
    ctx, _, _, client, body, calls, _ = ready
    result = post(ready).json()
    worker.process_next()
    with patch('django.utils.timezone.now', return_value=timezone.now()+timedelta(minutes=6)):
        activation.process_next()
        final = client.get(result['status_url']).json()
    assert final['repository_saved'] and not final['live'] and final['state'] == 'saved'
    assert not NativeReportArtifact.objects.exists() and len(calls) == 3


def test_csrf_extra_body_and_legacy_token_cannot_approve(ready):
    ctx, _, review, client, body, calls, _ = ready
    endpoint = url(ctx, 'assistant-publish-report', review_id=review.pk)
    strict = Client(enforce_csrf_checks=True); strict.cookies = client.cookies.copy()
    assert strict.post(endpoint, body, content_type='application/json').status_code == 403
    assert client.get(endpoint).status_code == 405
    assert post(ready, extra='x').status_code == 409
    assert client.post(endpoint, body, content_type='application/json', HTTP_X_TRELLUM_CHAT_ACTOR='123').status_code == 403
    assert not PublicationDisclosureIntent.objects.exists() and not calls


def test_new_approval_cannot_select_legacy_publication(ready):
    ctx, _, review, client, body, calls, _ = ready
    legacy = {'operation_id': body['operation_id'], 'action': 'publish_to_repository',
        'digest': review.digest, 'view_token': body['approval_token']}
    assert client.post(url(ctx, 'assistant-publication-create', review_id=review.pk),
        legacy, content_type='application/json').status_code == 403
    assert not PublicationIntent.objects.exists() and not calls


def test_new_uuid_cannot_repeat_destination_and_review_erasure_retains_outcome(ready):
    ctx, _, review, client, body, calls, _ = ready
    result = post(ready).json()
    assert post(ready, operation_id=str(uuid.uuid4())).status_code == 409
    assert PublicationDisclosureIntent.objects.count() == PublicationOperation.objects.count() == 1
    worker.process_next(); activation.process_next()
    from apps.assistant import source_review
    source_review.cancel_review(review.pk, **ctx)
    final = client.get(result['status_url']).json()
    assert final['repository_saved'] and final['live'] and final['state'] == 'succeeded'
    assert discover(ready).json()['operation']['operation_id'] == body['operation_id']
    assert not PublicationDisclosureIntent.objects.exists()
    assert not ChatStorageRecord.objects.filter(kind='publicationdisclosureintent').exists()
    assert PublicationReceipt.objects.exists() and SourceQuarantine.objects.exists()
    assert not worker.process_next() and [x['mode'] for x in calls].count('publish') == 1


@pytest.mark.parametrize('change', ['session_epoch', 'mfa'])
def test_worker_uses_fresh_session_and_mfa_policy(ready, change):
    ctx, _, _, client, _, calls, _ = ready
    post(ready)
    if change == 'session_epoch':
        session = client.session; session['sp_epoch'] = ctx['actor'].auth_epoch + 1; session.save()
    else:
        from apps.orgs.models import OrgSecurityPolicy
        OrgSecurityPolicy.objects.create(org=ctx['studio'].org, require_mfa=True, mfa_grace_days=0)
    worker.process_next()
    assert PublicationOperation.objects.get().state == 'refused' and not calls


def test_unavailable_renderer_and_access_setup_fail_closed(ready, settings):
    ctx, _, review, client, _, calls, _ = ready
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = False
    response = client.get(url(ctx, 'assistant-publication-disclosure', review_id=review.pk))
    assert response.status_code == 200
    assert not response.json()['dispatch_available'] and response.json()['publish_url'] is None
    assert post(ready).status_code == 409
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    with patch('apps.assistant.output_evidence.renderer_identity', return_value=None):
        response = client.get(url(ctx, 'assistant-publication-disclosure', review_id=review.pk))
        assert response.status_code == 200
        assert not response.json()['dispatch_available'] and response.json()['reason']
        assert post(ready).status_code == 409
    assert not calls and not PublicationOperation.objects.exists()


@pytest.mark.heavy
def test_current_work_discovery_is_bounded_at_chat_capacity(ready):
    from django.test.utils import CaptureQueriesContext
    ctx, source, review, client, body, calls, _ = ready
    post(ready)
    row = PublicationOperation.objects.get()
    with CaptureQueriesContext(connection) as small:
        first = discover(ready)
    for _ in range(31):
        PublicationOperation.objects.create(id=uuid.uuid4(), work=source, review=review,
            review_identity=review.pk, review_digest=review.digest, login_digest=row.login_digest,
            browser=row.browser, policy=row.policy, expires_at=row.expires_at, next_at=row.next_at)
    with CaptureQueriesContext(connection) as full:
        response = discover(ready)
    assert first.status_code == response.status_code == 200
    assert len(full) <= len(small) + 1
    assert len(response.content) < 8192
    discovery_queries = [q['sql'] for q in full if 'assistant_publicationoperation' in q['sql']
        and 'ORDER BY' in q['sql']]
    assert len(discovery_queries) == 1 and 'LIMIT 1' in discovery_queries[0]
    assert not calls


def test_read_rereads_row_when_attempt_commits_mid_poll(ready, monkeypatch):
    ctx, _, _, _, body, _, _ = ready
    op_id = body['operation_id']
    assert post(ready).status_code == 202
    monkeypatch.setattr(combined, 'continue_activation', lambda row, c: None)
    assert worker.process_next()
    assert not NativeActivationOperation.objects.exists()
    PublicationOperation.objects.filter(pk=op_id).update(state='continuing')

    real_owned = worker.owned
    owned_calls = []

    def fake_owned(identifier, owned_ctx):
        owned_calls.append(str(identifier))
        row = real_owned(identifier, owned_ctx)
        if len(owned_calls) == 1:
            stale = copy.copy(row)
            stale.state = 'publishing'
            return stale
        return row

    monkeypatch.setattr(worker, 'owned', fake_owned)
    result = combined.read(op_id, **ctx)
    assert result['state'] == 'activating'
    assert result['repository_saved'] is True
    assert owned_calls == [op_id, op_id]
