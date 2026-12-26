"""Regression coverage for the opt-in Anthropic client context projection."""
from copy import deepcopy

import pytest

from serein.api.settings import ModelEntry
from serein.chat_context import ClientContext
from serein.model_runtime import request_for


MODEL = {'model': 'synthetic-sonnet', 'base_url': 'http://127.0.0.1/v1',
         'protocol': 'anthropic', 'api_key': 'synthetic',
         'prompt_cache': 'anthropic-explicit'}


def host(text):
    return {'role': 'system', 'name': 'orbis_host_data_v1', 'content': text}


def user(text):
    return {'role': 'user', 'content': text}


def text_of(message):
    content = message['content']
    return content if isinstance(content, str) else ''.join(
        block.get('text', '') for block in content if isinstance(block, dict))


def wire(messages, mode='late-system', **options):
    return request_for({**MODEL, 'anthropic_system_layout': mode, **options},
                       {'messages': messages})[2]


def test_three_modes_keep_original_request():
    messages = [
        {'role': 'system', 'content': 'Fixed instructions'},
        host('<orbis_user_message_time>old</orbis_user_message_time>'),
        user('old question ' * 3000),
        {'role': 'assistant', 'content': 'old answer ' * 3000},
        {'role': 'system', 'content': 'keyword worldbook'},
        host('<orbis_user_message_time>new</orbis_user_message_time>'),
        user('new question'),
    ]
    original = deepcopy(messages)
    legacy = wire(messages, 'legacy')
    known = wire(messages, 'host-data')
    late = wire(messages, anthropic_cache_tail_tokens=0)
    assert 'old</orbis_user_message_time>' in legacy['system'][0]['text']
    assert 'keyword worldbook' in known['system'][0]['text']
    assert late['system'][0]['text'] == 'Fixed instructions'
    assert 'old</orbis_user_message_time>' in text_of(late['messages'][0])
    assert 'keyword worldbook' in text_of(late['messages'][-1])
    assert 'new</orbis_user_message_time>' in text_of(late['messages'][-1])
    assert marked(late) == []
    assert messages == original


def test_stable_timestamps_across_turns_with_worldbook():
    history = [{'role': 'system', 'content': 'Fixed instructions'},
               host('time one'), user('first'),
               {'role': 'assistant', 'content': 'reply one'}]
    first = wire(history + [{'role': 'system', 'content': 'book A'},
                            host('time two'), user('second')])
    second = wire(history + [host('time two'), user('second'),
                             {'role': 'assistant', 'content': 'reply two'},
                             {'role': 'system', 'content': 'book B'},
                             host('time three'), user('third')])
    assert first['system'] == second['system']
    assert first['messages'][:2] == second['messages'][:2]
    assert 'time two' in text_of(second['messages'][2])
    assert 'book A' not in text_of(second['messages'][2])
    assert 'book B' in text_of(second['messages'][-1])


def test_tool_sequence_and_thinking_config_are_preserved():
    messages = [{'role': 'system', 'content': 'Fixed'},
                host('time'), user('question'),
                {'role': 'assistant', 'content': '', 'tool_calls': [
                    {'id': 'call_1', 'type': 'function',
                     'function': {'name': 'lookup', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'result'}]
    body = request_for({**MODEL, 'anthropic_system_layout': 'late-system'},
                       {'messages': messages, 'thinking': {'type': 'enabled', 'budget_tokens': 1024}})[2]
    assert body['thinking'] == {'type': 'enabled', 'budget_tokens': 1024}
    assert body['messages'][-2]['content'][-1]['type'] == 'tool_use'
    assert body['messages'][-1]['content'][0]['type'] == 'tool_result'
    assert body['messages'][-1]['content'][0]['tool_use_id'] == 'call_1'


def test_native_tool_result_is_not_dropped_or_promoted_to_system():
    messages = [
        {'role':'assistant', 'content':'', 'tool_calls':[
            {'id':'call_1','type':'function','function':{'name':'lookup','arguments':'{}'}}]},
        host('tool continuation time'),
        {'role':'user','content':[
            {'type':'tool_result','tool_use_id':'call_1','content':'result'}]},
    ]
    body = wire(messages)
    assert 'system' not in body
    assert body['messages'][-1]['content'][0] == {
        'type':'tool_result','tool_use_id':'call_1','content':'result'}
    assert body['messages'][-1]['content'][1] == {
        'type':'text',
        'text':'<serein_client_host_data>\ntool continuation time\n</serein_client_host_data>',
    }


def marked(body):
    return [i for i, message in enumerate(body['messages'])
            if isinstance(message['content'], list)
            for block in message['content'] if 'cache_control' in block]


@pytest.mark.parametrize('length, expected', [
    (4, []), (5, [0]), (23, [0, 18]), (25, [20]), (27, [20, 22]), (47, [40, 42]),
])
def test_explicit_anchor_and_progress_are_independent_of_dynamic_tail(length, expected):
    history = [{'role': 'user' if i % 2 == 0 else 'assistant', 'content': str(i)}
               for i in range(length - 1)]
    for size, reserve in [(1, 4000), (6000, 0)]:
        messages = [{'role': 'system', 'content': 'fixed ' * 3000}, *history,
                    {'role': 'system', 'content': 'book ' * size}, host('time'), user('now')]
        model = {**MODEL, 'anthropic_system_layout': 'late-system',
                 'prompt_cache_ttl': '1h', 'anthropic_cache_tail_tokens': reserve}
        body = request_for(model, {'messages': messages, 'tools': [
            {'type': 'function', 'function': {'name': 'lookup', 'parameters': {'type': 'object'}}}
        ]})[2]
        assert 'cache_control' not in body
        assert marked(body) == expected
        blocks = body['system'] + body['tools'] + [
            block for row in body['messages'] if isinstance(row['content'], list)
            for block in row['content']]
        assert [b['cache_control'] for b in blocks if 'cache_control' in b] == [
            {'type': 'ephemeral', 'ttl': '1h'}] * (2 + len(expected))


@pytest.mark.parametrize('target', [
    {'type': 'text', 'text': 'answer'}, {'type': 'tool_use', 'input': {}},
    {'type': 'tool_result', 'content': 'result'},
])
def test_explicit_fallback_and_stale_markers(target):
    invalid = [{'type': 'thinking'}, {'type': 'text', 'text': '  '},
               {'type': 'citation'}, {'type': 'text', 'text': 'quote', 'citations': [{}]},
               {'type': 'image'}, {'type': 'document'}]
    messages = [user('short') for _ in range(26)]
    messages[19]['content'] = [deepcopy(target), *deepcopy(invalid)]
    messages[20]['content'] = invalid
    messages[21]['content'] = '  '
    for row in messages[-4:-1]:
        row['content'] = [{'type': 'tool_result', 'cache_control': {'type': 'ephemeral'}}]
    body = {'messages': messages, 'cache_control': {'type': 'ephemeral'}}
    context = ClientContext()
    context._apply_anthropic_prompt_cache(body, MODEL)
    assert marked(body) == []
    body['system'] = 'fixed ' * 3000
    context._apply_anthropic_prompt_cache(body, MODEL)
    assert 'cache_control' not in body
    assert marked(body) == [19]
    assert messages[19]['content'][0]['cache_control'] == {'type': 'ephemeral'}


def test_long_tool_loop_keeps_current_worldbook_outside_cache():
    messages = [{'role': 'system', 'content': 'fixed ' * 3000},
                user('old'), {'role': 'assistant', 'content': 'answer'},
                {'role': 'system', 'content': 'worldbook'}, host('time'), user('now')]
    for i in range(3):
        messages.extend([
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': str(i), 'type': 'function',
                 'function': {'name': 'lookup', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': str(i), 'content': 'result'},
        ])
    body = wire(messages)
    assert 'worldbook' in text_of(body['messages'][2])
    assert marked(body) == [0, 1]


@pytest.mark.parametrize('section', ['system', 'tools', 'messages', 'tool_result'])
def test_automatic_cache_prefers_client_blocks(section):
    marker = {'type': 'ephemeral', 'ttl': '1h'}
    block = {'type': 'text', 'text': 'fixed', 'cache_control': marker}
    if section == 'system':
        body = {'system': [block]}
    elif section == 'tools':
        body = {'tools': [{'name': 'lookup', 'cache_control': marker}]}
    else:
        content = [block] if section == 'messages' else [{'type': 'tool_result', 'content': [block]}]
        body = {'messages': [user(content)]}
    expected = deepcopy(body)
    body['cache_control'] = {'type': 'ephemeral'}
    ClientContext()._apply_anthropic_prompt_cache(body, {'prompt_cache': 'anthropic'})
    assert body == expected


def test_tools_count_toward_prefix_and_auto_mode_is_unchanged():
    body = {'messages': [user('short') for _ in range(6)],
            'tools': [{'name': 'lookup', 'description': 'tool ' * 3000}]}
    auto = deepcopy(body)
    context = ClientContext()
    context._apply_anthropic_prompt_cache(auto, {'prompt_cache': 'anthropic'})
    assert auto == {**body, 'cache_control': {'type': 'ephemeral'}}
    context._apply_anthropic_prompt_cache(body, MODEL)
    assert marked(body) == [0, 1]


def test_default_reserve_and_settings_validation():
    base = dict(id='test', label='test', model='claude', base_url='http://127.0.0.1/v1')
    assert ModelEntry(**base).anthropic_cache_tail_tokens == 4000
    assert ModelEntry(**base, protocol='anthropic', anthropic_system_layout='late-system',
                      anthropic_cache_tail_tokens=0).anthropic_cache_tail_tokens == 0
    with pytest.raises(ValueError):
        ModelEntry(**base, anthropic_system_layout='late-system')
    with pytest.raises(ValueError):
        ModelEntry(**base, protocol='anthropic', anthropic_cache_tail_tokens=-1)
