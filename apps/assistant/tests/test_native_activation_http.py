# ruff: noqa: F401,F811
"""Purpose-bound cookie/CSRF admission and independently fresh final authority."""
import pytest
from unittest.mock import patch
from django.test import Client

from apps.assistant import native_activation as activation, publication_operations
from apps.assistant.tests.test_publication_flow import (
    browser_ready, native, make_review, backend, ctx, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query, publish,
)
from apps.assistant.native_activation_models import NativeActivationOperation
from apps.reports.native_models import NativeReportArtifact

pytestmark = pytest.mark.django_db(transaction=True)


def published(browser_ready):
    response = publish(browser_ready)
    assert response.status_code == 202
    publication_operations.process_next()
    ctx, _, _, client, _, _, _ = browser_ready
    status = response.json()['status_url']
    result = client.get(status).json()
    assert result['state'] == 'succeeded' and result['availability']['eligible']
    return client, status, {'action': 'make_available_in_portal', 'view_token': result['availability']['token']}


@pytest.mark.parametrize('part', ['token', 'action', 'login', 'get', 'csrf'])
def test_explicit_activation_binding_refuses(browser_ready, part):
    client, status, body = published(browser_ready)
    url = status + '/make-available'
    if part == 'token':
        body['view_token'] += 'x'
    elif part == 'action':
        body['action'] = 'publish_to_repository'
    elif part == 'login':
        client.logout()
        client.force_login(browser_ready[0]['actor'])
    elif part == 'get':
        assert client.get(url).status_code == 405
        return
    else:
        secure = Client(enforce_csrf_checks=True)
        secure.cookies = client.cookies
        client = secure
    assert client.post(url, body, content_type='application/json').status_code == 403
    assert not NativeActivationOperation.objects.exists()
    assert not NativeReportArtifact.objects.exists()


def test_admission_idempotency_and_revoked_final_authority(browser_ready, assistant_config):
    client, status, body = published(browser_ready)
    url = status + '/make-available'
    first = client.post(url, body, content_type='application/json')
    assert first.status_code == 202
    assert client.post(url, body, content_type='application/json').json()['operation_id'] == first.json()['operation_id']
    assert NativeActivationOperation.objects.count() == 1
    assistant_config.actions_enabled = False
    assistant_config.save()
    activation.process_next()
    assert NativeActivationOperation.objects.get().state == 'refused'
    assert not NativeReportArtifact.objects.exists()


def test_explicit_cancel_prevents_worker_promotion(browser_ready):
    client, status, body = published(browser_ready)
    assert client.post(status + '/make-available', body, content_type='application/json').status_code == 202
    assert client.post(status + '/cancel-availability', {}, content_type='application/json').status_code == 200
    activation.process_next()
    assert not NativeReportArtifact.objects.exists()
    assert not activation.Output.objects.exists()


def test_removed_report_status_is_terminal_and_truthful(browser_ready):
    from apps.reports.models import Report
    client, status, body = published(browser_ready)
    assert client.post(status + '/make-available', body, content_type='application/json').status_code == 202
    activation.process_next()
    op = NativeActivationOperation.objects.get()
    assert client.post(status + '/cancel-availability', {}, content_type='application/json').json()['state'] == 'activated'
    assert NativeReportArtifact.objects.exists()
    Report.objects.filter(pk=op.report_identity).delete()
    result = client.get(status).json()['availability']
    assert result['state'] == 'removed' and result['report_url'] is None and not result['eligible']
    activation.finalize(op.pk)
    assert not NativeReportArtifact.objects.exists()


def test_studio_outcome_survives_private_review_erasure_and_payload_retention(browser_ready, settings):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    from apps.assistant import source_review
    from apps.reports.models import Report
    from django.utils import timezone
    client, status, body = published(browser_ready)
    assert client.post(status + '/make-available', body, content_type='application/json').status_code == 202
    activation.process_next()
    artifact = NativeReportArtifact.objects.get()
    field = activation.Output._meta.get_field('content')
    with patch.object(field, 'from_db_value', side_effect=AssertionError('status decrypted staging')):
        assert client.get(status).json()['availability']['state'] == 'activated'
    source_review.cancel_review(browser_ready[2], **browser_ready[0])
    assert not activation.Output.objects.exists() and not NativeActivationOperation.objects.exists()
    current = client.get(status).json()['availability']
    assert current['state'] == 'activated' and current['report_url'] and not current['eligible']
    NativeReportArtifact.objects.filter(pk=artifact.pk).update(content=None, byte_count=0)
    Report.objects.filter(pk=artifact.report_id).update(data_expired_at=timezone.now())
    current = client.get(status).json()['availability']
    assert current['state'] == 'payload_removed' and not current['eligible']
    assert current['token'] is None
