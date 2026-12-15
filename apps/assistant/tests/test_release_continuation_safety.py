"""Regression coverage for queue repair and provider retry authorization."""
import pytest

from apps.assistant import llm, source_continuations, source_queries, source_tools, turns
from apps.assistant.chat_turn import prepare_turn
from apps.assistant.models import AssistantSession, SourceQuery
from apps.assistant.tests.test_provider_runtime import response
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_continuations import begin, source_call
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.transport import TransportError
from apps.orgs.models import OrgAssistantConfig

pytestmark = pytest.mark.django_db(transaction=True)


def _finish_on_previous_web_version(ctx, login):
    studio, actor, session, _ = ctx
    _, _, pending = begin(ctx, login)
    assert source_queries.process_next(worker_id="test")
    assert turns.claim(session, 60)
    assert source_tools.resume(session, actor=actor, studio=studio, query_id=pending["id"])
    turns.checkpoint(session, release=True)
    return SourceQuery.objects.get(pk=pending["id"])


def test_stale_oldest_mark_does_not_block_next_chat(source_context, executor, login, monkeypatch, settings):
    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    calls = []

    def provider(*args, **kwargs):
        calls.append(1)
        if len(calls) <= 2:
            yield source_call(grant)
        else:
            yield response([{"type": "text", "text": "Could not verify the requested data."}])

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    stale = _finish_on_previous_web_version(source_context, login)
    following = AssistantSession.objects.create(org=studio.org, studio=studio, user=actor, purpose="workspace")
    _, _, pending = begin((studio, actor, following, grant), login)
    assert source_queries.process_next(worker_id="test")
    session.refresh_from_db()
    before = session.state

    assert source_continuations.process_next()
    stale.refresh_from_db()
    session.refresh_from_db()
    assert stale.chat_resume_at is None and session.state == before
    assert len(calls) == 2
    assert source_continuations.process_next()
    assert len(calls) == 3
    assert SourceQuery.objects.get(pk=pending["id"]).chat_resume_at is None
    assert not source_continuations.process_next()


def test_stale_mark_repair_respects_manual_resume_claim(source_context, executor, login, monkeypatch, settings):
    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    monkeypatch.setattr(llm, "_adapter", lambda name: lambda *a, **kw: iter([source_call(grant)]))
    stale = _finish_on_previous_web_version(source_context, login)
    _, _, pending = begin(source_context, login)
    assert source_queries.process_next(worker_id="test")
    monkeypatch.setattr(llm, "_adapter", lambda name: lambda *a, **kw: iter([response([{"type": "text", "text": "Could not verify the requested data."}])]))

    stop = source_continuations.stop
    manual = None

    def claim_before_repair(*args, **kwargs):
        nonlocal manual
        session.refresh_from_db()
        manual = prepare_turn(session, studio=studio, user=actor, role="org_admin", is_admin=True,
                              resume_id=pending["id"])
        return stop(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(source_continuations, "stop", claim_before_repair)
        assert not source_continuations.process_next()
    assert manual is not None
    turns.check(session)
    session.refresh_from_db()
    stale.refresh_from_db()
    assert session.state["_source_continuing"] == pending["id"]
    assert stale.chat_resume_at is not None
    assert any(event["type"] == "done" for event in list(manual))
    assert source_continuations.process_next()
    assert not source_continuations.process_next()


@pytest.mark.parametrize("change", ["grant", "provider", "cancel", "unchanged"])
def test_source_retry_reauthorizes_before_dispatch(source_context, executor, login, monkeypatch, settings, change):
    studio, _, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = []
    monkeypatch.setattr(llm, "_adapter", lambda name: lambda *a, **kw: iter([source_call(grant)]))
    _, _, pending = begin(source_context, login)
    assert source_queries.process_next(worker_id="test")
    calls = []
    backoffs = []

    def provider(config, messages, *args, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            raise TransportError("rate_limit", "Synthetic rate limit")
        yield response([{"type": "text", "text": "Could not verify the requested data."}])

    def during_backoff(seconds):
        backoffs.append(seconds)
        if change == "grant":
            grant.users.clear()
        elif change == "provider":
            OrgAssistantConfig.objects.filter(org_id=studio.org_id).update(config_revision=2)
        elif change == "cancel":
            assert turns.cancel(session)

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    monkeypatch.setattr(llm.time, "sleep", during_backoff)
    assert source_continuations.process_next()
    assert len(backoffs) == 1
    assert len(calls) == (2 if change == "unchanged" else 1)
    assert any(entry.get("tool_use_id") == "read" and '[[42]]' in entry["result"] for entry in calls[0])
    session.refresh_from_db()
    assert not session.in_flight_until
    assert bool(session.state.get("_source_continuation_error")) == (change != "unchanged")
    assert SourceQuery.objects.get(pk=pending["id"]).chat_resume_at is None
    assert not source_continuations.process_next()
