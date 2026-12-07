"""The continuation status read stays bounded and rechecks source authority."""
from unittest.mock import Mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.assistant import llm
from apps.assistant.models import AssistantSession
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_continuations import begin, source_call
from apps.assistant.tests.test_source_queries import executor  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


def start_read(source_context, login, monkeypatch):
    def provider(*args, **kwargs):
        yield source_call(source_context[3])

    monkeypatch.setattr(llm, "_adapter", lambda name: provider)
    return begin(source_context, login)


def test_status_is_read_only_and_rechecks_pending_source(source_context, executor, login, monkeypatch):
    client, base, pending = start_read(source_context, login, monkeypatch)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(base + "?status=1")
    assert response.status_code == 200 and response["Cache-Control"] == "no-store"
    assert response.json()["source_pending"]["id"] == pending["id"]
    assert all(query["sql"].lstrip().upper().startswith("SELECT") for query in queries)

    source_context[3].users.clear()
    response = client.get(base + "?status=1")
    assert response.status_code == 403
    assert pending["id"].encode() not in response.content


@pytest.mark.heavy
def test_status_query_and_payload_bounds_at_two_history_sizes(source_context, executor, login, monkeypatch):
    _, _, session, _ = source_context
    client, base, _ = start_read(source_context, login, monkeypatch)
    full = Mock(side_effect=AssertionError("status must not serialize the conversation"))
    monkeypatch.setattr(AssistantSession, "to_full", full)
    monkeypatch.setattr("apps.assistant.source_views.hydrate_source_access_cards", full)
    session.refresh_from_db()

    def sample():
        with CaptureQueriesContext(connection) as queries:
            response = client.get(base + "?status=1")
        assert response.status_code == 200
        assert "transcript" not in response.json()
        assert all('"assistant_assistantsession"."state",' not in query["sql"] for query in queries)
        return len(response.content), len(queries)

    small = sample()
    session.state["transcript"] = [
        {"role": "assistant", "content": "Prior reply " + ("x" * 2048)} for _ in range(100)
    ]
    session.save(update_fields=["state"])
    large = sample()
    assert small == large
    assert large[0] < 1024 and large[1] < 60
    full.assert_not_called()
