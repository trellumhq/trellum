"""Internal, opt-in callable controller. No HTTP/tool/queue registration.

No concrete conformance or termination authority ships here. A normal controller
therefore returns analysis_unavailable without claiming or dispatching a run.
Crash recovery is cleanup-only, never executable-request reconstruction/replay.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import PurePosixPath

from asgiref.sync import async_to_sync, sync_to_async
from django.db import connection, transaction
from django.utils import timezone

from apps.runner.analysis_backend import (
    AnalysisRequest, Code, Identity, InputFile, Operation, OutputFile, digest, require,
)
from apps.runner.analysis_opensandbox import OpenSandboxAttempt, OpenSandboxCleanup
from apps.runner.analysis_layout import report_config as _validate_report_manifest
from . import agent_runs as runs, work
from .analysis_candidates import CandidateOutput, exact_termination
from .analysis_models import AnalysisExecutionReceipt as Record
from .analysis_receipts import ReceiptWriter, decode
from .run_models import AgentExecutionReservation as Reservation, AgentRun

MAX_SNAPSHOTS = 16
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024


def _outside_transaction():
    if connection.in_atomic_block:
        raise runs.RunError('Controller entry points require autocommit; remote IO must be outside transactions.')


def _request(run, identity, config, query_ids, context):
    fresh, current, user, conversation = runs._authorized(run, **context)
    revision = runs._input(fresh, current, user, conversation)
    require(not work.WorkRevision.objects.filter(work_id=fresh.work_id, number__gt=revision.number).exists(), Code.STALE)
    return _revision_request(fresh, revision, identity, config, query_ids, context)


def _revision_request(fresh, revision, identity, config, query_ids, context):
    current, user, conversation = work.context(**context)
    # Snapshot selection is trusted orchestration input, never model provenance.
    require(isinstance(query_ids, (list, tuple)) and len(query_ids) <= MAX_SNAPSHOTS, Code.LIMIT)
    from .query_recipes import selection, snapshot_bytes
    if revision.snapshot_query_ids is not None:
        selected = selection(revision.snapshot_query_ids, revision.provenance)
        require(not query_ids or sorted(str(q) for q in query_ids) == selected, Code.INVALID)
        query_ids = ()
    else:
        selected = None
    pins = work.provenance_for(query_ids, inherited=revision.provenance,
                               studio=current, actor=user, session=conversation)
    payload = work.read_revision(fresh.work_id, fresh.input_revision_id, **context)
    source = payload['files']
    paths = {item['path'] for item in source}
    require(all(p.split('/')[0].casefold() != 'snapshots' for p in paths), Code.INVALID)
    report_directory = ''
    if fresh.kind == 'report':
        roots = [PurePosixPath(p).parent for p in paths if PurePosixPath(p).name == 'generator.py']
        require(len(roots) == 1, Code.INVALID)
        root = roots[0]
        require(str(root / 'report.yaml') in paths, Code.INVALID)
        require(all(PurePosixPath(p).is_relative_to(root) for p in paths), Code.INVALID)
        require(all(p.endswith('.py') or PurePosixPath(p).name == 'report.yaml' for p in paths), Code.INVALID)
        manifest = _validate_report_manifest(next(item['content'] for item in source if item['path'] == str(root / 'report.yaml')))
        if (re.fullmatch(r'reports/[a-z0-9][a-z0-9-]{0,99}', str(root))
                and manifest.get('slug') == root.name
                and all(p.endswith('.py') or p == str(root / 'report.yaml') for p in paths)):
            operation = Operation.TRELLUM_BUILD_LAYOUT_V1
            report_directory = str(root)
            layout = [(item['path'], item) for item in source]
        else:
            # Supported private roots and historical manifests retain relocation.
            operation = Operation.TRELLUM_BUILD
            layout = [(f"reports/report/{PurePosixPath(item['path']).relative_to(root)}", item) for item in source]
    else:
        require(fresh.kind == 'analysis' and 'analysis.py' in paths, Code.INVALID)
        require(not any(PurePosixPath(p).name in ('generator.py', 'report.yaml') for p in paths), Code.INVALID)
        operation = Operation.PYTHON
        layout = [(item['path'], item) for item in source]
    files = []
    for path, item in layout:
        data = item['content'].encode('utf-8')
        files.append(InputFile(path, hashlib.sha256(data).hexdigest(), data))
    # Keep authorization-only dependencies without charging the snapshot budget.
    # provenance_for above authorizes every dependency in bulk.
    query_pins = [p for p in pins if ':' not in p['id'] and p['id'] != 'studio-source']
    if selected is not None:
        query_pins = [p for p in query_pins if p['id'] in selected]
    require(len(query_pins) <= MAX_SNAPSHOTS, Code.LIMIT)
    from .source_models import SourceQuery
    rows = {str(row.pk): row for row in SourceQuery.objects.filter(
        pk__in=[p['id'] for p in query_pins], studio=current, org_id=current.org_id, user=user, session=conversation)}
    from . import table_reports
    table = table_reports.mount(source, pins, conversation)
    dataset = table_reports.mount_dataset(source, pins, studio=current, actor=user, session=conversation)
    report_snapshots = [table] if table is not None else []
    if dataset is not None:
        path, data, presentation = dataset
        report_snapshots.append((path, data))
    total = 0
    require(len(query_pins) + len(report_snapshots) <= MAX_SNAPSHOTS, Code.LIMIT)
    for path, data in report_snapshots:
        total += len(data)
        require(total <= MAX_SNAPSHOT_BYTES, Code.LIMIT)
        files.append(InputFile(path, hashlib.sha256(data).hexdigest(), data))
    if dataset is not None and presentation != b'{}':
        from trellum.validation.private_preview import PRESENTATION_FILE
        require(fresh.kind == 'report', Code.INVALID)
        total += len(presentation)
        require(total <= MAX_SNAPSHOT_BYTES, Code.LIMIT)
        path = f"{report_directory or 'reports/report'}/{PRESENTATION_FILE}"
        files.append(InputFile(path, hashlib.sha256(presentation).hexdigest(), presentation))
    for pin in query_pins:
        row = rows.get(pin['id'])
        require(row is not None and row.state == SourceQuery.SUCCEEDED
                and row.policy_fingerprint == pin['policy'], Code.STALE)
        data = snapshot_bytes(row.result)
        total += len(data)
        require(total <= MAX_SNAPSHOT_BYTES, Code.LIMIT)
        files.append(InputFile(f"snapshots/{row.pk}.json", hashlib.sha256(data).hexdigest(), data))
    limits = config.profile.limits
    require(len(files) <= limits.files and sum(len(f.data) for f in files) <= limits.total_bytes, Code.LIMIT)
    require(all(len(f.data) <= limits.file_bytes and len(f.path.split('/')) <= limits.depth for f in files), Code.LIMIT)
    files = tuple(sorted(files, key=lambda f: f.path))
    request = AnalysisRequest(identity, fresh.input_revision_id,
        digest([(f.path, f.sha256, len(f.data)) for f in files]), config.profile.image,
        config.profile.profile_id, operation, files,
        (OutputFile('result.json', 'application/json'),), report_directory=report_directory)
    from apps.runner.analysis_artifacts import validate_request
    validate_request(request, limits)
    return fresh, request, tuple(pins)


@transaction.atomic
def _mark_stop(execution_id, lease_token):
    work.lock_scope()
    reservation = Reservation.objects.filter(pk=execution_id, started=True, lease_token=lease_token).first()
    if reservation is None:
        return
    Reservation.objects.filter(pk=execution_id, lease_token=lease_token).update(stop_requested=True)
    run = AgentRun.objects.filter(pk=execution_id, lease_token=lease_token).first()
    if run is not None:
        runs._cancel(run)


@dataclass(frozen=True)
class Outcome:
    execution_id: uuid.UUID
    code: str


class AnalysisController:
    """Trusted worker API. Config and authorities are worker dependencies only.

    run_once owns the attempt until completion or the original finite deadline.
    A second invocation cannot reclaim it. Use recover for process restart.
    The only output contract in this increment is unservable result.json.
    """
    def __init__(self, config=None, *, conformance=None, termination=None, _transport=None):
        self.config, self.conformance, self.termination = config, conformance, termination
        self._transport = _transport

    def prepare_revision(self, source, revision, kind, **context):
        """Bounded pre-admission preparation; no receipt, lease or remote mutation."""
        from types import SimpleNamespace
        _outside_transaction()
        if self.config is None or self.conformance is None or self.termination is None:
            return False
        provisional = SimpleNamespace(work_id=source.pk, input_revision_id=revision.pk, kind=kind)
        _, request, _ = _revision_request(provisional, revision,
            Identity(uuid.uuid4(), uuid.uuid4(), 1), self.config, (), context)
        probe = OpenSandboxAttempt(request, self.config, persist=None,
            conformance=self.conformance, termination=self.termination,
            deadline=timezone.now() + timedelta(seconds=self.config.profile.limits.total_seconds),
            _transport=self._transport)
        return async_to_sync(self._availability)(probe) is None

    def run_once(self, run, *, studio, actor, session, source_query_ids=()):
        _outside_transaction()
        execution_id = getattr(run, 'pk', run)
        if self.config is None or self.conformance is None or self.termination is None:
            return Outcome(execution_id, Code.UNAVAILABLE.value)
        context = dict(studio=studio, actor=actor, session=session)
        # Validate scoped inputs and availability BEFORE claiming capacity. This
        # provisional request is never prepared, persisted or sent remotely.
        fresh, provisional, _ = _request(run, Identity(execution_id, uuid.uuid4(), 1),
                                         self.config, source_query_ids, context)
        deadline = timezone.now() + timedelta(seconds=self.config.profile.limits.total_seconds)
        probe = OpenSandboxAttempt(provisional, self.config, persist=None, conformance=self.conformance,
                                   termination=self.termination, deadline=deadline, _transport=self._transport)
        if async_to_sync(self._availability)(probe) is not None:
            return Outcome(execution_id, Code.UNAVAILABLE.value)
        claimed = runs.claim_run(fresh, **context)
        if claimed is None:
            return Outcome(execution_id, Code.CONFLICT.value)
        try:
            _, request, pins = _request(claimed, Identity(claimed.pk, claimed.lease_token, 1),
                                        self.config, source_query_ids, context)
            writer = ReceiptWriter(claimed.pk, claimed.lease_token, uuid.uuid4(), claimed.input_hash,
                                   context=context, provenance=pins)
            return async_to_sync(self._execute)(claimed, request, pins, writer, deadline, context)
        except (Exception, asyncio.CancelledError):
            _mark_stop(claimed.pk, claimed.lease_token)
            # Read the saved receipt afresh; never use a failed save's local state.
            try:
                self._cleanup(claimed.pk)
            except Exception:
                pass  # Durable stop request/reservation remains for bounded recovery.
            return Outcome(execution_id, Code.UNCONFIRMED.value)

    async def _availability(self, attempt):
        try:
            return await attempt.availability()
        finally:
            try:
                await attempt.close()
            except Exception:
                pass  # Availability is already known; no remote work was submitted.

    def _guard(self, run, pins, writer, deadline, context):
        require(timezone.now() < deadline, Code.STALE)
        require(runs.renew_lease(run, lease_token=run.lease_token, **context), Code.STALE)
        work.provenance_for((), inherited=pins, **context)
        row = Record.objects.filter(pk=run.pk).first()
        if writer.version:
            require(row is not None and row.version == writer.version and row.owner == writer.owner, Code.STALE)
        fresh, current, user, conversation = runs._authorized(run, **context)
        revision = runs._input(fresh, current, user, conversation)
        require(not work.WorkRevision.objects.filter(work_id=fresh.work_id, number__gt=revision.number).exists(), Code.STALE)

    async def _execute(self, run, request, pins, writer, deadline, context):
        async def persist(receipt):
            await sync_to_async(writer.save)(receipt)
        attempt = OpenSandboxAttempt(request, self.config, persist=persist,
            conformance=self.conformance, termination=self.termination, deadline=deadline,
            _transport=self._transport)
        async def guard():
            await sync_to_async(self._guard)(run, pins, writer, deadline, context)
        try:
            for step in (attempt.prepare, attempt.create, attempt.upload, attempt.execute):
                await guard()
                await step()
            while True:
                await guard()
                status = await attempt.poll()
                require(status.code is None, Code.UNCONFIRMED)
                if status.running is False:
                    break
                await asyncio.sleep(0.25)
            quarantine = None
            if status.exit_code == 0:
                await guard()
                quarantine = await attempt.collect()
            await guard()
            await attempt.destroy()
            evidence = await attempt.confirm_termination()
            require(exact_termination(attempt.receipt, evidence), Code.UNCONFIRMED)
            await guard()
            require(await attempt.availability() is None, Code.UNAVAILABLE)
            candidate = CandidateOutput(quarantine, evidence, pins, request) if quarantine is not None else None
            completed = await sync_to_async(runs.finish_run)(run, lease_token=run.lease_token,
                state=AgentRun.SUCCEEDED if candidate else AgentRun.FAILED,
                verify_stopped=lambda execution: execution == evidence.identity.execution_id,
                candidate_output=candidate, **context)
            require(completed, Code.STALE)
            return Outcome(run.pk, 'succeeded' if candidate else 'failed')
        finally:
            try:
                await attempt.close()
            except Exception:
                pass  # Closing local clients cannot veto a known completion.

    def _cleanup(self, execution_id):
        row = Record.objects.filter(pk=execution_id).first()
        if row is None or self.config is None:
            return False
        saved = decode(row.receipt)
        writer = ReceiptWriter(row.pk, row.lease_token, row.owner, row.input_hash,
                               version=row.version, cleanup=True)
        cleanup = OpenSandboxCleanup(saved, self.config, persist=sync_to_async(writer.save),
            termination=self.termination, _transport=self._transport)
        evidence = async_to_sync(self._stop)(cleanup)
        require(exact_termination(cleanup.receipt, evidence, require_destroy=False), Code.UNCONFIRMED)
        return runs.reconcile_stopped(execution_id, lease_token=evidence.identity.attempt_id,
            verify_stopped=lambda execution: execution == evidence.identity.execution_id)

    async def _stop(self, cleanup):
        try:
            try:
                if cleanup.receipt.sandbox_id is None:
                    await cleanup.reconcile()
                if 'destroy' not in cleanup.receipt.mutations:
                    await cleanup.destroy()
            except Exception:
                # A lookup/deletion failure is neither a stop nor a reason to
                # ignore an independent observer's exact termination evidence.
                # Missing sandbox identity still cannot be confirmed.
                if cleanup.receipt.sandbox_id is None:
                    raise
            # DELETE acceptance/404/TTL/command exit never release capacity.
            return await cleanup.confirm_termination(require_destroy=False)
        finally:
            try:
                await cleanup.close()
            except Exception:
                pass  # Remote termination is independent of local client close.

    def recover(self, *, after=None):
        """One keyset batch, at most 100 stops. No dispatch or content read.

        Pass the returned cursor on the next call; restart at None at exhaustion.
        Original trusted configuration is required for each receipt's deployment.
        Revoked user/source/conformance authority does not block exact cleanup.
        """
        _outside_transaction()
        runs.recover_expired()
        rows = runs.pending_stops(after=after)
        confirmed = 0
        for item in rows:
            try:
                confirmed += bool(self._cleanup(item['id']))
            except Exception:
                pass
        return {'scanned': len(rows), 'confirmed': confirmed,
                'after': rows[-1]['id'] if rows else None}
