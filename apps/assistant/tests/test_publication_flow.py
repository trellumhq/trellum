# ruff: noqa: F811, F401
"""Real browser admission and queue/engine orchestration; synthetic transports."""
import copy
import threading
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection, connections
from django.test import Client, RequestFactory
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import publication_operations as flow, publication_views as views
from apps.assistant import publisher, publisher_process, source_review as reviews, work
from apps.assistant.models import AssistantSession, PublicationIntent, PublicationReceipt, PublicationOperation
from apps.assistant.publisher_models import PublicationAttempt, PublicationSlot
from apps.assistant.tests.test_publication_admission import (
    native, make_review, backend, ctx, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query,
)
from apps.assistant.tests.test_publication_git import base
from apps.assistant.tests.test_publisher import successful
from apps.assistant.tests.test_remote_verification import PROOF
from apps.assistant.tests.test_source_confirmation import url, viewed, post as confirm
from apps.reports.models import Report, SourceQuarantine
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def browser_ready(native, login, monkeypatch):
    ctx, source, revision, candidate, repo, preparation = native
    ready_repo(ctx['studio'], auth_method='https_token', token='synthetic-token')
    root, reports = base()
    with patch.dict(PROOF, root_tree=root['sha'], reports_tree=reports['sha']):
        review = make_review(native, confirm=False)
    client = login(ctx['actor'])
    assert confirm(client, ctx, review, viewed(client, ctx, review)).status_code == 200
    summary = client.get(url(ctx, review_id=review.pk)).json()
    assert summary['publication_eligible'] and not summary['publishable']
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
    body = {'action': 'publish_to_repository', 'operation_id': str(uuid.uuid4()),
        'digest': review.digest, 'view_token': summary['publication_token']}
    return ctx, source, review, client, body, calls, transport


def publish(ready, **changes):
    ctx, _, review, client, body, *_ = ready
    return client.post(url(ctx, 'assistant-publication-create', review_id=review.pk), body | changes,
        content_type='application/json')


def test_explicit_atomic_queue_recovery_and_worker_success(browser_ready):
    ctx, source, review, client, body, calls, _ = browser_ready
    assert not PublicationOperation.objects.exists() and not PublicationReceipt.objects.exists() and not calls
    response = publish(browser_ready)
    assert response.status_code == 202, response.content
    status_url = response.json()['status_url']
    assert response.json()['state'] == 'queued' and not calls
    assert PublicationOperation.objects.count() == PublicationIntent.objects.count() == PublicationReceipt.objects.count() == SourceQuarantine.objects.count() == 1
    assert publish(browser_ready).json() == response.json()
    # Discard the 202: the exact UUID is all read recovery needs.
    assert client.get(status_url).json()['state'] == 'queued'
    assert flow.process_next()
    result = client.get(status_url).json()
    assert result['state'] == 'succeeded' and result['repository_commit'] == 'b'*40 and not result['live']
    assert [x['mode'] for x in calls] == ['observe', 'observe', 'publish']
    assert not flow.process_next() and len(calls) == 3
    assert not Report.objects.filter(slug='fresh').exists()
    reviews.cancel_review(review, **ctx)
    assert client.get(status_url).json()['state'] == 'succeeded'
    assert publish(browser_ready).status_code == 202  # no expired consent reconstructed
    assert PublicationOperation.objects.get().review_id is None
    work.discard_work(source, **ctx)
    assert client.get(status_url).status_code == 403
    assert PublicationReceipt.objects.exists() and PublicationAttempt.objects.get().state == 'succeeded'
    assert SourceQuarantine.objects.exists() and not PublicationOperation.objects.exists()


@pytest.mark.parametrize('part', ['audit', 'queue'])
def test_queue_and_admission_rollback_together(browser_ready, monkeypatch, part):
    if part == 'audit':
        monkeypatch.setattr('apps.assistant.publication_admission.audit_system', lambda *a, **k: None)
    else:
        monkeypatch.setattr(flow, 'enqueue', lambda *a: (_ for _ in ()).throw(work.WorkError('synthetic queue failure')))
    assert publish(browser_ready).status_code == 409
    assert not any(m.objects.exists() for m in (PublicationOperation, PublicationIntent, PublicationReceipt, SourceQuarantine))
    assert not browser_ready[5]


@pytest.mark.parametrize('change', ['action', 'token', 'digest', 'identity', 'login', 'source', 'config', 'policy', 'expiry'])
def test_forged_stale_or_changed_admission_refuses(browser_ready, change):
    ctx, source, review, client, body, calls, _ = browser_ready
    changes = {}
    if change == 'action': changes['action'] = 'confirm_repository_access'
    if change == 'token': changes['view_token'] = body['view_token'] + 'x'
    if change == 'digest': changes['digest'] = '0'*64
    if change == 'identity': changes['operation_id'] = 'x'*200
    if change == 'login': client.logout(); client.force_login(ctx['actor'])
    if change == 'source': work.append_revision(source, parent_revision=review.revision_id, files=review.content['files'], **ctx)
    if change == 'config': StudioRepo.objects.filter(studio=ctx['studio']).update(branch='other')
    if change == 'policy':
        from apps.orgs.models import OrgAssistantConfig
        OrgAssistantConfig.objects.filter(org=ctx['studio'].org).update(actions_enabled=False)
    if change == 'expiry':
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_sourcereview SET expires_at=%s WHERE id=%s', [timezone.now()-timedelta(seconds=1), review.pk])
    assert publish(browser_ready, **changes).status_code in (403, 409)
    assert not PublicationOperation.objects.exists() and not calls


def test_cookie_csrf_api_mcp_and_get_boundaries(browser_ready):
    ctx, _, review, client, body, calls, _ = browser_ready
    endpoint = url(ctx, 'assistant-publication-create', review_id=review.pk)
    strict = Client(enforce_csrf_checks=True); strict.cookies = client.cookies.copy()
    assert strict.post(endpoint, body, content_type='application/json').status_code == 403
    assert client.get(endpoint).status_code == 405
    assert client.post(endpoint, body, content_type='application/json', HTTP_X_TRELLUM_CHAT_ACTOR='99999').status_code == 403
    request = RequestFactory().post('/'); request.api_key = object(); request.user = ctx['actor']
    for handler in (views.publish, views.status, views.cancel):
        assert handler.__wrapped__.__wrapped__.__wrapped__(request).status_code == 403
    from apps.assistant import mcp
    assert not any('publication' in name or 'publish_to_repository' in name for name in mcp._BY_NAME)
    assert not calls and not PublicationOperation.objects.exists()


@pytest.mark.parametrize('when', ['before', 'permitted'])
def test_cancellation_preserves_truth_and_private_status(browser_ready, monkeypatch, when):
    ctx, source, review, client, body, calls, transport = browser_ready
    response = publish(browser_ready); status_url = response.json()['status_url']
    cancel_url = url(ctx, 'assistant-publication-cancel', operation_id=body['operation_id'])
    if when == 'before':
        from apps.orgs.models import OrgAssistantConfig
        OrgAssistantConfig.objects.filter(org=ctx['studio'].org).update(actions_enabled=False)
        assert client.post(cancel_url, {}, content_type='application/json').json()['state'] == 'cancelled'
        flow.process_next()
        assert not calls
    else:
        def cancel_during_send(value, *, alive):
            if value['mode'] == 'publish':
                flow.cancel(body['operation_id'], **ctx)
                # The remote already accepted it: preserve the verified result.
                calls.append(copy.deepcopy(value))
                return successful(value['request'])
            return transport(value, alive=alive)
        monkeypatch.setattr(publisher_process, 'run', cancel_during_send)
        flow.process_next()
        assert client.get(status_url).json()['state'] == 'succeeded'
    assert client.get(status_url).json()['cancel_requested']
    assert work.PrivateWork.objects.filter(pk=source.pk).exists()
    assert not PublicationIntent.objects.exists() and SourceQuarantine.objects.exists()


@pytest.mark.parametrize('change', ['login', 'policy', 'source', 'config', 'review', 'expiry'])
def test_worker_reauthorizes_after_queue(browser_ready, change):
    ctx, source, review, client, body, calls, _ = browser_ready
    status_url = publish(browser_ready).json()['status_url']
    if change == 'login': client.logout(); client.force_login(ctx['actor'])
    if change == 'policy':
        from apps.orgs.models import OrgAssistantConfig
        OrgAssistantConfig.objects.filter(org=ctx['studio'].org).update(actions_enabled=False)
    if change == 'source': work.append_revision(source, parent_revision=review.revision_id, files=review.content['files'], **ctx)
    if change == 'config': StudioRepo.objects.filter(studio=ctx['studio']).update(branch='other')
    if change == 'review': reviews.cancel_review(review, **ctx)
    with patch('django.utils.timezone.now', return_value=timezone.now() + (timedelta(minutes=6) if change == 'expiry' else timedelta())):
        flow.process_next()
    assert client.get(status_url).json()['state'] in ('refused', 'expired')
    assert not calls
    flow.process_next(); assert not calls


def test_uncertain_never_replayed_background_readonly_recovery(browser_ready, monkeypatch):
    ctx, source, review, client, body, calls, transport = browser_ready
    result = publish(browser_ready).json()
    def lose(value, *, alive):
        if value['mode'] == 'publish':
            calls.append(copy.deepcopy(value))
            raise publisher.Refused()
        return transport(value, alive=alive)
    monkeypatch.setattr(publisher_process, 'run', lose)
    flow.process_next()
    assert client.get(result['status_url']).json()['state'] == 'unconfirmed'
    assert [c['mode'] for c in calls].count('publish') == 1
    # Reload/status GET does no remote work. Restart is a new bounded tick.
    for _ in range(3): client.get(result['status_url'])
    assert len(calls) == 3
    monkeypatch.setattr(publisher_process, 'run', transport)
    PublicationOperation.objects.update(next_at=timezone.now())
    flow.process_next()
    assert client.get(result['status_url']).json()['state'] == 'succeeded'
    assert [c['mode'] for c in calls] == ['observe', 'observe', 'publish', 'reconcile']


def test_cross_chat_tenant_and_erasure_boundary(browser_ready, member, other_studio):
    ctx, source, review, client, body, *_ = browser_ready
    publish(browser_ready)
    for override in ({'actor': member}, {'studio': other_studio}, {'session': AssistantSession.objects.create(
            user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])}):
        with pytest.raises(PermissionDenied): flow.read(body['operation_id'], **(ctx | override))
        with pytest.raises(PermissionDenied): flow.cancel(body['operation_id'], **(ctx | override))
    work.discard_work(source, **ctx)
    assert not flow.process_next() and not browser_ready[5]
    assert PublicationReceipt.objects.exists() and SourceQuarantine.objects.exists()


def test_only_ui_queue_pool_and_shutdown(browser_ready):
    ctx, source, review, client, body, calls, _ = browser_ready
    from apps.assistant import publication_admission
    intent = publication_admission.admit(review, identity=uuid.uuid4(), displayed_digest=review.digest, **ctx)
    assert not flow.process_next() and not calls  # internal intent isn't dispatch authority
    assert flow.start_for_worker(is_runner=False, pools=[]) is None


def test_no_match_bounded_backoff_never_negates_or_replays(browser_ready, monkeypatch):
    ctx, _, _, client, body, calls, transport = browser_ready
    status_url = publish(browser_ready).json()['status_url']
    def uncertain(value, *, alive):
        if value['mode'] == 'publish':
            calls.append(copy.deepcopy(value)); raise publisher.Refused()
        return transport(value, alive=alive)
    monkeypatch.setattr(publisher_process, 'run', uncertain)
    flow.process_next()
    def absent(value, *, alive):
        assert value['mode'] == 'reconcile' and alive()
        calls.append(copy.deepcopy(value))
        return {'state': 'success', 'proof': {'commit': None, 'head': PROOF['base']}}
    monkeypatch.setattr(publisher_process, 'run', absent)
    for i in range(flow.MAX_CHECKS):
        PublicationOperation.objects.update(next_at=timezone.now())
        flow.process_next()
        assert client.get(status_url).json()['state'] == 'unconfirmed'
        row = PublicationOperation.objects.get()
        assert row.checks == i + 1 and row.next_at > timezone.now()
        flow.process_next()  # not due; never busy-loop
    assert not client.get(status_url).json()['reconciling']
    PublicationOperation.objects.update(next_at=timezone.now())
    flow.process_next()
    assert [c['mode'] for c in calls].count('publish') == 1
    assert [c['mode'] for c in calls].count('reconcile') == flow.MAX_CHECKS


def test_live_browser_revocation_at_final_permit(browser_ready, monkeypatch):
    ctx, _, _, client, body, calls, transport = browser_ready
    status_url = publish(browser_ready).json()['status_url']
    def revoke(value, *, alive):
        proof = transport(value, alive=alive)
        if len(calls) == 2:
            client.logout()
        return proof
    monkeypatch.setattr(publisher_process, 'run', revoke)
    flow.process_next()
    assert [c['mode'] for c in calls] == ['observe', 'observe']
    assert PublicationAttempt.objects.get().permitted_at is None
    assert PublicationOperation.objects.get().state == 'refused'


def test_unproven_process_capacity_survives_stop_and_erasure(browser_ready, monkeypatch):
    ctx, source, _, _, body, *_ = browser_ready
    publish(browser_ready)
    monkeypatch.setattr(publisher_process, 'run', lambda *a, **k: (_ for _ in ()).throw(publisher_process.TerminationUnconfirmed()))
    with pytest.raises(publisher_process.TerminationUnconfirmed): flow.process_next()
    assert PublicationSlot.objects.get().process_active
    flow.cancel(body['operation_id'], **ctx)
    work.discard_work(source, **ctx)
    assert PublicationSlot.objects.get().process_active
    publisher.recover()
    assert PublicationSlot.objects.exists() and PublicationReceipt.objects.exists() and SourceQuarantine.objects.exists()


@pytest.mark.heavy
@pytest.mark.parametrize('kind', ['admission', 'worker'])
def test_duplicate_clicks_and_workers_have_one_dispatch(browser_ready, kind):
    from concurrent.futures import ThreadPoolExecutor
    ctx, _, review, client, body, calls, _ = browser_ready
    gate = threading.Barrier(2)
    if kind == 'worker': assert publish(browser_ready).status_code == 202
    def submit(_):
        try:
            gate.wait(timeout=10)
            if kind == 'admission':
                own = Client(**client.defaults); own.cookies = client.cookies.copy()
                return own.post(url(ctx, 'assistant-publication-create', review_id=review.pk), body, content_type='application/json').status_code
            try:
                flow.process_next()
            except reviews.ReviewBusy:
                pass
            return 200
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(submit, range(2)))
    assert set(codes) <= ({202, 409} if kind == 'admission' else {200})
    assert PublicationOperation.objects.count() == PublicationReceipt.objects.count() == 1
    assert publish(browser_ready).status_code == 202
    flow.process_next()
    assert [c['mode'] for c in calls].count('publish') == 1


def test_pool_shutdown_and_retention_quota(browser_ready, monkeypatch):
    ctx, _, _, _, body, calls, _ = browser_ready
    assert publish(browser_ready).status_code == 202
    assert not flow.process_next(pools=['synthetic-unassigned-pool'])
    shutdown = threading.Event(); shutdown.set()
    assert not flow.process_next(shutdown=shutdown) and not calls
    row = PublicationOperation.objects.get()
    assert row.worker is None
    from django.core.exceptions import ValidationError
    with pytest.raises(ValidationError): PublicationOperation.objects.update(login_digest='0'*64)
    with pytest.raises(ValidationError): PublicationOperation.objects.update(work_id=uuid.uuid4())


def test_cancel_ack_failure_rolls_back_and_status_remains(browser_ready, monkeypatch):
    ctx, _, _, client, body, *_ = browser_ready
    status_url = publish(browser_ready).json()['status_url']
    monkeypatch.setattr(flow, 'audit_system', lambda *a, **k: None)
    response = client.post(url(ctx, 'assistant-publication-cancel', operation_id=body['operation_id']), {}, content_type='application/json')
    assert response.status_code == 409
    assert client.get(status_url).json()['state'] == 'queued'
    assert PublicationIntent.objects.exists()


def test_current_token_cannot_move_operation_to_new_login(browser_ready):
    ctx, _, review, client, body, calls, _ = browser_ready
    assert publish(browser_ready).status_code == 202
    client.logout(); client.force_login(ctx['actor'])
    token = client.get(url(ctx, review_id=review.pk)).json()['publication_token']
    assert publish(browser_ready, view_token=token).status_code == 403
    # Reading its existing factual state is independently authorized by ownership.
    assert flow.read(body['operation_id'], **ctx)['state'] == 'queued'
    flow.process_next()
    assert not calls


def test_impersonation_and_existing_destination_cannot_authorize(browser_ready, superuser):
    from apps.core.impersonation import SESSION_OPERATOR_ID, SESSION_EXPIRES_AT
    ctx, _, review, client, body, calls, _ = browser_ready
    assert publish(browser_ready).status_code == 202
    assert publish(browser_ready, operation_id=str(uuid.uuid4())).status_code == 409
    assert PublicationReceipt.objects.count() == PublicationOperation.objects.count() == 1
    session = client.session; session[SESSION_OPERATOR_ID] = superuser.pk
    session[SESSION_EXPIRES_AT] = (timezone.now()+timedelta(minutes=10)).isoformat(); session.save()
    assert publish(browser_ready).status_code == 403
    assert client.get(url(ctx, 'assistant-publication-operation', operation_id=body['operation_id'])).status_code == 403
    assert client.post(url(ctx, 'assistant-publication-cancel', operation_id=body['operation_id']), {}, content_type='application/json').status_code == 403
    assert not calls


@pytest.mark.parametrize('policy', ['impersonation', 'session_epoch', 'mfa'])
def test_worker_obeys_current_browser_security_policy(browser_ready, superuser, policy):
    ctx, _, _, client, body, calls, _ = browser_ready
    assert publish(browser_ready).status_code == 202
    if policy == 'impersonation':
        from apps.core.impersonation import SESSION_OPERATOR_ID
        session = client.session; session[SESSION_OPERATOR_ID] = superuser.pk; session.save()
    elif policy == 'session_epoch':
        session = client.session; session['sp_epoch'] = ctx['actor'].auth_epoch + 1; session.save()
    else:
        from apps.orgs.models import OrgSecurityPolicy
        OrgSecurityPolicy.objects.create(org=ctx['studio'].org, require_mfa=True, mfa_grace_days=0)
    flow.process_next()
    assert PublicationOperation.objects.get().state == 'refused' and not calls


def test_deleted_studio_repo_and_quarantine_busy_do_not_strand_or_downgrade(browser_ready, monkeypatch):
    from apps.reports import quarantine
    ctx, _, review, client, body, calls, transport = browser_ready
    status_url = publish(browser_ready).json()['status_url']
    # QuarantineBusy after permitted_at must preserve 'unconfirmed' (never downgrade to 'queued').
    def uncertain(value, *, alive):
        if value['mode'] == 'publish':
            calls.append(copy.deepcopy(value)); raise publisher.Refused()
        return transport(value, alive=alive)
    monkeypatch.setattr(publisher_process, 'run', uncertain)
    flow.process_next()
    assert PublicationOperation.objects.get().state == 'unconfirmed'
    PublicationOperation.objects.update(next_at=timezone.now())
    with patch.object(publisher, 'reconcile', side_effect=quarantine.QuarantineBusy('busy')):
        flow.process_next()
    assert PublicationOperation.objects.get().state == 'unconfirmed'
    # Deleting StudioRepo transitions the operation cleanly instead of looping forever.
    StudioRepo.objects.filter(studio=ctx['studio']).delete()
    PublicationOperation.objects.update(next_at=timezone.now())
    flow.process_next()
    row = PublicationOperation.objects.get()
    assert row.state == 'unconfirmed_done' and row.worker is None
    assert client.get(status_url).status_code == 200


def test_deleted_studio_repo_before_dispatch_marks_refused(browser_ready):
    ctx, _, _, client, body, calls, _ = browser_ready
    status_url = publish(browser_ready).json()['status_url']
    StudioRepo.objects.filter(studio=ctx['studio']).delete()
    flow.process_next()
    row = PublicationOperation.objects.get()
    assert row.state == 'refused' and row.worker is None and not calls
    assert client.get(status_url).json()['state'] == 'refused'


def test_analysis_document_sidecar_text_and_disclosure_reasons(native, login, fast_renderer, settings):
    import base64
    import io
    from PIL import Image
    from apps.assistant import document_captures, document_preview, output_evidence
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    ctx, _, _, _, repo, _ = native
    Report.objects.create(studio=ctx['studio'], slug='sales', name='Sales Overview')
    buf = io.BytesIO()
    Image.new('RGB', (16, 12), 'navy').save(buf, format='PNG')
    cap, _ = document_captures.admit(
        **ctx, operation_uuid=str(uuid.uuid4()), origin='live_report', stem_hint='sales_chart', label='Sales Chart',
        raw_payload={'report_slug': 'sales', 'component_id': 'c1', 'component_title': 'Sales Chart',
                     'png_base64': base64.b64encode(buf.getvalue()).decode('ascii'), 'filters': {'country': 'NL'}},
    )
    assert document_captures.run_once() is True
    doc_files = [
        {'path': 'reports/doc-story/report.yaml', 'content': 'kind: analysis\nslug: doc-story\nname: Doc Story\n'},
        {'path': 'reports/doc-story/content.md', 'content': '## Finding\n\n![Chart](evidence/sales_chart.png)\n'},
    ]
    doc_work, doc_rev = work.create_work(files=doc_files, captures=[(cap.pk, 'sales_chart')], **ctx)
    prep = document_preview.admit(doc_work.pk, doc_rev.pk, idempotency_key='doc-flow-test', **ctx)
    assert document_preview.run_once() is True
    from apps.assistant import remote_verification as remote
    check = remote.admit(doc_work, doc_rev, selected_paths=[f['path'] for f in doc_files], slug='doc-story',
                         idempotency_key='doc-check', **ctx)
    with patch('apps.assistant.remote_verify_process.run',
               return_value={'state': 'success', 'proof': {**PROOF, 'path': 'reports/doc-story'}}):
        remote.run_once(check.pk, **ctx)
    doc_out = output_evidence.for_document(doc_rev.pk, output_evidence.renderer_identity(), ctx, preparation=prep.pk)
    review = reviews._create_review(doc_work.pk, doc_rev.pk, selected_paths=[f['path'] for f in doc_files],
                                    slug='doc-story', audience={'audience': 'studio', 'grants': []},
                                    verification=check.pk, renderer=output_evidence.renderer_identity(),
                                    preparation=prep.pk, document_output=doc_out, **ctx)
    client = login(ctx['actor'])
    summary = client.get(url(ctx, review_id=review.pk)).json()
    json_idx = next(i for i, f in enumerate(summary['files']) if f['path'].endswith('sales_chart.json'))
    resp = client.get(url(ctx, review_id=review.pk) + f'/files/{json_idx}')
    assert resp.status_code == 200, resp.content
    assert '"report_slug":"sales"' in resp.json()['source']
    # Disclosure failure reasons are specific to missing token, renderer, or missing repo.
    disc_url = url(ctx, 'assistant-publication-disclosure', review_id=review.pk)
    no_token = client.get(disc_url).json()
    assert not no_token['dispatch_available'] and 'HTTPS token' in no_token['reason']
    StudioRepo.objects.filter(pk=repo.pk).update(auth_method='https_token', token='synthetic-token')
    with patch('apps.assistant.output_evidence.renderer_identity', return_value=None):
        no_renderer = client.get(disc_url).json()
        assert not no_renderer['dispatch_available'] and 'renderer' in no_renderer['reason']
    StudioRepo.objects.filter(pk=repo.pk).delete()
    no_repo = client.get(disc_url).json()
    assert not no_repo['dispatch_available'] and 'configure a repository' in no_repo['reason']
