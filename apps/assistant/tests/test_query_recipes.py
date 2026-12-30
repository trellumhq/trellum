"""Preserved source recipes and immutable actual-input selection, without IO."""
from concurrent.futures import ThreadPoolExecutor
import uuid

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, connections, transaction

from apps.assistant import work, query_recipes as recipes
from apps.assistant.models import PrivateWork, SourceQuery, WorkQueryRecipe, WorkRevision
from apps.assistant.tests.test_source_access import ready_source_context as source_context  # noqa: F401
from apps.assistant.tests.test_private_work import succeeded_query, expire_query_result

pytestmark = pytest.mark.django_db
FILES = [{'path': 'analysis.py', 'content': 'print(1)'}]


def setup(source_context, *, rows=None):
    studio, actor, session, grant = source_context
    ctx = dict(studio=studio, actor=actor, session=session)
    return ctx, grant, succeeded_query(ctx, grant, rows=rows)


def test_encrypted_immutable_recipe_survives_cleanup_and_revocation(source_context):
    ctx, grant, query = setup(source_context, rows=[['private row value']])
    source, revision = work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    row = WorkQueryRecipe.objects.get(work=source)
    assert 'private row value' not in str(row.recipe) and 'rows' not in row.recipe
    with connection.cursor() as cursor:
        cursor.execute('SELECT recipe FROM assistant_workqueryrecipe WHERE id = %s', [row.pk])
        assert cursor.fetchone()[0].startswith('enc$1$')
    row.save(update_fields=['recipe'])
    with pytest.raises(ValidationError):
        WorkQueryRecipe.objects.filter(pk=row.pk).update(recipe={})
    row.recipe = {}
    with pytest.raises(ValidationError):
        row.save()
    recipes.preserve_revision(source, revision, **ctx)
    assert WorkQueryRecipe.objects.count() == 1
    expire_query_result(query)
    assert recipes.read(source, revision, **ctx)['recipes'][0]['sql']
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        recipes.read(source, revision, **ctx)


def test_selection_keeps_authority_and_original_keep(source_context):
    ctx, grant, old = setup(source_context)
    source, first = work.create_work(files=FILES, source_query_ids=[old.pk], **ctx)
    work.keep_revision(source, first, **ctx)
    new = succeeded_query(ctx, grant)
    second = work.append_revision(source, parent_revision=first, files=FILES, source_query_ids=[new.pk], **ctx)
    assert second.snapshot_query_ids == [str(new.pk)]
    assert {p['id'] for p in second.provenance} == {str(new.pk), str(old.pk)}
    third = work.append_revision(source, parent_revision=second, files=FILES, source_query_ids=[], **ctx)
    assert third.snapshot_query_ids == [] and third.provenance == second.provenance
    fourth = work.append_revision(source, parent_revision=third, files=FILES, **ctx)
    assert set(fourth.snapshot_query_ids) == {str(old.pk), str(new.pk)}
    source.refresh_from_db(); first.refresh_from_db()
    assert source.kept_revision_id == first.pk and first.snapshot_query_ids == [str(old.pk)]
    with pytest.raises(PermissionDenied):
        work.append_revision(source, parent_revision=fourth, files=FILES, source_query_ids=[uuid.uuid4()], **ctx)
    other_session = type(ctx['session']).objects.create(studio=ctx['studio'], org=ctx['studio'].org, user=ctx['actor'], purpose='workspace')
    with pytest.raises(PermissionDenied):
        recipes.read(source, fourth, **(ctx | {'session': other_session}))


def test_capture_capacity_and_missing_sql_roll_back(source_context, settings):
    ctx, grant, query = setup(source_context)
    settings.TRELLUM_WORK_CHAT_REVISIONS = 1
    with pytest.raises(work.WorkLimitReached):
        work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    assert not WorkRevision.objects.exists() and not WorkQueryRecipe.objects.exists()
    settings.TRELLUM_WORK_CHAT_REVISIONS = 512
    query.sql = ''; query.save(update_fields=['sql'])
    with pytest.raises(work.WorkError, match='original query SQL'):
        work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    assert not WorkRevision.objects.exists()


def test_snapshot_validation_distinguishes_cleared_and_zero_rows(source_context):
    _, _, query = setup(source_context)
    assert recipes.snapshot_bytes(query.result)
    for value in ({}, {'rows': []}, {'columns': [], 'rows': 'bad'}):
        with pytest.raises(work.WorkError, match='Needs input'):
            recipes.snapshot_bytes(value)


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_concurrent_capture_admission_is_bounded(source_context, settings):
    ctx, _, query = setup(source_context)
    settings.TRELLUM_WORK_CHAT_REVISIONS = 2  # one source and one recipe
    def save(_):
        try:
            work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
            return 'saved'
        except work.WorkLimitReached:
            return 'full'
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, range(2))) == ['full', 'saved']
    assert WorkQueryRecipe.objects.count() == WorkRevision.objects.count() == 1


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_capture_and_sql_clear_share_critical_section(source_context):
    ctx, _, query = setup(source_context)
    source = PrivateWork.objects.create(studio=ctx['studio'], org=ctx['studio'].org, user=ctx['actor'], session=ctx['session'])
    files, size, digest = work.validate_files(FILES)
    pins = work.provenance_for([query.pk], **ctx)
    revision = WorkRevision.objects.create(work=source, number=1, content=files, byte_count=size, file_count=1, source_hash=digest, provenance=pins)
    assert not WorkQueryRecipe.objects.exists()
    def capture(_):
        try:
            recipes.preserve_revision(source, revision, **ctx)
        finally:
            connections.close_all()
    def clear(_):
        try:
            with transaction.atomic():
                work.lock_scope()
                recipes.preserve_revision(source, revision, **ctx)
                fresh = SourceQuery.objects.get(pk=query.pk)
                expire_query_result(fresh)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda fn: fn(None), [capture, clear]))
    assert recipes.read(source, revision, **ctx)['recipes'][0]['sql']


def test_byte_capacity_preservation_failure_does_not_clear_sql(source_context, settings):
    ctx, _, query = setup(source_context)
    source = PrivateWork.objects.create(studio=ctx['studio'], org=ctx['studio'].org, user=ctx['actor'], session=ctx['session'])
    files, size, digest = work.validate_files(FILES)
    revision = WorkRevision.objects.create(work=source, number=1, content=files,
        byte_count=size, file_count=1, source_hash=digest, provenance=work.provenance_for([query.pk], **ctx))
    settings.TRELLUM_WORK_CHAT_BYTES = size
    with pytest.raises(work.WorkLimitReached):
        with transaction.atomic():
            work.lock_scope()
            recipes.preserve_revision(source, revision, **ctx)
            expire_query_result(query)
    query.refresh_from_db()
    assert query.sql and query.result and not WorkQueryRecipe.objects.exists()
