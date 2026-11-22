# ruff: noqa: F401,F811
"""Combined-policy recovery and serialization at durable service boundaries."""
import threading
from datetime import timedelta

import pytest
from django.db import close_old_connections, connections
from django.utils import timezone

from apps.assistant import native_activation as activation, publication_operations as worker
from apps.assistant import publication_flows as combined, publisher_process, source_review, work
from apps.assistant.native_activation_models import NativeActivationOperation
from apps.assistant.publication_models import PublicationReceipt
from apps.assistant.publication_operation_models import PublicationOperation
from apps.assistant.publisher_models import PublicationAttempt, PublicationSlot
from apps.assistant.tests.test_publisher import successful
from apps.assistant.tests.test_combined_publication import (
    ready, native, make_review, backend, ctx, fast_renderer, installed_package,
    trusted_install, action_authority, source_context, succeeded_query, post, discover,
)
from apps.reports.native_models import NativeReportArtifact
from apps.reports.models import SourceQuarantine

pytestmark = pytest.mark.django_db(transaction=True)


def test_unknown_process_keeps_reservation_after_private_erasure(ready, monkeypatch):
    ctx, source, _, client, _, calls, transport = ready
    result = post(ready).json()
    def uncertain(value, *, alive):
        if value['mode'] == 'publish':
            calls.append(value)
            raise publisher_process.TerminationUnconfirmed()
        return transport(value, alive=alive)
    monkeypatch.setattr(publisher_process, 'run', uncertain)
    with pytest.raises(publisher_process.TerminationUnconfirmed): worker.process_next()
    assert PublicationSlot.objects.get().process_active
    assert client.get(result['status_url']).json()['state'] == 'unconfirmed'
    worker.cancel(result['operation_id'], **ctx)
    work.discard_work(source, **ctx)
    assert PublicationSlot.objects.get().process_active
    assert PublicationReceipt.objects.exists() and SourceQuarantine.objects.exists()
    assert PublicationAttempt.objects.get().permitted_at
    assert not worker.process_next()
    assert [c['mode'] for c in calls].count('publish') == 1


def test_read_only_reconciliation_success_registers_activation(ready, monkeypatch):
    ctx, _, _, client, _, calls, transport = ready
    result = post(ready).json()
    accepted = []
    def lost(value, *, alive):
        if value['mode'] == 'publish':
            calls.append(value)
            accepted.append(value['request'])
            return {'state': 'unknown'}
        if value['mode'] == 'reconcile':
            calls.append(value)
            proof = successful(accepted[0])['proof']
            return {'state': 'success', 'proof': proof | {'head': proof['commit']}}
        return transport(value, alive=alive)
    monkeypatch.setattr(publisher_process, 'run', lost)
    worker.process_next()
    assert not NativeActivationOperation.objects.exists()
    PublicationOperation.objects.update(next_at=timezone.now(), checks=worker.MAX_CHECKS - 1)
    worker.process_next()
    PublicationOperation.objects.update(next_at=timezone.now())
    worker.process_next(); activation.process_next()
    final = client.get(result['status_url']).json()
    assert final['repository_saved'] and final['live']
    assert [c['mode'] for c in calls].count('publish') == 1


@pytest.mark.heavy
def test_final_activation_serializes_cancellation_without_rollback(ready, monkeypatch):
    ctx, _, _, client, _, calls, _ = ready
    result = post(ready).json()
    worker.process_next()
    op = NativeActivationOperation.objects.get()
    entered, release = threading.Event(), threading.Event()
    original = activation._audit
    outcomes = []
    def audit(row, context):
        if row.state == 'activated':
            entered.set()
            assert release.wait(10)
        return original(row, context)
    monkeypatch.setattr(activation, '_audit', audit)
    def promote():
        close_old_connections()
        try:
            activation.finalize(op.pk)
            outcomes.append('activated')
        except BaseException as exc:
            outcomes.append(exc)
        finally:
            connections.close_all()
    thread = threading.Thread(target=promote)
    thread.start()
    try:
        assert entered.wait(10)
        assert not NativeReportArtifact.objects.exists()
        with pytest.raises(source_review.ReviewBusy):
            worker.cancel(result['operation_id'], **ctx)
    finally:
        release.set()
        thread.join(15)
    assert not thread.is_alive() and outcomes == ['activated']
    worker.cancel(result['operation_id'], **ctx)
    final = client.get(result['status_url']).json()
    assert final['cancel_requested'] and final['repository_saved'] and final['live']
    assert NativeReportArtifact.objects.count() == 1
    assert [c['mode'] for c in calls].count('publish') == 1


def test_changed_notice_requires_fresh_approval(ready, monkeypatch):
    from apps.assistant import disclosure_approval
    post(ready)
    monkeypatch.setattr(disclosure_approval, 'NOTICE', disclosure_approval.NOTICE + ' Changed notice.')
    worker.process_next()
    assert PublicationOperation.objects.get().state == 'refused'
    assert not ready[5] and not NativeActivationOperation.objects.exists()


def test_prior_approval_record_does_not_extend_original_deadline(ready):
    from unittest.mock import patch
    from apps.assistant import disclosure_approval
    from apps.assistant.publication_models import PublicationIntent
    ctx, _, review, client, body, calls, _ = ready
    approved = disclosure_approval.approve(review.pk, identity=body['operation_id'],
        token=body['approval_token'], acknowledged=True, policy=body['policy'],
        browser=client.session.session_key, **ctx)
    assert not PublicationOperation.objects.exists()
    with patch('django.utils.timezone.now', return_value=timezone.now()+timedelta(seconds=20)):
        response = post(ready)
    assert response.status_code == 202, response.content
    assert PublicationIntent.objects.get().expires_at == approved.expires_at
    assert PublicationOperation.objects.get().expires_at == approved.expires_at
    assert not calls
