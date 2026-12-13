"""Real stream_turn + SDK SSE parsing, with an in-memory HTTP transport only."""
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import openai
import pytest

from apps.assistant import llm, answer_review
from apps.assistant.openai_responses import MAX_BYTES
from apps.assistant.tests.test_provider_runtime import Toolbox
from apps.assistant.tests.test_answer_review import Box, submission

CONFIG = llm.LLMConfig('openai', api_key='fake-key', model='gpt-4o', openai_api='responses')
REASONING = {'type': 'reasoning', 'id': 'rs_private', 'encrypted_content': '__ENCRYPTED_PRIVATE__', 'summary': []}
USAGE = {'input_tokens': 30, 'input_tokens_details': {'cached_tokens': 12},
         'output_tokens': 9, 'output_tokens_details': {'reasoning_tokens': 4}, 'total_tokens': 39}


def call(name='echo', args=None, call_id='call_A', id='fc_A'):
    return dict(type='function_call', id=id, call_id=call_id, name=name, arguments=json.dumps(args or {'value': 'probe'}), status='completed')


def message(text='OK'):
    return dict(type='message', id='msg_A', role='assistant', status='completed',
                content=[dict(type='output_text', text=text, annotations=[])])


def events(output=None, *, status='completed', usage=USAGE, extra=()):
    output = [message()] if output is None else output
    result = [dict(type='response.created', response=dict(id='resp_A', status='in_progress'))]
    for i, item in enumerate(output):
        result.append(dict(type='response.output_item.added', output_index=i, item={**item, 'status': 'in_progress'}))
        if item['type'] == 'function_call':
            args = item['arguments']
            result.extend(dict(type='response.function_call_arguments.delta', item_id=item['id'], output_index=i, delta=p)
                          for p in (args[:4], args[4:]))
            result.append(dict(type='response.function_call_arguments.done', item_id=item['id'], output_index=i, arguments=args))
        elif item['type'] == 'message':
            for part in item['content']:
                if part['type'] == 'output_text':
                    result.append(dict(type='response.output_text.delta', item_id=item['id'], output_index=i, content_index=0, delta=part['text']))
        result.append(dict(type='response.output_item.done', output_index=i, item=item))
    result.extend(extra)
    result.append(dict(type='response.' + status, response=dict(id='resp_A', status=status, output=output, usage=usage,
                                                               incomplete_details={'reason': 'max_output_tokens'} if status == 'incomplete' else None)))
    return result


def sdk(monkeypatch, replies):
    requests, closed = [], []
    replies = iter(replies)
    class Body(httpx.SyncByteStream):
        def __init__(self, payload):
            self.payload = payload
        def __iter__(self):
            for event in self.payload:
                yield ('event: ' + event['type'] + '\ndata: ' + json.dumps(event) + '\n\n').encode()
        def close(self):
            closed.append(True)
    def handle(request):
        assert str(request.url) == 'https://api.openai.com/v1/responses'
        payload = json.loads(request.content)
        requests.append(payload)
        response = next(replies)
        if callable(response):
            response = response(payload)
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Body(response))
    def client(config):
        return openai.OpenAI(api_key=config.api_key, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(llm, '_openai_client', client)
    return requests, closed


def run(state=None, toolbox=None, text='Read synthetic data', **kwargs):
    state = {} if state is None else state
    box = Toolbox() if toolbox is None else toolbox
    result = list(llm.stream_turn(CONFIG, state, text, toolbox=box, system_blocks=[{'text': 'Read only.'}], **kwargs))
    return result, state, box


def test_sdk_multi_tool_roundtrip_usage_private_reasoning_and_followup(monkeypatch):
    requests, closed = sdk(monkeypatch, [events([REASONING, call(), call(call_id='call_B', id='fc_B')]), events(), events()])
    result, state, box = run(remaining=lambda: 30)
    assert result[-1]['type'] == 'done' and len(box.executed) == 2
    assert requests[0]['store'] is False and requests[0]['include'] == ['reasoning.encrypted_content']
    assert requests[0]['max_output_tokens'] == 4096
    assert requests[0]['tools'][0]['name'] == 'echo' and requests[0]['tools'][0]['strict'] is False
    assert REASONING in requests[1]['input']
    outputs = [i for i in requests[1]['input'] if i.get('type') == 'function_call_output']
    assert [i['call_id'] for i in outputs] == ['call_A', 'call_B']
    assert all(i['output'] == 'synthetic result' for i in outputs)
    usage = next(e for e in result if e['type'] == 'usage')
    assert (usage['input_tokens'], usage['cache_read'], usage['output_tokens']) == (18, 12, 9)
    result2, _, _ = run(state=state, toolbox=box, text='Explain that again')
    assert result2[-1]['type'] == 'done' and REASONING in requests[2]['input']
    assert '__ENCRYPTED_PRIVATE__' not in json.dumps(result + result2) + json.dumps(state['transcript'])
    assert len(closed) == 3


def test_answer_review_and_followup_use_actual_stream_turn(monkeypatch):
    box = Box()
    def submit(payload):
        entry = next(e for e in state['transcript'] if e.get('role') == 'tool')
        return events([REASONING, call('submit_answer', submission(entry), 'submit_call', 'fc_submit')])
    query = {'source_id': 1, 'sql': 'SELECT 42 AS value'}
    requests, _ = sdk(monkeypatch, [events([REASONING, call(box.entry['name'], query, 'evidence-call')]), submit, submit])
    state = {}
    result, state, _ = run(state=state, toolbox=box)
    assert result[-1]['type'] == 'done' and state['_answer_review']['status'] == 'accepted'
    assert '42' in ''.join(e.get('text', '') for e in result)
    result2, _, _ = run(state=state, toolbox=box, text='Explain that observation again')
    assert result2[-1]['type'] == 'done' and state['_answer_review']['status'] == 'accepted'
    replay = requests[2]['input']
    assert any(i.get('type') == 'function_call_output' and i['call_id'] == 'submit_call' for i in replay)
    assert any(i.get('type') == 'function_call' and '42' in i['arguments'] for i in replay)
    assert '__ENCRYPTED_PRIVATE__' not in json.dumps(result + result2) + json.dumps(answer_review.visible_transcript(state['transcript']))


@pytest.mark.parametrize('status', ['incomplete', 'failed'])
def test_terminal_failure_is_metered_never_executes_or_replays(monkeypatch, status):
    requests, closed = sdk(monkeypatch, [events([call()], status=status)])
    result, state, box = run()
    assert result[-1]['type'] == 'error' and box.executed == [] and len(requests) == 1
    if status == 'incomplete':
        assert 'output token limit' in result[-1]['detail']
    assert state['usage']['output_tokens'] == 9 and len(closed) == 1


def test_refusal_is_sanitized_metered_and_tools_withheld(monkeypatch):
    refusal = message()
    refusal['content'] = [{'type': 'refusal', 'refusal': '__RAW_PRIVATE_REFUSAL__'}]
    requests, _ = sdk(monkeypatch, [events([call(), refusal])])
    result, state, box = run()
    assert result[-1]['type'] == 'error' and box.executed == [] and len(requests) == 1
    assert '__RAW_PRIVATE_REFUSAL__' not in json.dumps(result) + json.dumps(state)
    assert state['usage']['output_tokens'] == 9


def test_required_tool_mapping(monkeypatch):
    requests, _ = sdk(monkeypatch, [events([call()])])
    result, _, box = run(force_tool='echo', max_turns=1)
    assert requests[0]['tool_choice'] == {'type': 'function', 'name': 'echo'}
    assert len(box.executed) == 1


@pytest.mark.parametrize('fault', ['truncated', 'oversized', 'unknown_tool', 'malformed', 'nested_arguments', 'missing_usage'])
def test_protocol_and_budget_failures_never_execute(monkeypatch, fault):
    reply = events([call()])
    config = CONFIG
    if fault == 'truncated':
        reply.pop()
    elif fault == 'oversized':
        reply = events([dict(REASONING, encrypted_content='x' * (MAX_BYTES + 1)), call()])
    elif fault == 'unknown_tool':
        reply = events([call(name='publish')])
    elif fault == 'malformed':
        reply = events([dict(call(), arguments='{bad')])
    elif fault == 'nested_arguments':
        reply = events([dict(call(), arguments='[' * 2000 + '0' + ']' * 2000)])
    elif fault == 'missing_usage':
        reply = events([call()], usage=None)
        config = replace(CONFIG, budgeted=True)
    requests, closed = sdk(monkeypatch, [reply])
    box, state = Toolbox(), {}
    result = list(llm.stream_turn(config, state, 'Read', toolbox=box, system_blocks=[]))
    assert result[-1]['type'] == 'error' and not box.executed and len(requests) == len(closed) == 1
    if fault in {'unknown_tool', 'malformed', 'nested_arguments'}:
        usage = next(event for event in result if event['type'] == 'usage')
        assert (usage['input_tokens'], usage['cache_read'], usage['output_tokens']) == (18, 12, 9)
        assert usage['cost_delta_usd'] > 0 and state['usage']['cost_usd'] > 0


def test_protocol_change_rejects_private_lineage_before_network(monkeypatch):
    requests, _ = sdk(monkeypatch, [events([REASONING, call()]), events()])
    _, state, box = run()
    result = list(llm.stream_turn(replace(CONFIG, openai_api='chat_completions'), state, 'Continue', toolbox=box, system_blocks=[]))
    assert result[-1]['code'] == 'new_conversation' and len(requests) == 2


def test_connection_qualification_uses_selected_api_only(monkeypatch):
    requests, _ = sdk(monkeypatch, [events([REASONING, call('connection_probe', {'value': 'probe'})]), events(), events([call('connection_probe', {'value': 'probe'})])])
    result = llm.check_connection(CONFIG)
    assert result['ok'] and all(c['ok'] for c in result['checks'].values())
    assert result['protocol'] == 'responses' and result['tested_model'] == 'gpt-4o'
    assert len(requests) == 3


def test_catalog_does_not_infer_support_from_model_prefix(monkeypatch):
    models = ['text-embedding-3-small', 'gpt-4o-search-preview', 'o3-pro', 'gpt-4o', 'my-custom-alias']
    monkeypatch.setattr(llm, '_openai_client', lambda config: SimpleNamespace(models=SimpleNamespace(list=lambda **kw: [SimpleNamespace(id=i) for i in models])))
    entries = llm.list_models(CONFIG)
    assert [e['id'] for e in entries] == ['gpt-4o', 'my-custom-alias']
    assert all(e['protocol'] == 'responses' and not e['tested'] for e in entries)
    assert 'o3-pro' not in [e['id'] for e in llm.list_models(replace(CONFIG, openai_api='chat_completions'))]


def test_rejected_prose_retains_native_reasoning_for_review_retry(monkeypatch):
    requests, _ = sdk(monkeypatch, [events([REASONING, message('__PRIVATE_DRAFT__')]),
        events([call('submit_answer', {'mode': 'help', 'text': 'Ask about your synthetic reports.'})])])
    result, state, _ = run(toolbox=Box())
    assert result[-1]['type'] == 'done' and REASONING in requests[1]['input']
    assert any(i.get('type') == 'message' and i['content'][0]['text'] == '__PRIVATE_DRAFT__' for i in requests[1]['input'])
    assert '__PRIVATE_DRAFT__' not in json.dumps(result) + json.dumps(answer_review.visible_transcript(state['transcript']))


def test_reasoning_keepalive_deadline_closes_stream_and_client(monkeypatch):
    requests, closed = sdk(monkeypatch, [events([REASONING, call()])])
    count = 0
    def remaining():
        nonlocal count
        count += 1
        return 0 if count > 8 else 30
    result, _, box = run(remaining=remaining, deadline_s=30)
    assert result[-1]['code'] == 'deadline' and not box.executed and len(requests) == len(closed) == 1


def test_uncertain_server_failure_is_not_automatically_replayed(monkeypatch):
    calls = []
    def fail(request):
        calls.append(request)
        return httpx.Response(500, json={'error': {'message': '__PRIVATE_ERROR__'}})
    monkeypatch.setattr(llm, '_openai_client', lambda config: openai.OpenAI(api_key='fake-key', max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(fail))))
    result, _, box = run()
    assert len(calls) == 1 and result[-1]['type'] == 'error' and not box.executed
    assert '__PRIVATE_ERROR__' not in json.dumps(result)


def test_private_lineage_is_byte_bounded_without_silent_truncation(monkeypatch):
    opaque = dict(REASONING, encrypted_content='opaque' * 30000)
    requests, _ = sdk(monkeypatch, [events([opaque, call()])] * 3)
    result, state, box = run()
    assert result[-1]['code'] == 'new_conversation' and len(requests) == 3
    assert len(box.executed) == 2 and state['_continuation_error'] is True
    assert '_provider' in state
    assert len(json.dumps(state['_provider'], ensure_ascii=True).encode()) <= 524288
    assert state['usage']['output_tokens'] == 27
    later, _, _ = run(state=state, toolbox=box)
    assert later[-1]['code'] == 'new_conversation' and len(requests) == 3


@pytest.mark.django_db
def test_responses_native_items_stay_private_on_session_and_export(login, viewer, org_admin, org, studio_tree, prefix):
    from apps.assistant.models import AssistantSession
    state = {'transcript': [{'role': 'user', 'content': 'Read synthetic data'}],
             '_provider': {'identity': llm._connection_identity(CONFIG),
                           'messages': {'0': {'responses_items': [REASONING, call()]}}}}
    session = AssistantSession.objects.create(user=viewer, org=org, studio=studio_tree, state=state)
    for response in [login(viewer).get(f'{prefix}/sessions/{session.pk}'),
                     login(viewer).get(f'{prefix}/sessions'),
                     login(org_admin).get(f'/orgs/{org.slug}/settings/members/{viewer.pk}/export.json')]:
        assert response.status_code == 200
        assert '__ENCRYPTED_PRIVATE__' not in response.content.decode()
        assert 'responses_items' not in response.content.decode()
    session.refresh_from_db()
    assert session.state['_provider']['messages']['0']['responses_items'][0] == REASONING


def test_completed_function_call_accepts_optional_native_id_and_status(monkeypatch):
    reply = events([call()])
    for event in reply:
        item = event.get('item')
        if item and item.get('type') == 'function_call':
            item.pop('id', None)
            item.pop('status', None)
    # output_item.done and the final response share the same source object.
    requests, _ = sdk(monkeypatch, [reply, events()])
    result, _, box = run()
    assert result[-1]['type'] == 'done' and len(box.executed) == 1
    replay = next(i for i in requests[1]['input'] if i.get('type') == 'function_call')
    assert 'id' not in replay and replay['call_id'] == 'call_A'
