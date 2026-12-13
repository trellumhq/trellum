"""Opt-in real Vertica regression for approval in an existing Chat conversation."""
import json
import os
from decimal import Decimal
from pathlib import Path

import pytest
from django.test import Client
from django.urls import reverse

from apps.assistant import answer_review, source_continuations, source_queries
from apps.assistant.models import AssistantSession, SourceQuery
from apps.assistant.source_access import actor_has_source_grant
from apps.assistant.source_models import SourceAccessRequest, SourceReadGrant
from apps.assistant.tests.conftest import assistant_config, make_assistant_config  # noqa: F401
from apps.assistant.tests.test_message_sse import FakeResponse, ToolUseBlock, fake_llm, frames  # noqa: F401
from apps.core import roles
from apps.datasources.models import DataSource


@pytest.mark.django_db(transaction=True)
@pytest.mark.heavy
@pytest.mark.usefixtures("assistant_config")
def test_approval_applies_in_the_original_conversation(org, studio_tree, org_admin, make_user, grant_studio, fake_llm, settings):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    lab = Path(os.environ["TRELLUM_VERTICA_CHAT_LAB"])
    reader = json.loads((lab / "connection.json").read_text())
    oracle = json.loads((lab / "oracle.json").read_text())
    assert (reader["host"], reader["database"], reader["user"]) == ("127.0.0.1", "trellumqa", "qa_reader")
    studio = studio_tree
    member = make_user("approval-case@example.test", org=org)
    grant_studio(member, studio, roles.DEVELOPER)
    source = DataSource.objects.create(
        studio=studio, name="retail_warehouse", type="vertica", ai_discoverable=True,
        config={key: reader[key] for key in ("host", "port", "database", "tls_mode")},
        credentials={key: reader[key] for key in ("user", "password")},
    )
    requester, approver = Client(), Client()
    requester.force_login(member)
    approver.force_login(org_admin)
    session = AssistantSession.objects.create(org=org, studio=studio, user=member, scope="full", purpose="workspace")
    scope = {"org_slug": org.slug, "studio_slug": studio.slug}
    route = reverse("studio-assistant-message", kwargs={**scope, "session_id": session.pk})
    prompt = {"message": "What is today's gross revenue from retail_warehouse?"}

    def ask():
        return frames(requester.post(f"{route}?purpose=workspace", prompt, content_type="application/json"))

    # Control only the provider's tool choices to isolate the permission change.
    # The message, access request, approval, warehouse reads and review use the application.
    fake_llm(FakeResponse([ToolUseBlock("card", "suggest_source_access_request", {"datasource_name": source.name})], "tool_use"))
    cards = [data for event, data in ask() if event == "source_access_card"]
    assert [card["datasource_name"] for card in cards] == [source.name]
    assert not actor_has_source_grant(studio, member, source)
    jobs = SourceQuery.objects.filter(session=session).order_by("accepted_at")
    assert not jobs.exists()

    request = requester.post(
        reverse("studio-assistant-source-access-requests", kwargs=scope),
        {"datasource_name": source.name, "session_id": session.pk}, content_type="application/json",
    )
    assert request.status_code == 201
    request_id = request.json()["id"]
    saved = approver.post(
        reverse("studio-ai-sources", kwargs=scope),
        {"datasource": source.pk, "revision": 0, "approve_request": request_id, "audience": "selected",
         "ai_discoverable": "true", "users": [member.pk], "enabled": "on"},
        HTTP_X_TRELLUM_FORM="1",
    )
    assert saved.status_code == 200 and saved.json()["ok"]
    grant = SourceReadGrant.objects.get(datasource=source, studio=studio)
    assert SourceAccessRequest.objects.get(pk=request_id).status == "approved"
    assert actor_has_source_grant(studio, member, source)

    relation = "zz_commerce.daily_sales"
    fake_llm(
        FakeResponse([ToolUseBlock("catalog", "describe_source", {"source_id": grant.pk, "search": relation})], "tool_use"),
        FakeResponse([ToolUseBlock("read", "query_source", {
            "source_id": grant.pk, "day_lookup": {
                "relation": relation, "measure_column": "gross_revenue_gbp",
                "date_column": "business_date", "day": "today",
            },
        })], "tool_use"),
    )
    assert any(event == "source_wait" for event, _ in ask())
    for _ in range(2):
        assert source_queries.process_next(worker_id="approval-qa")
        assert source_continuations.process_next()

    describe, query = list(jobs)
    assert (describe.kind, query.kind) == ("describe", "query")
    assert all(job.user_id == member.pk and job.state == "succeeded" for job in (describe, query))
    today = oracle["as_of"]
    expected = Decimal(oracle["daily"][today]["gross_revenue_gbp"])
    ((date_cell, amount_cell),) = query.result["rows"]
    assert date_cell == today and Decimal(amount_cell) == expected
    session.refresh_from_db()
    review = session.state["_answer_review"]
    assert (review["mode"], review["status"]) == ("observed", "accepted")
    refs = [ref for entry in session.transcript if (ref := answer_review.reference(entry))
            and ref["context"].get("query_id") == str(query.pk)]
    assert len(refs) == 1
    assert {"tool_result_id": refs[0]["tool_result_id"], "evidence_hash": refs[0]["evidence_hash"]} in review["evidence"]
    reply = session.transcript[-1]["content"][0]["text"].replace("\\", "")
    assert f"GBP {expected:,.2f}" in reply and today in reply
