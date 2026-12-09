"""AI insights & health telemetry: recording, SQL bounds, auth, CSV, GDPR, retention."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json
import re
from types import SimpleNamespace

import pytest
from django.db import connections
from django.utils import timezone

from apps.assistant import answer_review, llm, turns
from apps.assistant.models import AssistantSession, AssistantTurnLog, LlmUsage
from apps.assistant.source_models import SourceAccessRequest, SourceQuery, SourceReadGrant
from apps.assistant.tests.test_tools import built  # noqa: F401
from apps.core import retention, roles
from apps.core.models import AuditLog
from apps.datasources.models import DataSource
from apps.orgs import personal_data
from apps.orgs.models import Organization, OrgMembership

pytestmark = pytest.mark.django_db(transaction=True)


class _TextBlock:
    type = "text"

    def __init__(self, text):
        self.text = text

    def model_dump(self):
        return {"type": "text", "text": self.text}


class _ToolBlock:
    type = "tool_use"

    def __init__(self, call_id, name, payload):
        self.id, self.name, self.input = call_id, name, payload

    def model_dump(self):
        return {"type": "tool_use", "id": self.id, "name": self.name, "input": self.input}


class _Resp:
    def __init__(self, content, stop_reason="end_turn", in_tok=1200, out_tok=400):
        self.content = content
        self.stop_reason = stop_reason
        self.usage = SimpleNamespace(
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_input_tokens=50,
            cache_creation_input_tokens=10,
        )


class _Stream:
    def __init__(self, resp):
        self._resp = resp

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def text_stream(self):
        for block in self._resp.content:
            if getattr(block, "type", None) == "text" and block.text:
                yield block.text

    def get_final_message(self):
        return self._resp


def _install_fake_llm(monkeypatch, *responses):
    queue = list(responses)
    client = SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **kwargs: _Stream(queue.pop(0)))
    )
    monkeypatch.setattr(llm, "_anthropic_client", lambda config, c=client: c)


def _post_and_drain(client, prefix, session, message="Show the published player-overview report. SECRET_PROMPT_REVENUE_CHECK"):
    payload = {"message": message}
    if session.purpose:
        payload["purpose"] = session.purpose
    resp = client.post(
        f"{prefix}/sessions/{session.pk}/message",
        data=json.dumps(payload),
        content_type="application/json",
    )
    assert resp.status_code == 200
    b"".join(resp.streaming_content)
    return resp


@pytest.fixture
def workspace_user(make_user, org, studio_tree, grant_studio):
    user = make_user("ws-dev@demo.example", org=org)
    grant_studio(user, studio_tree, roles.DEVELOPER)
    return user


class TestTurnRecording:
    def test_pilot_logs_calls_and_first_table_without_content(
        self, login, workspace_user, org, studio_tree, prefix, assistant_config, built, settings, monkeypatch, caplog
    ):
        settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(org.pk)]
        caplog.set_level("INFO", logger="apps.assistant.insights")
        session = AssistantSession.objects.create(user=workspace_user, org=org, studio=studio_tree, purpose="workspace")
        _install_fake_llm(monkeypatch, _Resp([_ToolBlock("query", "query_report_data", {
            "slug": "player-overview", "dataset_id": "revenue_daily", "group_by": ["platform"],
            "metrics": [{"column": "revenue"}], "present": {"columns": ["platform", "revenue"]},
        })], "tool_use"))
        resp = _post_and_drain(login(workspace_user), prefix, session)
        records = [r for r in caplog.records if r.getMessage().startswith("grounded_chat.")]
        assert len(records) == 2
        call, ready = records
        assert re.fullmatch(r"grounded_chat\.provider_call call=1 duration_ms=\d+ outcome=response "
                            r"input_tokens=1200 output_tokens=400 cache_read_tokens=50 cache_write_tokens=10",
                            call.getMessage())
        assert re.fullmatch(r"grounded_chat\.table_ready duration_ms=\d+ provider_calls=1", ready.getMessage())
        assert ready.request_id == call.request_id == resp["X-Request-ID"]
        row = AssistantTurnLog.objects.get(session=session)
        assert row.request_id == call.request_id and row.response_mode == "table"
        for record in records:
            assert all(secret not in repr(record.__dict__) for secret in
                       ("SECRET_PROMPT", "revenue", "player-overview", "android", "sk-test"))

    def test_pilot_records_failed_provider_attempt_without_raw_error_or_unknown_tokens_as_zero(self, caplog):
        from apps.assistant.insights import TurnRecorder

        recorder = TurnRecorder(org=None, studio=None, user=None, session=None, purpose="workspace",
                                trigger="message", provider="synthetic", model="test", request_id="retry-probe")
        caplog.set_level("INFO", logger="apps.assistant.insights")

        def failed():
            raise RuntimeError("SECRET_PROVIDER_BODY")

        with pytest.raises(RuntimeError, match="SECRET_PROVIDER_BODY"):
            list(recorder.trace_provider(failed)())
        list(recorder.trace_provider(lambda: iter([{"type": "response", "usage": None}]))())
        logs = [r for r in caplog.records if r.name == "apps.assistant.insights"]
        assert len(logs) == 2 and all(r.request_id == "retry-probe" for r in logs)
        for index, (record, outcome) in enumerate(zip(logs, ("no_final_response", "response")), start=1):
            assert f"call={index}" in record.getMessage() and f"outcome={outcome}" in record.getMessage()
            assert "input_tokens=unknown" in record.getMessage()
            assert "SECRET_PROVIDER_BODY" not in repr(record.__dict__)

    def test_records_success_turn_without_storing_prompt_or_reply(
        self, login, workspace_user, org, studio_tree, prefix, make_assistant_config, monkeypatch, caplog
    ):
        caplog.set_level("INFO", logger="apps.assistant.insights")
        make_assistant_config(
            org,
            price_in_per_mtok=Decimal("3.00"),
            price_out_per_mtok=Decimal("15.00"),
        )
        session = AssistantSession.objects.create(
            user=workspace_user, org=org, studio=studio_tree, scope="full", purpose="workspace"
        )
        _install_fake_llm(
            monkeypatch,
            _Resp([_ToolBlock("tu_1", "list_reports", {"q": "revenue"})], "tool_use"),
            _Resp([_TextBlock("SECRET_DRAFT_PROSE"), _ToolBlock("fin", "submit_answer", {"mode": "limitation"})], "tool_use"),
        )
        _post_and_drain(login(workspace_user), prefix, session, message="List the published reports. SECRET_USER_PROMPT_TEXT")

        row = AssistantTurnLog.objects.get(session=session)
        assert not any(r.getMessage().startswith("grounded_chat.") for r in caplog.records)
        assert row.org_id == org.pk
        assert row.studio_id == studio_tree.pk
        assert row.user_id == workspace_user.pk
        assert row.purpose == "workspace"
        assert row.trigger == "message"
        assert row.provider == "anthropic"
        assert row.model == "claude-sonnet-4-6"
        assert row.outcome == AssistantTurnLog.SUCCEEDED
        assert row.response_mode == "limitation"
        assert row.input_tokens == 2400
        assert row.output_tokens == 800
        assert row.cache_read_tokens == 100
        assert row.cache_write_tokens == 20
        assert row.cost_usd > 0
        assert row.tool_calls == 1
        assert row.tool_errors == 0
        assert row.tool_names == ["list_reports"]
        assert row.request_id != ""
        assert row.review_rejections == 0
        assert row.review_limited is False

        blob = json.dumps(
            [row.error_summary, row.error_code, row.tool_names, row.model, row.response_mode]
        )
        assert "SECRET_USER_PROMPT_TEXT" not in blob
        assert "SECRET_DRAFT_PROSE" not in blob
        assert "sk-test-not-a-real-key" not in blob

    def test_records_answer_review_limit_and_rejections(
        self, login, workspace_user, org, studio_tree, prefix, assistant_config, monkeypatch
    ):
        session = AssistantSession.objects.create(
            user=workspace_user, org=org, studio=studio_tree, scope="full", purpose="workspace"
        )
        _install_fake_llm(
            monkeypatch,
            *[_Resp([_TextBlock("SECRET_UNSTRUCTURED_DRAFT")]) for _ in range(answer_review.MAX_ATTEMPTS + 1)],
        )
        _post_and_drain(login(workspace_user), prefix, session, message="SECRET_PROMPT_LIMITED")

        row = AssistantTurnLog.objects.get(session=session)
        assert row.outcome == AssistantTurnLog.SUCCEEDED
        assert row.review_limited is True
        assert row.review_rejections == answer_review.MAX_ATTEMPTS
        assert row.response_mode == "limited"
        assert "prose draft" in row.error_summary.lower()
        assert "SECRET_UNSTRUCTURED_DRAFT" not in row.error_summary
        assert "SECRET_PROMPT_LIMITED" not in row.error_summary

    def test_records_provider_error_without_exposing_detail(
        self, login, workspace_user, org, studio_tree, prefix, assistant_config, monkeypatch
    ):
        session = AssistantSession.objects.create(
            user=workspace_user, org=org, studio=studio_tree, scope="full", purpose="workspace"
        )

        def boom(*args, **kwargs):
            yield {"type": "error", "code": "provider", "message": "Provider unavailable.", "detail": "RAW_API_SECRET_TOKEN"}

        monkeypatch.setattr(llm, "stream_turn", boom)
        _post_and_drain(login(workspace_user), prefix, session)

        row = AssistantTurnLog.objects.get(session=session)
        assert row.outcome == AssistantTurnLog.ERROR
        assert row.error_code == "provider"
        assert row.error_summary == "Provider unavailable."
        assert "RAW_API_SECRET_TOKEN" not in row.error_summary

    def test_records_deadline_error(
        self, login, workspace_user, org, studio_tree, prefix, assistant_config, settings, monkeypatch
    ):
        from threading import Event
        from apps.assistant import chat_turn, tools, views

        settings.ASSISTANT_TURN_DEADLINE_S = 0.05
        clock = [100.0]
        fake_time = SimpleNamespace(monotonic=lambda: clock[0])
        monkeypatch.setattr(views, "time", fake_time)
        monkeypatch.setattr(chat_turn, "time", fake_time)
        entered, release, finished = Event(), Event(), Event()

        def slow_tool(self, name, args):
            clock[0] += 2
            entered.set()
            try:
                release.wait(0.5)
                return "done"
            finally:
                connections.close_all()
                finished.set()

        monkeypatch.setattr(tools.AssistantToolbox, "execute", slow_tool)
        session = AssistantSession.objects.create(
            user=workspace_user, org=org, studio=studio_tree, scope="full", purpose="workspace"
        )
        _install_fake_llm(
            monkeypatch,
            _Resp([_ToolBlock("tu_1", "list_reports", {})], "tool_use"),
        )
        try:
            _post_and_drain(login(workspace_user), prefix, session)
        finally:
            release.set()
            finished.wait(5)

        row = AssistantTurnLog.objects.get(session=session)
        assert row.outcome == AssistantTurnLog.ERROR
        assert row.error_code == "deadline"

    def test_records_budget_error_after_usage(
        self, login, workspace_user, org, studio_tree, prefix, make_assistant_config, monkeypatch
    ):
        make_assistant_config(
            org,
            per_user_budget_usd=Decimal("0.0050"),
            price_in_per_mtok=Decimal("10.00"),
            price_out_per_mtok=Decimal("10.00"),
        )
        session = AssistantSession.objects.create(
            user=workspace_user, org=org, studio=studio_tree, scope="full", purpose="workspace"
        )
        _install_fake_llm(
            monkeypatch,
            _Resp([_ToolBlock("tu_1", "list_reports", {})], "tool_use", in_tok=1000, out_tok=1000),
            _Resp([_ToolBlock("fin", "submit_answer", {"mode": "limitation"})], "tool_use"),
        )
        _post_and_drain(login(workspace_user), prefix, session)

        row = AssistantTurnLog.objects.get(session=session)
        assert row.outcome == AssistantTurnLog.ERROR
        assert row.error_code == "budget"

    def test_records_cancelled_turn_on_stale_error(
        self, login, workspace_user, org, studio_tree, prefix, assistant_config, monkeypatch
    ):
        session = AssistantSession.objects.create(
            user=workspace_user, org=org, studio=studio_tree, scope="full", purpose="workspace"
        )

        def raise_stale(*args, **kwargs):
            raise turns.StaleTurnError()
            yield  # pragma: no cover

        monkeypatch.setattr(llm, "stream_turn", raise_stale)
        _post_and_drain(login(workspace_user), prefix, session)

        row = AssistantTurnLog.objects.get(session=session)
        assert row.outcome == AssistantTurnLog.CANCELLED
        assert row.error_code == "turn_cancelled"


class TestInsightsAccessAndTenancy:
    def test_authorization_matrix_html_and_csv(
        self, client, login, org, other_org, studio, org_admin, superuser, make_user, grant_studio
    ):
        url = f"/orgs/{org.slug}/settings/ai-insights"
        csv_url = f"/orgs/{org.slug}/settings/ai-insights/export.csv"

        assert client.get(url).status_code == 302
        assert client.get(csv_url).status_code == 302

        assert login(org_admin).get(url).status_code == 200
        assert login(org_admin).get(csv_url).status_code == 200
        assert login(superuser).get(url).status_code == 200

        studio_admin = make_user("sa@demo.example", org=org)
        grant_studio(studio_admin, studio, roles.ADMIN)
        dev = make_user("dev@demo.example", org=org)
        grant_studio(dev, studio, roles.DEVELOPER)
        viewer_user = make_user("v@demo.example", org=org)
        grant_studio(viewer_user, studio, roles.VIEWER)
        cross_admin = make_user("cross@demo.example", org=other_org, org_role=roles.ORG_ADMIN)

        for denied in (studio_admin, dev, viewer_user):
            c = login(denied)
            assert c.get(url).status_code == 403
            assert c.get(csv_url).status_code == 403
        # Non-members never see whether an org exists (404 tenant boundary).
        cross_c = login(cross_admin)
        assert cross_c.get(url).status_code == 404
        assert cross_c.get(csv_url).status_code == 404

    def test_multi_tenant_isolation_windows_filters_pagination_and_health(
        self, login, org, other_org, studio, studio2, other_studio, org_admin, member
    ):
        now = timezone.now()
        # Other org noise must never appear
        AssistantTurnLog.objects.create(
            org=other_org,
            studio=other_studio,
            user=org_admin,
            purpose="workspace",
            model="secret-other-model",
            outcome=AssistantTurnLog.ERROR,
            error_code="provider",
            error_summary="OTHER_ORG_FAILURE_TEXT",
            request_id="req-other-org",
        )

        # Create 30 turns inside window so pagination (25/page) exercises 2 pages
        for i in range(28):
            AssistantTurnLog.objects.create(
                org=org,
                studio=studio,
                user=org_admin,
                purpose="workspace",
                provider="anthropic",
                model="claude-sonnet-4-6",
                outcome=AssistantTurnLog.SUCCEEDED,
                response_mode="analysis",
                duration_ms=1000 + i,
                input_tokens=100,
                output_tokens=50,
                cost_usd=Decimal("0.010000"),
                tool_names=["list_reports", "query_source"] if i == 0 else ["list_reports"],
                request_id=f"req-ok-{i}",
                created_at=now - timedelta(days=2),
            )

        AssistantTurnLog.objects.create(
            org=org,
            studio=studio2,
            user=member,
            purpose="report_qa",
            provider="openai",
            model="gpt-5-mini",
            outcome=AssistantTurnLog.ERROR,
            error_code="deadline",
            error_summary="Timed out waiting on tool.",
            request_id="req-err-1",
            created_at=now - timedelta(days=10),
        )
        AssistantTurnLog.objects.create(
            org=org,
            studio=studio,
            user=org_admin,
            purpose="portal",
            outcome=AssistantTurnLog.SUCCEEDED,
            review_limited=True,
            review_rejections=3,
            response_mode="limited",
            request_id="req-lim-45d",
            created_at=now - timedelta(days=45),
        )

        # Failing source query + pending request for Needs attention (must NOT leak SQL)
        ds = DataSource.objects.create(studio=studio, name="poker_db", type="postgres")
        grant = SourceReadGrant.objects.create(studio=studio, datasource=ds, enabled=True)
        sess = AssistantSession.objects.create(user=member, org=org, studio=studio, purpose="workspace")
        SourceQuery.objects.create(
            org=org,
            studio=studio,
            user=member,
            session=sess,
            grant=grant,
            kind="query",
            state=SourceQuery.FAILED,
            sql="SELECT confidential_ssn FROM players_secret_table",
            policy_fingerprint="fp-1",
            message="Query exceeded 30s statement timeout.",
        )
        SourceAccessRequest.objects.create(
            org=org, studio=studio, datasource=ds, requester=member, status=SourceAccessRequest.PENDING
        )

        c = login(org_admin)
        resp = c.get(f"/orgs/{org.slug}/settings/ai-insights?days=30")
        html = resp.content.decode()
        assert resp.status_code == 200
        assert "OTHER_ORG_FAILURE_TEXT" not in html
        assert "secret-other-model" not in html
        assert "confidential_ssn" not in html
        assert "players_secret_table" not in html
        assert "poker_db" in html
        assert "Query exceeded 30s statement timeout." in html
        assert "<strong>1</strong> pending request" in html
        assert "Needs attention" in html
        assert "1–25 of 29" in html
        assert "list_reports" in html

        page2 = c.get(f"/orgs/{org.slug}/settings/ai-insights?days=30&page=2")
        assert page2.status_code == 200
        assert "26–29 of 29" in page2.content.decode()

        # Window 7 days excludes the 10-day error
        resp_7 = c.get(f"/orgs/{org.slug}/settings/ai-insights?days=7")
        assert "req-err-1" not in resp_7.content.decode()
        # Window 90 days includes the 45-day review-limited turn
        resp_90 = c.get(f"/orgs/{org.slug}/settings/ai-insights?days=90&outcome=review_limited")
        assert "req-lim-45d" in resp_90.content.decode()

        # Filters work composably
        by_studio2 = c.get(f"/orgs/{org.slug}/settings/ai-insights?days=30&studio={studio2.slug}&user={member.pk}&purpose=report_qa&error_code=deadline&q=req-err-1")
        body = by_studio2.content.decode()
        assert "req-err-1" in body
        assert "req-ok-0" not in body


class TestInsightsExportGdprAndRetention:
    def test_csv_export_audits_and_neutralizes_formulas(self, login, org, studio, org_admin):
        AssistantTurnLog.objects.create(
            org=org,
            studio=studio,
            user=org_admin,
            purpose="workspace",
            outcome=AssistantTurnLog.ERROR,
            error_code="provider",
            error_summary="=CMD|'/C calc'!A0",
            request_id="+req-formula",
        )
        c = login(org_admin)
        resp = c.get(f"/orgs/{org.slug}/settings/ai-insights/export.csv?days=30&outcome=error")
        assert resp.status_code == 200
        assert resp["Content-Type"] == "text/csv"
        csv_body = b"".join(resp.streaming_content).decode()
        assert "'=CMD|'/C calc'!A0" in csv_body
        assert "'+req-formula" in csv_body

        audit_row = AuditLog.objects.filter(org=org, action="assistant.insights.export").first()
        assert audit_row is not None
        assert audit_row.metadata["row_count"] == 1
        assert audit_row.metadata["filters"] == {"outcome": "error"}

    def test_gdpr_preview_export_erase_and_retention_purge(
        self, rf, org, other_org, studio, org_admin, member, settings
    ):
        OrgMembership.objects.create(user=member, org=other_org, role=roles.ORG_MEMBER)
        LlmUsage.add_cost(org, member, Decimal("1.50"))
        now = timezone.now()
        recent = AssistantTurnLog.objects.create(
            org=org,
            studio=studio,
            user=member,
            purpose="workspace",
            outcome=AssistantTurnLog.SUCCEEDED,
            created_at=now - timedelta(days=5),
        )
        old = AssistantTurnLog.objects.create(
            org=org,
            studio=studio,
            user=None,
            purpose="workspace",
            outcome=AssistantTurnLog.SUCCEEDED,
            created_at=now - timedelta(days=120),
        )

        prev = personal_data.preview(member, org)
        assert {"label": "AI turn telemetry logs", "count": 1} in prev["anonymised"]

        exported = personal_data.export(member, org)
        assert len(exported["activity"]["assistant_turn_logs"]) == 1

        req = rf.post("/")
        req.user = org_admin
        personal_data.erase(req, member, org)

        recent.refresh_from_db()
        assert recent.user_id is None  # detached on single-org erasure while keeping org stats

        settings.RETENTION = {**settings.RETENTION, "assistant_turn_log_days": 90}
        label, count = retention.purge_assistant_turn_logs()
        assert label == "assistant turn logs"
        assert count == 1
        assert AssistantTurnLog.objects.filter(pk=recent.pk).exists()
        assert not AssistantTurnLog.objects.filter(pk=old.pk).exists()
        assert LlmUsage.objects.filter(org=org, user=member).exists()
