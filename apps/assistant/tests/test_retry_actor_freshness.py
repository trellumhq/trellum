"""Provider retries use current chat scope and actor permissions."""
import pytest

from apps.assistant import context_refs, llm
from apps.assistant.chat_turn import prepare_turn
from apps.assistant.models import AssistantSession
from apps.assistant.tests.test_provider_runtime import response
from apps.assistant.transport import TransportError
from apps.core import roles
from apps.core.report_access import can_view_report
from apps.core.request_access import actor_studio_access

pytestmark = pytest.mark.django_db


def _rate_limited_turn(monkeypatch, session, actor, during_backoff, *, context=None):
    calls = []

    def adapter(config, messages, system, *args, **kwargs):
        calls.append((messages, system))
        if len(calls) == 1:
            raise TransportError("rate_limit", "Synthetic rate limit")
        yield response([{"type": "text", "text": "Here is what this report shows."}])

    monkeypatch.setattr(llm, "_adapter", lambda name: adapter)
    monkeypatch.setattr(llm.time, "sleep", during_backoff)
    events = list(prepare_turn(
        session, studio=session.studio, user=actor, role=roles.VIEWER, is_admin=False,
        message="What does this report show?", context=context,
    ))
    assert sum(event["type"] == "rate_limit" for event in events) == 1
    session.refresh_from_db()
    assert session.in_flight_until is None
    return calls, events


@pytest.mark.parametrize("change", ["grant", "account", "unchanged"])
def test_report_qa_retry_rechecks_scope_without_attachments(
    selected_viewer, report_row, assistant_config, monkeypatch, change,
):
    actor = selected_viewer
    session = AssistantSession.objects.create(
        org=report_row.studio.org, studio=report_row.studio, user=actor,
        purpose="report_qa", scope="report", report=report_row,
    )

    def during_backoff(seconds):
        if change == "grant":
            actor.selected_report_grant.report_grants.all().delete()
        elif change == "account":
            type(actor).objects.filter(pk=actor.pk).update(is_active=False)

    calls, events = _rate_limited_turn(monkeypatch, session, actor, during_backoff)
    assert session.state["_turn_context_refs"] == []
    assert any(report_row.slug in block["text"] for block in calls[0][1])
    if change == "unchanged":
        assert len(calls) == 2
        assert any(event["type"] == "done" for event in events)
    else:
        assert len(calls) == 1
        assert any(event.get("code") == "access_changed" for event in events), events


def test_workspace_retry_rechecks_private_attachment_after_superuser_demotion(
    viewer, report_row, assistant_config, monkeypatch, settings,
):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    report_row.audience = report_row.AUDIENCE_PRIVATE
    report_row.save(update_fields=["audience"])
    viewer.is_superuser = True
    viewer.save(update_fields=["is_superuser"])
    studio = report_row.studio
    session = AssistantSession.objects.create(
        org=studio.org, studio=studio, user=viewer, purpose="workspace",
    )
    item, = context_refs.choices(
        kind="report", query="", studio=studio, actor=viewer, session=session,
    )["results"]
    ref = {key: item[key] for key in ("kind", "id", "revision")}

    resolved_superuser = []
    resolve = context_refs.resolve

    def observe_actor(*args, **kwargs):
        resolved_superuser.append(kwargs["actor"].is_superuser)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(context_refs, "resolve", observe_actor)

    def during_backoff(seconds):
        users = type(viewer).objects
        users.filter(pk=viewer.pk).update(is_superuser=False)
        actor = users.get(pk=viewer.pk)
        assert actor_studio_access(actor, studio).role == roles.VIEWER
        assert not can_view_report(actor, report_row)

    calls, events = _rate_limited_turn(
        monkeypatch, session, viewer, during_backoff, context={"context_refs": [ref]},
    )
    assert len(calls) == 1
    assert resolved_superuser[0] is True and resolved_superuser[-1] is False
    assert any(ref["id"] in message.get("content", "") for message in calls[0][0])
    assert any(event.get("code") == "access_changed" for event in events), events
