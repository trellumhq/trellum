"""Synthetic stopped candidates and temporary test-only installed packages.

This setup is never an application admission path or runtime qualification.
"""
import base64
from datetime import timedelta
import hashlib
import os
from pathlib import Path
import shutil
import sys
import uuid

import pytest
from django.utils import timezone

from apps.assistant import agent_runs, preview_process, work
from apps.assistant.analysis_models import AnalysisCandidate, AnalysisExecutionReceipt
from apps.assistant.analysis_receipts import encode
from apps.assistant.models import AgentExecutionReservation, AgentRun
from apps.runner.analysis_artifacts import Artifact, Quarantine
from apps.runner.analysis_backend import Identity, Phase, Receipt
from trellum.preview import export_preview
from trellum.testing.test_native_preview import synthetic_context


def synthetic_candidate(context, *, title='Synthetic revenue preview', value=None, revision=None, source_query_ids=()):
    from apps.assistant.tests.repository_fixtures import ready_repo
    ready_repo(context['studio'])
    report = synthetic_context()
    report.config['name'] = title
    report.set_header(subtitle='Synthetic preview UI · test fixture, no AI execution')
    payload = value if value is not None else export_preview(report)
    if revision is None:
        item, revision = work.create_work(files=[{'path': 'report.py', 'content': '# synthetic source; never imported'}],
                                          source_query_ids=source_query_ids, **context)
    else:
        item = revision.work
    run, _ = agent_runs.admit_run(item, revision, kind='report', idempotency_key=str(uuid.uuid4()), **context)
    # Trusted test setup substitutes only persisted stopped-run lineage.
    run.state = AgentRun.SUCCEEDED
    run.finished_at = timezone.now()
    run.save(update_fields=['state', 'finished_at'])
    AgentExecutionReservation.objects.filter(pk=run.pk).delete()
    token, now = uuid.uuid4(), timezone.now()
    receipt = Receipt(identity=Identity(run.pk, token, 1), request_sha256='a' * 64,
        input_revision=revision.pk, content_hash='b' * 64, backend='opensandbox', deployment_id='synthetic',
        profile_sha256='c' * 64, conformance_sha256='d' * 64, deadline=now + timedelta(minutes=5),
        issued_at=now - timedelta(seconds=10), stop_requested_at=now - timedelta(seconds=2),
        phase=Phase.TERMINATED, sandbox_id='synthetic-stopped', command_id='synthetic-command',
        mutations=('create', 'upload', 'execute', 'destroy'), exit_code=0)
    AnalysisExecutionReceipt.objects.create(id=run.pk, lease_token=token, owner=uuid.uuid4(),
                                            input_hash=revision.source_hash, receipt=encode(receipt))
    digest = hashlib.sha256(payload).hexdigest()
    artifact = Artifact('result.json', 'application/json', digest, payload)
    q = Quarantine(receipt.request_sha256, receipt.sandbox_id, (artifact,))
    candidate = AnalysisCandidate.objects.create(run=run, revision=revision, input_hash=revision.source_hash,
        request_sha256=receipt.request_sha256, input_manifest_sha256=receipt.content_hash,
        termination_report_sha256='e' * 64, quarantine_sha256=q.sha256, provenance=revision.provenance,
        manifest=[{'path': 'result.json', 'media_type': 'application/json', 'sha256': digest, 'byte_count': len(payload)}],
        content=[base64.b64encode(payload).decode()], byte_count=len(payload), file_count=1)
    return item, revision, candidate


@pytest.fixture(scope='session')
def installed_package(tmp_path_factory):
    prefix = tmp_path_factory.mktemp('private-preview-install') / 'venv'
    # Hardlink trusted dependency files; copy the package under test. Nothing in
    # the shared interpreter/venv changes, and no package manager is invoked.
    shutil.copytree(sys.prefix, prefix, copy_function=os.link, symlinks=True)
    site = prefix / f'lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages'
    package = site / 'trellum'
    if package.exists():
        shutil.rmtree(package)
    shutil.copytree(Path(__file__).resolve().parents[3] / 'trellum', package,
                    ignore=shutil.ignore_patterns('__pycache__', '.pytest_cache'))
    return prefix, site


_INSTALLATION_CACHE = {}


@pytest.fixture
def trusted_install(installed_package, monkeypatch):
    prefix, site = installed_package
    marker = site / 'trellum' / 'renderer-upgrade-test.txt'
    key = (str(prefix), str(site))

    def resolve():
        if marker.exists():
            return preview_process._installation(prefix, site)
        cached = _INSTALLATION_CACHE.get(key)
        if cached is None:
            cached = preview_process._installation(prefix, site)
            _INSTALLATION_CACHE[key] = cached
        return cached

    monkeypatch.setattr(preview_process, 'installation', resolve)
    # workspace imports the resolver at request time; uses this same package.
    return resolve()


@pytest.fixture
def fast_renderer(trusted_install, monkeypatch):
    from trellum.preview.worker import prepare
    # Database tests exercise fences with an explicitly fake process boundary.
    monkeypatch.setattr(
        preview_process,
        'render',
        lambda payload, installed, *, alive, supervision=None, max_input=preview_process.MAX_INPUT, max_output=preview_process.MAX_OUTPUT: prepare(payload) if alive() else None,
    )
    return trusted_install
