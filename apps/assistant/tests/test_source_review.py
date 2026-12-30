"""Private exact-selection review, without any execution/publication seams."""
from datetime import timedelta
from unittest.mock import patch
import uuid

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import source_review as reviews, work
from apps.assistant.models import AssistantSession, SourceReview
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.reports.models import SourceQuarantine
from apps.reports.quarantine import _install_new_target
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db
FILES = [{'path': 'reports/fresh/report.yaml', 'content': 'slug: fresh\nname: Synthetic\n'},
         {'path': 'reports/fresh/generator.py', 'content': '# synthetic source, never executed\n'}]


@pytest.fixture
def setup_review(studio, org_admin, assistant_config, client):
    client.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    assistant_config.actions_enabled = True
    assistant_config.save()
    ctx = dict(studio=studio, actor=org_admin, session=AssistantSession.objects.create(
        org=studio.org, studio=studio, user=org_admin, purpose='workspace'))
    repo = ready_repo(studio=studio, repo_url='https://example.invalid/reports.git', auth_method='none')
    w, r = work.create_work(files=FILES, **ctx)
    return ctx, repo, w, r


def create(setup, **kwargs):
    ctx, repo, w, r = setup
    return reviews.create_review(w, r, selected_paths=[f['path'] for f in FILES], slug='fresh',
        audience={'audience': 'private', 'grants': []}, **(ctx | kwargs))


def test_immutable_encrypted_unpublishable_and_idempotent(setup_review):
    ctx, repo, w, r = setup_review
    row = create(setup_review)
    assert create(setup_review).pk == row.pk
    assert not SourceQuarantine.objects.exists()  # opening does not reserve
    result = reviews.read_review(row, **ctx)
    assert result['publishable'] is False and result['status'] == 'unverified'
    snap = result['snapshot']
    assert snap['files'] == sorted(FILES, key=lambda x: x['path'])
    assert snap['evidence']['disclosure'] == 'unresolved'
    assert snap['evidence']['remote_base'] == 'missing'
    assert '+# synthetic' in snap['diff']
    with connection.cursor() as cursor:
        cursor.execute('SELECT content FROM assistant_sourcereview WHERE id=%s', [row.pk])
        raw = cursor.fetchone()[0]
    assert raw.startswith('enc$1$') and 'Synthetic' not in raw
    row.content = {}
    with pytest.raises(ValidationError):
        row.save()
    with pytest.raises(ValidationError):
        SourceReview.objects.filter(pk=row.pk).update(digest='0' * 64)
    assert reviews.list_reviews(**ctx).paginator.count == 1


@pytest.mark.parametrize('change', ['session', 'actor', 'actions'])
def test_current_same_chat_and_action_authority(setup_review, member, change):
    ctx, repo, w, r = setup_review
    row = create(setup_review)
    if change == 'session':
        ctx = ctx | {'session': AssistantSession.objects.create(user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])}
    elif change == 'actor':
        ctx = ctx | {'actor': member}
    else:
        from apps.orgs.models import OrgAssistantConfig
        OrgAssistantConfig.objects.filter(org=ctx['studio'].org).update(actions_enabled=False)
    with pytest.raises(PermissionDenied):
        reviews.read_review(row, **ctx)


def test_current_configuration_generation_head_and_source(setup_review):
    ctx, repo, w, r = setup_review
    row = create(setup_review)
    StudioRepo.objects.filter(pk=repo.pk).update(branch='other')
    repo.refresh_from_db()
    assert repo.configuration_generation == 2
    assert reviews.read_review(row, **ctx)['status'] == 'stale'
    StudioRepo.objects.filter(pk=repo.pk).update(branch='main')
    repo.refresh_from_db()
    assert repo.configuration_generation == 3  # ABA does not restore evidence
    StudioRepo.objects.filter(pk=repo.pk).update(remote_sha='a' * 40)
    assert reviews.read_review(row, **ctx)['status'] == 'stale'
    ready_repo(ctx['studio'])
    work.append_revision(w, parent_revision=r, files=FILES, **ctx)
    assert 'work_revision_changed' in reviews.read_review(row, **ctx)['reasons']
    with pytest.raises(work.WorkError):
        create(setup_review)


@pytest.mark.parametrize('files', [FILES + [{'path': 'reports/_shared/helper.py', 'content': ''}],
    [FILES[0] | {'content': 'slug: alias\n'}, FILES[1]],
    FILES + [{'path': 'requirements.txt', 'content': ''}]])
def test_reject_alias_external_helpers_and_layout_transform(setup_review, files):
    ctx, repo, _, _ = setup_review
    w, r = work.create_work(files=files, **ctx)
    with pytest.raises(work.WorkError):
        reviews.create_review(w, r, selected_paths=[f['path'] for f in files], slug='fresh',
            audience={'audience': 'private', 'grants': []}, **ctx)


@pytest.mark.django_db(transaction=True)
def test_subset_diff_quota_and_expiry_erasure(setup_review):
    ctx, repo, w, r = setup_review
    with pytest.raises(work.WorkError):
        reviews.create_review(w, r, selected_paths=[FILES[0]['path']], slug='fresh',
            audience={'audience': 'private', 'grants': []}, **ctx)
    with patch.object(reviews, 'MAX_BYTES', 10):
        with pytest.raises(work.WorkError):
            create(setup_review)
    row = create(setup_review)
    snap = reviews.repository_snapshot(repo)
    fence = _install_new_target(studio=ctx['studio'], slug='fresh', repository_identity=snap['identity'],
        configuration_generation=snap['generation'], source_path='reports/fresh', attempt_identity=uuid.uuid4())
    with patch('apps.assistant.source_review.timezone.now', return_value=timezone.now() + timedelta(days=8)):
        with pytest.raises(work.WorkError):
            reviews.read_review(row, **ctx)
        assert reviews.purge_expired() == 1
    assert SourceQuarantine.objects.filter(pk=fence.pk).exists()
    row = create(setup_review)
    reviews.cancel_review(row, **ctx)
    assert not SourceReview.objects.exists()
    row = create(setup_review)
    work.discard_work(w, **ctx)
    assert not SourceReview.objects.exists()
    repo.delete()
    assert SourceQuarantine.objects.filter(pk=fence.pk).exists()


def test_inherited_revocation_blocks_read_and_list_but_not_erasure(source_context, assistant_config):
    from apps.assistant.tests.test_private_work import succeeded_query
    studio, actor, session, grant = source_context
    assistant_config.actions_enabled = True
    assistant_config.save()
    ctx = dict(studio=studio, actor=actor, session=session)
    ready_repo(studio=studio, repo_url='https://example.invalid/reports.git')
    query = succeeded_query(ctx, grant)
    w, r = work.create_work(files=FILES, source_query_ids=[query.pk], **ctx)
    row = reviews.create_review(w, r, selected_paths=[f['path'] for f in FILES], slug='fresh',
            audience={'audience': 'studio', 'grants': []}, **ctx)
    assert reviews.read_review(row, **ctx)['snapshot']['policy_pins'] == r.provenance
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        reviews.read_review(row, **ctx)
    with pytest.raises(PermissionDenied):
        reviews.list_reviews(**ctx)
    assistant_config.actions_enabled = False
    assistant_config.save()
    reviews.cancel_review(row, **ctx)
    assert not SourceReview.objects.exists()


@pytest.mark.parametrize('audience', [{'audience': 'private'}, {'audience': 'private', 'grants': [1]},
                                     {'audience': 'public', 'grants': []}])
def test_explicit_supported_audience_only(setup_review, audience):
    ctx, repo, w, r = setup_review
    with pytest.raises(work.WorkError):
        reviews.create_review(w, r, selected_paths=[f['path'] for f in FILES], slug='fresh', audience=audience, **ctx)


def test_external_helper_import_is_refused_without_execution(setup_review):
    ctx, repo, w, r = setup_review
    files = [FILES[0], FILES[1] | {'content': 'from reports._shared import helpers\n'}]
    r = work.append_revision(w, parent_revision=r, files=files, **ctx)
    with pytest.raises(work.WorkError):
        reviews.create_review(w, r, selected_paths=[f['path'] for f in files], slug='fresh',
            audience={'audience': 'private', 'grants': []}, **ctx)


def test_metadata_pagination_does_not_decrypt_or_query_per_row(setup_review):
    from django.test.utils import CaptureQueriesContext
    ctx, repo, w, r = setup_review
    create(setup_review)
    for _ in range(25):
        w, r = work.create_work(files=FILES, **ctx)
        reviews.create_review(w, r, selected_paths=[f['path'] for f in FILES], slug='fresh',
            audience={'audience': 'private', 'grants': []}, **ctx)
    with CaptureQueriesContext(connection) as queries:
        page = reviews.list_reviews(**ctx)
        assert len(page.object_list) == 25 and page.paginator.count == 26
    assert not any('"assistant_sourcereview"."content"' in q['sql'] for q in queries)
    assert len(queries) < 20


def test_all_bound_content_audience_and_observed_head_affect_digest(setup_review):
    ctx, repo, w, r = setup_review
    first = create(setup_review)
    changed_audience = reviews.create_review(w, r, selected_paths=[f['path'] for f in FILES], slug='fresh',
        audience={'audience': 'studio', 'grants': []}, **ctx)
    assert changed_audience.digest != first.digest
    StudioRepo.objects.filter(pk=repo.pk).update(remote_sha='a' * 40)
    next_row = create(setup_review)
    assert next_row.digest != first.digest
    files = [FILES[0], FILES[1] | {'content': '# a different immutable source\n'}]
    r2 = work.append_revision(w, parent_revision=r, files=files, **ctx)
    changed_source = reviews.create_review(w, r2, selected_paths=[f['path'] for f in files], slug='fresh',
        audience={'audience': 'private', 'grants': []}, **ctx)
    assert changed_source.digest not in (first.digest, next_row.digest, changed_audience.digest)


def test_diff_count_bounds_and_untrusted_candidate_selector(setup_review):
    ctx, repo, w, r = setup_review
    with pytest.raises(PermissionDenied):
        create(setup_review, candidate=uuid.uuid4())
    create(setup_review)
    with patch.object(reviews, 'MAX_REVIEWS', 1):
        with pytest.raises(work.WorkLimitReached):
            reviews.create_review(w, r, selected_paths=[f['path'] for f in FILES], slug='fresh',
                audience={'audience': 'studio', 'grants': []}, **ctx)
    files = [FILES[0], FILES[1] | {'content': '#' + ('s' * 140000) + '\n'}]
    r2 = work.append_revision(w, parent_revision=r, files=files, **ctx)
    with patch.object(reviews, 'MAX_DIFF_BYTES', 1):
        with pytest.raises(work.WorkError, match='diff exceeds'):
            reviews.create_review(w, r2, selected_paths=[f['path'] for f in files], slug='fresh',
                audience={'audience': 'private', 'grants': []}, **ctx)


def test_expired_review_can_be_recreated_and_git_incompatible_paths_rejected(setup_review):
    ctx, _, w, r = setup_review
    row = create(setup_review)
    with patch('apps.assistant.source_review.timezone.now', return_value=timezone.now() + timedelta(days=8)):
        recreated = create(setup_review)
    assert recreated.pk != row.pk and not SourceReview.objects.filter(pk=row.pk).exists()
    bad_files = [
        [FILES[0], FILES[1] | {'path': 'reports/fresh/bad name.py'}],
        [FILES[0], FILES[1] | {'path': 'reports/fresh/.hidden.py'}],
        [FILES[0], FILES[1] | {'path': 'reports/fresh/a/b/c/d/e/f/g/h/deep.py'}],
    ]
    for files in bad_files:
        w2, r2 = work.create_work(files=files, **ctx)
        with pytest.raises(work.WorkError):
            reviews.create_review(w2, r2, selected_paths=[f['path'] for f in files], slug='fresh',
                audience={'audience': 'private', 'grants': []}, **ctx)
