"""Binding shadowing never transfers AI consent between source identities."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections

from apps.assistant.models import AssistantSession, OrgSourcePolicy, SourceAccessRequest, SourceReadGrant
from apps.assistant.source_access import grants_for, resolve_grant, policy_fingerprint
from apps.datasources.models import DataSource
from apps.datasources.source_mutations import SourceBindingConflict, source_binding_mutation

pytestmark = pytest.mark.django_db


@pytest.fixture
def shared(org, studio_tree, viewer):
    ds = DataSource.objects.create(org=org, name="warehouse", type="postgres", config={"host": "db.invalid"})
    OrgSourcePolicy.objects.create(org=org, datasource=ds, enabled=True, all_members=True)
    return ds


def override(studio, name="warehouse"):
    return DataSource.objects.create(studio=studio, name=name, type="postgres", config={"host": "local.invalid"})


def pending(studio, shared, viewer):
    return SourceAccessRequest.objects.create(org=studio.org, studio=studio, datasource=shared, requester=viewer)


def approve(client, studio, req):
    return client.post(
        f"/s/{studio.org.slug}/{studio.slug}/settings/assistant-sources/access-requests/{req.pk}/decide",
        {"action": "approve"}, HTTP_X_TRELLUM_FORM="1",
    )


def test_unshadowed_grants_keep_legacy_policy_pin(shared, studio_tree, viewer, assistant_config, monkeypatch):
    from apps.assistant import source_access

    grant = SourceReadGrant.objects.create(studio=studio_tree, datasource=shared, enabled=True, all_members=True)
    digest = source_access._digest
    payloads = []

    def capture(value):
        if isinstance(value, dict) and 'grant' in value:
            payloads.append(value)
        return digest(value)

    monkeypatch.setattr(source_access, '_digest', capture)
    pin = policy_fingerprint(grant)
    legacy = dict(payloads[-1])
    legacy.pop('effective_binding', None)
    assert pin == digest(legacy)


def test_override_disables_shared_grant_and_removal_requires_enable(shared, studio_tree, viewer, assistant_config):
    grant = SourceReadGrant.objects.create(studio=studio_tree, datasource=shared, enabled=True, all_members=True)
    session = AssistantSession.objects.create(org=studio_tree.org, studio=studio_tree, user=viewer, scope="full", purpose="workspace")
    pin = policy_fingerprint(resolve_grant(studio_tree, viewer, grant.pk, session=session))
    local = override(studio_tree)
    grant.refresh_from_db()
    assert not grant.enabled and grant.revision == 2 and grant.all_members
    assert not SourceReadGrant.objects.filter(datasource=local).exists()
    assert not list(grants_for(studio_tree, viewer, session=session))
    with pytest.raises(PermissionDenied):
        resolve_grant(studio_tree, viewer, grant.pk, session=session)
    local.delete()
    grant.refresh_from_db()
    assert not grant.enabled
    grant.enabled = True
    grant.revision += 1
    grant.save()
    assert policy_fingerprint(resolve_grant(studio_tree, viewer, grant.pk, session=session)) != pin


@pytest.mark.parametrize("org_level", [False, True])
def test_no_grant_pending_override_approval_conflicts(shared, studio_tree, viewer, org_admin, login, org_level):
    req = pending(studio_tree, shared, viewer)
    override(studio_tree)
    client = login(org_admin)
    response = (client.post(
        f"/orgs/{studio_tree.org.slug}/settings/datasources/access-requests/{req.pk}/decide",
        {"action": "approve"}, HTTP_X_TRELLUM_FORM="1",
    ) if org_level else approve(client, studio_tree, req))
    assert response.status_code == 409, response.content
    req.refresh_from_db()
    assert req.status == SourceAccessRequest.PENDING
    assert not SourceReadGrant.objects.filter(datasource=shared).exists()


def test_approval_then_override_revokes(shared, studio_tree, viewer, org_admin, login):
    req = pending(studio_tree, shared, viewer)
    assert approve(login(org_admin), studio_tree, req).status_code == 200
    override(studio_tree)
    grant = SourceReadGrant.objects.get(datasource=shared)
    assert not grant.enabled and grant.revision == 2


def test_rename_to_shared_name_revokes_and_restore_does_not(shared, studio_tree):
    grant = SourceReadGrant.objects.create(studio=studio_tree, datasource=shared, enabled=True, all_members=True)
    local = override(studio_tree, "other")
    local.name = shared.name
    local.save()
    grant.refresh_from_db()
    assert not grant.enabled
    local.name = "other"
    local.save()
    grant.refresh_from_db()
    assert not grant.enabled


def test_manual_save_rechecks_after_form_validation(shared, studio_tree, viewer, org_admin, login, monkeypatch):
    from apps.assistant.source_grant_forms import SourceGrantForm
    original = SourceGrantForm.is_valid
    def interleave(form):
        valid = original(form)
        if valid:
            override(studio_tree)
        return valid
    monkeypatch.setattr(SourceGrantForm, "is_valid", interleave)
    response = login(org_admin).post(
        f"/s/{studio_tree.org.slug}/{studio_tree.slug}/settings/assistant-sources",
        {"datasource": shared.pk, "revision": 0, "enabled": "on", "audience": "everyone"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert response.status_code == 409, response.content
    assert not SourceReadGrant.objects.filter(datasource=shared).exists()


def test_model_and_bulk_paths_guard_bindings(shared, studio_tree):
    grant = SourceReadGrant.objects.create(studio=studio_tree, datasource=shared, enabled=True, all_members=True)
    DataSource.objects.bulk_create([DataSource(studio=studio_tree, name=shared.name, type="postgres")])
    grant.refresh_from_db()
    assert not grant.enabled
    grant.enabled = True
    with pytest.raises(SourceBindingConflict):
        grant.save()
    DataSource.objects.filter(studio=studio_tree).delete()
    grant.refresh_from_db()
    assert not grant.enabled
    DataSource.objects.update_or_create(studio=studio_tree, name=shared.name, defaults={"type": "postgres"})
    assert not SourceReadGrant.objects.get(pk=grant.pk).enabled


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["override", "approval"])
def test_absent_grant_lock_interleaving(shared, studio_tree, viewer, org_admin, login, first):
    """Two DB connections contend even though no local/grant row exists yet."""
    req = pending(studio_tree, shared, viewer)
    client = login(org_admin)
    entered, release = Event(), Event()
    def held_operation():
        close_old_connections()
        try:
            with source_binding_mutation(org_id=studio_tree.org_id, name=shared.name):
                entered.set()
                assert release.wait(10)
                if first == "override":
                    override(studio_tree)
                else:
                    assert approve(client, studio_tree, req).status_code == 200
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(held_operation)
        assert entered.wait(10)
        try:
            if first == "override":
                assert approve(client, studio_tree, req).status_code == 409
                req.refresh_from_db()
                assert req.status == SourceAccessRequest.PENDING
            else:
                with pytest.raises(SourceBindingConflict):
                    override(studio_tree)
        finally:
            release.set()
        future.result(timeout=15)
    if first == "override":
        assert approve(client, studio_tree, req).status_code == 409
        assert not SourceReadGrant.objects.filter(datasource=shared).exists()
    else:
        override(studio_tree)
        assert not SourceReadGrant.objects.get(datasource=shared).enabled


def test_conflict_ignoring_bulk_insert_is_rejected(shared, studio_tree):
    with pytest.raises(ValueError, match="update_or_create"):
        DataSource.objects.bulk_create([
            DataSource(studio=studio_tree, name=shared.name, type="postgres")
        ], ignore_conflicts=True)
    assert not DataSource.objects.filter(studio=studio_tree).exists()


def test_queryset_delete_rejects_renamed_snapshot(shared, studio_tree, monkeypatch):
    from apps.datasources.models import BindingQuerySet
    local = override(studio_tree)
    original = BindingQuerySet._mutation_locks
    def interleave(queryset, rows):
        local.name = "renamed"
        local.save()
        return original(queryset, rows)
    monkeypatch.setattr(BindingQuerySet, "_mutation_locks", interleave)
    with pytest.raises(SourceBindingConflict):
        DataSource.objects.filter(studio=studio_tree).delete()
    assert DataSource.objects.filter(pk=local.pk).exists()


def test_historical_shadow_is_unreadable_and_delete_requires_enable(shared, studio_tree, viewer, assistant_config):
    grant = SourceReadGrant.objects.create(studio=studio_tree, datasource=shared, enabled=True, all_members=True)
    local = override(studio_tree)
    # Simulate a pre-enforcement row without running a historical mutation pass.
    SourceReadGrant.objects.filter(pk=grant.pk).update(enabled=True)
    session = AssistantSession.objects.create(org=studio_tree.org, studio=studio_tree, user=viewer, scope="full", purpose="workspace")
    assert not list(grants_for(studio_tree, viewer, session=session))
    with pytest.raises(PermissionDenied):
        resolve_grant(studio_tree, viewer, grant.pk, session=session)
    local.delete()
    grant.refresh_from_db()
    assert not grant.enabled
    assert not list(grants_for(studio_tree, viewer, session=session))


@pytest.mark.parametrize('field', ['config', 'credentials'])
def test_partial_save_ignores_an_unpersisted_shadowing_name(shared, studio_tree, field):
    grant = SourceReadGrant.objects.create(studio=studio_tree, datasource=shared, enabled=True, all_members=True)
    local = override(studio_tree, 'other')
    local.name = shared.name
    local.config = {'host': 'changed.invalid'}
    local.credentials = {'user': 'local', 'password': 'local-secret'}
    local.save(update_fields=[field])
    local.refresh_from_db()
    grant.refresh_from_db()
    assert local.name == 'other'
    assert grant.enabled and grant.revision == 1
    assert not DataSource.objects.filter(studio=studio_tree, name=shared.name).exists()
