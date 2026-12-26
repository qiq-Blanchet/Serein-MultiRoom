import json

import httpx
import pytest
from fastapi.testclient import TestClient

from test_chat_image_transport import install_transport
from test_public_settings import deployment
from test_responses_api import originals

PATH = '/anthropic/v1/messages'
TOOL = {'name': 'lookup', 'input_schema': {'type': 'object'}}
THINKING = {'type': 'thinking', 'thinking': 'Synthetic thought', 'signature': 'opaque-synthetic-signature'}
CALL = {'type': 'tool_use', 'id': 'toolu_synthetic', 'name': 'lookup', 'input': {}}
TOOL_RESULT = {'type': 'tool_result', 'tool_use_id': CALL['id'], 'content': 'Synthetic tool output', 'is_error': False}
FINAL = {'type': 'text', 'text': 'Final answer'}


def configure_native(client, **options):
    response = client.patch('/v1/settings', json={
        'models': [
            {'id': 'model-a', 'label': 'Native Claude', 'model': 'claude-synthetic',
             'base_url': 'http://127.0.0.1:9999/v1', 'protocol': 'anthropic',
             'api_key': 'synthetic-provider-secret', **options},
            {'id': 'model-b', 'label': 'OpenAI', 'model': 'openai-synthetic',
             'base_url': 'http://127.0.0.1:9999/v1', 'protocol': 'openai',
             'api_key': 'other-synthetic-secret'}],
        'assignments': {'chat': 'model-a'}})
    assert response.status_code == 200, response.text


def answer(content, stop='end_turn'):
    return {'id': 'msg_synthetic', 'model': 'claude-synthetic', 'type': 'message', 'role': 'assistant',
            'content': content, 'stop_reason': stop, 'stop_sequence': None,
            'usage': {'input_tokens': 20, 'output_tokens': 10}}


def test_native_json_keeps_recall_tools_thinking_and_auth_scope(deployment, monkeypatch):
    settings, client = deployment
    configure_native(client)
    native = TestClient(client.app, headers={'x-api-key': 'synthetic'})
    recalls, calls = [], []
    def recall(self, query, **kwargs):
        recalls.append(query)
        return {'context': 'Synthetic recall', 'selected_refs': ['scene:test']}
    monkeypatch.setattr('serein.configured_models.memory_ready', lambda _: True)
    monkeypatch.setattr('serein.application.Services.recall', recall)

    def upstream(request):
        assert request.url.path == '/v1/messages'
        assert request.headers['x-api-key'] == 'synthetic-provider-secret'
        assert request.headers['anthropic-version'] == '2023-06-01'
        sent = json.loads(request.content)
        calls.append(sent)
        assert sent['model'] == 'claude-synthetic'
        assert sent['thinking'] == {'type': 'adaptive'} and sent['output_config'] == {'effort': 'high'}
        assert sent['tools'] == [TOOL] and sent['max_tokens'] == 2048
        assert sent['system'] == [{'type': 'text', 'text': 'System instruction'}]
        assert 'serein' not in sent and 'Synthetic recall' in str(sent['messages'][0])
        return httpx.Response(200, json=answer([THINKING,CALL], 'tool_use') if len(calls) == 1 else answer([FINAL]))
    install_transport(monkeypatch, upstream)
    assert [m['id'] for m in native.get('/anthropic/v1/models').json()['data']] == ['127.0.0.1/Native Claude']
    assert native.get('/v1/models').status_code == 401
    options = {'model': 'model-a', 'system': 'System instruction', 'max_tokens': 2048, 'tools': [TOOL],
               'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'high'},
               'serein': {'memory': True, 'window_id': 'tests'}}
    question = {'role': 'user', 'content': 'What was lunch?'}
    first = native.post(PATH, json={**options, 'messages': [question]})
    assert first.status_code == 200, first.text
    assert first.json() == answer([THINKING,CALL], 'tool_use')
    history = [{'role': 'assistant', 'content': [THINKING, CALL]}, {'role': 'user', 'content': [TOOL_RESULT]}]
    second = native.post('/v1/messages', json={**options, 'messages': [question, *history]})
    assert second.status_code == 200, second.text
    assert second.json() == answer([FINAL])
    assert calls[1]['messages'] == calls[0]['messages'] + history
    assert recalls == ['What was lunch?']
    assert originals(settings) == [('user', 'What was lunch?'), ('assistant', 'Final answer')]
    assert native.post(PATH, json={**options, 'model':'model-b', 'messages':[question]}).status_code == 400
    assert TestClient(client.app).post(PATH, json={**options, 'messages':[question]}).status_code == 401
    assert len(calls) == 2


@pytest.mark.parametrize('terminal', ['complete', 'eof', 'error'])
def test_native_sse_preserves_protocol_and_archives_only_completed(deployment, monkeypatch, terminal):
    settings, client = deployment
    configure_native(client)
    events = [
        {'type': 'message_start', 'message': answer([])},
        {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'thinking', 'thinking': ''}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'thinking_delta', 'thinking': 'Visible '}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'thinking_delta', 'thinking': 'summary'}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'signature_delta', 'signature': 'part-'}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'signature_delta', 'signature': 'two'}},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'redacted_thinking', 'data': 'opaque'}},
        {'type': 'content_block_stop', 'index': 1},
        {'type': 'content_block_start', 'index': 2, 'content_block': {
            'type': 'server_tool_use', 'id': 'srv_1', 'name': 'web_search', 'input': {}}},
        {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json':'{}'}},
        {'type': 'content_block_stop', 'index': 2},
        {'type': 'content_block_start', 'index': 3, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 3, 'delta': {'type': 'text_delta', 'text':'Final answer'}},
        {'type': 'content_block_stop', 'index': 3},
        {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 10}},
    ]
    if terminal == 'complete':
        events.append({'type': 'message_stop'})
    elif terminal == 'error':
        events.append({'type': 'error', 'error': {'message': 'Sensitive upstream error'}})
    wire = ''.join('event: '+e['type']+'\ndata: '+json.dumps(e)+'\n\n' for e in events)
    clients = install_transport(monkeypatch, lambda _: httpx.Response(200, text=wire, headers={'content-type':'text/event-stream'}))
    result = client.post('/v1/messages', json={'messages':[{'role':'user','content':'Question'}],'max_tokens':64,'stream':True})
    assert result.status_code == 200, result.text
    assert '[DONE]' not in result.text and all(c.is_closed for c in clients)
    if terminal == 'complete':
        assert result.text == wire
        assert originals(settings) == [('user','Question'),('assistant','Final answer')]
    else:
        assert 'event: error' in result.text and 'Sensitive upstream error' not in result.text
        assert originals(settings) == []


def test_redacted_only_is_a_completed_response(deployment, monkeypatch):
    _, client = deployment
    configure_native(client)
    result = answer([{'type': 'redacted_thinking', 'data': 'opaque'}])
    install_transport(monkeypatch, lambda _: httpx.Response(200, json=result))
    response = client.post(PATH, json={'messages': [{'role': 'user', 'content': 'Question'}], 'max_tokens': 64})
    assert response.json() == result
    row = client.get('/api/gateway-injections').json()['items'][0]
    assert row['payload']['request_status'] == 'completed'


def test_native_automatic_cache_respects_four_client_markers(deployment, monkeypatch):
    _, client = deployment
    configure_native(client, prompt_cache='anthropic')
    mark = {'cache_control': {'type': 'ephemeral'}}
    block = {'type': 'text', 'text': 'fixed', **mark}
    requests = []
    def upstream(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=answer([FINAL]))
    install_transport(monkeypatch, upstream)
    response = client.post(PATH, json={'system': [block], 'tools': [{**TOOL, **mark}],
        'messages': [{'role': 'user', 'content': [block, block]}], 'max_tokens': 64})
    assert response.status_code == 200
    assert 'cache_control' not in requests[0]
    assert json.dumps(requests[0]).count('"cache_control"') == 4


def test_native_explicit_cache_keeps_signed_history_and_uses_two_breakpoints(deployment, monkeypatch):
    _, client = deployment
    configure_native(client, model='claude-opus-4-6', prompt_cache='anthropic-explicit',
                     prompt_cache_retention='1h')
    old = {'type': 'ephemeral'}
    expected = {**old, 'ttl': '1h'}
    history = [{'role': 'user' if i % 2 == 0 else 'assistant',
                'content': [{'type': 'text', 'text': str(i), 'cache_control': old}]}
               for i in range(27)]
    signed = [THINKING, {'type': 'redacted_thinking', 'data': 'opaque'}, FINAL]
    history[21]['content'] = signed

    def upstream(request):
        body = json.loads(request.content)
        assert 'cache_control' not in body
        assert 'thinking' not in body and 'output_config' not in body
        assert body['tools'][-1]['cache_control'] == body['system'][-1]['cache_control'] == expected
        assert body['messages'][21]['content'] == signed
        markers = [(i, b['cache_control']) for i, row in enumerate(body['messages'])
                   for b in row['content'] if 'cache_control' in b]
        assert markers == [(20, expected), (22, expected)]
        return httpx.Response(200, json=answer(signed))

    install_transport(monkeypatch, upstream)
    response = client.post(PATH, json={'system': 'fixed ' * 3000, 'tools': [TOOL],
                                       'max_tokens': 200, 'cache_control': old, 'messages': history})
    assert response.status_code == 200
    assert response.json() == answer(signed)


def test_native_http_error_is_sanitized(deployment, monkeypatch):
    _, client = deployment
    configure_native(client)
    install_transport(monkeypatch, lambda _: httpx.Response(429, json={'error':{'message':'private upstream text'}}))
    result = client.post(PATH, json={'messages':[{'role':'user','content':'Question'}], 'max_tokens':64})
    assert result.status_code == 502
    assert result.json()['error']['type'] == 'api_error' and 'private upstream text' not in result.text
