"""Model registry transport shared by chat and optional authoring tasks."""
import asyncio
from copy import deepcopy
from time import monotonic
import json
import logging
import re
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5
import httpx
from .chat_context import ClientContext
from .deployment import read_settings, structured_task_model, task_model
from .optional_integrations import codex_runner_enabled
from .timeout_diagnostics import annotate_timeout


logger = logging.getLogger(__name__)


class UpstreamError(ValueError):
    def __init__(self, response):
        super().__init__(f'Upstream returned HTTP {response.status_code}')
        self.response = response


# Providers can echo request data even in a plain-text error. Keep diagnostic
# vocabulary and limits only, never fall back to logging arbitrary prose.
_ERROR_WORDS = frozenset("""
    a an and are as at be between by can cannot do does for from has in is it may must no not of on or
    only please than that the this to was when with without you your
    api bad equal exceed exceeded exceeds expected failed forbidden greater high invalid large less limit limited longer
    low many maximum minimum missing more much operation operations out over overloaded provided range
    received rejected request requests required requires response server service should smaller supplied
    support supported take timeout too unavailable unknown unsupported use value valid error internal gateway
    allowed enable enabled disabled set reduce retry try again rate length long short size seconds minutes
    context window input output completion model messages content text system parameter parameters field
    stream streaming non-streaming true false max_tokens max_output_tokens max_completion_tokens tokens
    thinking budget_tokens tools tool tool_choice tool_use tool_result schema input_schema function type
    non context_length_exceeded redacted
""".split())


def _error_summary(response, model, payload):
    if len(response.content) > 65536:
        return {}
    try:
        data = response.json()
    except (ValueError, RecursionError):
        data = {'message': response.content[:1024].decode('utf-8', 'replace')}
    error = data.get('error', data) if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return {}
    message = error.get('message')
    message = message[:1024] if isinstance(message, str) else ''
    fields = {}
    for key in ('type', 'code'):
        value = error.get(key)
        if (isinstance(value, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}|[0-9]{1,6}', value)
                and not re.search(r'sk_|token_|secret|password|bearer|api_key|[a-z0-9]{24}', value)):
            fields[key] = value
    if type(error.get('code')) is int and 0 <= error['code'] <= 999999:
        fields['code'] = error['code']

    def hide_echo(value, depth=0):
        nonlocal message
        if depth >= 32:
            # An unchecked subtree could contain text echoed by the provider.
            message = ''
            fields.clear()
            return
        if isinstance(value, dict):
            for name, item in value.items():
                if name not in ('role', 'type'):
                    hide_echo(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                hide_echo(item, depth + 1)
        elif isinstance(value, str) and 3 <= len(value) <= 1024:
            message = message.replace(value, '[redacted]')
            for key in ('type', 'code'):
                if fields.get(key) == value:
                    fields.pop(key)

    hide_echo(model.get('api_key'))
    for key in ('messages', 'system', 'instructions', 'input', 'tools', 'tool_choice'):
        hide_echo(payload.get(key))
    message = re.sub(r'(?i)\b(?:bearer|authorization|(?:x-)?api[_ -]?key|token|password|cookie)\b.*|https?://\S+',
                     '[redacted]', ' '.join(message.split()))
    message = re.sub(r"[\w-]+|[^\w .,;:!?()\[\]'<>+=-]+", lambda m: m[0] if m[0].lower() in _ERROR_WORDS
                     or re.fullmatch(r'[0-9]{1,7}', m[0]) else '[redacted]', message)
    if message:
        fields['message'] = re.sub(r'(?:\[redacted\] *)+', '[redacted] ', message).strip()[:300]
    return fields


def log_upstream_http_error(response, model, payload, entry):
    try:
        _log_upstream_http_error(response, model, payload, entry)
    except Exception:
        # Diagnostics must never interrupt transport cleanup or expose exception text.
        return


def _log_upstream_http_error(response, model, payload, entry):
    if not 400 <= response.status_code < 600:
        return

    def kind(value, allowed):
        value = value.get('type') if isinstance(value, dict) else value
        return value if isinstance(value, str) and value in allowed else None

    tools = payload.get('tools')
    limit = payload.get('max_tokens', payload.get('max_output_tokens', payload.get('max_completion_tokens')))
    record = {'entry': entry, 'protocol': model.get('protocol', 'openai'),
              'host': urlsplit(model.get('base_url') or '').hostname, 'model': model.get('model'),
              'stream': bool(payload.get('stream')), 'max_tokens': limit if type(limit) is int else None,
              'thinking.type': kind(payload.get('thinking'), ('enabled', 'disabled', 'adaptive', 'low', 'medium', 'high')),
              'tool_choice': kind(payload.get('tool_choice'), ('auto', 'any', 'none', 'tool', 'function', 'required')),
              'tools_count': len(tools) if isinstance(tools, list) else 0, 'status': response.status_code,
              'error': _error_summary(response, model, payload)}
    logger.warning('upstream_http_error %s', json.dumps(record, separators=(',', ':')))


def safe_upstream_http_error(response):
    """Classify by status only; provider bodies/headers may contain private input."""
    status = response.status_code
    categories = {
        400: ('upstream_invalid_request', 'The upstream rejected the request. Check the configured provider/model supports the submitted inputs and options.'),
        422: ('upstream_validation_error', 'The upstream could not process the request. Check the configured provider/model supports the submitted inputs and options.'),
        401: ('upstream_authentication_error', 'The upstream rejected its configured credentials.'),
        403: ('upstream_permission_error', 'The upstream denied access to the configured model or endpoint.'),
        404: ('upstream_endpoint_not_found', 'The upstream model or endpoint was not found.'),
        413: ('upstream_request_too_large', 'The upstream rejected the request size.'),
        429: ('upstream_rate_limit', 'The upstream rate or quota limit was reached.'),
    }
    category, message = categories.get(status, (
        ('upstream_service_error', 'The upstream service returned an error.') if status >= 500
        else ('upstream_http_error', 'The upstream returned an unsuccessful HTTP response.')))
    # Only request validation statuses are passed through. Authentication and
    # capacity belong to the configured upstream, not to gateway authorization.
    return status if status in (400, 422) else 502, {
        'code': category, 'message': message, 'upstream_status': status}


def non_thinking_options(model):
    """Disable reasoning only through provider/model controls known to support it."""
    base_url = str(model.get('base_url') or '')
    host = (urlsplit(base_url).hostname or '').lower()
    name = str(model.get('model') or '').lower()
    deepseek = 'deepseek' in host or 'deepseek' in name
    if str(model.get('protocol') or 'openai') == 'anthropic':
        return {'reasoning': {'effort': 'none'}} if deepseek else {}
    if 'siliconflow.' in host:
        return {'enable_thinking': False}
    return {'thinking': {'type': 'disabled'}} if deepseek else {}


def deepseek_tool_reasoning_compat(model, payload, *, window_id=''):
    """Fill missing reasoning fields for opted-in tool-history compatibility."""
    if str(model.get('protocol') or 'openai') != 'openai':
        return payload, 0
    identity = ' '.join((str(model.get('model') or ''), str(model.get('base_url') or ''))).lower()
    policy = model.get('reasoning_content_compat', 'auto')
    if policy not in ('auto', 'on') or (policy == 'auto' and 'deepseek' not in identity):
        return payload, 0
    messages = payload.get('messages')
    if not isinstance(messages, list):
        return payload, 0
    has_tools = isinstance(payload.get('tools'), list) and bool(payload['tools'])
    has_tool_history = any(isinstance(message, dict) and message.get('role') == 'assistant'
                           and isinstance(message.get('tool_calls'), list) and message['tool_calls']
                           for message in messages)
    if not (has_tools or has_tool_history):
        return payload, 0
    patched = None
    count = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get('role') != 'assistant':
            continue
        if 'reasoning_content' in message and message['reasoning_content'] is not None:
            continue
        if patched is None:
            patched = deepcopy(messages)
        patched[index]['reasoning_content'] = ''
        count += 1
    if patched is None:
        return payload, 0
    result = {**payload, 'messages': patched}
    logger.info('Gateway added empty reasoning_content compatibility fallback | window=%s messages=%s',
                window_id or 'main', count)
    return result, count


# Chat-only defaults; internal Writer/Persona/embedding jobs keep their own budgets.
ASSUMED_ANTHROPIC_MAX_TOKENS = 64000
DEFAULT_ANTHROPIC_EFFORT = 'high'


class ClaudeThinkingOptionsError(ValueError):
    """Safe client-facing error; never include prompts or provider response bodies."""


def _claude_thinking_family(model):
    """Classify Claude generations, including provider-prefixed upstream IDs.

    Avoid a release-by-release allowlist: 4.6+ and all numbered 5+ generations
    use the same adaptive interface. A date suffix is not a minor version.
    Pre-4.6 and unknown IDs retain the original transport behavior.
    """
    name = str(model.get('model') or '').lower()
    if re.search(r'\bclaude[-_. ]+mythos[-_. ]+preview\b', name):
        return 'adaptive'
    version = re.search(
        r'\bclaude[-_. ]+(?:(?:opus|sonnet|haiku|fable|mythos)[-_. ]+)?'
        r'(\d+)(?:[-_.](\d{1,2})(?!\d))?(?!\d)', name)
    if not version:
        return None
    major, minor = int(version[1]), int(version[2] or 0)
    if major >= 5 or (major == 4 and minor >= 7):
        return 'adaptive'
    if (major, minor) == (4, 6):
        return 'adaptive-46'
    return None


def anthropic_chat_defaults(model, payload):
    """Translate Chat Completions controls without changing explicit effort.

    Native thinking/output_config and output limits take precedence.
    Unsupported settings fail explicitly instead of silently downgrading.
    """
    if model.get('protocol') != 'anthropic':
        return payload
    # An explicit per-model effort mapping replaces the Claude chat defaults.
    if model.get('reasoning_effort_conversion') in ('manual', 'proportional', 'adaptive'):
        return payload
    family = _claude_thinking_family(model)
    if family is None:
        return payload
    result = dict(payload)
    output_limit = next((key for key in ('max_tokens', 'max_completion_tokens', 'max_output_tokens')
                         if key in result), None)
    if output_limit is None:
        result['max_tokens'] = ASSUMED_ANTHROPIC_MAX_TOKENS
    else:
        value = result[output_limit]
        if type(value) is not int or value <= 0:
            raise ClaudeThinkingOptionsError(output_limit + ' must be a positive integer.')
        if output_limit != 'max_tokens':
            result['max_tokens'] = value

    if 'thinking' in result and not isinstance(result['thinking'], dict):
        raise ClaudeThinkingOptionsError('thinking must be an object.')
    if 'output_config' in result and not isinstance(result['output_config'], dict):
        raise ClaudeThinkingOptionsError('output_config must be an object.')

    generic = result.get('reasoning_effort')
    if generic is None and isinstance(result.get('reasoning'), dict):
        generic = result['reasoning'].get('effort')
        if generic is None and result['reasoning'].get('enabled') is False:
            generic = 'none'
    effort = str(generic or '').lower().strip()
    # Only spelling aliases, never a change in thinking intensity.
    effort = {'extra_high':'xhigh', 'extra-high':'xhigh',
              'very_high':'xhigh', 'very-high':'xhigh', 'off':'none'}.get(effort, effort)
    output = deepcopy(result.get('output_config')) if isinstance(result.get('output_config'), dict) else {}
    native_effort = output.get('effort')
    selected = native_effort if native_effort is not None else effort
    if selected == 'xhigh' and family == 'adaptive-46':
        raise ClaudeThinkingOptionsError('Claude 4.6 does not support xhigh effort. Choose high or max, or use a model that supports xhigh.')

    disabled = effort == 'none' or (not effort and result.get('enable_thinking') is False)
    thinking = deepcopy(result['thinking']) if isinstance(result.get('thinking'), dict) else None
    if thinking is None:
        thinking = {'type':'disabled' if disabled else 'adaptive'}
    if thinking.get('type') == 'adaptive':
        # Supported across adaptive Claude generations; explicit omitted wins.
        thinking.setdefault('display', 'summarized')
    result['thinking'] = thinking
    if thinking.get('type') in ('enabled', 'adaptive', 'between_tools'):
        result.pop('temperature', None)
        result.pop('top_p', None)
        result.pop('top_k', None)
    if 'effort' not in output:
        if effort not in ('', 'auto', 'none'):
            # Forward the requested level unchanged. Future/new levels are
            # validated by the actual provider rather than guessed here.
            output['effort'] = effort
        elif thinking.get('type') == 'adaptive':
            output['effort'] = DEFAULT_ANTHROPIC_EFFORT
    if output:
        result['output_config'] = output
    return result


def _thinking_from_effort(model, payload, converted):
    """Opt-in Chat Completions mapping, with caller-supplied thinking taking priority."""
    mode = model.get('reasoning_effort_conversion', 'off')
    if mode not in ('manual', 'proportional', 'adaptive'):
        return
    if 'thinking' in payload or 'thinking' in converted or 'reasoning_effort' not in payload:
        return
    # Keep the requested output limit, sampling controls and tool choices intact.
    effort = payload['reasoning_effort']
    if mode == 'adaptive' and 'effort' in converted.get('output_config', {}):
        effort = converted['output_config']['effort']
    limit = converted['max_tokens']
    budget = None
    reason = None
    if effort not in ('low', 'medium', 'high'):
        reason = 'unsupported_effort'
    elif mode == 'manual':
        budget = {'low': 1024, 'medium': 4096, 'high': 8192}[effort]
    elif mode == 'proportional':
        percent = {'low': 20, 'medium': 50, 'high': 80}[effort]
        budget = max(1024, limit * percent // 100)
    if budget is not None and limit <= budget:
        reason = 'insufficient_max_tokens'
    elif converted.get('tool_choice', {}).get('type') in ('any', 'tool'):
        reason = 'forced_tool_choice'
    elif (payload.get('temperature') is not None and
          (type(payload['temperature']) not in (int, float) or payload['temperature'] != 1)):
        reason = 'incompatible_temperature'
    elif payload.get('top_k') is not None:
        reason = 'incompatible_top_k'
    elif (payload.get('top_p') is not None and
          (type(payload['top_p']) not in (int, float) or not 0.95 <= payload['top_p'] <= 1)):
        reason = 'incompatible_top_p'
    elif converted['messages'] and converted['messages'][-1].get('role') == 'assistant':
        reason = 'assistant_prefill'
    if reason:
        logger.warning('Gateway skipped reasoning_effort conversion | reason=%s', reason)
        return
    if mode == 'adaptive':
        converted['thinking'] = {'type': 'adaptive'}
        converted.setdefault('output_config', {})['effort'] = effort
    else:
        converted['thinking'] = {'type': 'enabled', 'budget_tokens': budget}


def request_for(model, payload, *, window_id='', go_session_id=None, responses=False, map_reasoning_effort=False):
    adapter = ClientContext()
    payload = {**payload, 'model': model['model']}
    payload.pop('reasoning_content_compat', None)
    if not responses:
        payload, _ = deepseek_tool_reasoning_compat(model, payload, window_id=window_id)
    if model.get('protocol') == 'anthropic':
        # The adapter gives explicit max_tokens and max_completion_tokens priority.
        adapter.gateway_cfg['anthropic_max_tokens'] = model.get('anthropic_max_tokens')
        if isinstance(payload.get('thinking'), dict):
            payload['_serein_anthropic_thinking'] = payload['thinking']
        converted = adapter._anthropic_payload_for_upstream(payload, {'upstream': model, 'upstream_model': model['model']})
        if isinstance(payload.get('output_config'), dict):
            converted['output_config'] = deepcopy(payload['output_config'])
        if map_reasoning_effort and not responses:
            _thinking_from_effort(model, payload, converted)
        # Official Haiku 5.5 rejects sampling controls. Keep legacy models and
        # proxy capabilities unchanged instead of guessing from model prefixes.
        if ((urlsplit(str(model.get('base_url') or '')).hostname or '').lower() == 'api.anthropic.com'
                and model['model'] == 'claude-haiku-5-5'):
            for field in ('temperature', 'top_p', 'top_k'):
                converted.pop(field, None)
        if isinstance(payload.get('reasoning'), dict) and (
                'deepseek' in str(model.get('base_url') or '').lower()
                or 'deepseek' in str(model.get('model') or '').lower()):
            converted['reasoning'] = payload['reasoning']
        # JSON schema is material for the authoring task on providers without a
        # compatible response_format. The host still validates the returned JSON.
        if payload.get('response_format'):
            rules = '\nReturn only JSON conforming to this schema: ' + json.dumps(payload['response_format'], ensure_ascii=False)
            system = converted.get('system', '')
            if isinstance(system, str):
                converted['system'] = system + rules
            else:
                converted['system'] = [*system, {'type':'text','text':rules}]
        headers = {'x-api-key': model.get('api_key', ''), 'anthropic-version': model.get('anthropic_version') or '2023-06-01'}
        if model.get('anthropic_beta'):
            headers['anthropic-beta'] = model['anthropic_beta']
        return model['base_url'] + '/messages', headers, converted
    if model.get('protocol') == 'codex':
        headers = {'Authorization': 'Bearer ' + model['api_key']} if model.get('api_key') else {}
        if window_id:
            headers['X-Serein-Window-ID'] = window_id
        return model['base_url'] + '/chat/completions', headers, payload
    if model.get('prompt_cache') == 'openai' and window_id:
        payload.setdefault('prompt_cache_key', window_id)
        if model.get('prompt_cache_retention'):
            payload.setdefault('prompt_cache_retention', model['prompt_cache_retention'])
    if not responses and model.get('prompt_cache') == 'anthropic':
        payload.setdefault('cache_control', adapter._anthropic_cache_control(model))
    headers = {'Authorization': 'Bearer ' + model['api_key']} if model.get('api_key') else {}
    if model.get('opencode_go_session') and go_session_id and model['base_url'] == 'https://opencode.ai/inference/go/openai/v1':
        scope = model.get('upstream_id') or model['base_url']
        headers['x-opencode-session'] = 'ses_' + uuid5(NAMESPACE_URL, json.dumps([scope, go_session_id])).hex
    return model['base_url'] + ('/responses' if responses else '/chat/completions'), headers, payload


def _usage_count(value):
    # Missing and explicitly zero are different; don't invent measurements.
    return value if type(value) is int and value >= 0 else None


def normalize_anthropic_usage(usage):
    """Preserve provider usage and add Chat Completions-compatible counters.

    Anthropic input_tokens excludes both cache reads and cache writes.
    output_tokens already includes thinking; never add it a second time.
    """
    if not isinstance(usage, dict):
        return {}
    normalized = deepcopy(usage)
    fresh = _usage_count(usage.get('input_tokens'))
    read = _usage_count(usage.get('cache_read_input_tokens'))
    write = _usage_count(usage.get('cache_creation_input_tokens'))
    output = _usage_count(usage.get('output_tokens'))
    if fresh is not None:
        normalized['prompt_tokens'] = fresh + (read or 0) + (write or 0)
    if output is not None:
        normalized['completion_tokens'] = output
    if 'prompt_tokens' in normalized and 'completion_tokens' in normalized:
        normalized['total_tokens'] = normalized['prompt_tokens'] + normalized['completion_tokens']
    if read is not None:
        normalized['prompt_tokens_details'] = {
            **(normalized.get('prompt_tokens_details') or {}), 'cached_tokens': read}
    # Preserve the provider's optional thinking count, if actually reported.
    details = usage.get('output_tokens_details')
    if isinstance(details, dict):
        thinking = _usage_count(details.get('thinking_tokens'))
        if thinking is not None:
            normalized['completion_tokens_details'] = {
                **(normalized.get('completion_tokens_details') or {}), 'reasoning_tokens': thinking}
    return normalized


def normalize_response(model, result):
    if model.get('protocol') != 'anthropic':
        return result
    message = ClientContext()._anthropic_response_body_to_openai_message(result)
    if message is None:
        if 'anthropic_max_tokens' in model and isinstance(result, dict) and result.get('stop_reason') == 'max_tokens':
            # Even a stop before the first text block must reach the task as length.
            message = {'role':'assistant', 'content':None}
        else:
            raise ValueError('Upstream returned no assistant message')
    reason = {'end_turn':'stop', 'stop_sequence':'stop', 'tool_use':'tool_calls', 'max_tokens':'length'}.get(result.get('stop_reason'), 'stop')
    usage = result.get('usage', {})
    return {'id':result.get('id',''), 'object':'chat.completion', 'created':int(time.time()), 'model':model['model'],
            'choices':[{'index':0,'message':message,'finish_reason':reason}],
            'usage': normalize_anthropic_usage(usage)}


async def complete(model, payload, *, window_id='', go_session_id=None, responses=False, map_reasoning_effort=False):
    codex = model.get('protocol') == 'codex'
    if codex and not codex_runner_enabled():
        raise RuntimeError('Codex upstreams require SEREIN_ENABLE_CODEX_RUNNER=1')
    url, headers, body = request_for(model, {**payload, 'stream':False}, window_id=window_id,
                                     go_session_id=go_session_id, responses=responses, map_reasoning_effort=map_reasoning_effort)
    timeout=httpx.Timeout(model.get('request_timeout_seconds', 1830 if codex else 120),connect=15,pool=15)
    started=monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=not codex) as client:
            response = await client.post(url, headers=headers, json=body)
            if not response.is_success:
                log_upstream_http_error(response, model, body, 'responses' if responses else 'chat/completions')
                raise UpstreamError(response)
            return response.json() if responses else normalize_response(model, response.json())
    except (httpx.TimeoutException,asyncio.CancelledError) as error:
        annotate_timeout(error,timeout,monotonic()-started)
        raise


class AnthropicStream:
    def __init__(self, model):
        self.model=model; self.identifier=''; self.tools={}; self.next_tool=0
        self.usage = {}
        self.content_blocks = {}
        self.tool_input_json = {}

    def native_content(self):
        blocks = []
        for index in sorted(self.content_blocks):
            block = deepcopy(self.content_blocks[index])
            partial = self.tool_input_json.get(index)
            if partial:
                try:
                    block['input'] = json.loads(partial)
                except (TypeError, ValueError):
                    # An invalid upstream tool payload is not safe to replay as
                    # provider-native content. The normal tool-call path will
                    # still surface it for existing error handling.
                    return []
            blocks.append(block)
        return blocks

    def _remember_content_event(self, event):
        kind = event.get('type')
        index = event.get('index', 0)
        if kind == 'message_start':
            self.content_blocks = {}
            self.tool_input_json = {}
            return
        if kind == 'content_block_start':
            block = event.get('content_block')
            if isinstance(block, dict):
                self.content_blocks[index] = deepcopy(block)
                if block.get('type') == 'tool_use':
                    self.tool_input_json[index] = ''
            return
        if kind != 'content_block_delta' or index not in self.content_blocks:
            return
        block = self.content_blocks[index]
        value = event.get('delta', {})
        typ = value.get('type')
        if typ == 'text_delta' and block.get('type') == 'text':
            block['text'] = str(block.get('text') or '') + str(value.get('text') or '')
        elif typ == 'thinking_delta' and block.get('type') == 'thinking':
            block['thinking'] = str(block.get('thinking') or '') + str(value.get('thinking') or '')
        elif typ == 'signature_delta' and block.get('type') == 'thinking':
            block['signature'] = str(block.get('signature') or '') + str(value.get('signature') or '')
        elif typ == 'input_json_delta' and block.get('type') == 'tool_use':
            self.tool_input_json[index] = self.tool_input_json.get(index, '') + str(value.get('partial_json') or '')

    def convert(self, event):
        self._remember_content_event(event)
        kind=event.get('type'); delta={}; finish=None; usage=None
        index=event.get('index',0)
        if kind=='error':
            return {'error': {'message':'Upstream streaming error','type':'upstream_error'}}
        if kind=='message_start':
            message=event.get('message',{});self.identifier=message.get('id','');delta={'role':'assistant'};usage=message.get('usage')
        elif kind=='content_block_start':
            block=event.get('content_block',{});typ=block.get('type')
            if typ=='tool_use':
                self.tools[index]=self.next_tool;self.next_tool+=1
                delta={'tool_calls':[{'index':self.tools[index],'id':block['id'],'type':'function','function':{'name':block['name'],'arguments':''}}]}
            elif typ=='text':delta={'content':block.get('text','')}
            elif typ in ('thinking','redacted_thinking'):
                detail=ClientContext._anthropic_thinking_block_to_reasoning_detail(block,index=index)
                delta={'reasoning_details':[detail]} if detail else {}
                if typ=='thinking' and block.get('thinking'):
                    delta['reasoning_content']=block['thinking']
        elif kind=='content_block_delta':
            value=event.get('delta',{});typ=value.get('type')
            if typ=='text_delta':delta={'content':value.get('text','')}
            elif typ=='input_json_delta':
                # Provider tools also stream JSON but have no Chat tool-call index.
                if index not in self.tools:
                    return None
                delta={'tool_calls':[{'index':self.tools[index],'function':{'arguments':value.get('partial_json','')}}]}
            elif typ in ('thinking_delta','signature_delta'):
                delta={'reasoning_details':[{'type':'reasoning.text','format':'anthropic-claude-v1','index':index,
                    **({'text':value.get('thinking','')} if typ=='thinking_delta' else {'signature':value.get('signature','')})}]}
                if typ=='thinking_delta' and value.get('thinking'):
                    delta['reasoning_content']=value['thinking']
        elif kind=='message_delta':
            finish={'tool_use':'tool_calls','max_tokens':'length'}.get(event.get('delta',{}).get('stop_reason'),'stop');usage=event.get('usage')
        else:return None
        result={'id':self.identifier,'object':'chat.completion.chunk','created':int(time.time()),'model':self.model,
                'choices':[{'index':0,'delta':delta,'finish_reason':finish}]}
        if isinstance(usage, dict):
            # message_delta counters are cumulative, not incremental. Keep
            # fields from message_start when a later event omits them.
            if kind == 'message_start':
                self.usage = {}
            for key, value in usage.items():
                if value is None:
                    continue
                if isinstance(value, dict) and isinstance(self.usage.get(key), dict):
                    self.usage[key] = {**self.usage[key], **deepcopy(value)}
                else:
                    self.usage[key] = deepcopy(value)
            result['usage'] = normalize_anthropic_usage(self.usage)
        return result


class TaskClient:
    """Small completion interface expected by the retained optional jobs."""
    def __init__(self, database, task):
        self.database=database;self.task=task;self.chat=SimpleNamespace(completions=self)

    async def create(self, **payload):
        model = (structured_task_model(read_settings(self.database), self.task) if self.task == 'relations'
                 else task_model(self.database, self.task))
        if not model:raise ValueError('Select a model for '+self.task)
        extra = payload.pop('extra_body', None)
        if extra:
            payload.update(extra)
        if self.task == 'persona':
            # The retained Persona engine carries a legacy generic thinking
            # option. Replace it with only the control supported by this
            # provider; unknown providers receive no private reasoning fields.
            for key in ('thinking','reasoning','enable_thinking'):
                payload.pop(key,None)
            payload.update(non_thinking_options(model))
        import asyncio
        timeout = payload.pop('timeout', 120)
        result=await asyncio.wait_for(complete(model,payload), timeout=timeout)
        return json.loads(json.dumps(result),object_hook=lambda row:SimpleNamespace(**row))

    async def close(self):
        pass
