"""Security, governance, discoverability, access-request, and UI integration tests for Data Sources."""
from __future__ import annotations

import json
import uuid

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from apps.assistant import llm, source_queries, source_tools
from apps.assistant.models import AssistantSession, OrgSourcePolicy, SourceAccessRequest, SourceReadGrant
from apps.assistant.source_access import (
    actor_has_source_grant,
    discoverable_restricted_sources,
    effective_relations,
    grants_for,
    policy_fingerprint,
    resolve_grant,
)
from apps.assistant.source_grant_forms import OrgSourcePolicyForm, SourceGrantForm
from apps.assistant.tools import AssistantToolbox
from apps.assistant.tests.test_message_sse import FakeResponse, ToolUseBlock, fake_llm, frames  # noqa: F401
from apps.core import roles
from apps.core.models import AuditLog
from apps.datasources.models import DataSource
from apps.orgs import personal_data
from apps.orgs.models import OrgAssistantConfig, OrgMembership, PermissionGroup

pytestmark = pytest.mark.django_db


def _workspace_box(studio, actor, session, role="developer"):
    return AssistantToolbox(studio, actor=actor, session=session, role=role)


def _client_for(user, password="pw-Str0ng-pw") -> Client:
    c = Client()
    assert c.login(username=user.email, password=password)
    return c


def test_org_ceiling_fail_closed_narrowing_and_widening_rejection(
    org, studio, make_user, grant_studio, make_group, attach_group, assistant_config, client,
):
    studio_admin = make_user("sadmin@demo.example", org=org)
    grant_studio(studio_admin, studio, roles.ADMIN)
    dev = make_user("dev@demo.example", org=org)
    grant_studio(dev, studio, roles.DEVELOPER)
    outsider_in_org = make_user("other-member@demo.example", org=org)
    grant_studio(outsider_in_org, studio, roles.DEVELOPER)

    finance_group = make_group("Finance")
    other_group = make_group("Engineering")
    attach_group(dev, finance_group)

    payment_api = DataSource.objects.create(
        org=org,
        name="payment_api",
        type="http_api",
        description="Settlement and refund events",
        config={"base_url": "https://payments.internal.example/v1", "auth_mode": "bearer"},
        credentials={"access_token": "tok_live_secret_xyz"},
    )

    # 1. Without OrgSourcePolicy: Studio Admin cannot save an enabled grant and runtime fails closed.
    form_no_policy = SourceGrantForm(
        data={
            "datasource": str(payment_api.pk),
            "revision": "0",
            "enabled": "on",
        },
        studio=studio,
        base_url=f"/s/{org.slug}/{studio.slug}/settings/assistant-sources",
    )
    assert not form_no_policy.is_valid()

    bypass_grant = SourceReadGrant.objects.create(studio=studio, datasource=payment_api, enabled=True)
    bypass_grant.groups.add(finance_group)
    session = AssistantSession.objects.create(
        org=org, studio=studio, user=dev, scope=AssistantSession.SCOPE_FULL, purpose="workspace",
    )
    assert not list(grants_for(studio, dev, session=session))
    with pytest.raises(PermissionDenied):
        resolve_grant(studio, dev, bypass_grant.pk, session=session)
    with pytest.raises(PermissionDenied):
        effective_relations(bypass_grant)

    # 2. Org Admin approves ceiling for Finance group.
    policy = OrgSourcePolicy.objects.create(org=org, datasource=payment_api, enabled=True)
    policy.groups.add(finance_group)

    # Studio Admin cannot add users or groups outside the org policy.
    bad_user_form = SourceGrantForm(
        data={
            "datasource": str(payment_api.pk),
            "revision": str(bypass_grant.revision),
            "users": [str(outsider_in_org.pk)],
            "enabled": "on",
        },
        studio=studio,
        grant=bypass_grant,
        base_url=f"/s/{org.slug}/{studio.slug}/settings/assistant-sources",
    )
    assert not bad_user_form.is_valid()

    bad_group_form = SourceGrantForm(
        data={
            "datasource": str(payment_api.pk),
            "revision": str(bypass_grant.revision),
            "groups": [str(other_group.pk)],
            "enabled": "on",
        },
        studio=studio,
        grant=bypass_grant,
        base_url=f"/s/{org.slug}/{studio.slug}/settings/assistant-sources",
    )
    assert not bad_group_form.is_valid()

    # 3. Studio Admin CAN authorize Finance group under the org ceiling (source-level access).
    allowed_form = SourceGrantForm(
        data={
            "datasource": str(payment_api.pk),
            "revision": str(bypass_grant.revision),
            "groups": [str(finance_group.pk)],
            "enabled": "on",
        },
        studio=studio,
        grant=bypass_grant,
        base_url=f"/s/{org.slug}/{studio.slug}/settings/assistant-sources",
    )
    assert allowed_form.is_valid(), allowed_form.errors
    assert effective_relations(bypass_grant) == ["/"]

    listed = json.loads(source_tools.execute(_workspace_box(studio, dev, session), "list_data_sources", {}))
    assert len(listed["sources"]) == 1
    assert listed["sources"][0]["name"] == "payment_api"
    assert "allowed_paths" not in listed["sources"][0]

    # 4. Runtime revocation via OrgSourcePolicy: admission/result fails closed when org ceiling disables or removes principal.
    job, created = source_queries.admit(
        studio=studio,
        actor=dev,
        session=session,
        grant_id=bypass_grant.pk,
        kind="api",
        sql=json.dumps({"method": "GET", "path": "/v1/payments/refunds", "query": {}}),
        idempotency_key="org-ceil-rev-1",
    )
    assert created
    fp_before = policy_fingerprint(resolve_grant(studio, dev, bypass_grant.pk, session=session))

    policy.enabled = False
    policy.revision += 1
    policy.save()

    assert not list(grants_for(studio, dev, session=session))
    with pytest.raises(PermissionDenied):
        effective_relations(bypass_grant)
    with pytest.raises(PermissionDenied):
        source_queries.public_result(job, actor=dev, studio=studio, session=session)

    # Restore enabled policy -> still rejected against job's original fingerprint if revision changed.
    policy.enabled = True
    policy.revision += 1
    policy.save()
    fp_after = policy_fingerprint(resolve_grant(studio, dev, bypass_grant.pk, session=session))
    assert fp_after != fp_before
    with pytest.raises(PermissionDenied):
        source_queries.public_result(job, actor=dev, studio=studio, session=session)


def test_org_policy_principals_validation_and_limits(org, make_user, other_org, make_group, monkeypatch):
    from apps.assistant import source_models

    ds = DataSource.objects.create(
        org=org, name="pg_shared", type="postgres",
        config={"host": "db.internal"}, credentials={"user": "ro", "password": "pw"},
    )
    policy = OrgSourcePolicy.objects.create(org=org, datasource=ds, enabled=True, relations=["public.orders"])
    outsider = make_user("out@other.example", org=other_org)
    other_group = make_group("OtherGroup", org_=other_org)

    from django.db import transaction
    with pytest.raises(ValidationError), transaction.atomic():
        policy.users.add(outsider)
    with pytest.raises(ValidationError), transaction.atomic():
        policy.groups.add(other_group)

    monkeypatch.setattr(source_models, "MAX_PRINCIPALS", 1)
    u1 = make_user("u1@demo.example", org=org)
    u2 = make_user("u2@demo.example", org=org)
    policy.users.add(u1)
    with pytest.raises(ValidationError), transaction.atomic():
        policy.users.add(u2)


def test_safe_discoverability_zero_leak_and_hidden_toggle(
    org, studio, make_user, grant_studio, assistant_config,
):
    dev = make_user("analyst@demo.example", org=org)
    grant_studio(dev, studio, roles.DEVELOPER)
    session = AssistantSession.objects.create(
        org=org, studio=studio, user=dev, scope=AssistantSession.SCOPE_FULL, purpose="workspace",
    )

    # 1. Authorized studio source
    pub_ds = DataSource.objects.create(
        studio=studio, name="public_metrics", type="postgres",
        config={"host": "pub.internal"}, credentials={"user": "pub_u", "password": "pub_pw"},
    )
    g = SourceReadGrant.objects.create(studio=studio, datasource=pub_ds, enabled=True, relations=["public.kpis"])
    g.users.add(dev)

    # 2. Discoverable unauthorized org HTTP API source with secrets & sensitive URL
    DataSource.objects.create(
        org=org,
        name="payment_api",
        type="http_api",
        description="Payment settlement transactions and refund endpoints",
        config={"base_url": "https://payments.internal.example/v1", "auth_mode": "bearer"},
        credentials={"access_token": "tok_live_secret_987"},
    )
    # 3. Discoverable unauthorized studio PG source
    DataSource.objects.create(
        studio=studio,
        name="hr_salaries",
        type="postgres",
        description="Employee compensation ledger",
        config={"host": "db-secret.internal"},
        credentials={"user": "hr_ro", "password": "pw-hr-secret"},
    )
    # 4. Hidden org source (ai_discoverable=False)
    DataSource.objects.create(
        org=org,
        name="confidential_mna",
        type="http_api",
        description="Top secret M&A deal room",
        ai_discoverable=False,
        config={"base_url": "https://mna.internal.example/api", "auth_mode": "none"},
    )

    box = _workspace_box(studio, dev, session)
    raw = source_tools.execute(box, "list_data_sources", {})
    payload = json.loads(raw)

    assert [s["name"] for s in payload["sources"]] == ["public_metrics"]
    restricted = {s["name"]: s for s in payload["restricted_sources"]}
    assert set(restricted) == {"payment_api", "hr_salaries"}
    assert "confidential_mna" not in restricted

    allowed_keys = {"name", "type", "scope", "description", "access_status", "approver_role", "request_status", "pending_request_id"}
    for name, item in restricted.items():
        assert set(item) == allowed_keys, (name, set(item))
    assert restricted["payment_api"]["approver_role"] == "organization_admin"
    assert restricted["payment_api"]["access_status"] == "org_approval_required"
    assert restricted["hr_salaries"]["approver_role"] == "studio_admin"
    assert restricted["hr_salaries"]["access_status"] == "access_required"

    # Zero leakage of restricted connection details, secrets, or hidden source metadata!
    for forbidden in (
        "payments.internal.example",
        "tok_live_secret_987",
        "db-secret.internal",
        "hr_ro",
        "pw-hr-secret",
        "mna.internal.example",
        "confidential_mna",
        "M&A",
    ):
        assert forbidden not in raw

    # Hidden vs unknown errors in suggest_source_access_request are byte-identical!
    err_hidden = source_tools.execute(box, "suggest_source_access_request", {"datasource_name": "confidential_mna"})
    err_unknown = source_tools.execute(box, "suggest_source_access_request", {"datasource_name": "no_such_source"})
    assert err_hidden == err_unknown
    assert err_hidden.startswith("Error:")
    assert box.source_access_card is None

    # Offering a card creates zero DB rows!
    offered = json.loads(source_tools.execute(
        box,
        "suggest_source_access_request",
        {"datasource_name": "payment_api", "reason": "Need settlement totals"},
    ))
    assert offered == {"offered": True, "datasource_name": "payment_api", "approver_role": "organization_admin", "request_status": "none"}
    assert SourceAccessRequest.objects.count() == 0
    assert box.source_access_card is not None
    assert box.source_access_card["datasource_name"] == "payment_api"
    assert box.source_access_card["suggested_reason"] == "Need settlement totals"
    assert box.source_access_card["configure_url"] == ""
    assert "payments.internal.example" not in json.dumps(box.source_access_card)


@pytest.mark.django_db(transaction=True)
def test_sse_emits_source_access_card_and_hydrates_on_reload(
    org, studio, org_admin, make_user, grant_studio, assistant_config, fake_llm, login,
):
    dev = make_user("chatdev@demo.example", org=org)
    grant_studio(dev, studio, roles.DEVELOPER)
    DataSource.objects.create(
        org=org, name="payment_api", type="http_api", description="Payments API",
        config={"base_url": "https://payments.internal.example/v1", "auth_mode": "none"},
    )
    session = AssistantSession.objects.create(
        org=org, studio=studio, user=dev, scope=AssistantSession.SCOPE_FULL, purpose="workspace",
    )
    client = login(dev)
    url = f"/s/{org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message?purpose=workspace"

    calls = fake_llm(
        FakeResponse([ToolUseBlock("card1", "suggest_source_access_request", {
            "datasource_name": "payment_api", "reason": "Inspect refund rates",
        })], "tool_use"),
        FakeResponse([ToolUseBlock("finish", "submit_answer", {
            "mode": "limitation", "text": "Ask your organization administrator for payment source access.",
        })], "tool_use"),
    )
    resp = client.post(url, data=json.dumps({"message": "Check refunds in payment_api"}), content_type="application/json")
    events = frames(resp)
    card_events = [data for name, data in events if name == "source_access_card"]
    assert len(card_events) == 1
    assert card_events[0]["datasource_name"] == "payment_api"
    assert card_events[0]["approver_role"] == "organization_admin"
    assert len(calls) == 2  # General requests retain the model's normal review turn.
    assert SourceAccessRequest.objects.count() == 0

    # Reload session detail after submitting access request -> live status hydrated.
    req = client.post(
        f"/s/{org.slug}/{studio.slug}/api/assistant/source-access-requests",
        data=json.dumps({"datasource_name": "payment_api", "reason": "Refunds review", "session_id": session.pk}),
        content_type="application/json",
    ).json()
    reloaded = client.get(f"/s/{org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}?purpose=workspace").json()
    tool_entries = [e for e in reloaded["transcript"] if e.get("role") == "tool" and e.get("source_access_card")]
    assert len(tool_entries) == 1
    card = tool_entries[0]["source_access_card"]
    assert card["request_status"] == "pending"
    assert card["pending_request_id"] == req["id"]
    assert card["cancel_url"]
    assert card["configure_url"] == ""


@pytest.mark.django_db(transaction=True)
def test_simple_lookup_stops_after_real_restricted_source_offer(
    org, studio, make_user, grant_studio, assistant_config, fake_llm, login,
):
    viewer = make_user("lookup-viewer@demo.example", org=org)
    grant_studio(viewer, studio, roles.VIEWER)
    DataSource.objects.create(
        studio=studio, name="store_warehouse", type="vertica",
        config={"host": "warehouse.invalid", "database": "shop", "user": "reader", "password": "unseen"},
    )
    session = AssistantSession.objects.create(
        org=org, studio=studio, user=viewer, scope=AssistantSession.SCOPE_FULL, purpose="workspace",
    )
    fake_llm(
        FakeResponse([ToolUseBlock("missing", "describe_source", {"source_id": 987654})], "tool_use"),
        FakeResponse([ToolUseBlock("card", "suggest_source_access_request", {
            "datasource_name": "store_warehouse",
        })], "tool_use"),
    )
    url = f"/s/{org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message?purpose=workspace"
    events = frames(login(viewer).post(url, data=json.dumps({
        "message": "What is today's gross revenue from store_warehouse?",
    }), content_type="application/json"))
    assert [payload["datasource_name"] for kind, payload in events if kind == "source_access_card"] == ["store_warehouse"]
    failed = next(payload for kind, payload in events if kind == "tool_result" and payload["id"] == "missing")
    assert failed["is_error"] and failed["provenance"] is None
    assert sum(kind == "usage" for kind, _ in events) == 2
    assert "Use the card to request access from a studio administrator." in "".join(
        payload["text"] for kind, payload in events if kind == "text_delta"
    )
    assert SourceAccessRequest.objects.count() == 0
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert (review["mode"], review["status"], review["evidence"]) == ("limitation", "accepted", [])


@pytest.mark.parametrize("prompt, offered, status, expected", [
    ("What is today's gross revenue from store_warehouse?", True, "none", "request access"),
    ("What is today's gross revenue from store_warehouse?", True, "pending", "pending request"),
    ("What is today's gross revenue from different_source?", True, "none", None),
    ("What is today's gross revenue from store_warehouse?", False, "none", None),
    ("What is today's gross revenue from store_warehouse or other_source?", True, "none", None),
    ("What permissions are needed from store_warehouse?", True, "none", None),
    ("What is today's gross revenue if available from store_warehouse?", True, "none", None),
    ("What is today's gross revenue from store_warehouse? Then request access.", True, "none", None),
])
def test_restricted_lookup_only_completes_for_exact_simple_offer(prompt, offered, status, expected):
    info = {"datasource_name": "store_warehouse", "approver_role": "studio_admin", "request_status": status}
    entry = {
        "role": "tool", "name": "suggest_source_access_request", "input": {"datasource_name": "store_warehouse"},
        "source_access_card": {**info, "request_url": "/requests", "pending_request_id": 1 if status == "pending" else None},
    }
    state = {"_answer_review": {"start": 0}, "transcript": [{"role": "user", "content": prompt}, entry]}
    reply = source_tools.restricted_lookup_reply(state, entry, json.dumps({**info, "offered": offered}))
    if expected is None:
        assert reply is None
    else:
        assert expected in reply


@pytest.mark.parametrize("previous, completes", [
    ({"name": "list_data_sources"}, True),
    ({"name": "describe_source", "is_error": True, "provenance": None}, True),
    ({"name": "query_source", "is_error": True, "provenance": None}, True),
    ({"name": "query_source", "is_error": True, "provenance": {"rows": [[1]]}}, False),
    ({"name": "describe_source", "is_error": False}, False),
    ({"name": "suggest_source_access_request", "source_access_card": {"datasource_name": "other"}}, False),
])
def test_restricted_lookup_preserves_existing_reads_and_other_cards(previous, completes):
    info = {"datasource_name": "store_warehouse", "approver_role": "studio_admin", "request_status": "none"}
    entry = {
        "role": "tool", "name": "suggest_source_access_request", "input": {"datasource_name": "store_warehouse"},
        "source_access_card": {**info, "request_url": "/requests"},
    }
    state = {"_answer_review": {"start": 0}, "transcript": [
        {"role": "user", "content": "What is today's gross revenue from store_warehouse?"},
        {"role": "tool", **previous},
        entry,
    ]}
    reply = source_tools.restricted_lookup_reply(state, entry, json.dumps({**info, "offered": True}))
    assert bool(reply) is completes


@pytest.mark.parametrize("source_type", ["http_api", "vertica"])
def test_admin_source_cards_follow_current_role_and_org_ceiling(
    org, studio, org_admin, superuser, member, grant_studio, assistant_config, login, source_type,
):
    membership = grant_studio(member, studio, roles.ADMIN)
    config = ({"base_url": "https://payments.internal.example/v1", "auth_mode": "none"}
              if source_type == "http_api" else {"host": "warehouse.invalid", "database": "commerce"})
    local = DataSource.objects.create(studio=studio, name="local_api", type=source_type, config=config)
    shared = DataSource.objects.create(org=org, name="shared_api", type=source_type, config=config)
    base = f"/s/{org.slug}/{studio.slug}"
    local_url = base + f"/settings/assistant/sources?source={local.pk}"
    org_url = f"/orgs/{org.slug}/settings/assistant/sources?source={shared.pk}"
    studio_grant_url = base + f"/settings/assistant/sources?source={shared.pk}"

    def conversation(actor):
        return AssistantSession.objects.create(
            org=org, studio=studio, user=actor, scope=AssistantSession.SCOPE_FULL, purpose="workspace",
        )

    def offer(session, source, expected_url):
        box = _workspace_box(studio, session.user, session)
        result = json.loads(source_tools.execute(box, "suggest_source_access_request", {
            "datasource_name": source.name,
            "configure_url": "https://untrusted.example",
        }))
        assert result["offered"]
        assert ("Configure AI access" in result.get("guidance", "")) == bool(expected_url)
        card = box.source_access_card
        assert card["configure_url"] == expected_url
        assert not actor_has_source_grant(studio, session.user, source)
        return card

    for actor in (org_admin, superuser):
        session = conversation(actor)
        offer(session, local, local_url)
        offer(session, shared, org_url)

    session = conversation(member)
    local_card = offer(session, local, local_url)
    shared_card = offer(session, shared, "")
    assert shared_card["approver_role"] == "organization_admin"
    policy = OrgSourcePolicy.objects.create(org=org, datasource=shared, enabled=True)
    policy.users.add(member)
    offer(session, shared, studio_grant_url)

    session.state["transcript"] = [
        {"role": "tool", "source_access_card": card} for card in (local_card, shared_card)
    ]
    session.save(update_fields=["state"])
    client = login(member)
    detail_url = base + f"/api/assistant/sessions/{session.pk}?purpose=workspace"

    def reload_cards():
        response = client.get(detail_url)
        assert response.status_code == 200
        return [entry["source_access_card"] for entry in response.json()["transcript"]]

    assert [card["configure_url"] for card in reload_cards()] == [local_url, studio_grant_url]
    policy.users.remove(member)
    cards = reload_cards()
    assert [card["configure_url"] for card in cards] == [local_url, ""]
    assert cards[1]["approver_role"] == "organization_admin"
    policy.users.add(member)
    membership.role = roles.DEVELOPER
    membership.save(update_fields=["role"])
    assert [card["configure_url"] for card in reload_cards()] == ["", ""]
    offer(session, local, "")
    assert not SourceReadGrant.objects.exists()
    assert not SourceAccessRequest.objects.exists()

    grant = SourceReadGrant.objects.create(studio=studio, datasource=shared, enabled=True)
    grant.users.add(member)
    assert reload_cards()[1]["already_authorized"]


def test_access_request_api_lifecycle_and_fail_closed(
    org, studio, make_user, grant_studio, assistant_config, login, client,
):
    from django.utils import timezone
    from apps.accounts.models import ApiKey

    dev = make_user("reqdev@demo.example", org=org)
    grant_studio(dev, studio, roles.DEVELOPER)
    other_dev = make_user("otherdev@demo.example", org=org)
    grant_studio(other_dev, studio, roles.DEVELOPER)

    ds_vis = DataSource.objects.create(
        studio=studio, name="vis_pg", type="postgres",
        config={"host": "db.internal"}, credentials={"user": "u", "password": "p"},
    )
    DataSource.objects.create(
        studio=studio, name="hidden_pg", type="postgres", ai_discoverable=False,
        config={"host": "hidden.internal"}, credentials={"user": "u", "password": "p"},
    )
    api_url = f"/s/{org.slug}/{studio.slug}/api/assistant/source-access-requests"

    # Unauthenticated & API-key calls rejected
    assert client.post(api_url, data=json.dumps({"datasource_name": "vis_pg"}), content_type="application/json").status_code in (401, 403)
    org.api_keys_enabled = True
    org.save(update_fields=["api_keys_enabled"])
    _, raw_token = ApiKey.mint(user=dev, org=org, name="test-key", scopes=ApiKey.READ_WRITE)
    assert client.post(
        api_url, data=json.dumps({"datasource_name": "vis_pg"}), content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    ).status_code == 403

    dev_client = _client_for(dev)
    # Hidden and nonexistent sources return identical 404!
    r_hidden = dev_client.post(api_url, data=json.dumps({"datasource_name": "hidden_pg"}), content_type="application/json")
    r_unknown = dev_client.post(api_url, data=json.dumps({"datasource_name": "does_not_exist"}), content_type="application/json")
    assert r_hidden.status_code == 404 and r_unknown.status_code == 404
    assert r_hidden.json() == r_unknown.json()

    # Valid POST creates request and audits without email in metadata
    r_create = dev_client.post(
        api_url, data=json.dumps({"datasource_name": "vis_pg", "reason": "Need KPI table"}), content_type="application/json",
    )
    assert r_create.status_code == 201
    created = r_create.json()
    assert created["status"] == "pending" and created["datasource_name"] == "vis_pg"
    audit_row = AuditLog.objects.filter(action="datasource.access_request.create").order_by("-pk").first()
    assert audit_row is not None and dev.email not in json.dumps(audit_row.metadata)

    # Duplicate POST returns 200 idempotently
    r_dup = dev_client.post(api_url, data=json.dumps({"datasource_name": "vis_pg"}), content_type="application/json")
    assert r_dup.status_code == 200 and r_dup.json()["id"] == created["id"] and r_dup.json()["already_pending"] is True

    # Other user cannot cancel requester's request
    other_client = _client_for(other_dev)
    assert other_client.post(created["cancel_url"]).status_code == 404

    # Requester cancels cleanly
    r_cancel = dev_client.post(created["cancel_url"])
    assert r_cancel.status_code == 200 and r_cancel.json()["status"] == "cancelled"

    # Cap at 20 pending requests per user per studio
    for i in range(20):
        d = DataSource.objects.create(studio=studio, name=f"cap_{i}", type="http_api", config={"base_url": "https://api.example.com"})
        SourceAccessRequest.objects.create(org=org, studio=studio, datasource=d, requester=dev, status=SourceAccessRequest.PENDING)
    r_cap = dev_client.post(api_url, data=json.dumps({"datasource_name": "vis_pg"}), content_type="application/json")
    assert r_cap.status_code == 429

    # Clear pending & grant direct access -> 409 already authorized
    SourceAccessRequest.objects.filter(studio=studio, requester=dev).update(status=SourceAccessRequest.CANCELLED, decided_at=timezone.now())
    grant = SourceReadGrant.objects.create(studio=studio, datasource=ds_vis, enabled=True, relations=["public.kpis"])
    grant.users.add(dev)
    r_has = dev_client.post(api_url, data=json.dumps({"datasource_name": "vis_pg"}), content_type="application/json")
    assert r_has.status_code == 409


def test_studio_and_org_access_request_decisions(
    org, studio, org_admin, make_user, grant_studio, assistant_config, login,
):
    studio_admin = make_user("sadm@demo.example", org=org)
    grant_studio(studio_admin, studio, roles.ADMIN)
    dev1 = make_user("d1@demo.example", org=org)
    dev2 = make_user("d2@demo.example", org=org)
    grant_studio(dev1, studio, roles.DEVELOPER)
    grant_studio(dev2, studio, roles.DEVELOPER)

    pay = DataSource.objects.create(
        org=org, name="pay_api", type="http_api",
        config={"base_url": "https://payments.internal.example/v1", "auth_mode": "none"},
    )
    req1 = SourceAccessRequest.objects.create(org=org, studio=studio, datasource=pay, requester=dev1, reason="Charges")
    req2 = SourceAccessRequest.objects.create(org=org, studio=studio, datasource=pay, requester=dev2, reason="Refunds")

    s_client = _client_for(studio_admin)
    o_client = _client_for(org_admin)

    # Studio Admin cannot approve org-scoped source before Org Admin approves ceiling
    r_s_fail = s_client.post(
        f"/s/{org.slug}/{studio.slug}/settings/assistant-sources/access-requests/{req1.pk}/decide",
        {"action": "approve"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert r_s_fail.status_code == 400
    req1.refresh_from_db()
    assert req1.status == SourceAccessRequest.PENDING

    # Org Admin one-click Approve succeeds immediately even before a policy exists -> creates policy + studio grant atomically!
    r_o_ok_1 = o_client.post(
        f"/orgs/{org.slug}/settings/datasources/access-requests/{req1.pk}/decide",
        {"action": "approve"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert r_o_ok_1.status_code == 200, r_o_ok_1.content
    req1.refresh_from_db()
    assert req1.status == SourceAccessRequest.APPROVED
    assert actor_has_source_grant(studio, dev1, pay)

    # Also test #ai-access policy save with approve_request on req2!
    pol = OrgSourcePolicy.objects.get(org=org, datasource=pay)
    r_save = o_client.post(
        f"/orgs/{org.slug}/settings/datasources/pay_api/access",
        {
            "revision": str(pol.revision),
            "approve_request": str(req2.pk),
            "ai_discoverable": "true",
            "users": [str(dev1.pk), str(dev2.pk)],
            "enabled": "on",
        },
        HTTP_X_TRELLUM_FORM="1",
    )
    assert r_save.status_code == 200, r_save.content
    req2.refresh_from_db()
    assert req2.status == SourceAccessRequest.APPROVED
    assert actor_has_source_grant(studio, dev2, pay)

    # Studio-scoped source approves in one click even with no prior SourceReadGrant
    studio_pg = DataSource.objects.create(
        studio=studio, name="studio_direct_pg", type="postgres",
        config={"host": "db.internal"}, credentials={"user": "u", "password": "p"},
    )
    req_studio = SourceAccessRequest.objects.create(org=org, studio=studio, datasource=studio_pg, requester=dev1, reason="Direct studio")
    r_s_ok = s_client.post(
        f"/s/{org.slug}/{studio.slug}/settings/assistant-sources/access-requests/{req_studio.pk}/decide",
        {"action": "approve"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert r_s_ok.status_code == 200, r_s_ok.content
    assert actor_has_source_grant(studio, dev1, studio_pg)

    # Studio Admin deny with note + malformed ?approve_request UUID never 500s
    req3 = SourceAccessRequest.objects.create(org=org, studio=studio, datasource=pay, requester=studio_admin, reason="Deny test")
    r_deny = s_client.post(
        f"/s/{org.slug}/{studio.slug}/settings/assistant-sources/access-requests/{req3.pk}/decide",
        {"action": "deny", "decision_note": "Use weekly summary report instead"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert r_deny.status_code == 200
    req3.refresh_from_db()
    assert req3.status == SourceAccessRequest.DENIED and "weekly summary" in req3.decision_note
    assert s_client.get(f"/s/{org.slug}/{studio.slug}/settings/assistant-sources?approve_request=not-a-uuid").status_code == 200
    assert o_client.get(f"/orgs/{org.slug}/settings/datasources/pay_api/edit?approve_request=not-a-uuid").status_code == 200


def test_org_source_policy_form_and_principals_api(org, studio, org_admin, make_user, grant_studio, login):
    studio_admin = make_user("sa2@demo.example", org=org)
    grant_studio(studio_admin, studio, roles.ADMIN)
    approved_u = make_user("approved@demo.example", org=org)
    unapproved_u = make_user("unapproved@demo.example", org=org)
    ds = DataSource.objects.create(org=org, name="org_wh", type="postgres", config={"host": "h"}, credentials={"user": "u", "password": "p"})

    policy = OrgSourcePolicy.objects.create(org=org, datasource=ds, enabled=True, relations=["public.a"])
    policy.users.add(approved_u)

    # Studio principals search scoped by org ceiling!
    s_client = login(studio_admin)
    resp = s_client.get(f"/s/{org.slug}/{studio.slug}/settings/assistant-sources/principals?source={ds.pk}")
    assert resp.status_code == 200
    member_ids = [m["id"] for m in resp.json()["members"]]
    assert approved_u.pk in member_ids
    assert unapproved_u.pk not in member_ids

    # Studio Admin cannot access org principals or org policy save endpoints
    assert s_client.get(f"/orgs/{org.slug}/settings/datasources/principals").status_code == 403
    assert s_client.post(f"/orgs/{org.slug}/settings/datasources/org_wh/access", {}).status_code == 403

    # Org Admin optimistic revision conflict check on /access
    o_client = login(org_admin)
    conflict = o_client.post(
        f"/orgs/{org.slug}/settings/datasources/org_wh/access",
        {"revision": "0", "users": [str(approved_u.pk)], "enabled": "on"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert conflict.status_code == 409


def test_permission_groups_ai_sources_and_gdpr_erasure(
    rf, org, studio, org_admin, make_user, grant_studio, make_group, attach_group, assistant_config, login,
):
    analyst = make_user("erasure@demo.example", org=org)
    grant_studio(analyst, studio, roles.DEVELOPER)
    co_worker = make_user("coworker@demo.example", org=org)
    grant_studio(co_worker, studio, roles.DEVELOPER)
    group = make_group("BI Analysts")
    attach_group(analyst, group)

    org_api = DataSource.objects.create(
        org=org, name="org_billing", type="http_api",
        config={"base_url": "https://billing.internal.example/v1", "auth_mode": "none"},
    )
    org_policy = OrgSourcePolicy.objects.create(
        org=org, datasource=org_api, enabled=True, relations=["/v1/invoices", "/v1/payouts"],
    )
    org_policy.groups.add(group)
    org_policy.users.add(analyst, co_worker)

    studio_grant = SourceReadGrant.objects.create(
        studio=studio, datasource=org_api, enabled=True, relations=["/v1/invoices", "/v1/admin_only"],
    )
    studio_grant.groups.add(group)
    studio_grant.users.add(analyst, co_worker)

    o_client = login(org_admin)
    ov_html = o_client.get(f"/orgs/{org.slug}/settings/groups/{group.pk}").content.decode()
    assert "AI org: org_billing" in ov_html
    acc_html = o_client.get(f"/orgs/{org.slug}/settings/groups/{group.pk}?tab=access").content.decode()
    assert "Data source AI access" in acc_html and "org_billing" in acc_html
    eff_html = o_client.get(f"/orgs/{org.slug}/settings/groups/{group.pk}?tab=effective&member={analyst.pk}").content.decode()
    assert "AI data sources" in eff_html and "org_billing" in eff_html

    # GDPR preview/export/erase parity + preserves shared grant & policy for co_worker!
    SourceAccessRequest.objects.create(org=org, studio=studio, datasource=org_api, requester=analyst, reason="History check")
    exported = personal_data.export(analyst, org)
    assert exported["activity"]["source_access_requests"][0]["datasource"] == "org_billing"

    promised = sum(row["count"] for row in personal_data.preview(analyst, org)["deleted"])
    req = rf.post("/")
    req.user = org_admin
    result = personal_data.erase(req, analyst, org)
    assert sum(result["removed"].values()) == promised
    assert not SourceAccessRequest.objects.filter(requester=analyst).exists()
    org_policy.refresh_from_db()
    studio_grant.refresh_from_db()
    assert list(org_policy.users.all()) == [co_worker]
    assert list(studio_grant.users.all()) == [co_worker]


@pytest.mark.heavy
def test_datasource_lists_keep_flat_queries_with_ai_governance(org, studio, org_admin, make_user, grant_studio, login):
    dev = make_user("reqq@demo.example", org=org)
    grant_studio(dev, studio, roles.DEVELOPER)
    for i in range(45):
        ds = DataSource.objects.create(
            org=org, name=f"s_org_{i:02d}", type="http_api",
            config={"base_url": f"https://api{i}.example.com", "auth_mode": "none"},
        )
        p = OrgSourcePolicy.objects.create(org=org, datasource=ds, enabled=(i % 2 == 0), relations=["/v1"])
        p.users.add(dev)
        g = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=(i % 2 == 0), relations=["/v1"])
        g.users.add(dev)
        if i < 5:
            SourceAccessRequest.objects.create(org=org, studio=studio, datasource=ds, requester=dev, reason="Batch")

    client = login(org_admin)
    with CaptureQueriesContext(connection) as studio_q:
        r_studio = client.get(f"/s/{org.slug}/{studio.slug}/settings/datasources")
    assert r_studio.status_code == 200
    assert len(studio_q) <= 32, len(studio_q)

    with CaptureQueriesContext(connection) as org_q:
        r_org = client.get(f"/orgs/{org.slug}/settings/datasources")
    assert r_org.status_code == 200
    assert len(org_q) <= 28, len(org_q)


def test_soc3_disabled_policy_or_grant_with_principals_blocks_quick_approve_and_preserves_draft(
    org, studio, org_admin, make_user, grant_studio, make_group, attach_group, assistant_config, login,
):
    other = make_user("other-member@demo.example", org=org)
    requester = make_user("req-soc3@demo.example", org=org)
    grant_studio(requester, studio, roles.DEVELOPER)
    org_ds = DataSource.objects.create(
        org=org, name="soc3_org_api", type="http_api",
        config={"base_url": "https://org-soc3.example.com/v1", "auth_mode": "none"},
    )
    pol = OrgSourcePolicy.objects.create(org=org, datasource=org_ds, enabled=False)
    pol.users.add(other)
    req_org = SourceAccessRequest.objects.create(org=org, studio=studio, datasource=org_ds, requester=requester, reason="Need API")

    o_client = login(org_admin)
    # One-click Approve is hidden in org datasources and edit #ai-access, and POST approve returns 400
    list_html = o_client.get(f"/orgs/{org.slug}/settings/datasources").content.decode()
    assert "Review in AI access" in list_html
    resp_block = o_client.post(
        f"/orgs/{org.slug}/settings/datasources/access-requests/{req_org.pk}/decide",
        {"action": "approve"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert resp_block.status_code == 400
    pol.refresh_from_db()
    req_org.refresh_from_db()
    assert pol.enabled is False and list(pol.users.all()) == [other]
    assert req_org.status == SourceAccessRequest.PENDING

    # Non-JS invalid org_policy_save re-renders edit.html 400 and preserves draft selections (never discards!)
    bad_save = o_client.post(
        f"/orgs/{org.slug}/settings/datasources/soc3_org_api/access",
        {"revision": pol.revision, "enabled": "on", "ai_discoverable": "false"},
    )
    assert bad_save.status_code == 400
    assert 'value="false" selected' in bad_save.content.decode()

    # Studio grant disabled with existing principals also blocks one-click approve
    studio_ds = DataSource.objects.create(
        studio=studio, name="soc3_studio_api", type="http_api",
        config={"base_url": "https://st-soc3.example.com/v1", "auth_mode": "none"},
    )
    sg = SourceReadGrant.objects.create(studio=studio, datasource=studio_ds, enabled=False)
    sg.users.add(other)
    req_st = SourceAccessRequest.objects.create(org=org, studio=studio, datasource=studio_ds, requester=requester)
    resp_st = o_client.post(
        f"/s/{org.slug}/{studio.slug}/settings/assistant-sources/access-requests/{req_st.pk}/decide",
        {"action": "approve"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert resp_st.status_code == 400
    sg.refresh_from_db()
    req_st.refresh_from_db()
    assert sg.enabled is False and req_st.status == SourceAccessRequest.PENDING


def test_revoked_card_ineligible_request_org_ceiling_preservation_500_cap_and_csp(
    settings, org, studio, org_admin, make_user, grant_studio, make_group, attach_group, assistant_config, login,
):
    import re
    from django.contrib.auth import get_user_model
    from apps.assistant.source_grant_forms import SourceGrantForm
    from apps.assistant.source_views import hydrate_source_access_cards
    from apps.orgs.models import OrgMembership, PermissionGroupGrant

    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    dev = make_user("dev-r09@demo.example", org=org)
    grant_studio(dev, studio, roles.DEVELOPER)
    restricted_viewer = make_user("rviewer@demo.example", org=org)
    rviewer_group = make_group("Restricted Viewers")
    attach_group(restricted_viewer, rviewer_group)
    PermissionGroupGrant.objects.create(
        group=rviewer_group,
        studio=studio,
        role=roles.VIEWER,
        viewer_scope=PermissionGroupGrant.REPORT_SCOPE_SELECTED,
    )

    ds = DataSource.objects.create(
        org=org, name="r09_api", type="http_api",
        config={"base_url": "https://r09.example.com/v1", "auth_mode": "none"},
    )
    pol = OrgSourcePolicy.objects.create(org=org, datasource=ds, enabled=True)
    pol.users.add(dev, restricted_viewer)
    sg = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=True)
    sg.users.add(dev, restricted_viewer)

    # 1. group_detail hides AI sources from restricted viewers without full studio visibility
    o_client = login(org_admin)
    eff_html = o_client.get(f"/orgs/{org.slug}/settings/groups/{rviewer_group.pk}?tab=effective&member={restricted_viewer.pk}").content.decode()
    assert "AI data sources" not in eff_html

    # 2. hydrate_source_access_cards resets stale approved cards when grant is revoked
    SourceAccessRequest.objects.create(
        org=org, studio=studio, datasource=ds, requester=dev, status=SourceAccessRequest.APPROVED,
    )
    sg.enabled = False
    sg.save()
    transcript = [{"role": "tool", "source_access_card": {"datasource_name": "r09_api", "already_authorized": True, "request_status": "approved"}}]
    hydrate_source_access_cards(studio, dev, transcript)
    card = transcript[0]["source_access_card"]
    assert card["already_authorized"] is False and card["request_status"] == "none"

    # 3. settings_page saving enabled=False with missing org ceiling preserves disabled studio principals
    pol.enabled = False
    pol.save()
    grant_path = f"/s/{org.slug}/{studio.slug}/settings/assistant-sources"
    keep_res = o_client.post(grant_path, {"datasource": ds.pk, "revision": sg.revision, "enabled": ""}, HTTP_X_TRELLUM_FORM="1")
    assert keep_res.status_code == 200
    sg.refresh_from_db()
    assert set(sg.users.values_list("pk", flat=True)) == {dev.pk, restricted_viewer.pk}

    # 4. Ineligible source cannot be requested via POST source_access_requests (404)
    bad_api = DataSource.objects.create(studio=studio, name="bad_post_req", type="http_api", config={"base_url": "https://bad.example.com/v1", "auth_mode": "none", "allow_post": True})
    req_resp = login(dev).post(
        f"/s/{org.slug}/{studio.slug}/api/assistant/source-access-requests",
        data=json.dumps({"datasource_name": "bad_post_req"}),
        content_type="application/json",
    )
    assert req_resp.status_code == 404

    # 5. Revocation (enabled=False) succeeds even if source is now ineligible!
    o_client = login(org_admin)
    sg_bad = SourceReadGrant.objects.create(studio=studio, datasource=DataSource.objects.create(studio=studio, name="temp_api", type="http_api", config={"base_url": "https://t.example.com/v1", "auth_mode": "none"}), enabled=True)
    sg_bad.users.add(dev)
    DataSource.objects.filter(pk=sg_bad.datasource_id).update(config={"base_url": "https://t.example.com/v1", "auth_mode": "none", "allow_post": True})
    rev_res = o_client.post(grant_path, {"datasource": sg_bad.datasource_id, "revision": 1, "enabled": ""}, HTTP_X_TRELLUM_FORM="1")
    assert rev_res.status_code == 200
    assert SourceReadGrant.objects.get(pk=sg_bad.pk).enabled is False

    # 6. >500-user cap flags approve_request_limit_reached instead of silently truncating
    bulk_users = get_user_model().objects.bulk_create([get_user_model()(email=f"cap-{i}@demo.example") for i in range(500)])
    OrgMembership.objects.bulk_create([OrgMembership(user=u, org=org) for u in bulk_users])
    cap_ds = DataSource.objects.create(studio=studio, name="cap_ds", type="http_api", config={"base_url": "https://cap.example.com/v1", "auth_mode": "none"})
    cap_sg = SourceReadGrant.objects.create(studio=studio, datasource=cap_ds, enabled=True)
    cap_sg.users.set(bulk_users)
    cap_req = SourceAccessRequest.objects.create(org=org, studio=studio, datasource=cap_ds, requester=dev)
    cap_form = SourceGrantForm(studio=studio, grant=cap_sg, base_url=grant_path, approve_request=cap_req)
    assert cap_form.approve_request_limit_reached is True

    # 7. CSP check across all 4 governance/editor templates: zero executable inline <script> or on*= handlers
    urls = [
        grant_path + f"?source={ds.pk}",
        f"/orgs/{org.slug}/settings/datasources/r09_api/edit",
        f"/orgs/{org.slug}/settings/datasources",
        f"/orgs/{org.slug}/settings/groups/{rviewer_group.pk}?tab=effective&member={restricted_viewer.pk}",
    ]
    for page_url in urls:
        body = o_client.get(page_url).content.decode()
        inline_scripts = [
            tag for tag in re.findall(r"<script\b[^>]*>", body, re.I)
            if "src=" not in tag.lower() and 'type="application/json"' not in tag.lower()
        ]
        assert not inline_scripts, (page_url, inline_scripts)
        assert not re.search(r"\son(?:click|submit|change|input|load|error)=", body, re.I), page_url


def test_bare_assistant_sources_page_preselects_first_source_and_saves_grant(studio, org_admin, member, login):
    ds = DataSource.objects.create(
        studio=studio,
        name="bare_first_api",
        type="http_api",
        config={"base_url": "https://bare.example.com/v1", "auth_mode": "none"},
    )
    sg = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=True, revision=2)
    client = login(org_admin)
    grant_path = f"/s/{studio.org.slug}/{studio.slug}/settings/assistant-sources"
    get_res = client.get(grant_path)
    assert get_res.status_code == 200
    html = get_res.content.decode()
    assert f'name="datasource" value="{ds.pk}"' in html
    assert 'name="revision" value="2"' in html

    post_res = client.post(
        grant_path,
        {"datasource": str(ds.pk), "revision": "2", "enabled": "on", "users": [str(member.pk)]},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert post_res.status_code == 200
    sg.refresh_from_db()
    assert sg.revision == 3
    assert set(sg.users.values_list("pk", flat=True)) == {member.pk}
