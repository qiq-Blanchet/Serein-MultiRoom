"""Safe classification of rejected requests through the actual HTTP transport."""
import json

import httpx
import pytest

from serein.core.store import Store
from serein.model_runtime import log_upstream_http_error, safe_upstream_http_error
from test_public_settings import deployment
from test_chat_image_transport import PNG, REMOTE, configure_transport, install_transport


def diagnostic(caplog):
    records = [r.getMessage() for r in caplog.records if r.getMessage().startswith('upstream_http_error ')]
    assert len(records) == 1 and len(records[0].splitlines()) == 1
    return json.loads(records[0].split(' ', 1)[1])


@pytest.mark.parametrize('stream', [False, True])
def test_messages_logs_limit_without_changing_client_error(deployment, monkeypatch, caplog, stream):
    _, client = deployment
    configure_transport(client, 'anthropic', operit=False)
    message = 'Streaming is required for requests with max_tokens greater than 16384.'
    def reject(request):
        assert json.loads(request.content)['max_tokens'] == 64000
        return httpx.Response(400, json={'error': {'type': 'invalid_request_error',
            'code': 'invalid_max_tokens', 'message': message, 'details': 'private details'}})
    install_transport(monkeypatch, reject)
    response = client.post('/v1/messages', json={
        'model': 'vision', 'messages': [{'role': 'user', 'content': 'private question'}],
        'system': 'private instructions', 'stream': stream, 'max_tokens': 64000,
        'thinking': {'type': 'disabled'}, 'tool_choice': {'type': 'tool', 'name': 'private_tool'},
        'tools': [{'name': 'private_tool', 'input_schema': {'type': 'object',
                   'properties': {'private_argument': {'type': 'string'}}}}]})
    assert response.status_code == 400
    assert response.json() == {'type': 'error', 'error': {'type': 'invalid_request_error',
        'message': 'The upstream rejected the request. Check the configured provider/model supports the submitted inputs and options.'}}
    assert diagnostic(caplog) == {'entry': 'messages', 'protocol': 'anthropic', 'host': 'provider.invalid',
        'model': 'synthetic-vision', 'stream': stream, 'max_tokens': 64000, 'thinking.type': 'disabled',
        'tool_choice': 'tool', 'tools_count': 1, 'status': 400,
        'error': {'type': 'invalid_request_error', 'code': 'invalid_max_tokens', 'message': message}}
    assert 'private' not in caplog.text and 'synthetic-key' not in caplog.text


@pytest.mark.parametrize('stream', [False, True])
def test_responses_logs_only_safe_fragment(deployment, monkeypatch, caplog, stream):
    _, client = deployment
    configure_transport(client, 'openai', operit=False)
    install_transport(monkeypatch, lambda request: httpx.Response(503, text=
        'Service unavailable\nprivate question Bearer hidden-value'))
    response = client.post('/v1/responses', json={'input': 'private question', 'stream': stream})
    assert response.status_code == 502
    record = diagnostic(caplog)
    assert record['entry'] == 'responses' and record['stream'] is stream and record['status'] == 503
    assert record['error']['message'].startswith('Service unavailable')
    for text in ('hidden-value', 'private question', 'Bearer', 'synthetic-key', 'Service unavailable'):
        assert text not in response.text
        if text != 'Service unavailable':
            assert text not in caplog.text


def test_diagnostic_filters_echoes_credentials_and_untrusted_fields(caplog):
    model = {'base_url': 'https://user:private@provider.invalid:8080/v1?key=hidden',
             'model': 'vision', 'api_key': 'synthetic-key'}
    payload = {'messages': [{'content': 'this is a test'}], 'system': 'long system text',
               'tools': [{'parameters': {'value': 'input value'}}],
               'thinking': {'type': 'private'}, 'tool_choice': 'hidden'}
    message = ('Invalid request: this is a test; long system text; input value; synthetic-key; '
               'sk-synthetic-example; https://host.invalid/?key=hidden; ' + 'too many tokens ' * 30)
    log_upstream_http_error(httpx.Response(400, json={'error': {'message': message,
        'type': 'Bearer private', 'code': 'synthetic-key'}}), model, payload, 'chat/completions')
    record = diagnostic(caplog)
    assert record['host'] == 'provider.invalid' and record['tool_choice'] is record['thinking.type'] is None
    assert set(record['error']) == {'message'} and len(record['error']['message']) == 300
    for text in ('private', 'hidden', 'this is a', 'long system text', 'input value', 'synthetic', 'host.invalid'):
        assert text not in caplog.text


def test_diagnostic_missing_metadata_and_deep_schema_drop_unchecked_echo(caplog):
    schema = {'description': 'input value'}
    for _ in range(40):
        schema = {'items': [schema]}
    response = httpx.Response(400, json={'error': {'message': 'input value', 'code': 'invalid_schema'}})
    log_upstream_http_error(response, {}, {'tools': [schema]}, 'messages')
    record = diagnostic(caplog)
    assert record['host'] is None and record['model'] is None
    assert record['status'] == 400 and record['error'] == {}


@pytest.mark.parametrize('stream', [False, True])
def test_diagnostic_failure_preserves_error_and_closes_transport(deployment, monkeypatch, caplog, stream):
    _, client = deployment
    configure_transport(client, 'openai', operit=False)
    upstream = httpx.Response(400, json={'error': {'message': 'private rejection'}})
    clients = install_transport(monkeypatch, lambda request: upstream)

    def broken_logger(*args):
        raise RuntimeError('private logging failure')

    monkeypatch.setattr('serein.model_runtime.logger.warning', broken_logger)
    response = client.post('/v1/chat/completions', json={
        'messages': [{'role': 'user', 'content': 'Synthetic question'}], 'stream': stream})
    status, detail = safe_upstream_http_error(upstream)
    assert response.status_code == status and response.json() == {'detail': detail}
    assert upstream.is_closed and clients and all(item.is_closed for item in clients)
    assert 'private' not in caplog.text


@pytest.mark.parametrize('status', [200, 307])
def test_diagnostic_ignores_non_errors(caplog, status):
    log_upstream_http_error(httpx.Response(status), {}, {}, 'messages')
    assert not caplog.records


@pytest.mark.parametrize('secret', ['x-api-key: 123456', 'Bearer 123456', 'api_key=123456'])
def test_diagnostic_removes_even_short_credentials(caplog, secret):
    model = {'base_url': 'https://provider.invalid/v1', 'model': 'vision'}
    log_upstream_http_error(httpx.Response(401, text='Invalid request. ' + secret), model, {}, 'messages')
    assert diagnostic(caplog)['error']['message'] == 'Invalid request. [redacted]'
    assert '123456' not in caplog.text


@pytest.mark.parametrize('status,gateway,category', [
    (400, 400, 'upstream_invalid_request'),
    (422, 422, 'upstream_validation_error'),
    (401, 502, 'upstream_authentication_error'),
    (403, 502, 'upstream_permission_error'),
    (404, 502, 'upstream_endpoint_not_found'),
    (413, 502, 'upstream_request_too_large'),
    (429, 502, 'upstream_rate_limit'),
    (500, 502, 'upstream_service_error'),
    (503, 502, 'upstream_service_error'),
    (307, 502, 'upstream_http_error'),
    (418, 502, 'upstream_http_error'),
])
def test_classification_never_accesses_upstream_body_or_headers(status, gateway, category):
    class StatusOnly:
        status_code = status
        def __getattr__(self, name):
            raise AssertionError('Classifier accessed private response material: ' + name)
    actual_status, detail = safe_upstream_http_error(StatusOnly())
    assert actual_status == gateway
    assert detail['code'] == category and detail['upstream_status'] == status
    assert set(detail) == {'code', 'message', 'upstream_status'}


@pytest.mark.parametrize('protocol', ['openai', 'anthropic'])
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('status,category', [
    (400, 'upstream_invalid_request'), (422, 'upstream_validation_error'),
    (503, 'upstream_service_error')])
@pytest.mark.parametrize('body_kind', ['json', 'html'])
def test_rejected_image_request_returns_only_safe_classification(
        deployment, monkeypatch, caplog, protocol, stream, status, category, body_kind):
    settings, client = deployment
    configure_transport(client, protocol, operit=True)
    secrets = ['PRIVATE_PROMPT', PNG, REMOTE, 'Bearer synthetic-secret-token',
               'arbitrary-provider-code', 'private-request-id']
    provider_text = '|'.join(secrets)
    upstream_responses = []
    def handler(request):
        payload = json.loads(request.content)
        # Reject exactly what the caller sent, without an image/thinking retry.
        assert payload['thinking'] == {'type': 'low'}
        assert PNG.split(',', 1)[1] in json.dumps(payload)
        options = ({'json': {'error': {'message': provider_text, 'code': secrets[4]}}}
                   if body_kind == 'json' else {'text': '<html>' + provider_text + '</html>'})
        response = httpx.Response(status, headers={'x-request-id': secrets[5],
            'location': REMOTE}, **options)
        upstream_responses.append(response)
        return response
    clients = install_transport(monkeypatch, handler)
    response = client.post('/v1/chat/completions', json={'messages': [{'role': 'user', 'content': [
        {'type': 'text', 'text': 'Synthetic question'}, {'type': 'image_url', 'image_url': {'url': PNG}}]}],
        'thinking': {'type': 'low'}, 'stream': stream, 'serein': {'memory': False}})
    assert response.status_code == (status if status in (400, 422) else 502)
    detail = response.json()['detail']
    assert set(detail) == {'code', 'message', 'upstream_status'}
    assert detail['code'] == category and detail['upstream_status'] == status
    assert 'text/event-stream' not in response.headers.get('content-type', '')
    assert len(upstream_responses) == 1
    assert all(item.is_closed for item in clients + upstream_responses)
    with Store(settings.database, read_only=True) as store:
        observation = json.loads(store.conn.execute(
            'SELECT payload_json FROM injection_debug ORDER BY id DESC LIMIT 1').fetchone()[0])
        assert store.conn.execute('SELECT count(*) FROM raw_events').fetchone()[0] == 0
    assert observation['request_status'] == 'failed' and observation['injected_bucket_ids'] == []
    exposed = response.text + json.dumps(dict(response.headers)) + observation['failure_reason'] + caplog.text
    assert all(secret not in exposed for secret in secrets)
    record = diagnostic(caplog)
    assert record['entry'] == 'chat/completions' and record['protocol'] == protocol
    assert record['status'] == status and record['stream'] is stream


@pytest.mark.parametrize('stream', [False, True])
def test_network_error_remains_generic_and_closes_client(deployment, monkeypatch, stream):
    _, client = deployment
    configure_transport(client, 'openai', operit=False)
    def handler(request):
        raise httpx.ConnectError('PRIVATE_NETWORK_ERROR ' + REMOTE, request=request)
    clients = install_transport(monkeypatch, handler)
    response = client.post('/v1/chat/completions', json={
        'messages': [{'role': 'user', 'content': 'Synthetic question'}],
        'stream': stream, 'serein': {'memory': False}})
    assert response.status_code == 502
    assert 'PRIVATE_NETWORK_ERROR' not in response.text and REMOTE not in response.text
    assert all(item.is_closed for item in clients)
