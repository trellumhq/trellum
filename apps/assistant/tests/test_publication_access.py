# ruff: noqa: F401,F811
"""Publication reuses current group Viewer grants and live membership."""
import uuid
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext

from apps.assistant import publication_access as access, source_review as reviews, work
from apps.assistant import review_preparation, native_activation as activation, publisher
from apps.assistant.tests.test_source_review import setup_review, FILES
from apps.assistant.tests.test_native_activation import (
    ready, native, make_review, backend, ctx, fast_renderer, installed_package,
    trusted_install, action_authority, source_context, succeeded_query, prepare,
)
from apps.core.report_access import can_view_report, visible_reports
from apps.core.models import AuditLog
from apps.orgs.models import PermissionGroup, PermissionGroupGrant, OrgMembership
from apps.reports.models import Report, ReportPermissionGrant
from apps.reports.native_models import NativeReportArtifact
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def selection(setup_review, make_group, settings):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    ctx = setup_review[0]
    group = make_group('Readers')
    grant = PermissionGroupGrant.objects.create(group=group, studio=ctx['studio'], role='viewer', viewer_scope='selected')
    return setup_review, group, grant


def audience(grant):
    return {'audience': 'private', 'grants': [grant.pk]}


def create(selection):
    (ctx, _, source, revision), _, grant = selection
    return reviews.create_review(source, revision, selected_paths=[f['path'] for f in FILES],
        slug='fresh', audience=audience(grant), **ctx)


def url(ctx):
    studio = ctx['studio']
    return f'/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{ctx["session"].pk}/publication-access'


def test_admin_metadata_choices_fallback_and_exact_binding(selection, client):
    setup, group, grant = selection
    ctx = setup[0]
    client.force_login(ctx['actor'])
    response = client.get(url(ctx))
    assert response.status_code == 200
    data = response.json()
    assert data['can_assign_groups'] and data['selected_access_available']
    choices = client.get(data['groups_url'], {'selected': str(grant.pk), 'q': 'absent'})
    assert choices.status_code == 200
    expected = [{'value': str(grant.pk), 'label': group.name}]
    assert choices.json()['results'] == choices.json()['selected'] == expected
    assert choices.json()['pagination']['searchable'] is False
    assert choices['Cache-Control'] == 'private, no-store'
    assert client.post(data['groups_url'], {'selected': [str(grant.pk)]}, content_type='application/json').json()['selected'] == expected
    row = create(selection)
    result = reviews.read_review(row, **ctx)
    assert result['snapshot']['audience'] == audience(grant)
    assert reviews.confirm_disclosure(row, displayed_digest=row.digest, **ctx)['confirmed']
    empty = reviews.create_review(setup[2], setup[3], selected_paths=[f['path'] for f in FILES],
        slug='fresh', audience={'audience': 'private', 'grants': []}, **ctx)
    assert empty.digest != row.digest and not reviews.read_review(empty, **ctx)['confirmed']


def test_browser_grant_ids_preserve_full_database_identity(selection, client):
    setup, group, old_grant = selection
    ctx = setup[0]
    old_grant.delete()
    grant = PermissionGroupGrant.objects.create(pk=2**63 - 1, group=group,
        studio=ctx['studio'], role='viewer', viewer_scope='selected')
    client.force_login(ctx['actor'])
    api = url(ctx).rsplit('/publication-access', 1)[0]
    selected = {'audience': 'private', 'grants': [str(grant.pk)]}
    response = client.post(api + f'/work/{setup[2].pk}/review', {
        'revision': str(setup[3].pk), 'audience': selected,
        'operation_id': str(uuid.uuid4())}, content_type='application/json')
    assert response.status_code == 202, response.content
    operation = response.json()
    assert operation['audience_grants'] == selected['grants']
    assert client.get(operation['status_url']).json()['audience_grants'] == selected['grants']
    review = create((setup, group, grant))
    before = reviews.read_review(review, **ctx)
    summary = client.get(api + f'/reviews/{review.pk}')
    assert summary.status_code == 200, summary.content
    assert summary.json()['audience_grants'] == selected['grants']
    disclosure = client.get(api + f'/reviews/{review.pk}/disclosure')
    assert disclosure.status_code == 200, disclosure.content
    assert disclosure.json()['audience'] == selected
    assert disclosure.json()['dispatch_available'] is False
    assert disclosure.json()['publish_url'] is None
    assert 'administrator' in disclosure.json()['reason']
    after = reviews.read_review(review, **ctx)
    assert before['digest'] == after['digest']
    assert before['snapshot'] == after['snapshot']
    assert after['snapshot']['audience'] == audience(grant)


@pytest.mark.parametrize('value', [None, {}, {'audience': 'studio', 'grants': [1]},
    {'audience': 'private', 'grants': [True]}, {'audience': 'private', 'grants': ['01']},
    {'audience': 'private', 'grants': [1, '1']}, {'audience': 'private', 'grants': [0]},
    {'audience': 'private', 'grants': [2**63]}, {'audience': 'private', 'grants': list(range(1,130))},
    {'audience': 'private', 'grants': [], 'extra': True}])
def test_shape_rejects(value):
    with pytest.raises(work.WorkError):
        access.normalize(value)


def test_developer_no_enumeration_or_assignment_but_ordinary_choices(selection, client):
    setup, _, grant = selection
    ctx = setup[0]
    OrgMembership.objects.filter(user=ctx['actor'], org=ctx['studio'].org).update(role='member')
    StudioMembership.objects.create(user=ctx['actor'], studio=ctx['studio'], role='developer')
    client.force_login(ctx['actor'])
    response = client.get(url(ctx))
    assert response.status_code == 200 and response.json()['can_assign_groups'] is False
    assert response.json()['groups_url'] is None
    assert client.get(url(ctx) + '/groups').status_code == 403
    with pytest.raises(PermissionDenied):
        create(selection)
    review_url = url(ctx).rsplit('/publication-access', 1)[0] + f'/work/{setup[2].pk}/review'
    assert client.post(review_url, {'revision': str(setup[3].pk), 'audience': audience(grant),
        'operation_id': str(uuid.uuid4())}, content_type='application/json').status_code == 403
    for value in ('private', 'studio'):
        op = review_preparation.admit(setup[2], setup[3], audience=value, identity=uuid.uuid4(), **ctx)
        assert op.request['audience'] == {'audience': value, 'grants': []}
    StudioMembership.objects.filter(user=ctx['actor']).update(role='viewer')
    assert client.get(url(ctx)).status_code == 403


@pytest.mark.parametrize('change', ['delete', 'group', 'studio', 'role', 'scope', 'inherited'])
def test_grant_freshness(selection, make_group, other_studio, change):
    setup, group, grant = selection
    row = create(selection)
    if change == 'delete': grant.delete()
    elif change == 'group': PermissionGroupGrant.objects.filter(pk=grant.pk).update(group=make_group('Other readers'))
    elif change == 'studio': PermissionGroupGrant.objects.filter(pk=grant.pk).update(studio=other_studio)
    elif change == 'role': PermissionGroupGrant.objects.filter(pk=grant.pk).update(role='developer', viewer_scope='all')
    elif change == 'scope': PermissionGroupGrant.objects.filter(pk=grant.pk).update(viewer_scope='all')
    else: PermissionGroup.objects.filter(pk=group.pk).update(default_studio_role='developer')
    result = reviews.read_review(row, **setup[0])
    assert result['status'] == 'stale' and 'audience_grants_changed' in result['reasons']
    assert not result['confirmed']


def test_foreign_missing_and_readiness(selection, other_studio, studio2, make_group, settings):
    setup, _, grant = selection
    foreign = PermissionGroupGrant.objects.create(group=make_group('Foreign'), studio=other_studio, role='viewer')
    foreign_org = PermissionGroupGrant.objects.create(group=make_group('Other organization', org_=other_studio.org), studio=other_studio, role='viewer')
    sibling = PermissionGroupGrant.objects.create(group=make_group('Sibling'), studio=studio2, role='viewer')
    for pk in (foreign.pk, foreign_org.pk, sibling.pk, grant.pk + 10000):
        with pytest.raises(work.WorkError):
            access.bindings({'audience': 'private', 'grants': [pk]}, setup[0])
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = False
    with pytest.raises(work.WorkError):
        create(selection)


def test_grant_move_during_lock_acquisition_is_refused(selection, make_group):
    setup, group, grant = selection
    context = setup[0]
    expected = access.bindings(audience(grant), context)
    transient_group = make_group('Transient readers')
    PermissionGroupGrant.objects.filter(pk=grant.pk).update(group=transient_group)
    lock_groups = PermissionGroup.objects.select_for_update

    def restore_reviewed_group(*args, **kwargs):
        # The grant returns to its reviewed group after the initial group-ID
        # read. That group is not included in the pending group lock query.
        PermissionGroupGrant.objects.filter(pk=grant.pk).update(group=group)
        return lock_groups(*args, **kwargs)

    with patch.object(PermissionGroup.objects, 'select_for_update', side_effect=restore_reviewed_group):
        with transaction.atomic(), pytest.raises(work.WorkError, match='groups changed'):
            access.validate(audience(grant), expected, context, lock=True)


@pytest.mark.parametrize('scope', ['selected', 'all'])
def test_membership_dynamic_with_atomic_assignment(selection, member, attach_group, scope):
    setup, group, grant = selection
    ctx = setup[0]
    PermissionGroupGrant.objects.filter(pk=grant.pk).update(viewer_scope=scope)
    expected = access.bindings(audience(grant), ctx)
    with transaction.atomic():
        selected = access.validate(audience(grant), expected, ctx, lock=True)
        report = Report.objects.create(studio=ctx['studio'], slug='assigned', name='Assigned', audience='private', present_in_scan=True)
        access.assign(report, selected)
    assert not can_view_report(member, report)
    membership = attach_group(member, group)
    assert can_view_report(member, report)
    assert visible_reports(member, Report.objects.filter(pk=report.pk)).exists()
    membership.delete()
    assert not can_view_report(member, report)


@pytest.mark.heavy
def test_choice_bounds_at_realistic_and_large_counts(selection, client):
    setup, _, grant = selection
    ctx = setup[0]
    client.force_login(ctx['actor'])
    for target in (100, 501):
        count = PermissionGroupGrant.objects.filter(studio=ctx['studio']).count()
        groups = PermissionGroup.objects.bulk_create([PermissionGroup(org=ctx['studio'].org, name=f'Bound {target} {i:04}') for i in range(target-count)])
        PermissionGroupGrant.objects.bulk_create([PermissionGroupGrant(group=g, studio=ctx['studio'], role='viewer') for g in groups])
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url(ctx) + '/groups', {'selected': [str(grant.pk), 'invalid', '9' * 200]})
        assert response.status_code == 200
        data = response.json()
        assert len(data['results']) == (100 if target == 100 else 25)
        assert data['pagination']['searchable'] is (target > 500)
        assert data['selected'] == [{'value': str(grant.pk), 'label': 'Readers'}]
        assert len(queries) < 40 and len(response.content) < 70000


@pytest.fixture
def grouped(native, make_group, settings, monkeypatch):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    group = make_group('Published readers')
    grant = PermissionGroupGrant.objects.create(group=group, studio=native[0]['studio'], role='viewer', viewer_scope='selected')
    original = reviews.create_review
    def create_group_review(*args, **kwargs):
        return original(*args, **(kwargs | {'audience': audience(grant)}))
    from types import SimpleNamespace
    # Supply selected groups as the real review input before the existing
    # publisher fixture admits its one permanent destination receipt.
    with patch.object(reviews, 'create_review', side_effect=create_group_review):
        prepared = ready.__wrapped__(native, monkeypatch, SimpleNamespace(param=False))
    return prepared, group, grant


def test_activation_assigns_and_audit_failure_rolls_back(grouped, member, attach_group):
    ready, group, grant = grouped
    attempt = prepare(ready)
    publisher.run_once(attempt.pk, **ready[0])
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(attempt.pk, browser={'session': 'synthetic'}, **ready[0])
        with patch.object(ReportPermissionGrant.objects, 'bulk_create', side_effect=IntegrityError('synthetic')), pytest.raises(IntegrityError):
            activation.finalize(op.pk)
        assert not Report.objects.filter(studio=ready[0]['studio'], slug='fresh').exists()
        with patch.object(activation, 'audit_system', return_value=None), pytest.raises(work.WorkError):
            activation.finalize(op.pk)
        assert not ReportPermissionGrant.objects.exists() and not NativeReportArtifact.objects.exists()
        assert not Report.objects.filter(studio=ready[0]['studio'], slug='fresh').exists()
        activation.finalize(op.pk)
    report = NativeReportArtifact.objects.get().report
    assert ReportPermissionGrant.objects.get(report=report).grant_id == grant.pk
    assert AuditLog.objects.filter(metadata__operation_id=str(op.pk), metadata__event='report_availability_activated').exists()
    membership = attach_group(member, group)
    assert can_view_report(member, report)
    membership.delete()
    assert not can_view_report(member, report)


def test_deleted_grant_refuses_publisher_fresh_permit(grouped):
    ready, _, grant = grouped
    attempt = prepare(ready)
    from apps.assistant import publisher_process
    original = ready[6]
    def revoke_after_observation(value, *, alive):
        result = original(value, alive=alive)
        if value['mode'] == 'observe':
            grant.delete()
        return result
    with patch.object(publisher_process, 'run', side_effect=revoke_after_observation):
        publisher.run_once(attempt.pk, **ready[0])
    attempt.refresh_from_db()
    assert attempt.permitted_at is None
    assert not NativeReportArtifact.objects.exists()
    assert all(call['mode'] != 'publish' for call in ready[4])


def test_choice_invalid_parameters_and_cookie_only(selection, client, superuser):
    from django.test import RequestFactory
    from apps.assistant import publication_access_views as views
    setup = selection[0]
    context = setup[0]
    client.force_login(context['actor'])
    for params in ({'page': '2'}, {'selected': ['1'] * 129}, {'q': 'x' * 201}, {'other': 'x'}):
        assert client.get(url(context) + '/groups', params).status_code == 409
    assert client.post(url(context) + '/groups', {'selected': [1]}, content_type='application/json').status_code == 409
    factory = RequestFactory()
    request = factory.get(url(context))
    request.user, request.studio, request.org = context['actor'], context['studio'], context['studio'].org
    request.api_key = object()
    for view in (views.metadata, views.groups):
        assert view.__wrapped__.__wrapped__.__wrapped__(request).status_code == 403
    from apps.core.impersonation import SESSION_OPERATOR_ID, SESSION_EXPIRES_AT
    from django.utils import timezone
    from datetime import timedelta
    session = client.session
    session[SESSION_OPERATOR_ID] = superuser.pk
    session[SESSION_EXPIRES_AT] = (timezone.now() + timedelta(minutes=10)).isoformat()
    session.save()
    assert client.get(url(context)).status_code == 403
    assert client.get(url(context) + '/groups').status_code == 403


def test_preparation_canonical_audience_and_fresh_materialization(selection):
    setup, _, grant = selection
    context, _, source, revision = setup
    op = review_preparation.admit(source, revision,
        audience={'audience': 'private', 'grants': [str(grant.pk)]}, identity=uuid.uuid4(), **context)
    assert op.request['audience'] == audience(grant)
    assert op.request['audience_grant_bindings'] == access.bindings(audience(grant), context)
    assert review_preparation.read(op, **context)['audience_grants'] == [grant.pk]
    grant.delete()
    assert review_preparation.read(op, **context)['state'] == 'stale'
    with pytest.raises(work.WorkError):
        review_preparation.complete(op, **context)
    assert not reviews.SourceReview.objects.exists()


@pytest.mark.heavy
def test_activation_nowait_group_contention_has_no_partial_report(grouped):
    import psycopg
    ready, group, grant = grouped
    attempt = prepare(ready)
    publisher.run_once(attempt.pk, **ready[0])
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(attempt.pk, browser={'session': 'synthetic'}, **ready[0])
        with psycopg.connect(**connection.get_connection_params()) as blocker:
            blocker.execute('SELECT id FROM orgs_permissiongroup WHERE id=%s FOR UPDATE', [group.pk])
            with transaction.atomic():
                assert reviews.read_review(ready[2], **ready[0])['status'] == 'stale'
                assert PermissionGroup.objects.filter(pk=group.pk).exists()
            with pytest.raises(reviews.ReviewBusy):
                activation.finalize(op.pk)
            assert not ReportPermissionGrant.objects.exists()
            assert not NativeReportArtifact.objects.exists()
        activation.finalize(op.pk)
    assert ReportPermissionGrant.objects.get().grant_id == grant.pk


@pytest.mark.parametrize('change', ['deleted_grant', 'administrator_revoked'])
def test_saved_output_cannot_activate_changed_audience_authority(grouped, change):
    ready, _, grant = grouped
    attempt = prepare(ready)
    publisher.run_once(attempt.pk, **ready[0])
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(attempt.pk, browser={'session': 'synthetic'}, **ready[0])
        if change == 'deleted_grant':
            grant.delete()
        else:
            ctx = ready[0]
            OrgMembership.objects.filter(user=ctx['actor'], org=ctx['studio'].org).update(role='member')
            StudioMembership.objects.create(user=ctx['actor'], studio=ctx['studio'], role='developer')
        with pytest.raises((PermissionDenied, work.WorkError)):
            activation.finalize(op.pk)
    assert not ReportPermissionGrant.objects.exists() and not NativeReportArtifact.objects.exists()


def test_choices_exclude_inherited_managers_and_nonviewer_grants(selection, make_group, client):
    setup, group, grant = selection
    context = setup[0]
    for name, options, role in (
        ('Org managers', {'org_role': 'admin'}, 'viewer'),
        ('Default managers', {'default_studio_role': 'admin'}, 'viewer'),
        ('Default developers', {'default_studio_role': 'developer'}, 'viewer'),
        ('Studio developers', {}, 'developer'),
    ):
        other = make_group(name, **options)
        rejected = PermissionGroupGrant.objects.create(group=other, studio=context['studio'], role=role)
        with pytest.raises(work.WorkError):
            access.bindings(audience(rejected), context)
    client.force_login(context['actor'])
    assert client.get(url(context) + '/groups').json()['results'] == [{'value': str(grant.pk), 'label': group.name}]


@pytest.mark.heavy
def test_bindings_and_finalize_lock_actor_membership_and_org_config(grouped, other_studio, make_group):
    import psycopg
    from apps.orgs.models import OrgAssistantConfig
    ready, _, grant = grouped
    ctx = ready[0]
    foreign_group = make_group('Foreign locked', org_=other_studio.org)
    foreign_grant = PermissionGroupGrant.objects.create(group=foreign_group, studio=other_studio, role='viewer', viewer_scope='selected')
    with psycopg.connect(**connection.get_connection_params()) as blocker:
        blocker.execute('SELECT id FROM orgs_permissiongroup WHERE id=%s FOR UPDATE', [foreign_group.pk])
        # Foreign-studio group lock must not block or be acquired by bindings().
        with transaction.atomic(), pytest.raises(work.WorkError):
            access.bindings({'audience': 'private', 'grants': [foreign_grant.pk]}, ctx, lock=True)

    # OrgAssistantConfig lock contends with bindings(..., lock=True) and activation.finalize().
    cfg = OrgAssistantConfig.objects.get(org=ctx['studio'].org)
    with psycopg.connect(**connection.get_connection_params()) as blocker:
        blocker.execute('SELECT id FROM orgs_orgassistantconfig WHERE id=%s FOR UPDATE', [cfg.pk])
        with transaction.atomic(), pytest.raises(reviews.ReviewBusy):
            access.bindings(audience(grant), ctx, lock=True)

    attempt = prepare(ready)
    publisher.run_once(attempt.pk, **ctx)
    with patch('apps.assistant.publication_operations.browser_current'):
        op = activation.admit(attempt.pk, browser={'session': 'synthetic'}, **ctx)
        with psycopg.connect(**connection.get_connection_params()) as blocker:
            blocker.execute('SELECT id FROM orgs_orgassistantconfig WHERE id=%s FOR UPDATE', [cfg.pk])
            with pytest.raises(reviews.ReviewBusy):
                activation.finalize(op.pk)
            assert not NativeReportArtifact.objects.exists()
        activation.finalize(op.pk)
    assert NativeReportArtifact.objects.count() == 1
