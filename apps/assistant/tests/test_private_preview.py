"""PostgreSQL authority, immutable output, quotas and lifecycle; synthetic data."""
import base64
from dataclasses import replace
from datetime import timedelta
import json
import uuid

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.assistant import private_preview as preview, preview_process as process, work
from apps.assistant.analysis_models import AnalysisCandidate, AnalysisExecutionReceipt
from apps.assistant.models import AssistantSession
from apps.assistant.preview_models import PreparedPreview as Output, PreviewPreparation as Job, PreviewReservation as Slot
from apps.assistant.tests.test_private_work import ctx, succeeded_query  # noqa: F401
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate, installed_package, trusted_install, fast_renderer  # noqa: F401
from apps.core.crypto import encrypted_field_targets
from apps.core.retention import purge_assistant_sessions
from apps.orgs.models import OrgMembership

pytestmark = pytest.mark.django_db


@pytest.fixture
def candidate(ctx):
    return synthetic_candidate(ctx)


def prepared(candidate, ctx):
    job = preview.admit(candidate[2], idempotency_key='prepare-one', **ctx)
    assert preview.run_once()
    job.refresh_from_db()
    assert job.state == 'ready', job.message
    return job


def test_encrypted_immutable_output_and_exact_keep_survive_edit(candidate, ctx, fast_renderer):
    job = prepared(candidate, ctx)
    result = preview.deliver(job.pk, **ctx)
    assert 'Content-Security-Policy' in result['html']
    assert result['title'] == 'Synthetic revenue preview'
    assert result['revision'] == str(candidate[1].pk)
    row = Output.objects.get(preparation=job)
    with connection.cursor() as cursor:
        cursor.execute('SELECT content FROM assistant_preparedpreview WHERE id=%s', [row.pk])
        stored = cursor.fetchone()[0]
    assert stored.startswith('enc$1$') and 'Synthetic' not in stored
    assert (Output, ['content']) in list(encrypted_field_targets())
    row.save(update_fields=['content'])  # rotation resaves identical plaintext
    row.title = 'different'
    with pytest.raises(ValidationError):
        row.save()
    with pytest.raises(ValidationError):
        Output.objects.filter(pk=row.pk).update(title='changed')
    with pytest.raises(ValidationError):
        AnalysisCandidate.objects.filter(pk=candidate[2].pk).update(state='renderable')
    pin = preview.keep(job.pk, **ctx)
    second = work.append_revision(candidate[0], parent_revision=candidate[1], files=[{'path':'report.py','content':'# later edit'}], **ctx)
    candidate[0].refresh_from_db()
    assert candidate[0].kept_revision_id == candidate[1].pk
    assert candidate[0].kept_preview_id == row.pk
    assert pin['kept_preview'] == str(row.pk)
    overview = list(preview.overview(**ctx).object_list)
    assert overview[0]['latest_number'] == 2 and overview[0]['kept_number'] == 1
    assert second.pk != candidate[0].kept_revision_id
    assert preview.deliver(job.pk, **ctx)['id'] == str(row.pk)
    with pytest.raises(work.KeptWorkError), transaction.atomic():
        ctx['session'].delete()
    work.discard_work(candidate[0], **ctx)
    assert not Output.objects.exists() and not AnalysisCandidate.objects.exists() and not Slot.objects.exists()


def test_version_switch_is_scoped_to_ready_authorized_previews(candidate, ctx, fast_renderer):
    first = prepared(candidate, ctx)
    previews = preview.deliver(first.pk, **ctx)
    assert previews["versions"] == {}
    preview.keep(first.pk, **ctx)
    second = work.append_revision(candidate[0], parent_revision=candidate[1],
        files=[{"path": "report.py", "content": "# new title"}], **ctx)
    changed = synthetic_candidate(ctx, revision=second)
    job = preview.admit(changed[2], idempotency_key="second-preview", **ctx)
    assert preview.deliver(first.pk, **ctx)["versions"] == {}
    assert preview.run_once()
    assert preview.deliver(job.pk, **ctx)["versions"] == {"previous": {"preparation": str(first.pk), "number": 1}}
    assert preview.deliver(first.pk, **ctx)["versions"] == {"next": {"preparation": str(job.pk), "number": 2}}
    candidate[0].refresh_from_db()
    assert str(candidate[0].kept_preview_id) == previews["id"]
    with transaction.atomic():
        Output.objects.all()._erase_generated_payload(identity=Output.objects.get(preparation=job).pk,
                                                      expired_at=timezone.now())
    assert preview.deliver(first.pk, **ctx)["versions"] == {}


def test_claim_checks_authority_before_decrypt_and_delivery_reads_only_prepared_blob(candidate,ctx,fast_renderer,monkeypatch):
    from apps.core.crypto import EncryptedJSONField
    job=prepared(candidate,ctx)
    original=EncryptedJSONField.from_db_value
    def only_prepared(field,*args):
        assert field.model is Output, f'Unexpected private blob read: {field.model}'
        return original(field,*args)
    monkeypatch.setattr(EncryptedJSONField,'from_db_value',only_prepared)
    assert preview.status(job.pk,**ctx)['state']=='ready'
    assert preview.deliver(job.pk,**ctx)['title']=='Synthetic revenue preview'
    preview.keep(job.pk,**ctx)
    job2=preview.admit(candidate[2],idempotency_key='unauthorized',**ctx)
    type(ctx['actor']).objects.filter(pk=ctx['actor'].pk).update(is_active=False)
    with pytest.raises(PermissionDenied):preview._claim(job2.pk)


@pytest.mark.parametrize('change', ['actor', 'chat', 'studio', 'inactive', 'membership', 'scope', 'source'])
def test_current_authority_at_admission_completion_and_delivery(ctx, candidate, fast_renderer, member, other_studio, change):
    job = prepared(candidate, ctx)
    changed = dict(ctx)
    if change == 'actor': changed['actor'] = member
    elif change == 'chat': changed['session'] = AssistantSession.objects.create(user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])
    elif change == 'studio': changed['studio'] = other_studio
    elif change == 'inactive': type(ctx['actor']).objects.filter(pk=ctx['actor'].pk).update(is_active=False)
    elif change == 'membership': OrgMembership.objects.filter(user=ctx['actor']).delete()
    elif change == 'scope': AssistantSession.objects.filter(pk=ctx['session'].pk).update(scope='report')
    else:
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_workrevision SET source_hash=%s WHERE id=%s', ['0'*64,candidate[1].pk])
    for operation in (lambda: preview.deliver(job.pk, **changed), lambda: preview.keep(job.pk, **changed),
                      lambda: preview.admit(candidate[2].pk, idempotency_key='new', **changed)):
        with pytest.raises(PermissionDenied): operation()


@pytest.mark.parametrize('field,value', [('input_hash','0'*64), ('request_sha256','0'*64), ('input_manifest_sha256','0'*64),
    ('quarantine_sha256','0'*64), ('termination_report_sha256','bad'), ('state','ready')])
def test_forged_persisted_candidate_binding_is_rejected(candidate, ctx, fast_renderer, field, value):
    with connection.cursor() as cursor:
        cursor.execute(f'UPDATE assistant_analysiscandidate SET {field}=%s WHERE id=%s', [value,candidate[2].pk])
    with pytest.raises(PermissionDenied): preview.admit(candidate[2].pk, idempotency_key='x', **ctx)
    assert not Job.objects.exists()


def test_candidate_bytes_hash_and_safe_validation_error(candidate, ctx, fast_renderer):
    job = preview.admit(candidate[2], idempotency_key='one', **ctx)
    from apps.core.crypto import encrypt_str
    bad = encrypt_str(json.dumps([base64.b64encode(b'PRIVATE INVALID BYTES').decode()]))
    with connection.cursor() as cursor:
        cursor.execute('UPDATE assistant_analysiscandidate SET content=%s WHERE id=%s', [bad,candidate[2].pk])
    preview.run_once()
    job.refresh_from_db()
    assert job.state == 'failed' and 'PRIVATE' not in job.message
    assert not Output.objects.exists() and not Slot.objects.exists()
    item, revision, unsupported = synthetic_candidate(ctx, value=b'{"secret":"DO NOT DISCLOSE"}')
    badjob = preview.admit(unsupported, idempotency_key='two', **ctx)
    preview.run_once(); badjob.refresh_from_db()
    assert badjob.state == 'failed' and 'DO NOT' not in badjob.message


def test_idempotency_expiry_cancel_and_no_lease_capacity_release(candidate, ctx, fast_renderer):
    job = preview.admit(candidate[2], idempotency_key='one', **ctx)
    assert preview.admit(candidate[2], idempotency_key='one', **ctx).pk == job.pk
    Job.objects.filter(pk=job.pk).update(accepted_at=timezone.now()-timedelta(minutes=6))
    preview.recover(); job.refresh_from_db()
    assert job.state == 'failed' and not Slot.objects.exists()
    job2 = preview.admit(candidate[2], idempotency_key='two', **ctx)
    claimed = preview._claim(job2.pk)
    Job.objects.filter(pk=job2.pk).update(lease_expires_at=timezone.now()-timedelta(seconds=1))
    preview.recover(); job2.refresh_from_db()
    assert job2.state == 'unconfirmed' and Slot.objects.filter(pk=job2.pk,started=True).exists()
    assert not preview._live(claimed[0],ctx)
    preview.cancel(job2.pk, **ctx)
    assert Slot.objects.filter(pk=job2.pk).exists()  # no stop proof from cancellation
    Slot.objects.filter(pk=job2.pk).delete()  # test setup positively never spawned
    job3 = preview.admit(candidate[2], idempotency_key='three', **ctx)
    assert preview.cancel(job3.pk, **ctx)['state']=='cancelled'
    assert not Slot.objects.exists()
    assert not preview.run_once()


@pytest.mark.parametrize('event', ['cancel', 'erase', 'revoke', 'stale'])
def test_completion_fences_during_fake_process(candidate, ctx, fast_renderer, monkeypatch, event):
    from trellum.preview.worker import prepare
    job = preview.admit(candidate[2], idempotency_key='one', **ctx)
    def render(payload, installed, *, alive, supervision=None, max_output):
        assert Slot.objects.get(pk=job.pk).started
        if event == 'cancel': preview.cancel(job.pk, **ctx)
        elif event == 'erase': work.discard_work(candidate[0], **ctx)
        elif event == 'revoke': OrgMembership.objects.filter(user=ctx['actor']).delete()
        else: Job.objects.filter(pk=job.pk).update(lease_token=uuid.uuid4())
        assert Slot.objects.filter(pk=job.pk).exists()
        return prepare(payload)
    monkeypatch.setattr(process,'render',render)
    preview.run_once()
    assert not Output.objects.exists() and not Slot.objects.exists()


def test_upgrade_requires_new_preparation_never_retrusts_old_output(candidate, ctx, fast_renderer, monkeypatch):
    job = prepared(candidate,ctx)
    old = process.installation()
    monkeypatch.setattr(process,'installation',lambda:replace(old,fingerprint='0'*64))
    with pytest.raises(work.WorkError,match='renderer changed'): preview.deliver(job.pk,**ctx)
    with pytest.raises(PermissionDenied): preview.keep(job.pk,**ctx)
    with pytest.raises(work.WorkError): preview.admit(candidate[2],idempotency_key='prepare-one',**ctx)
    next_job=preview.admit(candidate[2],idempotency_key='new-version',**ctx)
    assert next_job.renderer != job.renderer


@pytest.mark.parametrize('mode', ['kept', 'new_revision', 'other_work', 'denied', 'same_renderer'])
def test_automatic_upgrade_admission_rechecks_current_work(candidate, ctx, fast_renderer, monkeypatch, login, member, mode):
    item, revision, report = candidate
    original = prepared(candidate, ctx)
    if mode == 'kept':
        preview.keep(original.pk, **ctx)
    elif mode == 'new_revision':
        work.append_revision(item, parent_revision=revision, files=[{'path': 'report.py', 'content': '# newer'}], **ctx)
    elif mode == 'other_work':
        report = synthetic_candidate(ctx)[2]
    if mode != 'same_renderer':
        old = process.installation()
        monkeypatch.setattr(process, 'installation', lambda: replace(old, fingerprint='0' * 64))
    client = login(member if mode == 'denied' else ctx['actor'])
    session_url = f"/s/{ctx['studio'].org.slug}/{ctx['studio'].slug}/api/assistant/sessions/{ctx['session'].pk}"
    result = client.post(session_url + f'/candidates/{report.pk}/prepare',
                         {'idempotency_key': 'auto', 'replace_preparation': str(original.pk)},
                         content_type='application/json')
    assert result.status_code in ((403, 404) if mode == 'denied' else (409,))
    assert Job.objects.count() == 1


def test_transactional_storage_reservation_covers_source_and_output(candidate,ctx,fast_renderer,settings):
    settings.TRELLUM_WORK_CHAT_BYTES = process.MAX_OUTPUT + candidate[1].byte_count + candidate[2].byte_count
    job=preview.admit(candidate[2],idempotency_key='one',**ctx)
    with pytest.raises(work.WorkLimitReached):
        work.append_revision(candidate[0],parent_revision=candidate[1],files=[{'path':'x','content':'x'}],**ctx)
    with pytest.raises(work.WorkLimitReached): preview.admit(candidate[2],idempotency_key='two',**ctx)
    assert preview.run_once() and Output.objects.count()==1 and not Slot.objects.exists()
    settings.TRELLUM_WORK_CHAT_REVISIONS = 3
    with pytest.raises(work.WorkLimitReached): preview.admit(candidate[2],idempotency_key='three',**ctx)


@pytest.mark.heavy
def test_metadata_sql25_never_decrypts_and_queries_stay_flat(ctx,candidate,fast_renderer,monkeypatch):
    prepared(candidate,ctx)
    from apps.core.crypto import EncryptedJSONField
    def no_decrypt(*args): raise AssertionError('metadata decrypted a blob')
    monkeypatch.setattr(EncryptedJSONField,'from_db_value',no_decrypt)
    with CaptureQueriesContext(connection) as queries:
        rows=preview.overview(**ctx); one=list(rows.object_list)
    count=len(queries)
    for i in range(30):
        type(candidate[0]).objects.create(studio=ctx['studio'],org=ctx['studio'].org,user=ctx['actor'],session=ctx['session'])
    with CaptureQueriesContext(connection) as queries:
        rows=preview.overview(**ctx); many=list(rows.object_list)
    assert len(one)==1 and len(many)==25 and len(queries)==count
    assert 'content' not in json.dumps(many,default=str) and len(json.dumps(many,default=str))<25000


def test_kept_retention_and_erasure_cascade(candidate,ctx,fast_renderer,settings):
    job=prepared(candidate,ctx); preview.keep(job.pk,**ctx)
    from cryptography.fernet import Fernet
    from django.core.management import call_command
    import io
    new=Fernet.generate_key().decode()
    settings.SECRET_ENCRYPTION_KEY=new+','+settings.SECRET_ENCRYPTION_KEY
    call_command('rotate_encryption',stdout=io.StringIO())
    settings.SECRET_ENCRYPTION_KEY=new
    assert preview.deliver(job.pk,**ctx)['title']=='Synthetic revenue preview'
    settings.RETENTION={**settings.RETENTION,'assistant_session_days':1}
    AssistantSession.objects.filter(pk=ctx['session'].pk).update(updated_at=timezone.now()-timedelta(days=2))
    purge_assistant_sessions()
    assert Output.objects.exists() and AnalysisCandidate.objects.exists()
    with transaction.atomic(): type(ctx['actor']).objects.filter(pk=ctx['actor'].pk).delete()
    assert not Output.objects.exists() and not AnalysisCandidate.objects.exists()


def test_http_envelope_ownership_csrf_actor_and_no_raw_candidate(candidate,ctx,fast_renderer,login,member):
    client=login(ctx['actor']); base=f"/s/{ctx['studio'].org.slug}/{ctx['studio'].slug}/api/assistant/sessions/{ctx['session'].pk}"
    admitted=client.post(base+f'/candidates/{candidate[2].pk}/prepare',json.dumps({'idempotency_key':'http'}),content_type='application/json')
    assert admitted.status_code==202
    status_url=admitted.json()['status_url']
    assert client.get(status_url).status_code==202
    assert preview.run_once()
    response=client.get(status_url+'/content')
    assert response.status_code==200 and response['Content-Type']=='application/json'
    assert response['Cache-Control']=='private, no-store' and response['X-Content-Type-Options']=='nosniff'
    assert 'content' not in client.get(base+'/work').json()['work'][0]
    assert client.get(base+f'/candidates/{candidate[2].pk}/content').status_code==404
    assert client.get(status_url,HTTP_X_TRELLUM_CHAT_ACTOR=str(member.pk)).status_code==403
    csrf=Client(enforce_csrf_checks=True); csrf.force_login(ctx['actor'])
    assert csrf.post(status_url+'/keep').status_code==403
    assert csrf.post(status_url+'/cancel').status_code==403
    assert csrf.post(base+f'/work/{candidate[0].pk}/discard').status_code==403
    assert csrf.post(base+f'/candidates/{candidate[2].pk}/prepare').status_code==403
    client=login(member)
    assert client.get(status_url+'/content').status_code in (403,404)


@pytest.mark.parametrize('revoke', ['membership', 'policy', 'query', 'provider'])
def test_revoked_actual_query_policy_blocks_preparation_and_delivery(source_context,fast_renderer,login,revoke):
    studio,actor,session,grant=source_context
    ctx={'studio':studio,'actor':actor,'session':session}
    query=succeeded_query(ctx,grant)
    candidate=synthetic_candidate(ctx,source_query_ids=[str(query.pk)])
    job=prepared(candidate,ctx)
    base=f'/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/work'
    client=login(actor)
    assert client.get(base).status_code==200
    if revoke=='membership': grant.users.clear()
    elif revoke=='policy':
        type(grant).objects.filter(pk=grant.pk).update(revision=grant.revision+1)
    elif revoke=='query': query.delete()
    else:
        from apps.orgs.models import OrgAssistantConfig
        OrgAssistantConfig.objects.filter(org=studio.org).update(enabled=False)
    with pytest.raises(PermissionDenied): preview.deliver(job.pk,**ctx)
    with pytest.raises(PermissionDenied): preview.admit(candidate[2],idempotency_key='revoked',**ctx)
    response=client.get(base)
    assert response.status_code==403 and response['Cache-Control']=='private, no-store'
    assert b'Synthetic revenue preview' not in response.content


@pytest.mark.heavy
def test_source_metadata_authorization_is_bounded_and_never_reads_private_blobs(source_context,fast_renderer,monkeypatch):
    from apps.core.crypto import EncryptedJSONField
    from apps.assistant.source_models import SourceQuery
    studio,actor,session,grant=source_context
    context={'studio':studio,'actor':actor,'session':session}
    query=succeeded_query(context,grant)
    item=synthetic_candidate(context,source_query_ids=[str(query.pk)])
    prepared(item,context)
    original=EncryptedJSONField.from_db_value
    def guarded(field,*args):
        assert field.model not in (AssistantSession,work.WorkRevision,AnalysisCandidate,Output,SourceQuery)
        return original(field,*args)
    def measure():
        with monkeypatch.context() as patch, CaptureQueriesContext(connection) as queries:
            patch.setattr(EncryptedJSONField,'from_db_value',guarded)
            values=list(preview.overview(**context).object_list)
        return values,len(queries)
    one,count=measure()
    for i in range(30):
        work.create_work(files=[{'path':'report.py','content':'# synthetic'}],
                         source_query_ids=[str(query.pk)],**context)
    many,more=measure()
    assert len(one)==1 and len(many)==25 and count==more
    assert all(not any(key.startswith('_') for key in row) for row in many)
    assert len(json.dumps(many,default=str))<25000


def test_unknown_renderer_termination_retains_independent_capacity(candidate,ctx,trusted_install,monkeypatch):
    job=preview.admit(candidate[2],idempotency_key='stop-unknown',**ctx)
    def failed_stop(payload,installed,*,alive,supervision,max_output):
        supervision.may_be_running=True
        raise OSError('Synthetic supervisor failure')
    monkeypatch.setattr(process,'render',failed_stop)
    assert preview.run_once()
    job.refresh_from_db()
    assert job.state=='unconfirmed' and Slot.objects.filter(pk=job.pk,started=True).exists()
    assert not Output.objects.exists()
    work.discard_work(candidate[0],**ctx)
    assert Slot.objects.filter(pk=job.pk,started=True).exists()


def test_unclaimed_worker_failure_cannot_fail_another_owner(candidate,ctx,trusted_install):
    job=preview.admit(candidate[2],idempotency_key='owner',**ctx)
    claimed=preview._claim(job.pk)
    preview._failed(job.pk,'A competing preflight failed.')
    job.refresh_from_db()
    assert job.state=='running' and job.lease_token==claimed[0].lease_token
    preview._failed(job.pk,'Stale owner.',lease_token=uuid.uuid4())
    job.refresh_from_db()
    assert job.state=='running'


@pytest.mark.parametrize('path,method', [('work','GET'),('results/{candidate}','GET'),('work/{work}/discard','POST'),
    ('candidates/{candidate}/prepare','POST'),('previews/{job}','GET'),('previews/{job}/content','GET'),
    ('previews/{job}/keep','POST'),('previews/{job}/cancel','POST')])
def test_every_route_denies_api_keys_and_report_limited_roles(candidate,ctx,fast_renderer,client,login,selected_viewer,path,method):
    from apps.accounts.models import ApiKey
    job=prepared(candidate,ctx)
    path=path.format(work=candidate[0].pk,candidate=candidate[2].pk,job=job.pk)
    url=f"/s/{ctx['studio'].org.slug}/{ctx['studio'].slug}/api/assistant/sessions/{ctx['session'].pk}/"+path
    _,secret=ApiKey.mint(user=ctx['actor'],org=ctx['studio'].org,name='preview-boundary',scopes=ApiKey.READ_WRITE)
    call=getattr(client,method.lower())
    assert call(url,HTTP_AUTHORIZATION=f'Bearer {secret}').status_code==403
    restricted=login(selected_viewer)
    assert getattr(restricted,method.lower())(url).status_code==404


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_concurrent_admissions_reserve_storage_and_workers_claim_once(candidate,ctx,trusted_install,settings):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.db import connections
    settings.TRELLUM_WORK_CHAT_BYTES=process.MAX_OUTPUT+candidate[1].byte_count+candidate[2].byte_count
    gate=Barrier(2)
    def admit(key):
        try:
            gate.wait(timeout=5)
            try: return preview.admit(candidate[2],idempotency_key=key,**ctx).pk
            except work.WorkLimitReached:return None
        finally:connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(admit,['one','two']))
    assert len([r for r in results if r])==1 and Slot.objects.count()==1
    identifier=next(r for r in results if r)
    gate=Barrier(2)
    def claim(_):
        try:
            gate.wait(timeout=5)
            return preview._claim(identifier)
        finally:connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed=list(pool.map(claim,[1,2]))
    assert len([c for c in claimed if c])==1 and Slot.objects.get().started
    # Neither claimant spawned a process in this test.
    Slot.objects.all().delete()


def test_overview_pending_metadata_is_bounded_and_terminal(candidate, ctx, fast_renderer):
    job = preview.admit(candidate[2], idempotency_key='async-overview', **ctx)
    before = list(preview.overview(**ctx).object_list)[0]
    assert before['pending_preparation'] == job.pk
    assert before['preparation'] is None and before['title'] is None
    assert preview.run_once()
    after = list(preview.overview(**ctx).object_list)[0]
    assert after['pending_preparation'] is None
    assert after['preparation'] == job.pk and after['title'] == 'Synthetic revenue preview'
    assert Job.objects.count() == 1


def test_overview_does_not_poll_abandoned_preparation(candidate, ctx, fast_renderer):
    job = preview.admit(candidate[2], idempotency_key='abandoned-overview', **ctx)
    Job.objects.filter(pk=job.pk).update(accepted_at=timezone.now() - preview.PENDING_TTL)
    assert list(preview.overview(**ctx).object_list)[0]['pending_preparation'] is None
    assert preview.status(job.pk, **ctx)['state'] == 'failed'
    job.refresh_from_db()
    assert job.state == 'accepted' and Slot.objects.filter(pk=job.pk).exists()


def test_expired_prepared_preview_raises_tombstone_not_typeerror(candidate, ctx, fast_renderer):
    from apps.assistant.payload_tombstones import GeneratedDataExpired
    job = prepared(candidate, ctx)
    output = Output.objects.get(preparation=job)
    with transaction.atomic():
        assert Output.objects.all()._erase_generated_payload(identity=output.pk, expired_at=timezone.now()) == 1
    assert preview.status(job.pk, **ctx)['state'] == 'data_expired'
    with pytest.raises(GeneratedDataExpired):
        preview.deliver(job.pk, **ctx)
    with pytest.raises(GeneratedDataExpired):
        preview.keep(job.pk, **ctx)
