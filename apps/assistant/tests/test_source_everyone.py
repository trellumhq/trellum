"""Everyone is explicit consent within existing full-studio authority."""
import json

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied

from apps.assistant import source_access, source_tools
from apps.assistant.models import AssistantSession, OrgSourcePolicy, SourceReadGrant
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tools import AssistantToolbox
from apps.core import roles
from apps.datasources.models import DataSource
from apps.orgs.models import OrgMembership, PermissionGroupMembership
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db


@pytest.fixture
def everyone(source_context):
    studio, actor, session, grant = source_context
    grant.users.clear()
    grant.all_members = True
    grant.save()
    return source_context


def resolve(ctx):
    studio, actor, session, grant = ctx
    return source_access.resolve_grant(studio, actor, grant.pk, session=session)


@pytest.mark.parametrize('role', [roles.VIEWER, roles.DEVELOPER, roles.ADMIN])
def test_current_and_future_members_are_dynamic(everyone, member, make_user, grant_studio, role):
    studio, _, _, grant = everyone
    grant_studio(member, studio, role)
    future = make_user('future@example.invalid', org=studio.org)
    grant_studio(future, studio, role)
    for actor in (member, future):
        session = AssistantSession.objects.create(org=studio.org, studio=studio, user=actor, purpose='workspace')
        assert resolve((studio, actor, session, grant)).pk == grant.pk
        assert source_access.actor_has_source_grant(studio, actor, grant.datasource)
    assert not grant.users.exists() and not grant.groups.exists()


def test_existing_full_access_operator_needs_explicit_everyone(everyone, superuser):
    studio, _, _, grant = everyone
    session = AssistantSession.objects.create(org=studio.org, studio=studio, user=superuser)
    ctx = studio, superuser, session, grant
    assert resolve(ctx)
    SourceReadGrant.objects.filter(pk=grant.pk).update(all_members=False)
    with pytest.raises(PermissionDenied):
        resolve(ctx)


@pytest.mark.parametrize('actor_kind', ['anonymous', 'unrelated', 'org_only', 'selected'])
def test_everyone_does_not_widen_studio_authority(everyone, member, make_user, other_org, selected_viewer, actor_kind):
    studio, _, _, grant = everyone
    actor = {'anonymous': AnonymousUser(), 'unrelated': make_user('other@example.invalid', org=other_org),
             'org_only': member, 'selected': selected_viewer}[actor_kind]
    session = None if actor_kind == 'anonymous' else AssistantSession.objects.create(
        org=studio.org, studio=studio, user=actor)
    with pytest.raises(PermissionDenied):
        resolve((studio, actor, session, grant))
    assert not source_access.actor_has_source_grant(studio, actor, grant.datasource)


@pytest.mark.parametrize('change', ['user', 'org', 'org_membership', 'studio_membership', 'grant', 'audience', 'provider'])
def test_everyone_rechecks_revocations(everyone, member, grant_studio, assistant_config, change):
    studio, _, _, grant = everyone
    grant_studio(member, studio, roles.VIEWER)
    session = AssistantSession.objects.create(org=studio.org, studio=studio, user=member)
    ctx = studio, member, session, grant
    assert resolve(ctx)
    assert source_access.actor_has_source_grant(studio, member, grant.datasource)
    if change == 'user':
        type(member).objects.filter(pk=member.pk).update(is_active=False)
    elif change == 'org':
        type(studio.org).objects.filter(pk=studio.org_id).update(is_active=False)
    elif change == 'org_membership':
        OrgMembership.objects.filter(user=member).delete()
    elif change == 'studio_membership':
        StudioMembership.objects.filter(user=member).delete()
    elif change == 'grant':
        SourceReadGrant.objects.filter(pk=grant.pk).update(enabled=False)
    elif change == 'audience':
        SourceReadGrant.objects.filter(pk=grant.pk).update(all_members=False)
    else:
        type(assistant_config).objects.filter(pk=assistant_config.pk).update(enabled=False)
    with pytest.raises(PermissionDenied):
        resolve(ctx)
    assert not source_access.actor_has_source_grant(studio, member, grant.datasource)


@pytest.mark.parametrize('scope,purpose', [('report', 'workspace'), ('full', 'authoring')])
def test_everyone_requires_workspace_conversation(everyone, scope, purpose):
    studio, actor, session, grant = everyone
    AssistantSession.objects.filter(pk=session.pk).update(scope=scope, purpose=purpose)
    with pytest.raises(PermissionDenied):
        resolve(everyone)
    with pytest.raises(PermissionDenied):
        source_access.resolve_grant(studio, actor, grant.pk)


@pytest.mark.parametrize('all_members', [None, False])
@pytest.mark.parametrize('mode', ['direct', 'group'])
def test_selected_mode_keeps_direct_and_group_rules(source_context, member, grant_studio, make_group, attach_group, all_members, mode):
    studio, actor, session, grant = source_context
    grant.users.clear()
    grant.all_members = all_members
    grant.save()
    with pytest.raises(PermissionDenied):
        resolve(source_context)  # Administrator status alone never grants a read.
    if mode == 'direct':
        grant.users.add(actor)
    else:
        group = make_group('Readers')
        attach_group(actor, group)
        grant.groups.add(group)
    assert resolve(source_context)
    grant_studio(member, studio, roles.DEVELOPER)
    member_session = AssistantSession.objects.create(org=studio.org, studio=studio, user=member)
    with pytest.raises(PermissionDenied):
        resolve((studio, member, member_session, grant))
    grant.users.clear()
    PermissionGroupMembership.objects.filter(user=actor).delete()
    with pytest.raises(PermissionDenied):
        resolve(source_context)


@pytest.mark.parametrize('grant_everyone,policy_everyone', [(True, True), (True, False), (False, True), (False, False)])
def test_org_ceiling_and_studio_grant_intersect(everyone, grant_everyone, policy_everyone):
    studio, actor, session, grant = everyone
    shared = DataSource.objects.create(org=studio.org, name='shared', type='postgres')
    policy = OrgSourcePolicy.objects.create(org=studio.org, datasource=shared, enabled=True, all_members=policy_everyone)
    grant.datasource, grant.all_members = shared, grant_everyone
    grant.save()
    if not grant_everyone:
        grant.users.add(actor)
    if not policy_everyone:
        policy.users.add(actor)
    assert resolve(everyone)
    assert source_access.org_covered_source_ids(studio, actor, [shared.pk]) == {shared.pk}
    policy.users.clear()
    OrgSourcePolicy.objects.filter(pk=policy.pk).update(all_members=False)
    assert not source_access.org_covered_source_ids(studio, actor, [shared.pk])
    with pytest.raises(PermissionDenied):
        resolve(everyone)
    OrgSourcePolicy.objects.filter(pk=policy.pk).update(all_members=True)
    assert resolve(everyone)
    grant.users.clear()
    SourceReadGrant.objects.filter(pk=grant.pk).update(all_members=False)
    with pytest.raises(PermissionDenied):
        resolve(everyone)


def test_everyone_discovery_and_history_are_fresh(everyone):
    studio, actor, session, grant = everyone
    box = AssistantToolbox(studio, actor=actor, session=session)
    payload = json.loads(source_tools.execute(box, 'list_data_sources', {}))
    assert payload['sources'][0]['source_id'] == grant.pk
    restricted, _ = source_access.discoverable_restricted_sources(studio, actor, session=session)
    assert not restricted
    source_tools.check_history(session, actor=actor, studio=studio)
    SourceReadGrant.objects.filter(pk=grant.pk).update(all_members=False)
    restricted, _ = source_access.discoverable_restricted_sources(studio, actor, session=session)
    assert restricted[0]['name'] == grant.datasource.name
    with pytest.raises(PermissionDenied):
        source_tools.check_history(session, actor=actor, studio=studio)


@pytest.mark.parametrize('target', ['grant', 'org_policy'])
def test_fingerprint_legacy_compatibility_and_mode_changes(source_context, monkeypatch, target):
    studio, actor, session, grant = source_context
    obj = grant
    if target == 'org_policy':
        ds = DataSource.objects.create(org=studio.org, name='shared', type='postgres')
        obj = OrgSourcePolicy.objects.create(org=studio.org, datasource=ds, enabled=True)
        obj.users.add(actor)
        grant.datasource = ds
        grant.save()
    original_digest = source_access._digest
    payloads = []
    def capture(value):
        if isinstance(value, dict) and 'grant' in value:
            payloads.append(value)
        return original_digest(value)
    monkeypatch.setattr(source_access, '_digest', capture)
    pins = []
    for mode in (None, False, True, False):
        type(obj).objects.filter(pk=obj.pk).update(all_members=mode)
        pins.append(source_access.policy_fingerprint(resolve(source_context)))
    assert pins[0] == pins[1] == pins[3]
    assert pins[2] != pins[1] and pins[2] != pins[3]
    meta = lambda p: p if target == 'grant' else p['org_policy']
    assert all('all_members' not in meta(payloads[i]) for i in (0, 1, 3))
    assert meta(payloads[2])['all_members'] is True


def test_audience_fields_expand_without_defaults():
    for model in (SourceReadGrant, OrgSourcePolicy):
        field = model._meta.get_field('all_members')
        assert field.null and field.blank and not field.has_default()


@pytest.mark.parametrize('target', ['grant', 'org_policy'])
@pytest.mark.parametrize('before,after', [(False, True), (True, False)])
def test_history_rejects_audience_mode_changes_even_with_retained_direct_access(source_context, target, before, after):
    studio, actor, session, grant = source_context
    obj = grant
    if target == 'org_policy':
        ds = DataSource.objects.create(org=studio.org, name='shared_history', type='postgres')
        obj = OrgSourcePolicy.objects.create(org=studio.org, datasource=ds, enabled=True)
        obj.users.add(actor)
        grant.datasource = ds
        grant.save()
    type(obj).objects.filter(pk=obj.pk).update(all_members=before)
    box = AssistantToolbox(studio, actor=actor, session=session)
    source_tools.execute(box, 'list_data_sources', {})
    source_tools.check_history(session, actor=actor, studio=studio)
    type(obj).objects.filter(pk=obj.pk).update(all_members=after)
    assert resolve(source_context)  # Authority remains; the stored consent pin does not.
    with pytest.raises(PermissionDenied):
        source_tools.check_history(session, actor=actor, studio=studio)


def test_org_everyone_admits_future_members_and_revokes_policy(everyone, make_user, grant_studio):
    studio, _, _, grant = everyone
    ds = DataSource.objects.create(org=studio.org, name='shared_dynamic', type='postgres')
    policy = OrgSourcePolicy.objects.create(org=studio.org, datasource=ds, enabled=True, all_members=True)
    grant.datasource = ds
    grant.save()
    actor = make_user('new-org-reader@example.invalid', org=studio.org)
    grant_studio(actor, studio, roles.VIEWER)
    session = AssistantSession.objects.create(org=studio.org, studio=studio, user=actor)
    ctx = studio, actor, session, grant
    assert resolve(ctx)
    assert source_access.actor_has_source_grant(studio, actor, ds)
    OrgSourcePolicy.objects.filter(pk=policy.pk).update(enabled=False)
    with pytest.raises(PermissionDenied):
        resolve(ctx)
    assert not source_access.actor_has_source_grant(studio, actor, ds)
    assert not source_access.org_covered_source_ids(studio, actor, [ds.pk])
