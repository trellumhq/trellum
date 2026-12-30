"""The availability probe: studio-scoped route and the legacy global one."""
import pytest

pytestmark = pytest.mark.django_db


class TestStudioScoped:
    def test_workspace_label_and_readiness_follow_worker_changes(self, login, viewer, prefix, assistant_config):
        client = login(viewer)
        url = f"{prefix}/available?purpose=workspace"
        initial = client.get(url).json()
        assert initial["workspace_runtime"] == "trellum" and initial["available"]
        # A separate worker updates the config without touching this process's cache.
        configs = type(assistant_config).objects.filter(pk=assistant_config.pk)
        configs.update(workspace_runtime="opencode")
        pending = client.get(url).json()
        assert pending["workspace_runtime"] == "opencode" and not pending["available"]
        configs.update(workspace_runtime="trellum")
        assert client.get(url).json()["available"]

    def test_false_when_unconfigured(self, login, viewer, prefix):
        body = login(viewer).get(f"{prefix}/available").json()
        assert body["available"] is False
        assert "not configured" in body["reason"]

    def test_false_when_disabled(self, login, viewer, org, prefix, make_assistant_config):
        make_assistant_config(org, enabled=False)
        body = login(viewer).get(f"{prefix}/available").json()
        assert body["available"] is False
        assert "disabled" in body["reason"]

    def test_true_when_configured(self, login, viewer, prefix, assistant_config):
        assert login(viewer).get(f"{prefix}/available").json() == {
            "available": True,
            "reason": "",
            "studio_name": "Casino Studio",
            "actor_id": str(viewer.pk),
            "configured": True,
            "can_configure": False,
            "can_author_workspace": False,
            "settings_url": None,
            "suggestions": ["Which reports cover revenue?"],
            "deadline_s": 240,
        }

    def test_unconfigured_admin_gets_setup_state(self, login, org_admin, prefix):
        body = login(org_admin).get(f"{prefix}/available").json()
        assert body["available"] is False
        assert body["configured"] is False
        assert body["can_configure"] is True
        assert body["reason"] == "The AI assistant is not configured for this organization."

    def test_org_admin_is_pointed_at_the_settings(
        self, login, org_admin, org, studio_tree, grant_studio, prefix, make_assistant_config
    ):
        from apps.core import roles

        make_assistant_config(org, enabled=False)
        grant_studio(org_admin, studio_tree, roles.VIEWER)
        body = login(org_admin).get(f"{prefix}/available").json()
        assert body["available"] is False
        assert body["can_configure"] is True
        assert body["settings_url"] == f"/orgs/{org.slug}/settings/assistant"
        assert body["suggestions"] == []  # nothing to suggest while it is off

    def test_saved_config_reports_readiness_blocker(
        self, login, org_admin, org, studio_tree, grant_studio, prefix, make_assistant_config
    ):
        from apps.core import roles

        make_assistant_config(org, model="claude-future-9", monthly_budget_usd=10)
        grant_studio(org_admin, studio_tree, roles.VIEWER)
        body = login(org_admin).get(f"{prefix}/available").json()
        assert body["available"] is False
        assert body["configured"] is True
        assert body["reason"] == "Set input and output prices in AI settings to enforce budgets, or leave both budgets blank."
        assert "api_key" not in body and "sk-test-not-a-real-key" not in str(body)

    def test_suggestions_for_a_report_page(
        self, login, viewer, prefix, assistant_config, studio_tree, report_row
    ):
        import json

        out = studio_tree.output_dir / report_row.slug
        out.mkdir(parents=True, exist_ok=True)
        (out / "_meta.json").write_text(json.dumps({"details": {
            "datasets": [{"id": "revenue_daily"}, {"id": "payers"}],
            "filter_matrix": [{"chart_title": "Revenue by platform"}, {"chart_title": "Payers"}],
        }}), encoding="utf-8")
        body = login(viewer).get(
            f"{prefix}/available", {"path": f"/s/demo/casino/r/{report_row.slug}/", "title": "x"}
        ).json()
        assert body["suggestions"] == [
            "Summarise this report",
            "Explain Revenue by platform",
            "What does revenue_daily show over the last 4 weeks?",
        ]

    def test_suggestions_for_the_dashboard_name_the_biggest_categories(
        self, login, viewer, prefix, assistant_config, studio_tree, write_report
    ):
        from apps.reports.scan import sync_studio_registry

        for slug, cat in [("a", "Finance"), ("b", "Finance"), ("c", "Growth"), ("d", None)]:
            write_report(slug, **({"category": cat} if cat else {}))
        sync_studio_registry(studio_tree)
        body = login(viewer).get(f"{prefix}/available", {"path": "/s/demo/casino/"}).json()
        assert body["suggestions"] == ["What's in Finance?", "What's in Growth?"]

    def test_unauthenticated_401(self, client, prefix):
        assert client.get(f"{prefix}/available").status_code == 401

    def test_mints_the_csrf_cookie_for_the_widget(self, login, viewer, prefix, assistant_config):
        # A built report page renders no form, so this probe is the widget's
        # only chance to obtain a CSRF token before it POSTs.
        resp = login(viewer).get(f"{prefix}/available")
        assert "csrftoken" in resp.cookies

    def test_member_without_studio_access_404(self, login, member, prefix, assistant_config):
        assert login(member).get(f"{prefix}/available").status_code == 404

    def test_selected_viewer_needs_an_allowed_report_context(
        self, login, selected_viewer, prefix, assistant_config, report_row, monkeypatch
    ):
        from apps.core import storage
        from apps.reports.models import Report

        client = login(selected_viewer)
        dashboard = client.get(f"{prefix}/available", {"path": "/s/demo/casino/"}).json()
        assert dashboard["available"] is False
        assert "Open a report" in dashboard["reason"]

        forbidden = Report.objects.create(
            studio=report_row.studio, slug="private-report", name="Private report"
        )
        monkeypatch.setattr(
            storage, "read_meta",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("forbidden report was read")),
        )
        denied = client.get(
            f"{prefix}/available",
            {"path": f"/s/demo/casino/r/{forbidden.slug}/"},
        ).json()
        assert denied["available"] is False

    def test_selected_viewer_gets_suggestions_for_the_allowed_report(
        self, login, selected_viewer, prefix, assistant_config, studio_tree, report_row
    ):
        import json

        out = studio_tree.output_dir / report_row.slug
        out.mkdir(parents=True, exist_ok=True)
        (out / "_meta.json").write_text(json.dumps({"details": {
            "datasets": [{"id": "allowed_data"}],
            "filter_matrix": [{"chart_title": "Allowed chart"}],
        }}), encoding="utf-8")
        body = login(selected_viewer).get(
            f"{prefix}/available",
            {"path": f"/s/demo/casino/r/{report_row.slug}/"},
        ).json()
        assert body["available"] is True
        assert body["suggestions"] == [
            "Summarise this report", "Explain Allowed chart",
            "What does allowed_data show over the last 4 weeks?",
        ]

    def test_selected_viewer_is_fail_closed_until_scoped_access_is_ready(
        self, login, selected_viewer, prefix, assistant_config, report_row, settings
    ):
        settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = False
        response = login(selected_viewer).get(
            f"{prefix}/available",
            {"path": f"/s/demo/casino/r/{report_row.slug}/"},
        )
        assert response.status_code == 200
        assert response.json()["available"] is False
        assert response.json()["suggestions"] == []
        assert response.json()["reason"]


class TestGlobalRoute:
    """Kept for report pages built before the studio-scoped route existed."""

    URL = "/api/assistant/available"

    def test_anonymous_is_unavailable_not_an_error(self, client, db):
        body = client.get(self.URL).json()
        assert body["available"] is False
        assert "Log in" in body["reason"]

    def test_org_query_param(self, login, viewer, org, assistant_config):
        body = login(viewer).get(f"{self.URL}?org={org.slug}").json()
        assert body["available"] is True

    def test_org_resolved_from_referring_studio_path(
        self, login, viewer, org, studio_tree, assistant_config
    ):
        resp = login(viewer).get(
            self.URL,
            HTTP_REFERER=f"http://testserver/s/{org.slug}/{studio_tree.slug}/r/x/index.html",
        )
        assert resp.json()["available"] is True

    def test_single_org_membership_is_inferred(self, login, viewer, assistant_config):
        assert login(viewer).get(self.URL).json()["available"] is True

    def test_non_member_org_is_not_leaked(self, login, make_user, other_org, org, assistant_config):
        outsider = make_user("spy@rival.com", org=other_org)
        body = login(outsider).get(f"{self.URL}?org={org.slug}").json()
        assert body["available"] is False
        assert "No organization context" in body["reason"]

    def test_unknown_org_slug(self, login, viewer, assistant_config):
        assert login(viewer).get(f"{self.URL}?org=nope").json()["available"] is False

    def test_false_when_org_has_no_config(self, login, viewer, org):
        body = login(viewer).get(f"{self.URL}?org={org.slug}").json()
        assert body["available"] is False


class TestWidgetBundle:
    def test_bundle_still_served_at_frozen_url(self, client, db):
        # Anonymous client: report pages load it before any session check; the
        # APIs it calls are the gated part.
        resp = client.get("/api/assistant/widget.js")
        assert resp.status_code == 200
        assert resp["Content-Type"].startswith("application/javascript")
        # CSS is injected by the bundle prologue, then assistant.js follows.
        assert b"document.head.appendChild" in resp.content
        assert b"assistantPanel" in resp.content


@pytest.mark.parametrize("status_actor", ["another-account", ""])
def test_probe_fences_changed_actor(login, viewer, prefix, status_actor):
    response = login(viewer).get(f"{prefix}/available", HTTP_X_TRELLUM_CHAT_ACTOR=status_actor)
    assert response.status_code == 403
    assert response.json()["code"] == "identity_changed"


def test_member_setup_failure_does_not_disclose_configuration(login, viewer, prefix, monkeypatch):
    from apps.assistant import llm
    monkeypatch.setattr(llm, "is_available_cached", lambda *_: (False, "Model private-deployment failed: secret-value"))
    body = login(viewer).get(f"{prefix}/available").json()
    assert body["reason"] == "AI model or connection setup needs attention. Contact an organization admin."
    assert body["settings_url"] is None
    assert "secret-value" not in str(body)


def test_admin_probe_does_not_return_raw_connection_diagnostics(login, org_admin, prefix, monkeypatch):
    from apps.assistant import llm
    monkeypatch.setattr(llm, "is_available_cached", lambda *_: (False, "Raw provider diagnostic: secret-value"))
    body = login(org_admin).get(f"{prefix}/available").json()
    assert body["reason"] == "AI model/API compatibility needs verification in AI settings."
    assert "secret-value" not in str(body)


@pytest.mark.parametrize("lead", [
    "The AI assistant", "Open a report", "Enter a model", "No LLM API key",
    "Add cloud credentials", "Set input and output prices", "Test the connection",
])
@pytest.mark.parametrize("legacy", [False, True])
def test_provider_diagnostic_cannot_bypass_safe_copy_with_known_prefix(
    login, org_admin, org, prefix, monkeypatch, lead, legacy,
):
    from apps.assistant import llm

    monkeypatch.setattr(llm, "is_available_cached", lambda *_: (False, lead + ": secret-value"))
    url = f"/api/assistant/available?org={org.slug}" if legacy else f"{prefix}/available"
    response = login(org_admin).get(url)
    assert response.status_code == 200
    assert response.json()["available"] is False
    assert "secret-value" not in response.content.decode()


def test_changed_configuration_at_message_admission_uses_safe_copy(
    login, viewer, org, studio_tree, prefix, monkeypatch,
):
    from apps.assistant import llm
    from apps.assistant.models import AssistantSession

    session = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree)
    monkeypatch.setattr(llm, "is_available", lambda *_: (False, "Test the connection: secret-value"))
    response = login(viewer).post(
        f"{prefix}/sessions/{session.pk}/message", data='{"message":"Keep this question"}',
        content_type="application/json",
    )
    assert response.status_code == 503
    assert response.json()["error"] == "AI model or connection setup needs attention. Contact an organization admin."
    assert "secret-value" not in response.content.decode()
    session.refresh_from_db()
    assert session.transcript == []

@pytest.mark.django_db
def test_disconnected_workspace_retains_chat_and_links_only_admin(
    login, org_admin, viewer, studio_tree, assistant_config,
):
    base = f"/s/{studio_tree.org.slug}/{studio_tree.slug}"
    admin = login(org_admin)
    page = admin.get(base + "/chat")
    assert page.status_code == 200
    assert b'data-repository-state="missing"' in page.content
    assert (base + "/settings/repo").encode() in page.content
    available = admin.get(base + "/api/assistant/available?purpose=workspace").json()
    assert available["available"] is True
    assert available["can_author_workspace"] is False
    assert available["can_draft_report"] is False
    assert available["repository_state"] == "missing"
    assert available["repository_settings_url"] == base + "/settings/repo"
    page = login(viewer).get(base + "/chat")
    assert page.status_code == 200
    assert b'data-repository-state=""' in page.content
    assert b'id="chatRepositorySettings" target="_blank" rel="noopener" hidden' in page.content


@pytest.mark.django_db
def test_disconnected_workspace_prompt_guides_upfront_without_dead_end_clarification(
    org_admin, viewer, studio_tree, assistant_config,
):
    from apps.assistant.models import AssistantSession
    from apps.assistant.system_prompt import build_system_prompt
    from apps.assistant.tools import AssistantToolbox
    from apps.core import roles

    admin_session = AssistantSession.objects.create(
        user=org_admin, org=studio_tree.org, studio=studio_tree, purpose="workspace",
    )
    admin_box = AssistantToolbox(studio_tree, role=roles.ADMIN, actor=org_admin, session=admin_session)
    admin_session_block = " ".join(build_system_prompt(admin_box)[1]["text"].split())
    assert "# Repository required for saved reports" in admin_session_block
    assert "no authorized data sources and no built reports" in admin_session_block
    clarify_result = admin_box._ask_clarification({
        "questions": [{"id": "metric", "header": "Metric", "question": "Which metric?",
                       "options": [{"label": "Revenue"}, {"label": "Orders"}]}],
    })
    assert "Connect repository button in Chat" in clarify_result

    viewer_session = AssistantSession.objects.create(
        user=viewer, org=studio_tree.org, studio=studio_tree, purpose="workspace",
    )
    viewer_box = AssistantToolbox(studio_tree, role=roles.VIEWER, actor=viewer, session=viewer_session)
    viewer_session_block = build_system_prompt(viewer_box)[1]["text"]
    assert "# Repository required for saved reports" not in viewer_session_block
    viewer_clarify = viewer_box._ask_clarification({
        "questions": [{"id": "metric", "header": "Metric", "question": "Which metric?",
                       "options": [{"label": "Revenue"}, {"label": "Orders"}]}],
    })
    assert "Connect repository button in Chat" not in viewer_clarify
