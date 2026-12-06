"""Offline structured provider errors: real SDK HTTP parsing and safe Chat stops."""
import json
from dataclasses import replace

import anthropic
import httpx
import openai
import pytest

from apps.assistant import llm
from apps.assistant.transport import normalize_error
from apps.assistant.tests.test_provider_runtime import CONFIG, Toolbox, response, tool

SECRET = '__HOSTILE_PRIVATE_CREDENTIAL_PROMPT_REASONING__'
QUOTA = ['insufficient_quota', 'credit_balance_exhausted',
         'organization_spend_limit_exceeded', 'project_spend_limit_exceeded',
         'organization_usage_limit_exceeded']


def sdk_error(body, status=429):
    request = httpx.Request('POST', 'https://synthetic.invalid/v1')
    cls = {429: openai.RateLimitError, 401: openai.AuthenticationError,
           403: openai.PermissionDeniedError, 404: openai.NotFoundError,
           500: openai.InternalServerError}.get(status, openai.BadRequestError)
    return cls(SECRET, response=httpx.Response(status, request=request), body=body)


@pytest.mark.parametrize('body', [*({'code': code, 'type': 'insufficient_quota'} for code in QUOTA),
                                {'type': 'insufficient_quota'}, {'code': None, 'type': 'insufficient_quota'}])
def test_quota_fields_are_allowlisted(body, caplog):
    error = sdk_error({**body, 'message': SECRET, 'param': SECRET, 'extra': SECRET})
    assert normalize_error(error).kind == 'quota'
    event = llm._provider_error(error, 'https://user:password@synthetic.invalid/v1')
    assert event['code'] == 'provider' and 'administrator' in event['message']
    assert 'Try again' not in event['message']
    assert SECRET not in json.dumps(event) + caplog.text
    assert 'password' not in event['detail']


@pytest.mark.parametrize('body', [None, '', [], {}, {'code': 'rate_limit_exceeded'},
    {'code': 'slow_down', 'type': 'rate_limit_error'}, {'code': 'unknown', 'type': 'insufficient_quota'},
    {'code': [], 'type': 'insufficient_quota'}, {'code': {}, 'type': 'insufficient_quota'},
    {'code': 5, 'type': 'insufficient_quota'}, {'code': 'x' * 10000, 'type': SECRET},
    {'code': SECRET, 'type': SECRET, 'message': 'insufficient_quota'},
    {'error': {'code': 'insufficient_quota'}}, {'type': ['insufficient_quota']},
    {'code': 'INSUFFICIENT_QUOTA'}, {'code': ' insufficient_quota'}])
def test_unknown_malformed_and_foreign_bodies_keep_status_fallback(body):
    assert normalize_error(sdk_error(body)).kind == 'rate_limit'


@pytest.mark.parametrize('status,kind', [(401, 'authentication'), (403, 'authentication'),
    (400, 'unsupported'), (404, 'unsupported'), (422, 'unsupported'), (500, 'server')])
def test_status_categories_do_not_become_billing_claims(status, kind):
    assert normalize_error(sdk_error({'code': 'insufficient_quota'}, status)).kind == kind


def test_other_sdk_and_connection_protocol_regressions():
    request = httpx.Request('POST', 'https://synthetic.invalid')
    error = anthropic.RateLimitError(SECRET, response=httpx.Response(429, request=request),
                                    body={'code': 'insufficient_quota'})
    assert normalize_error(error).kind == 'rate_limit'
    assert normalize_error(openai.APIConnectionError(request=request)).kind == 'connection'
    assert normalize_error(httpx.RemoteProtocolError('peer closed connection')).kind == 'connection'
    assert normalize_error(httpx.ReadError('stream reset')).kind == 'connection'
    assert normalize_error(openai.APIError(SECRET, request=request, body={'type': 'server_error', 'code': 'server_error'})).kind == 'server'
    assert normalize_error(openai.APIError(SECRET, request=request, body={'type': 'rate_limit_error', 'code': 'rate_limit_exceeded'})).kind == 'rate_limit'
    assert normalize_error(openai.APIError(SECRET, request=request, body={'code': 'insufficient_quota'})).kind == 'quota'
    assert normalize_error(RuntimeError(SECRET)).kind == 'protocol'
    messages = [llm._provider_error(error)['message'] for error in [
        sdk_error({'code': 'insufficient_quota'}), sdk_error({}, 401), sdk_error({}, 404),
        sdk_error({}), sdk_error({}, 500), openai.APIConnectionError(request=request), RuntimeError(SECRET)]]
    assert len(set(messages)) == 7 and SECRET not in json.dumps(messages)


@pytest.mark.parametrize('api', ['responses', 'chat_completions'])
@pytest.mark.parametrize('code,status,kind', [*[(c, 429, 'quota') for c in QUOTA],
    ('rate_limit_exceeded', 429, 'rate_limit'), ('slow_down', 429, 'rate_limit'),
    ('unknown', 429, 'rate_limit'), ('server_is_overloaded', 503, 'server')])
def test_real_sdk_http_parsing_retry_counts(monkeypatch, api, code, status, kind):
    calls, sleeps = [], []
    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(status, json={'error': {'code': code, 'type': 'insufficient_quota' if kind == 'quota' else SECRET,
                                                     'message': SECRET, 'param': SECRET}})
    monkeypatch.setattr(llm, '_openai_client', lambda config: openai.OpenAI(api_key='synthetic', max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handle))))
    monkeypatch.setattr(llm.time, 'sleep', sleeps.append)
    state, box = {}, Toolbox()
    events = list(llm.stream_turn(replace(CONFIG, openai_api=api), state, 'Synthetic', toolbox=box, system_blocks=[]))
    expected = llm.RETRY_MAX_ATTEMPTS if api == 'chat_completions' and kind in {'rate_limit', 'server'} else 1
    assert len(calls) == expected and len(sleeps) == expected - 1
    assert calls == ['/v1/' + ('responses' if api == 'responses' else 'chat/completions')] * expected
    assert events[-1]['code'] == 'provider' and events[-1]['detail'].startswith(kind + ':')
    assert not box.executed and SECRET not in json.dumps(events) + json.dumps(state)
    if api == 'responses':
        assert state['usage']['cost_usd'] is None


@pytest.mark.parametrize('progress', ['keepalive', 'text_delta', 'response'])
@pytest.mark.parametrize('code', ['insufficient_quota', 'rate_limit_exceeded'])
def test_no_retry_after_progress(monkeypatch, progress, code):
    calls = []
    def adapter(*args, **kwargs):
        calls.append(1)
        yield response([tool()]) if progress == 'response' else {'type': progress, 'text': 'Synthetic partial'}
        raise sdk_error({'code': code})
    monkeypatch.setattr(llm, '_adapter', lambda provider: adapter)
    monkeypatch.setattr(llm.time, 'sleep', lambda seconds: pytest.fail('must not retry'))
    state, box = {}, Toolbox()
    events = list(llm.stream_turn(CONFIG, state, 'Synthetic', toolbox=box, system_blocks=[]))
    assert len(calls) == 1 and not box.executed and state['usage']['cost_usd'] is None
    assert events[-1]['code'] == ('cut_off' if progress == 'text_delta' else 'provider')


def test_local_stops_remain_distinct():
    assert llm._turn_limit(3)['code'] == 'turn_limit'
    assert llm._Clock(lambda: 0, 30).expired_event()['code'] == 'deadline'


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('admin', [False, True])
def test_error_event_detail_is_admin_only(login, viewer, org_admin, prefix, assistant_config, monkeypatch, admin):
    def fail(*args, **kwargs):
        raise sdk_error({'code': 'credit_balance_exhausted', 'type': 'insufficient_quota',
                         'message': SECRET, 'param': SECRET})
        yield
    monkeypatch.setattr(llm, '_adapter', lambda provider: fail)
    client = login(org_admin if admin else viewer)
    created = client.post(prefix + '/sessions', data=json.dumps({'purpose': 'workspace'}), content_type='application/json')
    assert created.status_code == 201
    sid = created.json()['id']
    reply = client.post(prefix + f'/sessions/{sid}/message', data=json.dumps({'message': 'Synthetic question', 'purpose': 'workspace'}),
                        content_type='application/json')
    assert reply.status_code == 200
    wire = b''.join(reply.streaming_content).decode()
    assert ('"detail"' in wire) is admin
    assert 'provider account reached a credit, spend, or usage limit' in wire
    assert SECRET not in wire


def test_completed_tool_is_never_reexecuted_after_ambiguous_connection_failure(monkeypatch):
    calls = []
    def adapter(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            yield response([tool()])
        else:
            raise openai.APIConnectionError(request=httpx.Request('POST', 'https://synthetic.invalid'))
    monkeypatch.setattr(llm, '_adapter', lambda provider: adapter)
    monkeypatch.setattr(llm.time, 'sleep', lambda seconds: pytest.fail('must not retry'))
    state, box = {}, Toolbox()
    events = list(llm.stream_turn(CONFIG, state, 'Synthetic', toolbox=box, system_blocks=[]))
    assert len(calls) == 2 and len(box.executed) == 1
    assert state['usage']['cost_usd'] is None and events[-1]['code'] == 'provider'


@pytest.mark.parametrize('api', ['responses', 'chat_completions'])
@pytest.mark.parametrize('body', [None, {}, {'code': None, 'type': None},
    {'code': [], 'type': 'insufficient_quota'}, {'code': {'nested': 'insufficient_quota'}},
    {'code': SECRET, 'type': SECRET, 'message': SECRET, 'param': SECRET},
    {'error': {'code': 'insufficient_quota'}}, {'type': 'insufficient_quota'}])
def test_actual_sdk_preserves_raw_structured_fields_for_normalization(api, body):
    with openai.OpenAI(api_key='synthetic', max_retries=0, http_client=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(429, json={'error': body})))) as client:
        with pytest.raises(openai.RateLimitError) as caught:
            if api == 'responses':
                client.responses.create(model='synthetic', input='Synthetic')
            else:
                client.chat.completions.create(model='synthetic', messages=[{'role': 'user', 'content': 'Synthetic'}])
    expected = 'quota' if body == {'type': 'insufficient_quota'} else 'rate_limit'
    assert normalize_error(caught.value).kind == expected
    assert SECRET not in json.dumps(llm._provider_error(caught.value))


def test_anthropic_stream_multi_chunk_snapshots_do_not_exhaust_frame_budget(monkeypatch):
    from types import SimpleNamespace
    from apps.assistant import transport

    chunks = [f'word{i:04d} ' * 20 for i in range(400)]
    stream_events = []
    running = ''
    for chunk in chunks:
        running += chunk
        stream_events.append(SimpleNamespace(type='content_block_delta', delta=SimpleNamespace(type='text_delta', text=chunk)))
        # SDK emits snapshot-carrying events whose snapshot grows O(N^2) across chunks.
        stream_events.append(SimpleNamespace(type='text', text=chunk, snapshot=running))
        stream_events.append(SimpleNamespace(type='input_json', partial_json='{"a":1}', snapshot={'a': running[:200]}))
    stream_events.append(SimpleNamespace(type='message_stop'))
    final_message = SimpleNamespace(
        content=[SimpleNamespace(
            type='text',
            text=running[:1000],
            model_dump=lambda: {'type': 'text', 'text': running[:1000]},
        )],
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=20,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
        stop_reason='end_turn',
    )

    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            return iter(stream_events)

        def get_final_message(self):
            return final_message

    class FakeAnthropic:
        def __init__(self, **kwargs):
            self.messages = SimpleNamespace(stream=lambda **kw: FakeStream())

    monkeypatch.setattr(llm, '_anthropic_client', lambda config: FakeAnthropic())
    out = list(transport.stream_anthropic(
        CONFIG,
        messages=[{'role': 'user', 'content': 'hi'}],
        system_blocks=[{'type': 'text', 'text': 'sys'}],
        schemas=[],
        max_tokens=1024,
    ))
    assert any(e['type'] == 'response' for e in out)


@pytest.mark.parametrize(('err_type', 'expected_kind'), [
    ('rate_limit_error', 'rate_limit'),
    ('api_error', 'server'),
])
def test_anthropic_sse_200_stream_error_maps_rate_limit_and_server(err_type, expected_kind):
    import anthropic

    req = httpx.Request('POST', 'https://api.anthropic.com/v1/messages')
    resp = httpx.Response(200, request=req)
    err = anthropic.APIStatusError(
        'stream error',
        response=resp,
        body={'type': 'error', 'error': {'type': err_type, 'message': 'boom'}},
    )
    assert normalize_error(err).kind == expected_kind

