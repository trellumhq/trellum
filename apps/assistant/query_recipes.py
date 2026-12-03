"""Bounded preservation and disclosure of trusted query recipes; no query execution."""
from __future__ import annotations

import json
import uuid

from django.db import transaction

from . import work
from .work_models import WorkQueryRecipe

MAX_RECIPE_BYTES = 32768
MAX_RECIPE_TOTAL = work.MAX_PROVENANCE * MAX_RECIPE_BYTES


def query_ids(pins):
    return [p['id'] for p in pins if ':' not in p['id'] and p['id'] != 'studio-source']


def selection(selector, pins):
    # Omission preserves historical service behavior, but freezes it explicitly.
    ids = query_ids(pins) if selector is None else selector
    if not isinstance(ids, (list, tuple)) or len(ids) > 16:
        raise work.WorkError('Select at most 16 query snapshots.')
    try:
        ids = sorted({str(uuid.UUID(str(value))) for value in ids})
    except (ValueError, TypeError, AttributeError):
        raise work.WorkError('Select valid query snapshot IDs.') from None
    if not set(ids) <= set(query_ids(pins)):
        raise work.WorkError('Selected snapshots must belong to authorized source provenance.')
    return ids


@transaction.atomic
def capture(source, pins, *, studio, actor, session, dry_run=False):
    """At most 64 recipes, under the same global lock as cleanup/admission.

    Missing legacy SQL is explicit; callers clearing reconstruction inputs must
    let this exception roll back their entire critical section.
    """
    from .source_models import SourceQuery
    work.lock_scope()
    studio, actor, session = work.context(studio=studio, actor=actor, session=session)
    source = work._work(source, studio, actor, session)
    from .models import AssistantSession
    AssistantSession.objects.select_for_update().only('pk').get(pk=session.pk)
    pins = work.provenance_for((), inherited=pins, studio=studio, actor=actor, session=session)
    ids = query_ids(pins)
    if len(ids) > work.MAX_PROVENANCE:
        raise work.WorkError('Query recipe lineage exceeds its bound.')
    existing = set(WorkQueryRecipe.objects.filter(work=source, original_query_id__in=ids).values_list('original_query_id', flat=True))
    from django.db.models.expressions import RawSQL
    rows = SourceQuery.objects.defer('sql', 'result').annotate(
        payload_bytes=RawSQL('octet_length(result::text) + octet_length(sql)', [])).filter(pk__in=ids, session=session, user=actor, studio=studio,
                                     org_id=studio.org_id, state=SourceQuery.SUCCEEDED).exclude(pk__in=existing).select_related('grant')
    from .source_queries import MAX_RESULT_BYTES, MAX_SQL_BYTES
    pending, total = [], 0
    for row in rows:
        if row.payload_bytes > 2 * MAX_RESULT_BYTES + MAX_SQL_BYTES:
            raise work.WorkError('Query recipe inputs exceed their byte bound.')
        if row.kind not in (SourceQuery.QUERY, SourceQuery.DESCRIBE, SourceQuery.API, SourceQuery.TABULAR) or (row.kind in (SourceQuery.QUERY, SourceQuery.API, SourceQuery.TABULAR) and not row.sql) or len(row.sql.encode()) > 16384:
            raise work.WorkError('Needs input: original query SQL is unavailable or oversized; recipe cannot be reconstructed.')
        if row.result_expired_at is not None:
            raise work.WorkError('Needs input: query payload expired before its recipe was preserved.')
        result = row.result
        # SQL is the normalized trusted representation admitted by source_queries.
        recipe = dict(version=1, kind=row.kind, sql=row.sql, grant_id=row.grant_id,
                      datasource_id=row.grant.datasource_id, relations=row.grant.relations,
                      parameter_identity=None, original_query_id=str(row.pk),
                      accepted_at=row.accepted_at.isoformat(),
                      started_at=row.started_at.isoformat() if row.started_at else None,
                      finished_at=row.finished_at.isoformat() if row.finished_at else None,
                      result_digest=work.digest(result),
                      schema_digest=work.digest(result.get('columns')) if isinstance(result, dict) else None)
        size = len(json.dumps(recipe, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode())
        if size > MAX_RECIPE_BYTES:
            raise work.WorkError('Query recipe exceeds its byte bound.')
        total += size
        pending.append(WorkQueryRecipe(work=source, original_query_id=row.pk,
            policy_fingerprint=row.policy_fingerprint, recipe=recipe, digest=work.digest(recipe), byte_count=size))
    if pending:
        work._quota(session, studio.org_id, total, added_records=len(pending))
        if not dry_run:
            WorkQueryRecipe.objects.bulk_create(pending)
    return total, len(pending)


@transaction.atomic
def preserve_revision(source, revision, **context):
    """Explicit bounded legacy preservation; no backfill or cleanup is started."""
    work.lock_scope()
    current, actor, session = work.context(**context)
    source = work._work(source, current, actor, session)
    revision = work._revision(revision, source)
    capture(source, revision.provenance, studio=current, actor=actor, session=session)


def read(source, revision, **context):
    current, actor, session = work.context(**context)
    source = work._work(source, current, actor, session)
    revision = work._revision(revision, source)
    pins = work.provenance_for((), inherited=revision.provenance, studio=current, actor=actor, session=session)
    ids = query_ids(pins)
    if len(ids) > work.MAX_PROVENANCE:
        raise work.WorkError('Query recipe lineage exceeds its bound.')
    from django.db.models import Sum
    bounded = WorkQueryRecipe.objects.filter(work=source, original_query_id__in=ids)
    if (bounded.aggregate(total=Sum('byte_count'))['total'] or 0) > MAX_RECIPE_TOTAL:
        raise work.WorkError('Query recipes exceed their byte bound.')
    rows = list(bounded.order_by('original_query_id')[:work.MAX_PROVENANCE + 1])
    if len(rows) != len(ids):
        raise work.WorkError('Needs input: a preserved query recipe is missing.')
    policies = {p['id']: p['policy'] for p in pins}
    if sum(row.byte_count for row in rows) > MAX_RECIPE_TOTAL:
        raise work.WorkError('Query recipes exceed their byte bound.')
    result = []
    for row in rows:
        if row.policy_fingerprint != policies[str(row.original_query_id)] or work.digest(row.recipe) != row.digest:
            raise work.WorkError('Query recipe evidence is unavailable.')
        result.append(row.recipe)
    return {'recipes': result, 'snapshot_query_ids': revision.snapshot_query_ids}


def snapshot_bytes(result):
    from .source_queries import _bounded_result
    try:
        _bounded_result(result)
        return json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()
    except (ValueError, TypeError, OverflowError):
        raise work.WorkError('Needs input: selected query snapshot is cleared, unavailable or malformed; request a new successful read.') from None
