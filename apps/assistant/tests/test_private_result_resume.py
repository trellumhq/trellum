"""Exact report continuation acknowledgement and preparation admission fences."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from django.db import connection, connections

from apps.assistant import llm, private_preview, private_runs, turns, work, preview_process
from apps.assistant.models import AgentRun, AssistantSession
from apps.assistant.preview_models import PreparedPreview, PreviewPreparation, PreviewReservation
from apps.assistant.private_run_models import PrivateRunContinuation
from apps.assistant.tests.test_private_results_browser import _start
from apps.assistant.tests.test_private_authoring import box, create, ctx  # noqa: F401
from apps.assistant.tests.test_message_sse import fake_llm  # noqa: F401
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import installed_package, trusted_install, fast_renderer  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _private_runtime_active(monkeypatch):
    from apps.assistant import private_runtime
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())


def ready(box, backend):
    accepted = _start(box, backend, kind='report')
    assert turns.claim(box.session, 300)
    return accepted


def resume(box, accepted):
    return private_runs.resume(box.session, actor=box.actor, studio=box.studio,
        run_uuid=accepted['run_id'], provider_identity=llm._connection_identity(llm.LLMConfig.for_org(box.studio.org)))


def test_atomic_report_preparation_exact_ack_and_lost_response(box, backend, fast_renderer, monkeypatch):
    accepted = ready(box, backend)
    original = preview_process.installation
    def installed():
        assert not connection.in_atomic_block
        return original()
    monkeypatch.setattr(preview_process, 'installation', installed)
    assert resume(box, accepted)
    job = PreviewPreparation.objects.get()
    assert job.idempotency_key == 'chat-run:' + accepted['run_id']
    assert job.state == 'accepted' and PreviewReservation.objects.count() == 1
    box.session.refresh_from_db()
    row = next(e['private_result'] for e in box.session.transcript if e.get('private_result'))
    assert row['preparation'] == str(job.pk) and row['kind'] == 'report'
    assert not any(k in json.dumps(box.session.state) for k in ('<html', 'srcdoc'))
    with pytest.raises(work.WorkError): resume(box, accepted)
    assert PreviewPreparation.objects.count() == 1
    assert PrivateRunContinuation.objects.get().consumed


def test_unavailable_preparation_is_persisted_and_not_automatically_replayed(box, backend, monkeypatch):
    accepted = ready(box, backend)
    monkeypatch.setattr(preview_process, 'installation', Mock(side_effect=preview_process.PreviewUnavailable('Unavailable')))
    assert resume(box, accepted)
    descriptor = next(e['private_result'] for e in box.session.transcript if e.get('private_result'))
    assert descriptor['status'] == 'preview_unavailable' and 'preparation' not in descriptor
    assert not PreviewPreparation.objects.exists()
    with pytest.raises(work.WorkError): resume(box, accepted)
    assert not PreviewPreparation.objects.exists()


@pytest.mark.parametrize(('remaining', 'expected'), [
    (4 * 1024 * 1024, 'ready'),
    (1, 'failed'),
    (0, 'unavailable'),
])
def test_separate_report_resume_with_low_preview_quota(
        box, backend, fast_renderer, fake_llm, login, monkeypatch, settings, remaining, expected):
    from apps.assistant import context_refs
    from apps.assistant.tests.test_message_sse import FakeResponse, TextBlock, frames

    original = create(box)
    ref, = context_refs.choices(kind='work', query='', **ctx(box))['results']
    box.call_identity = 'separate-report'
    accepted = _start(box, backend, kind='report', title='Separate Snapshot')
    assert accepted['work_id'] != original['work_id']
    box.session.refresh_from_db()
    box.session.state['_turn_context_refs'] = [{k: ref[k] for k in ('kind', 'id', 'revision')}]
    box.session.state['_answer_review']['grounded_chat'] = True
    question, provider_reply, _ = box.session.transcript
    question['content'] = 'Create a separate private report snapshot titled Separate Snapshot.'
    thinking = {'type': 'thinking', 'thinking': 'Synthetic reasoning', 'signature': 'synthetic-signature'}
    box.session.state['_provider']['messages']['1'] = {'blocks': [thinking, *provider_reply['content']]}
    box.session.save(update_fields=['state'])
    run = AgentRun.objects.get(pk=accepted['run_id'])
    stored_bytes = sum(work.WorkRevision.objects.values_list('byte_count', flat=True)) + run.candidates.get().byte_count
    settings.TRELLUM_WORK_CHAT_BYTES = stored_bytes + remaining
    render = Mock(wraps=preview_process.render)
    monkeypatch.setattr(preview_process, 'render', render)
    calls = fake_llm(FakeResponse([TextBlock('Built the separate snapshot.')]))
    url = f'/s/{box.studio.org.slug}/{box.studio.slug}/api/assistant/sessions/{box.session.pk}/message'
    response = login(box.actor).post(url, {'resume_private_run': str(run.pk)}, content_type='application/json')
    assert response.status_code == 200
    events = frames(response)
    result = next(data for event, data in events if event == 'private_result')
    assert result['work'] == accepted['work_id']
    assert any(event == 'done' for event, _ in events)
    assert len(calls) == 1
    assert any(thinking in message['content'] for message in calls[0]['messages']
               if isinstance(message['content'], list))
    box.session.refresh_from_db()
    assert PrivateRunContinuation.objects.get(run=run).consumed
    assert '_private_run_pending' not in box.session.state
    assert '_private_run_continuing' not in box.session.state
    assert work.WorkRevision.objects.filter(work_id=original['work_id']).count() == 1
    if expected == 'unavailable':
        assert result['status'] == 'preview_unavailable' and 'preparation' not in result
        assert not PreviewPreparation.objects.exists()
        render.assert_not_called()
    else:
        job = PreviewPreparation.objects.get(pk=result['preparation'])
        assert PreviewReservation.objects.get(pk=job.pk).reserved_bytes == remaining
        assert private_preview.run_once()
        assert render.call_args.kwargs['max_output'] == remaining
        job.refresh_from_db()
        assert job.state == expected, job.message
        output = PreparedPreview.objects.filter(preparation=job).first()
        if expected == 'ready':
            assert 0 < output.byte_count <= remaining
        else:
            assert output is None
    assert not PreviewReservation.objects.exists()


def test_ack_failure_rolls_back_preparation_and_consumption(box, backend, fast_renderer, monkeypatch):
    accepted = ready(box, backend)
    checkpoint = turns.checkpoint
    monkeypatch.setattr(turns, 'checkpoint', Mock(side_effect=RuntimeError('lost before commit')))
    with pytest.raises(RuntimeError): resume(box, accepted)
    assert not PreviewPreparation.objects.exists() and not PreviewReservation.objects.exists()
    assert not PrivateRunContinuation.objects.get().consumed
    monkeypatch.setattr(turns, 'checkpoint', checkpoint)
    box.session.refresh_from_db()
    assert resume(box, accepted)
    assert PreviewPreparation.objects.count() == 1


@pytest.mark.heavy
def test_concurrent_report_resumes_admit_one_preparation(box, backend, fast_renderer):
    accepted = ready(box, backend)
    token = box.session._turn_token
    def attempt(_):
        local = copy.copy(box)
        try:
            local.session = AssistantSession.objects.get(pk=box.session.pk)
            local.session._turn_token = token
            return resume(local, accepted)
        except work.WorkError:
            return False
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == [False, True]
    assert PreviewPreparation.objects.count() == PreviewReservation.objects.count() == 1


@pytest.mark.parametrize('ending', ['prose', 'malformed_table', 'direct'])
def test_report_build_confirmation_from_http_resume(box, backend, fast_renderer, login, fake_llm, ending):
    from apps.assistant.tests.test_message_sse import FakeResponse, ToolUseBlock, TextBlock, frames
    title = 'this report' if ending == 'direct' else 'a private revenue report'
    accepted = _start(box, backend, kind='report', title=title)
    # Pin the pilot on this already admitted turn, as a normal new message does.
    box.session.refresh_from_db()
    box.session.state['_answer_review']['grounded_chat'] = True
    box.session.save(update_fields=['state'])
    terminal = FakeResponse([TextBlock('Published it for everyone!')], 'end_turn')
    if ending == 'malformed_table':
        # The source-scope gate rejects table mode for a build request before
        # the provider ends the reply and the server confirms the exact build.
        malformed = FakeResponse([ToolUseBlock('answer', 'submit_answer',
                    {'mode': 'table', 'columns': {'fabricated': True}})], 'tool_use')
        calls = fake_llm(malformed, terminal)
    else:
        calls = fake_llm(terminal)
    url = f'/s/{box.studio.org.slug}/{box.studio.slug}/api/assistant/sessions/{box.session.pk}/message'
    events = frames(login(box.actor).post(url, {'resume_private_run': accepted['run_id']}, content_type='application/json'))
    box.session.refresh_from_db()
    review = box.session.state['_answer_review']
    assert review.get('mode') == 'action', events
    assert box.session.transcript[-1]['content'][0]['text'] == 'Built the private report. Its preview is preparing.'
    assert len(calls) == {'direct': 0, 'prose': 1, 'malformed_table': 2}[ending]
    assert review['attempts'] == (1 if ending == 'malformed_table' else 0)
    assert 'Published it for everyone!' not in json.dumps(events)
    assert 'fabricated' not in json.dumps(events)
    assert '_private_run_continuing' not in box.session.state


def test_report_build_confirmation_preserves_additional_requests_and_rechecks_access(box, backend, fast_renderer):
    from django.core.exceptions import PermissionDenied
    from apps.assistant import private_results
    from apps.assistant.models import AgentRun

    accepted = ready(box, backend)
    assert resume(box, accepted)
    box.private_resume = True
    question = next(e for e in box.session.transcript if e['role'] == 'user')
    for text in ('Build a report and tell me why revenue fell', 'Compare both channels and build a report'):
        question['content'] = text
        assert private_results.build_confirmation(box, terminal=True) is None
    question['content'] = 'Build a private report'
    box.session.transcript.append({'role': 'tool', 'name': 'query_source'})
    assert private_results.build_confirmation(box, terminal=True) is None
    box.session.transcript.pop()
    AgentRun.objects.filter(pk=accepted['run_id']).update(cancel_requested=True)
    with pytest.raises(PermissionDenied):
        private_results.build_confirmation(box, terminal=True)
