"""Session CRUD, privacy and studio scoping."""
import json

import pytest
from django.core.exceptions import ValidationError

from apps.assistant.models import AssistantSession
from apps.core import roles

pytestmark = pytest.mark.django_db


@pytest.fixture
def session(viewer, org, studio_tree):
    return AssistantSession.objects.create(
        user=viewer, org=org, studio=studio_tree, title="Payer churn"
    )


class TestCreate:
    def test_create_returns_full_shape(self, login, viewer, prefix):
        resp = login(viewer).post(f"{prefix}/sessions")
        assert resp.status_code == 201
        body = resp.json()
        assert body["transcript"] == []
        assert body["message_count"] == 0
        assert body["cost_usd"] == 0
        row = AssistantSession.objects.get(pk=body["id"])
        assert row.user == viewer
        assert row.studio_id is not None
        assert row.scope == AssistantSession.SCOPE_FULL

    def test_non_object_json_body_is_treated_as_empty(self, login, viewer, prefix):
        resp = login(viewer).post(
            f"{prefix}/sessions", data="[]", content_type="application/json"
        )
        assert resp.status_code == 201

    def test_create_links_report_when_given(self, login, viewer, prefix, report_row):
        resp = login(viewer).post(
            f"{prefix}/sessions",
            data=json.dumps({"report": report_row.slug}),
            content_type="application/json",
        )
        assert AssistantSession.objects.get(pk=resp.json()["id"]).report == report_row
        assert resp.json()["scope"] == AssistantSession.SCOPE_FULL

    def test_unknown_report_slug_is_ignored(self, login, viewer, prefix):
        resp = login(viewer).post(
            f"{prefix}/sessions",
            data=json.dumps({"report": "ghost"}),
            content_type="application/json",
        )
        assert resp.status_code == 201
        assert AssistantSession.objects.get(pk=resp.json()["id"]).report is None


class TestListGetDelete:
    def test_summary_distinguishes_missing_cost_from_unknown_cost(self, session):
        session.state = {"usage": {}}
        assert session.to_summary()["cost_usd"] == 0.0
        session.state = {"usage": {"cost_usd": None}}
        assert session.to_summary()["cost_usd"] is None

    def test_list_only_own_sessions(self, login, viewer, other_viewer, org, studio_tree, prefix, session):
        AssistantSession.objects.create(user=other_viewer, org=org, studio=studio_tree)
        body = login(viewer).get(f"{prefix}/sessions").json()
        assert [s["id"] for s in body["sessions"]] == [session.pk]
        assert body["sessions"][0]["title"] == "Payer churn"

    def test_list_newest_first(self, login, viewer, org, studio_tree, prefix, session):
        newer = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
        ids = [s["id"] for s in login(viewer).get(f"{prefix}/sessions").json()["sessions"]]
        assert ids == [newer.pk, session.pk]

    def test_get_returns_transcript(self, login, viewer, prefix, session):
        session.state["transcript"] = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
        ]
        session.save()
        body = login(viewer).get(f"{prefix}/sessions/{session.pk}").json()
        assert len(body["transcript"]) == 2
        assert body["message_count"] == 2

    def test_delete(self, login, viewer, prefix, session):
        from apps.core.models import AuditLog

        assert login(viewer).delete(f"{prefix}/sessions/{session.pk}").json() == {"ok": True}
        assert not AssistantSession.objects.filter(pk=session.pk).exists()
        entry = AuditLog.objects.get(action="assistant.session.delete")
        assert entry.actor == viewer
        assert entry.target_id == str(session.pk)
        assert entry.metadata["message_count"] == 0
        assert "title" not in entry.metadata

    def test_unknown_id_404(self, login, viewer, prefix):
        assert login(viewer).get(f"{prefix}/sessions/424242").status_code == 404

    def test_put_not_allowed(self, login, viewer, prefix, session):
        assert login(viewer).put(f"{prefix}/sessions/{session.pk}").status_code == 405


class TestPrivacyAndScoping:
    def test_other_users_session_is_404(self, login, other_viewer, prefix, session):
        assert login(other_viewer).get(f"{prefix}/sessions/{session.pk}").status_code == 404

    def test_other_users_session_cannot_be_deleted(self, login, other_viewer, prefix, session):
        assert login(other_viewer).delete(f"{prefix}/sessions/{session.pk}").status_code == 404
        assert AssistantSession.objects.filter(pk=session.pk).exists()

    def test_session_of_studio_a_invisible_from_studio_b(
        self, login, viewer, org, studio2, grant_studio, prefix, session
    ):
        grant_studio(viewer, studio2, roles.VIEWER)
        other_prefix = f"/s/{org.slug}/{studio2.slug}/api/assistant"
        assert login(viewer).get(f"{other_prefix}/sessions/{session.pk}").status_code == 404
        assert login(viewer).get(f"{other_prefix}/sessions").json()["sessions"] == []

    def test_unauthenticated_401(self, client, prefix, session):
        assert client.get(f"{prefix}/sessions").status_code == 401
        assert client.post(f"{prefix}/sessions").status_code == 401
        assert client.get(f"{prefix}/sessions/{session.pk}").status_code == 401

    def test_org_member_without_studio_grant_404(self, login, member, prefix):
        assert login(member).get(f"{prefix}/sessions").status_code == 404

    def test_viewer_role_is_enough(self, login, viewer, prefix):
        assert login(viewer).get(f"{prefix}/sessions").status_code == 200

    def test_foreign_org_user_404(self, login, make_user, other_org, prefix):
        outsider = make_user("spy@rival.com", org=other_org)
        assert login(outsider).get(f"{prefix}/sessions").status_code == 404


class TestReportBoundSessions:
    def test_bounded_session_rows_preserve_full_and_selected_partitions(
        self, viewer, selected_viewer, org, studio_tree, studio2, report_row, settings,
    ):
        from django.test import RequestFactory
        from apps.assistant.views import _session_rows
        from apps.core.request_access import request_org_access
        from apps.reports.models import Report

        settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
        full = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
        bound = AssistantSession.objects.create(
            user=viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
        )
        selected_full = AssistantSession.objects.create(user=selected_viewer, org=org, studio=studio_tree)
        selected_bound = AssistantSession.objects.create(
            user=selected_viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
        )
        foreign = Report.objects.create(studio=studio2, slug="foreign-session")
        foreign_bound = AssistantSession.objects.create(
            user=selected_viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
        )
        AssistantSession.objects.filter(pk=foreign_bound.pk).update(report=foreign)
        missing = Report.objects.create(studio=studio_tree, slug="missing-session", present_in_scan=False)
        missing_bound = AssistantSession.objects.create(
            user=selected_viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=missing,
        )
        null_bound = AssistantSession.objects.create(
            user=selected_viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
        )
        AssistantSession.objects.filter(pk=null_bound.pk).update(report=None)

        def rows_for(user):
            request = RequestFactory().get("/")
            request.user, request.org, request.studio = user, org, studio_tree
            request.org_roles = request_org_access(request, org)
            ids = set(_session_rows(request).values_list("pk", flat=True))
            assert not hasattr(request, "_bi_effective_roles")
            return ids

        assert rows_for(viewer) == {full.pk, bound.pk}
        assert rows_for(selected_viewer) == {selected_bound.pk}
        settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = False
        assert rows_for(selected_viewer) == set()

    def test_selected_viewer_must_bind_an_allowed_report(
        self, login, selected_viewer, prefix, report_row
    ):
        client = login(selected_viewer)
        assert client.post(f"{prefix}/sessions").status_code == 400
        assert client.post(
            f"{prefix}/sessions",
            data=json.dumps({"report": "unknown"}),
            content_type="application/json",
        ).status_code == 404

        response = client.post(
            f"{prefix}/sessions",
            data=json.dumps({"report": report_row.slug}),
            content_type="application/json",
        )
        assert response.status_code == 201
        assert response.json()["scope"] == AssistantSession.SCOPE_REPORT
        assert response.json()["report"] == report_row.slug

    def test_selected_sessions_are_fail_closed_until_scoped_access_is_ready(
        self, login, selected_viewer, org, studio_tree, prefix, report_row, settings
    ):
        session = AssistantSession.objects.create(
            user=selected_viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
        )
        settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = False
        client = login(selected_viewer)
        listing = client.get(f"{prefix}/sessions")
        assert listing.status_code == 200
        assert listing.json()["sessions"] == []
        assert client.get(f"{prefix}/sessions/{session.pk}").status_code == 404
        response = client.post(
            f"{prefix}/sessions",
            data=json.dumps({"report": report_row.slug}),
            content_type="application/json",
        )
        assert response.status_code == 503

    def test_full_session_titles_are_hidden_after_downgrade(
        self, login, viewer, org, studio_tree, prefix, report_row, settings
    ):
        from apps.orgs.models import PermissionGroup, PermissionGroupGrant, PermissionGroupMembership
        from apps.reports.models import ReportPermissionGrant

        settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
        secret = AssistantSession.objects.create(
            user=viewer, org=org, studio=studio_tree, title="Secret studio analysis"
        )
        group = PermissionGroup.objects.create(org=org, name="Downgraded viewers")
        grant = PermissionGroupGrant.objects.create(
            group=group, studio=studio_tree, role=roles.VIEWER, viewer_scope="selected"
        )
        PermissionGroupMembership.objects.create(user=viewer, group=group)
        ReportPermissionGrant.objects.create(grant=grant, report=report_row)
        viewer.studio_memberships.all().delete()

        client = login(viewer)
        assert client.get(f"{prefix}/sessions").json()["sessions"] == []
        assert client.get(f"{prefix}/sessions/{secret.pk}").status_code == 404
        assert client.delete(f"{prefix}/sessions/{secret.pk}").status_code == 404

    def test_revocation_hides_report_session_and_promotion_does_not_widen_it(
        self, login, selected_viewer, org, studio_tree, prefix, report_row, grant_studio
    ):
        response = login(selected_viewer).post(
            f"{prefix}/sessions",
            data=json.dumps({"report": report_row.slug}),
            content_type="application/json",
        )
        session = AssistantSession.objects.get(pk=response.json()["id"])

        grant_studio(selected_viewer, studio_tree, roles.VIEWER)
        promoted = login(selected_viewer)
        assert promoted.get(f"{prefix}/sessions/{session.pk}").status_code == 200
        session.refresh_from_db()
        assert session.scope == AssistantSession.SCOPE_REPORT
        assert session.report == report_row

        selected_viewer.studio_memberships.all().delete()
        selected_viewer.selected_report_grant.report_grants.all().delete()
        assert login(selected_viewer).get(f"{prefix}/sessions/{session.pk}").status_code == 404

    @pytest.mark.parametrize("how", ["deleted", "removed_from_scan"])
    def test_gone_bound_report_makes_session_inaccessible(
        self, login, viewer, org, studio_tree, prefix, report_row, how
    ):
        session = AssistantSession.objects.create(
            user=viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
        )
        if how == "deleted":
            report_row.delete()
        else:
            report_row.present_in_scan = False
            report_row.save(update_fields=["present_in_scan"])
        assert login(viewer).get(f"{prefix}/sessions/{session.pk}").status_code == 404

    def test_cross_studio_bound_report_corruption_is_inaccessible(
        self, login, viewer, org, studio_tree, studio2, prefix, report_row
    ):
        from apps.reports.models import Report

        session = AssistantSession.objects.create(
            user=viewer, org=org, studio=studio_tree,
            scope=AssistantSession.SCOPE_REPORT, report=report_row,
            title="Must stay hidden",
        )
        other = Report.objects.create(studio=studio2, slug="other-report", name="Other")
        AssistantSession.objects.filter(pk=session.pk).update(report=other)

        client = login(viewer)
        assert client.get(f"{prefix}/sessions/{session.pk}").status_code == 404
        assert "Must stay hidden" not in str(client.get(f"{prefix}/sessions").content)

    def test_scope_and_report_are_immutable(self, viewer, org, studio_tree, report_row):
        session = AssistantSession.objects.create(
            user=viewer, org=org, studio=studio_tree, report=report_row,
            scope=AssistantSession.SCOPE_REPORT,
        )
        session.scope = AssistantSession.SCOPE_FULL
        with pytest.raises(ValidationError):
            session.save()
        session.refresh_from_db()
        session.report = None
        with pytest.raises(ValidationError):
            session.save()

    def test_report_scope_requires_report(self, viewer, org, studio_tree):
        with pytest.raises(ValidationError):
            AssistantSession.objects.create(
                user=viewer, org=org, studio=studio_tree, scope=AssistantSession.SCOPE_REPORT
            )


class TestBoundedHistory:
    def test_listing_returns_everything_in_main_shape(self, login, viewer, org, studio_tree, prefix, report_row):
        for i in range(27):
            AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree, title=f"s{i}")
        AssistantSession.objects.create(
            user=viewer, org=org, studio=studio_tree, title="r", scope=AssistantSession.SCOPE_REPORT, report=report_row
        )
        data = login(viewer).get(f"{prefix}/sessions").json()
        assert set(data) == {"sessions"}  # no paging fields: nothing for the panel to page through
        assert len(data["sessions"]) == 28
        scopes = {s["title"]: (s["scope"], s["report"]) for s in data["sessions"]}
        assert scopes["r"] == (AssistantSession.SCOPE_REPORT, report_row.slug)  # the panel filters on these

    def test_invisible_cap_keeps_the_most_recent(self, login, viewer, org, studio_tree, prefix, monkeypatch):
        monkeypatch.setattr("apps.assistant.views.SESSION_LIST_CAP", 3)
        for i in range(5):
            AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree, title=f"s{i}")
        titles = [s["title"] for s in login(viewer).get(f"{prefix}/sessions").json()["sessions"]]
        assert titles == ["s4", "s3", "s2"]


@pytest.mark.parametrize("usage", [{}, {"cost_usd": None}, {"cost_usd": 1.234567}])
def test_projected_summary_matches_full_conversation(login, viewer, session, prefix, usage):
    session.state = {"usage": usage, "transcript": [
        {"role": "user", "content": "question"},
        {"role": "user", "_internal": True, "content": "correction"},
        {"role": "assistant", "content": []},
        {"role": "assistant", "content": [{"name": "submit_answer"}]},
        {"role": "assistant", "content": [{"name": "submit_answer"}, {"text": "shown"}]},
        {"role": "assistant", "content": "legacy reply"},
        {"role": "tool", "content": "result"},
    ]}
    session.save()
    assert session.to_summary()["message_count"] == 3
    response = login(viewer).get(f"{prefix}/sessions")
    assert response.json()["sessions"] == [session.to_summary()]


@pytest.mark.heavy
def test_chat_history_selects_summary_payload_only(login, viewer, org, studio_tree, prefix, report_row):
    from django.db import connection
    from apps.alerts.models import AlertRule, AlertRun

    client = login(viewer)
    rule = AlertRule.objects.create(org=org, studio=studio_tree, report=report_row, name="Rule fallback")
    alert = AlertRun.objects.create(rule=rule, evidence={"data": "a" * 32768})
    transcript = [
        {"role": "user", "content": "u" * 65536},
        {"role": "assistant", "content": [{"type": "text", "text": "a" * 65536}]},
    ]
    query_counts = []
    for previous, total in ((0, 25), (25, 200)):
        AssistantSession.objects.bulk_create(
            AssistantSession(user=viewer, org=org, studio=studio_tree, report=report_row,
                             alert_run=alert, purpose="report_qa", scope="report",
                             title=f"Chat {index}", authoring_context={"data": "c" * 16384},
                             state={"transcript": transcript, "usage": {"cost_usd": None}})
            for index in range(previous, total)
        )
        queries = []

        def capture(execute, sql, params, many, context):
            queries.append((sql, params))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(capture):
            response = client.get(f"{prefix}/sessions", {"purpose": "report_qa", "report": report_row.slug})
        sessions = response.json()["sessions"]
        assert [row["title"] for row in sessions] == [f"Chat {i}" for i in reversed(range(total))]
        assert all(row["message_count"] == 2 and row["alert_title"] == rule.name
                   and row["report"] == report_row.slug for row in sessions)
        query_counts.append(len(queries))
        [(sql, params)] = [(q, p) for q, p in queries if 'FROM "assistant_assistantsession"' in q]
        # Measure selected records before Django turns them into model objects.
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT sum(octet_length(projected::text)) FROM ({sql}) projected", params)
            assert cursor.fetchone()[0] <= total * 2048
    assert query_counts[0] == query_counts[1]
