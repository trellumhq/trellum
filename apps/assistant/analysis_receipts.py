"""Versioned receipt persistence. No remote calls occur in these transactions.

A writer is a capability of the trusted controller, not a model/tool parameter.
The expected version is local to each worker instance; possession of a lease
alone never permits a duplicate prepared mutation to be dispatched.
"""
from dataclasses import asdict, dataclass
from datetime import datetime
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from apps.runner.analysis_backend import Code, Identity, LogCursor, Phase, Receipt, require
from . import agent_runs as runs, work
from .analysis_models import AnalysisExecutionReceipt as Record
from .run_models import AgentExecutionReservation as Reservation


def encode(receipt):
    value = asdict(receipt)
    value['identity'] = {**value['identity'], 'execution_id': str(receipt.identity.execution_id),
                         'attempt_id': str(receipt.identity.attempt_id)}
    value['input_revision'] = str(receipt.input_revision)
    for key in ('deadline', 'issued_at', 'stop_requested_at'):
        value[key] = value[key].isoformat() if value[key] is not None else None
    value['phase'] = receipt.phase.value
    value['mutations'] = list(receipt.mutations)
    return value


def decode(value):
    value = dict(value)
    identity = value['identity']
    value['identity'] = Identity(UUID(identity['execution_id']), UUID(identity['attempt_id']), identity['fence'])
    value['input_revision'] = UUID(value['input_revision'])
    for key in ('deadline', 'issued_at', 'stop_requested_at'):
        value[key] = datetime.fromisoformat(value[key]) if value[key] is not None else None
    value['phase'] = Phase(value['phase'])
    value['mutations'] = tuple(value['mutations'])
    value['log_cursor'] = LogCursor(**value['log_cursor'])
    return Receipt(**value)


def immutable(receipt):
    return (receipt.identity, receipt.request_sha256, receipt.input_revision, receipt.content_hash,
            receipt.backend, receipt.deployment_id, receipt.profile_sha256,
            receipt.conformance_sha256, receipt.deadline, receipt.issued_at, receipt.execution_contract)


@dataclass
class ReceiptWriter:
    execution_id: UUID
    lease_token: UUID
    owner: UUID
    input_hash: str
    version: int = 0
    cleanup: bool = False
    context: dict | None = None
    provenance: tuple = ()

    @transaction.atomic
    def save(self, receipt):
        work.lock_scope()
        require(receipt.identity == Identity(self.execution_id, self.lease_token, 1), Code.STALE)
        row = Record.objects.select_for_update().filter(pk=self.execution_id).first()
        reservation = Reservation.objects.filter(pk=self.execution_id, started=True, lease_token=self.lease_token).first()
        require(reservation is not None, Code.STALE)
        if not self.cleanup:
            require(self.context is not None, Code.STALE)
            run, current, user, conversation = runs._authorized(self.execution_id, **self.context)
            require(runs._live(run, self.lease_token) and not reservation.stop_requested, Code.STALE)
            revision = runs._input(run, current, user, conversation)
            work.provenance_for((), inherited=self.provenance, studio=current, actor=user, session=conversation)
            require(receipt.input_revision == run.input_revision_id and run.input_hash == self.input_hash, Code.STALE)
            require(not work.WorkRevision.objects.filter(work_id=run.work_id, number__gt=revision.number).exists(), Code.STALE)
            require(receipt.deadline > timezone.now() or receipt.phase in {
                Phase.STOP_REQUESTED, Phase.DESTROY_ACCEPTED, Phase.TERMINATED, Phase.UNCONFIRMED}, Code.STALE)
        if row is None:
            require(not self.cleanup and self.version == 0 and receipt.phase is Phase.PREPARED
                    and not receipt.mutations and receipt.sandbox_id is None, Code.STALE)
            Record.objects.create(id=self.execution_id, lease_token=self.lease_token, owner=self.owner,
                                  input_hash=self.input_hash, receipt=encode(receipt))
            self.version = 1
            return
        require(row.version == self.version and row.lease_token == self.lease_token
                and row.input_hash == self.input_hash and (self.cleanup or row.owner == self.owner), Code.STALE)
        old = decode(row.receipt)
        require(immutable(old) == immutable(receipt) and set(old.mutations) <= set(receipt.mutations), Code.STALE)
        require(old.sandbox_id is None or old.sandbox_id == receipt.sandbox_id, Code.STALE)
        require(old.command_id is None or old.command_id == receipt.command_id, Code.STALE)
        require(old.stop_requested_at is None or old.stop_requested_at == receipt.stop_requested_at, Code.STALE)
        if self.cleanup:
            require(reservation.stop_requested, Code.STALE)
            require(set(receipt.mutations) - set(old.mutations) <= {'destroy'}, Code.STALE)
            require(receipt.phase in {Phase.STOP_REQUESTED, Phase.DESTROY_ACCEPTED,
                                      Phase.TERMINATED, Phase.UNCONFIRMED}, Code.STALE)
            require(old.command_id == receipt.command_id and old.log_cursor == receipt.log_cursor
                    and old.exit_code == receipt.exit_code, Code.STALE)
        # The compare is kept in SQL as well as under the shared admission lock.
        changed = Record.objects.filter(pk=row.pk, version=self.version).update(
            receipt=encode(receipt), version=self.version + 1, updated_at=timezone.now())
        require(changed == 1, Code.STALE)
        self.version += 1
