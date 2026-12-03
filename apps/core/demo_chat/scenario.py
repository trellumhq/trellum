"""Bounded synthetic model/build/Git seams. Installed only by chat_review settings.

No input is evaluated or imported. Simulation receipts have an extra envelope
field that the ordinary receipt decoder rejects. Renderer identity also differs
from the production installation. Persistence and access checks remain real.
"""
import base64
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import uuid

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import connection, transaction
from django.utils import timezone

from .identity import PROFILE_DATABASES

MARKER = 'SYNTHETIC-CHAT314-NO-EXECUTION-v1'
HELP = ('SIMULATION · fixed fabricated sales/operations scenarios; no AI provider, Python execution or GitHub write. '
        'Try “Compare regional sales and channels”, “Why is North different?”, '
        '“Create a sales report”, “Adjust the sales report to North only”, '
        '“Create an operations report”. Use the real Keep and publication review controls. '
        'In this studio, “Report published” means SIMULATION only: external responses are fabricated, with no GitHub write. '
        'Other requests, arbitrary SQL/code, uploads and external tools are unsupported.')


def profile_guard():
    profile = os.environ.get('TRELLUM_CHAT_REVIEW', '')
    if (settings.SETTINGS_MODULE != 'trellum_portal.settings.chat_review'
            or profile not in PROFILE_DATABASES
            or os.environ.get('TRELLUM_DEMO_PROJECT') != profile
            or connection.settings_dict['NAME'] != PROFILE_DATABASES.get(profile)
            or connection.settings_dict['HOST'] != 'db'
            or settings.DATA_DIR != Path('/data')):
        raise ImproperlyConfigured('Synthetic Chat adapters require the isolated review profile.')


def guard():
    profile_guard()
    if (settings.DATA_DIR / '.chat-review314').read_text() != MARKER:
        raise PermissionDenied('Disposable review volume marker missing.')
    with connection.cursor() as cursor:
        cursor.execute('SELECT marker FROM chat_review314_marker')
        if cursor.fetchall() != [(MARKER,)]:
            raise PermissionDenied('Disposable review database marker missing.')


def scoped(toolbox):
    guard()
    if toolbox is None or toolbox.session is None or toolbox._access_error():
        raise PermissionDenied('The review conversation is no longer available.')
    studio, actor = toolbox.studio, toolbox.actor
    if toolbox.session.purpose == 'workspace':
        from apps.assistant import work
        studio, actor, _ = work.context(studio=studio, actor=actor, session=toolbox.session)
    if studio.slug != 'demo' or studio.org.slug != 'demo' or studio.name != 'Synthetic Chat review':
        raise PermissionDenied('Only the disposable sample studio supports simulation.')
    return dict(studio=studio, actor=actor, session=toolbox.session)


def candidate(ctx, kind, payload, files, *, previous=None):
    """Persist a visibly synthetic stopped fixture, never dispatch an interpreter."""
    from apps.assistant import agent_runs, work, build_evidence, analysis_receipts
    from apps.assistant.analysis_models import AnalysisCandidate, AnalysisExecutionReceipt
    from apps.assistant.models import AgentRun, AgentExecutionReservation
    from apps.runner.analysis_backend import Identity, Phase, Receipt, digest
    from apps.runner.analysis_artifacts import Artifact, Quarantine
    guard()
    from apps.assistant.private_runs import authority
    authority(**ctx)
    from apps.assistant import turns
    turns.check(ctx['session'])
    with transaction.atomic():
        turns.check(ctx['session'])
        if previous:
            source = work._work(previous['work'], ctx['studio'], ctx['actor'], ctx['session'])
            parent = source.revisions.latest('number')
            revision = work.append_revision(source, parent_revision=parent, files=files, **ctx)
        else:
            source, revision = work.create_work(files=files, **ctx)
        run, _ = agent_runs.admit_run(source, revision, kind=kind, idempotency_key=uuid.uuid4().hex, **ctx)
        now, token = timezone.now(), uuid.uuid4()
        identity = Identity(run.pk, token, 1)
        manifest = sorted([[f['path'], hashlib.sha256(f['content'].encode()).hexdigest(), len(f['content'].encode())] for f in files])
        content_hash = digest(manifest)
        witness = None
        request_hash = digest([MARKER, str(run.pk)])
        if kind == 'report':
            directory = files[0]['path'].rsplit('/', 1)[0]
            witness = dict(schema=1, directory=directory, operation=build_evidence.CONTRACT,
                           image=MARKER, profile=MARKER, files=manifest)
            request_hash = digest(dict(execution=str(run.pk), attempt=str(token), fence=1,
                revision=str(revision.pk), content=content_hash, image=MARKER, profile=MARKER,
                operation=build_evidence.CONTRACT, outputs=[('result.json','application/json')], report_directory=directory))
        receipt = Receipt(identity=identity, request_sha256=request_hash, input_revision=revision.pk,
            content_hash=content_hash, backend='opensandbox', deployment_id=MARKER,
            profile_sha256=digest(MARKER), conformance_sha256=digest([MARKER,'NOT-QUALIFIED']),
            deadline=now + timedelta(minutes=5), issued_at=now - timedelta(seconds=2),
            stop_requested_at=now - timedelta(seconds=1), phase=Phase.TERMINATED,
            sandbox_id=MARKER, command_id=MARKER, mutations=('destroy',), exit_code=0,
            execution_contract=build_evidence.CONTRACT if witness else '')
        encoded = analysis_receipts.encode(receipt) | {'_chat_review314': MARKER}
        AnalysisExecutionReceipt.objects.create(id=run.pk, lease_token=token, owner=uuid.uuid4(),
            input_hash=revision.source_hash, receipt=encoded)
        artifact = Artifact('result.json', 'application/json', hashlib.sha256(payload).hexdigest(), payload)
        quarantine = Quarantine(request_hash, MARKER, (artifact,))
        contents = [base64.b64encode(payload).decode()]
        size = len(payload)
        if witness:
            contents = dict(artifacts=contents, build_request=witness)
            size += build_evidence.witness_bytes(witness)
        row = AnalysisCandidate.objects.create(run=run, revision=revision, input_hash=revision.source_hash,
            request_sha256=request_hash, input_manifest_sha256=content_hash, termination_report_sha256=digest([MARKER,'NO-RUNTIME']),
            quarantine_sha256=quarantine.sha256, provenance=revision.provenance,
            manifest=[dict(path='result.json',media_type='application/json',sha256=artifact.sha256,byte_count=len(payload))],
            content=contents, byte_count=size, file_count=1)
        run.state, run.finished_at = AgentRun.SUCCEEDED, now
        run.save(update_fields=['state','finished_at'])
        AgentExecutionReservation.objects.filter(pk=run.pk).delete()
    from apps.assistant.candidate_access import read_candidate
    _, _, _, binding, _ = read_candidate(row, max_bytes=8*1024*1024, kind=kind, **ctx)
    from apps.assistant import private_results, private_preview
    ref = private_results.reference(row, revision, source, binding)
    private_results.remember(ctx['session'], ref)
    delivery = private_results.descriptor(ref, studio=ctx['studio'], session=ctx['session'])
    if kind == 'report':
        job = private_preview.admit(row, idempotency_key='simulation:' + str(run.pk), **ctx)
        delivery.update(status='preview_preparing', preparation=str(job.pk), work=str(source.pk), revision_number=revision.number)
    else:
        delivery['status'] = 'analysis_result'
    ctx['session'].transcript.append(dict(role='tool', name='synthetic_review_fixture', private_result=delivery))
    return ref, delivery


def report_files(slug, title, *, operations=False, north=False):
    import inspect
    from .data import sales, compose
    # Source is available for optional technical inspection and never imported/executed.
    source = """# SIMULATION fixture: displayed source; not executed in review.
from trellum import BaseReport
from .layout import compose
from .sample_data import sales

class SampleReport(BaseReport):
    def generate(self, ctx):
        frame = sales()
"""
    if north:
        source += "        frame = frame[frame.region == 'North'].copy()\n"
    source += f"        compose(ctx, frame, operations={operations!r})\n"
    return [dict(path=f'reports/{slug}/generator.py', content=source),
            dict(path=f'reports/{slug}/layout.py', content=inspect.getsource(compose)),
            dict(path=f'reports/{slug}/report.yaml', content=f'slug: {slug}\nname: {title}\n'),
            dict(path=f'reports/{slug}/sample_data.py', content='# SIMULATION: fabricated order fixture, never executed in review.\nfrom datetime import date, timedelta\nimport pandas as pd\n\n' + inspect.getsource(sales))]


def stream(config, state, message, *, toolbox, **kwargs):
    from .data import sales, tables, context
    from trellum.analysis_results import export_analysis_result
    from trellum.preview import export_preview
    ctx = scoped(toolbox)
    text = str(message or '').strip().lower()
    ctx['session'].transcript.append(dict(role='user', content=str(message or '')))
    answer, delivery = HELP, None
    purpose = ctx['session'].purpose
    if purpose == 'report_qa':
        answer = ('SIMULATION · This conversation is limited to the selected published report. '
                  'Creating or changing reports belongs in Workspace. This fixed simulator shows the '
                  'report-question boundary; model answers are available in the separate OpenAI review.')
    elif purpose == 'portal':
        answer = ('SIMULATION · Portal assistance is separate from private Workspace authoring. '
                  'Use Workspace to try the fixed sales and operations scenarios. '
                  'This simulator does not perform Portal management actions.')
    elif purpose != 'workspace':
        answer = ('SIMULATION · This historical conversation is read-only. '
                  'Start a new Workspace conversation to try the sales and operations scenarios.')
    elif len(text) <= 500 and not any(x in text for x in ('import ', 'exec(', 'eval(', 'http:', 'https:', 'select ', 'delete ', '```')):
        reports = state.setdefault('_chat_review_reports', {})
        is_report = 'report' in text and any(x in text for x in ('create', 'build', 'make', 'adjust', 'change', 'edit', 'update'))
        if is_report and any(x in text for x in ('sales', 'revenue', 'operations', 'fulfil', 'north')):
            operations = any(x in text for x in ('operations', 'fulfil'))
            key = 'operations' if operations else 'sales'
            previous = reports.get(key) if any(x in text for x in ('adjust', 'change', 'edit', 'update')) else None
            title = 'SIMULATION · Operations pulse' if operations else 'SIMULATION · Regional sales'
            north = 'north' in text
            if north: title += ' · North'
            slug = (previous or {}).get('slug') or f'{key}-{uuid.uuid4().hex[:8]}'
            ref, delivery = candidate(ctx, 'report', export_preview(context(title, operations=operations, north=north)),
                report_files(slug, title, operations=operations, north=north), previous=previous)
            reports[key] = dict(work=ref['work'], slug=slug)
            answer = f'{title} is prepared from the fixed fabricated orders in the native report pane. No source code was executed. Use Keep to retain this revision; Publish report approves saving and activation after the sharing notice; technical code is optional. Simulated publication never contacts GitHub.'
        elif any(x in text for x in ('sales', 'revenue', 'region', 'channel', 'north', 'south', 'operations', 'late', 'margin')):
            frame = sales()
            followup = any(x in text for x in ('why', 'north only', 'focus on north'))
            if followup: frame = frame[frame.region == 'North']
            _, delivery = candidate(ctx, 'analysis', export_analysis_result(tables(frame), notes=[
                'SIMULATION · fixed fabricated orders · 1 Aug–29 Oct 2026 · EUR. No SQL or Python request was executed.']),
                [dict(path='analysis.py', content='# SIMULATION: fixed fabricated order aggregation; never executed\n')])
            answer = f'SIMULATION · {len(frame):,} fabricated orders total EUR {int(frame.revenue.sum()):,}; {int(frame.late.sum()):,} were late. ' + ('North-only observations are shown. Fixed price and order mix explain differences; this scenario cannot infer causality.' if followup else 'The two tables compare regional sales and channel economics. Ask “Why is North different?” or “Create a sales report”.')
    ctx['session'].transcript.append(dict(role='assistant', content=answer))
    # Hydration can race the SSE delivery. Commit the real reference first.
    from apps.assistant import turns
    turns.checkpoint(ctx['session'])
    if delivery: yield dict(type='private_result', **delivery)
    yield dict(type='text_delta', text=answer)
    yield dict(type='done')


def listing(entries):
    from apps.assistant.publication_git import tree_oid
    return dict(sha=tree_oid(entries), truncated=False, tree=[dict(path=k,type=v[0],mode=v[1],sha=v[2]) for k,v in entries.items()])


def trees():
    reports = listing({})
    return listing({'reports': ('tree','040000',reports['sha'])}), reports


def remote(value, *, alive, **kwargs):
    guard()
    if not alive(): raise PermissionDenied('Review operation expired.')
    root, reports = trees()
    request = value
    if value.get('token') != MARKER or value.get('url') != 'https://github.com/trellum-chat314-synthetic/never-publish.git':
        raise PermissionDenied('Only the synthetic destination is supported.')
    return dict(state='success', proof=dict(schema=1, provider='github', api_version='2026-03-10', hash_algorithm='sha1',
        repository=dict(id=314000001,node_id='R_SYNTHETIC_CHAT314',owner_id=314000002), base='a'*40,
        root_tree=root['sha'], reports_tree=reports['sha'], path='reports/' + request['slug'],
        absence='complete_reports_tree_without_target'))


def publish(value, *, alive):
    guard()
    if not alive() or value['token'] != MARKER:
        raise PermissionDenied('Synthetic publisher unavailable.')
    root, reports = trees()
    if value['mode'] == 'observe':
        return dict(state='success', proof=dict(repository_node='R_SYNTHETIC_CHAT314',repository_number=314000001,
            ref_node='REF_SYNTHETIC_CHAT314',qualified_ref='refs/heads/main',expected_parent='a'*40,root=root,reports=reports))
    if value['mode'] not in ('publish', 'reconcile'):
        raise PermissionDenied('Unsupported synthetic publisher request.')
    r = value['request']
    from apps.assistant.publisher_http import message
    commit = dict(oid='b'*40,message=message(r['marker']),repository=dict(id='R_SYNTHETIC_CHAT314'),
        tree=dict(oid=r['expected_tree']), parents=dict(totalCount=1,nodes=[dict(oid=r['expected_parent'])]))
    ref = dict(id='REF_SYNTHETIC_CHAT314',name='main',prefix='refs/heads/',repository=dict(id='R_SYNTHETIC_CHAT314',databaseId=314000001),
        target=dict(__typename='Commit',oid='b'*40,history=dict(nodes=[commit],pageInfo=dict(hasNextPage=False))))
    return dict(state='success',proof=dict(commit='b'*40,head='b'*40,repository_node=r['repository_node'],
        ref_node=r['ref_node'],marker=r['marker'],commit_evidence=commit,ref_evidence=ref))


def _install_receipt_decoder():
    """Bind the marked decoder even when a consumer was imported before startup."""
    profile_guard()
    from apps.assistant import (
        analysis_receipts, analysis_candidates, analysis_controller,
        candidate_access, private_results,
    )
    original_decode = analysis_receipts.decode
    def decode(value):
        guard()
        value = dict(value)
        if value.pop('_chat_review314', None) != MARKER:
            raise PermissionDenied('Only marked synthetic receipts are accepted by this profile.')
        return original_decode(value)
    for consumer in (analysis_receipts, analysis_candidates, analysis_controller,
                     candidate_access, private_results):
        consumer.decode = decode


def install():
    profile_guard()
    # No provider/tool HTTP even if a user changes review settings in the UI.
    # DB uses its fixed isolated service. Listening/accepted browser sockets
    # are unaffected. This hook belongs only to this disposable process.
    db_addresses = {entry[4][0] for entry in socket.getaddrinfo('db', 5432, type=socket.SOCK_STREAM)}
    def no_external_sockets(event, args):
        if event == 'socket.getaddrinfo' and args[0] != 'db':
            raise PermissionDenied('External services are disabled in synthetic Chat review.')
        if event == 'socket.connect':
            target = args[1]
            if not isinstance(target, tuple) or len(target) < 2 or target[1] != 5432 or target[0] not in db_addresses:
                raise PermissionDenied('External services are disabled in synthetic Chat review.')
    sys.addaudithook(no_external_sockets)
    from apps.assistant import llm, preview_process, remote_verify_process, publisher_process
    _install_receipt_decoder()
    original_installation = preview_process.installation
    def installation():
        from apps.assistant.work import digest
        result = original_installation()
        return replace(result, fingerprint=digest([MARKER, result.fingerprint]))
    def render(payload, installed, *, alive, supervision=None):
        guard()
        if not alive() or installed.fingerprint != installation().fingerprint:
            raise PermissionDenied('Synthetic renderer identity changed.')
        # Only immutable installed-package code runs; stdin is typed native JSON.
        # No source path, module name or command is supplied by chat/user data.
        result = subprocess.run([str(installed.prefix / 'bin/python'), '-I', '-m', 'trellum.preview.worker'],
            input=payload, capture_output=True, timeout=25, cwd='/tmp', env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8'})
        if result.returncode or len(result.stdout) > preview_process.MAX_OUTPUT:
            raise ValueError('Synthetic native preparation failed.')
        return json.loads(result.stdout)
    llm.stream_turn = stream
    preview_process.installation = installation
    preview_process.render = render
    remote_verify_process.run = remote
    publisher_process.run = publish
    # Fixed opening prompts in the real widget/workspace; no alternate UI.
    from apps.assistant import views
    views._suggestions = lambda toolbox, path: ['Compare regional sales and channels', 'Create a sales report', 'Create an operations report']
