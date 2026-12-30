# ruff: noqa: F811, RUF059
"""Synthetic trusted transport; durable PostgreSQL authority/dispatch fences."""
import copy
import threading
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection, connections
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import publication_admission as admission, publisher, work
from apps.assistant import publisher_process, source_review as reviews
from apps.assistant.publisher_models import PublicationAttempt as Attempt, PublicationPlan as Plan, PublicationSlot as Slot
from apps.assistant.publication_models import PublicationIntent as Intent, PublicationReceipt as Receipt
from apps.assistant.tests.test_publication_admission import (  # noqa: F401
    native, make_review, backend, ctx, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query,
)
from apps.assistant.tests.test_publication_git import base
from apps.assistant.tests.test_publisher_http import commit, ref
from apps.assistant.tests.test_remote_verification import PROOF
from apps.reports.models import Report, SourceQuarantine
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db(transaction=True)


def successful(request, head='b'*40):
    reference = ref(head)
    nodes = [commit(request)]
    if head != 'b'*40:
        other = commit(request, head)
        other['message'] = 'Other commit'
        nodes.insert(0, other)
    reference['target']['history'] = {'nodes': nodes, 'pageInfo': {'hasNextPage': False}}
    return {'state': 'success', 'proof': {'commit': 'b'*40, 'head': head,
        'repository_node': request['repository_node'], 'ref_node': request['ref_node'],
        'marker': request['marker'], 'commit_evidence': commit(request), 'ref_evidence': reference}}


@pytest.fixture
def ready(native, monkeypatch, request):
    context, source, revision, candidate, repo, prep = native
    hosted = getattr(request, 'param', False)
    if hosted:
        from apps.studios import provider_api
        from apps.studios.provider_models import StudioRepoProviderCredential
        repo = ready_repo(context['studio'], auth_method='hosted', token='')
        StudioRepoProviderCredential.objects.create(
            repo=repo, provider='github', repository_key='owner/repository',
            installation_id=17, github_repo_id=12, publish_granted=True,
        )
        monkeypatch.setattr(provider_api, 'config', lambda name: {'write': True} if name == 'github' else {})

        def mint(installation_id, repo_id, *, write=False):
            assert not connection.in_atomic_block
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()")
                assert cursor.fetchone() == (0,)
            assert (installation_id, repo_id) == (17, 12)
            return 'synthetic-write-token' if write else 'synthetic-read-token'

        monkeypatch.setattr(provider_api, 'mint_github_token', mint)
    else:
        ready_repo(context['studio'], auth_method='https_token', token='synthetic-token')
    root, reports = base()
    with patch.dict(PROOF, root_tree=root['sha'], reports_tree=reports['sha']):
        review = make_review(native)
    intent = admission.admit(review, displayed_digest=review.digest, identity=uuid.uuid4(), **context)
    calls = []
    observation = {'repository_node':'R_12', 'repository_number':12, 'ref_node':'REF_12_main',
        'qualified_ref':'refs/heads/main', 'expected_parent':PROOF['base'], 'root':root, 'reports':reports}
    def transport(value, *, alive):
        assert not connection.in_atomic_block and alive()
        if hosted:
            assert value['token'] in {'synthetic-read-token', 'synthetic-write-token'}
            if value['mode'] == 'publish':
                assert value['token'] == 'synthetic-write-token'
        else:
            assert value['token'] == 'synthetic-token'
        calls.append(copy.deepcopy(value))
        request = value['request']
        if value['mode'] == 'observe':
            assert 'additions' not in request
            return {'state':'success', 'proof':copy.deepcopy(observation)}
        return successful(request)
    monkeypatch.setattr(publisher_process, 'run', transport)
    return context, source, review, intent, calls, observation, transport


def prepare(ready):
    return publisher.prepare(ready[3].pk, **ready[0])


@pytest.mark.parametrize('ready', [False, True], indirect=True)
def test_executable_prepare_dispatch_success_and_permanent_facts(ready):
    context, source, review, intent, calls, observation, transport = ready
    before = Report.objects.count()
    row = prepare(ready)
    assert row.state == 'prepared' and [c['mode'] for c in calls] == ['observe']
    assert publisher.prepare(intent.pk, **context).pk == row.pk and len(calls) == 1
    assert Plan.objects.get(pk=row.pk).digest == row.request_digest
    with connection.cursor() as cursor:
        cursor.execute('SELECT content FROM assistant_publicationplan WHERE intent_id=%s', [row.pk])
        assert cursor.fetchone()[0].startswith('enc$1$')
    assert publisher.run_once(row.pk, **context) == row.pk
    row.refresh_from_db()
    assert row.state == 'succeeded' and row.permitted_at and row.observed_commit == 'b'*40
    assert row.actor_identity == context['actor'].pk
    assert [c['mode'] for c in calls] == ['observe','observe','publish']
    assert publisher.run_once(row.pk, **context) is None
    assert len(calls) == 3 and not Slot.objects.exists()
    result = publisher.status(row.pk, **context)
    assert result['state'] == 'succeeded' and result['live'] is False and result['publishable'] is False
    assert reviews.read_review(review, **context)['publishable'] is False
    assert Report.objects.count() == before and SourceQuarantine.objects.count() == 1
    assert 'synthetic-token' not in repr(Plan.objects.get(pk=row.pk).content)
    admission.cancel(row.pk, **context)
    assert not Intent.objects.exists() and not Plan.objects.exists()
    assert Attempt.objects.get().state == 'succeeded' and Receipt.objects.exists() and SourceQuarantine.objects.exists()
    with pytest.raises(ValidationError): Attempt.objects.all().update(expected_tree='0'*40)
    with pytest.raises(ValidationError): Attempt.objects.all().delete()
    with pytest.raises(ValidationError): row.delete()


@pytest.mark.parametrize('failure', ['lost', 'malformed', 'after_permit', 'before_ack'])
def test_unknown_write_never_replayed(ready, monkeypatch, failure):
    row = prepare(ready)
    real = ready[-1]
    def run(value, *, alive):
        if value['mode'] == 'publish':
            ready[4].append(copy.deepcopy(value))
            if failure == 'malformed': return {'state':'success','proof':{'commit':'b'*40}}
            raise publisher.Refused()
        return real(value, alive=alive)
    monkeypatch.setattr(publisher_process, 'run', run)
    if failure == 'after_permit':
        # Crash after permit commit, before handing any mutation to a child.
        real_call = publisher._call
        def call(mode, *args, **kwargs):
            if mode == 'publish': raise SystemExit('synthetic crash')
            return real_call(mode, *args, **kwargs)
        monkeypatch.setattr(publisher, '_call', call)
        with pytest.raises(SystemExit): publisher.run_once(row.pk, **ready[0])
    elif failure == 'before_ack':
        monkeypatch.setattr(publisher, '_finish', lambda *a: (_ for _ in ()).throw(RuntimeError('synthetic ack crash')))
        with pytest.raises(RuntimeError): publisher.run_once(row.pk, **ready[0])
    else:
        publisher.run_once(row.pk, **ready[0])
    row.refresh_from_db()
    assert row.permitted_at and row.state in ('dispatching','unconfirmed')
    with patch('django.utils.timezone.now', return_value=timezone.now()+timedelta(minutes=3)):
        publisher.recover()
    row.refresh_from_db()
    assert row.state == 'unconfirmed'
    assert publisher.run_once(row.pk, **ready[0]) is None
    assert sum(c['mode']=='publish' for c in ready[4]) <= 1
    assert Receipt.objects.count() == SourceQuarantine.objects.count() == 1


@pytest.mark.parametrize('when', ['before_check', 'before_permit', 'after_permit', 'after_response'])
def test_cancellation_linearization_and_erasure(ready, monkeypatch, when):
    row = prepare(ready)
    context = ready[0]
    real = ready[-1]
    if when == 'before_check':
        admission.cancel(row.pk, **context)
    else:
        def run(value, *, alive):
            if (value['mode'] == 'observe' and when == 'before_permit') or (value['mode'] == 'publish' and when == 'after_permit'):
                admission.cancel(row.pk, **context)
                assert not alive()
                if value['mode'] == 'publish':
                    # Remote accepted just before cancellation; retain factual result.
                    return successful(value['request'])
            result = real(value, alive=lambda: True)
            if value['mode'] == 'publish' and when == 'after_response': admission.cancel(row.pk, **context)
            return result
        monkeypatch.setattr(publisher_process, 'run', run)
    publisher.run_once(row.pk, **context)
    row.refresh_from_db()
    assert row.state == ('succeeded' if when in ('after_permit','after_response') else 'cancelled')
    assert not Plan.objects.exists() and not Intent.objects.exists()
    assert Receipt.objects.exists() and SourceQuarantine.objects.exists()
    assert sum(c['mode']=='publish' for c in ready[4]) == (1 if when == 'after_response' else 0)


@pytest.mark.parametrize('change', ['head','repo','ref','tree','files','consent','source','expiry','config','renderer'])
def test_fresh_checks_block_mutation(ready, monkeypatch, change):
    row = prepare(ready)
    context = ready[0]
    real = ready[-1]
    def run(value, *, alive):
        result = real(value, alive=alive)
        if value['mode'] == 'observe':
            proof = result['proof']
            if change == 'head': proof['expected_parent'] = '0'*40
            elif change == 'repo': proof['repository_node'] = 'R_other'
            elif change == 'ref': proof['ref_node'] = 'REF_other'
            elif change == 'tree': proof['root']['tree'].pop()
            elif change == 'files':
                with connection.cursor() as cursor:
                    field = Plan._meta.get_field('content')
                    content = Plan.objects.get(pk=row.pk).content
                    content['additions'][0]['contents'] = 'ZXh0cmE='
                    cursor.execute('UPDATE assistant_publicationplan SET content=%s WHERE intent_id=%s', [field.get_prep_value(content),row.pk])
            elif change == 'consent': reviews.SourceDisclosureConfirmation.objects.all().delete()
            elif change == 'source':
                from apps.assistant.tests.test_build_evidence import FILES
                work.append_revision(ready[1], parent_revision=work.WorkRevision.objects.filter(work=ready[1]).latest('number'), files=FILES, **context)
            elif change == 'expiry':
                with connection.cursor() as cursor:
                    cursor.execute('UPDATE assistant_publicationintent SET expires_at=%s WHERE id=%s', [timezone.now(), row.pk])
            elif change == 'config': StudioRepo.objects.filter(studio=context['studio']).update(branch='other')
            elif change == 'renderer': monkeypatch.setattr(publisher.output_evidence, 'renderer_identity', lambda: None)
        return result
    monkeypatch.setattr(publisher_process, 'run', run)
    publisher.run_once(row.pk, **context)
    row.refresh_from_db()
    assert row.permitted_at is None and row.state == 'refused'
    assert not any(c['mode']=='publish' for c in ready[4])


@pytest.mark.parametrize('stage', ['prepare', 'permit', 'outcome'])
def test_audit_ack_rollback_never_grants_retry(ready, monkeypatch, stage):
    if stage != 'prepare': row = prepare(ready)
    real = publisher.audit_system
    events = {'prepare':'publication_prepared', 'permit':'publication_dispatch_permitted', 'outcome':'publication_outcome'}
    monkeypatch.setattr(publisher, 'audit_system', lambda *a, **k: None if k.get('event') == events[stage] else real(*a, **k))
    if stage == 'prepare':
        with pytest.raises(work.WorkError): prepare(ready)
        assert not Attempt.objects.exists() and not Plan.objects.exists()
    elif stage == 'permit':
        publisher.run_once(row.pk, **ready[0])
        row.refresh_from_db()
        assert row.permitted_at is None and row.state == 'refused'
        assert not any(c['mode']=='publish' for c in ready[4])
    else:
        with pytest.raises(work.WorkError): publisher.run_once(row.pk, **ready[0])
        row.refresh_from_db()
        assert row.state == 'dispatching' and row.permitted_at
        assert publisher.run_once(row.pk, **ready[0]) is None


@pytest.mark.parametrize('event', ['review','work','session','repo','token'])
def test_erasure_before_permit_and_current_recovery_authority(ready, event):
    row = prepare(ready)
    if event == 'review': reviews.cancel_review(ready[2], **ready[0])
    elif event == 'work': ready[1].delete()
    elif event == 'session': ready[0]['session'].delete()
    elif event == 'repo': StudioRepo.objects.filter(studio=ready[0]['studio']).delete()
    else: StudioRepo.objects.filter(studio=ready[0]['studio']).update(token='replacement')
    if event in ('review','work','session'):
        assert not Intent.objects.exists() and not Plan.objects.exists()
        assert Attempt.objects.get().state == 'cancelled'
    else:
        with pytest.raises((work.WorkError, StudioRepo.DoesNotExist)): publisher.run_once(row.pk, **ready[0])
    assert Receipt.objects.exists() and SourceQuarantine.objects.exists()
    assert not any(c['mode']=='publish' for c in ready[4])


def unknown(ready, monkeypatch):
    row = prepare(ready)
    real = ready[-1]
    def lost(value, *, alive):
        if value['mode']=='publish': raise publisher.Refused()
        return real(value, alive=alive)
    monkeypatch.setattr(publisher_process, 'run', lost)
    publisher.run_once(row.pk, **ready[0])
    row.refresh_from_db()
    assert row.state == 'unconfirmed'
    return row


@pytest.mark.parametrize('ready', [True], indirect=True)
def test_hosted_write_grant_revocation_prevents_worker_dispatch(ready):
    from apps.studios.provider_models import StudioRepoProviderCredential

    row = prepare(ready)
    assert row.state == 'prepared'
    assert ready[4][0]['token'] == 'synthetic-read-token'
    StudioRepoProviderCredential.objects.filter(repo__studio=ready[0]['studio']).update(publish_granted=False)
    with pytest.raises(work.WorkError, match='explicit GitHub App write access'):
        publisher.run_once(row.pk, **ready[0])
    row.refresh_from_db()
    assert row.permitted_at is None
    assert [call['mode'] for call in ready[4]] == ['observe']


def test_reconciliation_after_erasure_query_only_and_historical_success(ready, monkeypatch):
    row = unknown(ready, monkeypatch)
    admission.cancel(row.pk, **ready[0])
    calls = []
    def reconcile(value, *, alive):
        assert alive() and value['mode']=='reconcile' and not connection.in_atomic_block
        assert 'additions' not in value['request'] and 'slug' not in value['request']
        calls.append(value)
        return successful(value['request'], head='c'*40)
    monkeypatch.setattr(publisher_process, 'run', reconcile)
    assert publisher.reconcile(row.pk, **ready[0]) == 'b'*40
    row.refresh_from_db()
    assert row.state == 'succeeded' and row.observed_head == 'c'*40
    assert not Plan.objects.exists() and not Intent.objects.exists() and len(calls)==1
    assert publisher.run_once(row.pk, **ready[0]) is None
    monkeypatch.setattr(publisher_process, 'run', lambda *a, **k: {'state':'success','proof':{'commit':None,'head':'a'*40}})
    assert publisher.reconcile(row.pk, **ready[0]) is None
    assert Attempt.objects.get().state == 'succeeded'  # A later rewind cannot erase the fact.


@pytest.mark.parametrize('change', ['token', 'repo', 'actions', 'no_match'])
def test_reconcile_cannot_reuse_erased_authority_or_infer_failure(ready, monkeypatch, assistant_config, change):
    row = unknown(ready, monkeypatch)
    admission.cancel(row.pk, **ready[0])
    if change=='token': StudioRepo.objects.filter(studio=ready[0]['studio']).update(token='new-token')
    elif change=='repo': StudioRepo.objects.filter(studio=ready[0]['studio']).delete()
    elif change=='actions': assistant_config.actions_enabled=False; assistant_config.save()
    else:
        monkeypatch.setattr(publisher_process,'run',lambda *a,**k:{'state':'success','proof':{'commit':None,'head':'a'*40}})
    if change=='no_match': assert publisher.reconcile(row.pk, **ready[0]) is None
    else:
        with pytest.raises((work.WorkError, PermissionDenied, StudioRepo.DoesNotExist)):
            publisher.reconcile(row.pk, **ready[0])
    assert Attempt.objects.get().state == 'unconfirmed'


def test_stale_completion_fenced_and_orphan_capacity_retained(ready, monkeypatch):
    row = prepare(ready)
    real = ready[-1]
    def late(value, *, alive):
        result = real(value, alive=alive)
        if value['mode']=='publish':
            Attempt.objects.filter(pk=row.pk).update(lease_until=timezone.now()-timedelta(seconds=1))
        return result
    monkeypatch.setattr(publisher_process, 'run', late)
    publisher.run_once(row.pk, **ready[0])
    assert Attempt.objects.get().state == 'dispatching'
    publisher.recover()
    assert Attempt.objects.get().state == 'unconfirmed'
    Slot.objects.create(slot=0,operation=row.pk,worker=uuid.uuid4(),deadline=timezone.now()-timedelta(days=1),process_active=True)
    publisher.recover()
    assert Slot.objects.exists()


def test_uncertain_termination_keeps_capacity(ready, monkeypatch):
    row = prepare(ready)
    monkeypatch.setattr(publisher_process,'run',lambda *a,**k: (_ for _ in ()).throw(publisher_process.TerminationUnconfirmed()))
    with pytest.raises(publisher_process.TerminationUnconfirmed): publisher.run_once(row.pk, **ready[0])
    assert Slot.objects.get().process_active


@pytest.mark.heavy
def test_duplicate_worker_race_has_one_mutation(ready, monkeypatch):
    row = prepare(ready)
    entered, release = threading.Event(), threading.Event()
    real = ready[-1]
    outcomes = []
    def run(value, *, alive):
        if value['mode']=='publish':
            entered.set()
            assert release.wait(10)
        return real(value, alive=alive)
    monkeypatch.setattr(publisher_process,'run',run)
    def worker():
        close_old_connections()
        try: outcomes.append(publisher.run_once(row.pk, **ready[0]))
        except BaseException as exc: outcomes.append(exc)
        finally: connections.close_all()
    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(10)
        assert publisher.run_once(row.pk, **ready[0]) is None
    finally:
        release.set()
        thread.join(15)
    assert not thread.is_alive() and outcomes == [row.pk]
    assert sum(c['mode']=='publish' for c in ready[4]) == 1


@pytest.mark.parametrize('change', ['none','empty','ssh'])
def test_unsupported_authentication_refuses_before_disclosure(ready, monkeypatch, change):
    repo = StudioRepo.objects.get(studio=ready[0]['studio'])
    # Tests the actual fixed credential boundary without inspecting real secrets.
    if change == 'none': repo.auth_method='none'
    elif change == 'empty': repo.token=''
    else: repo.repo_url='git@github.com:owner/repository'
    with pytest.raises((work.WorkError,publisher.Refused)):
        publisher._credential(repo)
    assert not ready[4]


@pytest.mark.parametrize('bad', ['extra_bytes','unrelated_tree','parent','ref','echo'])
def test_parent_revalidates_exact_success_evidence(ready, monkeypatch, bad):
    row = prepare(ready)
    real = ready[-1]
    def run(value, *, alive):
        result = real(value, alive=alive)
        if value['mode']=='publish':
            proof=result['proof']
            if bad in ('extra_bytes','unrelated_tree'): proof['commit_evidence']['tree']['oid']='0'*40
            elif bad=='parent': proof['commit_evidence']['parents']['nodes'][0]['oid']='0'*40
            elif bad=='ref': proof['ref_evidence']['id']='REF_other'
            else: proof['marker']=str(uuid.uuid4())
        return result
    monkeypatch.setattr(publisher_process,'run',run)
    publisher.run_once(row.pk, **ready[0])
    assert Attempt.objects.get().state == 'unconfirmed'
    assert publisher.run_once(row.pk, **ready[0]) is None


@pytest.mark.heavy
@pytest.mark.parametrize('permitted', [False, True])
def test_cross_connection_erasure_dispatch_race(ready, monkeypatch, permitted):
    row=prepare(ready)
    entered, release=threading.Event(),threading.Event()
    real=ready[-1]
    outcomes=[]
    def run(value, *, alive):
        if value['mode']==('publish' if permitted else 'observe'):
            entered.set()
            assert release.wait(10)
        # A response already received by a permitted worker can be recorded
        # factually even after its approval has been erased by another connection.
        return real(value, alive=lambda: True)
    monkeypatch.setattr(publisher_process,'run',run)
    def worker():
        close_old_connections()
        try: outcomes.append(publisher.run_once(row.pk, **ready[0]))
        except BaseException as exc: outcomes.append(exc)
        finally: connections.close_all()
    thread=threading.Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(10)
        admission.cancel(row.pk, **ready[0])
        assert Receipt.objects.exists() and SourceQuarantine.objects.exists()
    finally:
        release.set()
        thread.join(15)
    assert not thread.is_alive() and outcomes==[row.pk]
    assert Attempt.objects.get().state==('succeeded' if permitted else 'cancelled')
    assert not Plan.objects.exists() and not Slot.objects.exists()


def test_read_status_and_cleanup_do_not_dispatch(ready, monkeypatch):
    row=prepare(ready)
    before=len(ready[4])
    monkeypatch.setattr(publisher_process,'run',lambda *a,**k: pytest.fail('read/cleanup dispatched'))
    assert publisher.status(row.pk, **ready[0])['state']=='prepared'
    with patch('django.utils.timezone.now', return_value=timezone.now()+timedelta(minutes=6)):
        assert publisher.status(row.pk, **ready[0])['state']=='expired'
        publisher.recover()
    assert len(ready[4])==before and Attempt.objects.get().state=='prepared'


def test_reconciliation_requires_parent_side_reachability(ready, monkeypatch):
    row=unknown(ready, monkeypatch)
    def malicious(value, **kwargs):
        result=successful(value['request'], head='c'*40)
        result['proof']['ref_evidence']['target']['history']['nodes'].pop()
        return result
    monkeypatch.setattr(publisher_process,'run',malicious)
    assert publisher.reconcile(row.pk, **ready[0]) is None
    assert Attempt.objects.get().state=='unconfirmed'


def test_reconcile_with_new_authorized_session_after_conversation_erasure(ready, monkeypatch):
    from apps.assistant.models import AssistantSession
    row=unknown(ready, monkeypatch)
    ready[0]['session'].delete()
    assert not Intent.objects.exists() and not Plan.objects.exists()
    current=ready[0] | {'session':AssistantSession.objects.create(user=ready[0]['actor'],
        org=ready[0]['studio'].org,studio=ready[0]['studio'])}
    monkeypatch.setattr(publisher_process,'run',lambda value, **k: successful(value['request'],head='c'*40))
    assert publisher.reconcile(row.pk, **current)=='b'*40
    assert Attempt.objects.get().state=='succeeded'
