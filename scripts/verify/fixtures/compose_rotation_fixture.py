"""Exercise mixed issuer/verifier versions on the disposable Compose stack."""
from contextlib import ExitStack
import json
import secrets
from time import monotonic

from websockets.exceptions import ConnectionClosed, InvalidStatus


CHECK_AI_RETIREMENT = """
import hmac, json, sys, time, urllib.error, urllib.request
keys = json.load(sys.stdin)
path = '/api/ai/v1/agent/brain/health'
for key, wanted in zip(keys, (200, 401), strict=True):
    expires = str(int(time.time()) + 20)
    canonical = '\\n'.join(('supportflow-ai:v1', 'customer', expires, 'GET', path, ''))
    signature = hmac.digest(key.encode(), canonical.encode(), 'sha256').hex()
    request = urllib.request.Request('http://127.0.0.1:9100' + path, headers={
        'X-SupportFlow-AI-Auth': f'customer:{expires}:{signature}',
    })
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            actual = response.status
    except urllib.error.HTTPError as failure:
        actual = failure.code
    if actual != wanted:
        raise AssertionError(f'AI credential check expected {wanted}, got {actual}')
"""


def rotate_runtime_signing(docker, environment):
    services = ('ai-service', 'ai-worker', 'customer-service')
    recreate = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '150')
    old = environment['SUPPORTFLOW_AI_CUSTOMER_SECRET']
    new = secrets.token_hex(24)
    environment['SUPPORTFLOW_AI_CUSTOMER_SECONDARY_SECRET'] = new
    docker(*recreate, *services, profile='runtime')
    environment['SUPPORTFLOW_AI_CUSTOMER_SECRET'] = new
    environment['SUPPORTFLOW_AI_CUSTOMER_SECONDARY_SECRET'] = old
    # Customer keeps the old active key and the new verifier key.
    docker(*recreate, 'ai-service', 'ai-worker', profile='runtime')
    return old


def require_disconnect(socket):
    deadline = monotonic() + 8
    try:
        while monotonic() < deadline:
            socket.recv(timeout=max(0, deadline - monotonic()))
    except ConnectionClosed:
        return
    except TimeoutError:
        pass
    raise AssertionError('Pre-rollout WebSocket did not disconnect on realtime container replacement')


def verify_reconnected(client, agent, visitor, expected_message=None):
    with client.socket(agent) as socket:
        client.recv(socket, 'CONNECTED')
    with client.socket(visitor['visitorToken']) as socket:
        session = visitor['sessionNo']
        assert client.recv(socket, 'CONNECTED')['sessionNo'] == session
        if expected_message:
            client.send(socket, 'SYNC', session, data={'afterSeq': 0})
            history = client.recv(socket, 'SYNCED')['data']['messages']
            assert any(message['content'] == expected_message for message in history)


def require_retired_socket_rejected(client, token):
    try:
        with client.socket(token):
            raise AssertionError('WebSocket accepted a token signed with the retired key')
    except InvalidStatus as denial:
        assert denial.response.status_code == 401


def rotate_jwt(docker, environment, java_services, client, admin_email, admin_password, old, old_runtime,
               agent_token, app_key, observed_tokens):
    recreate = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '150')
    previous = environment['SUPPORTFLOW_JWT_SECRET']
    current = secrets.token_hex(24)
    environment['SUPPORTFLOW_JWT_SECONDARY_SECRET'] = current
    old_visitor = client.open_visitor(app_key, 'JWT rotation fixture')
    marker = 'JWT rotation sync ' + secrets.token_hex(8)
    with ExitStack() as sockets:
        live_agent = sockets.enter_context(client.socket(agent_token))
        live_visitor = sockets.enter_context(client.socket(old_visitor['visitorToken']))
        client.recv(live_agent, 'CONNECTED')
        client.recv(live_visitor, 'CONNECTED')
        client.message(live_visitor, old_visitor['sessionNo'], marker, secrets.token_hex(12))
        docker(*recreate, *java_services)
        require_disconnect(live_agent)
        require_disconnect(live_visitor)
    environment['SUPPORTFLOW_JWT_SECRET'] = current
    environment['SUPPORTFLOW_JWT_SECONDARY_SECRET'] = previous
    docker(*recreate, 'user-service', 'customer-service')
    issued = client.login(admin_email, admin_password)
    assert issued != old
    assert client.api('GET', '/user/auth/me', old) == client.api('GET', '/user/auth/me', issued)
    new_agent = client.api('POST', '/user/auth/refresh-token', agent_token)['token']
    new_visitor = client.open_visitor(app_key, 'JWT new-key fixture')
    assert new_agent != agent_token
    observed_tokens.extend([agent_token, new_agent, old_visitor['visitorToken'], new_visitor['visitorToken']])
    verify_reconnected(client, agent_token, old_visitor, marker)
    verify_reconnected(client, new_agent, new_visitor)

    environment['SUPPORTFLOW_JWT_SECONDARY_SECRET'] = ''
    environment['SUPPORTFLOW_AI_CUSTOMER_SECONDARY_SECRET'] = ''
    docker(*recreate, *java_services, 'ai-service')
    assert client.api('GET', '/user/auth/me', issued)
    assert client.api('GET', '/user/auth/me', old, want_failure=True)
    require_retired_socket_rejected(client, agent_token)
    require_retired_socket_rejected(client, old_visitor['visitorToken'])
    verify_reconnected(client, new_agent, new_visitor)
    docker('exec', '-T', 'ai-service', 'python', '-c', CHECK_AI_RETIREMENT,
           input=json.dumps((environment['SUPPORTFLOW_AI_CUSTOMER_SECRET'], old_runtime)))
    return {'jwt_old_and_new_accepted_during_overlap': True, 'jwt_old_key_retired': True,
            'agent_and_visitor_websocket_reconnected_during_overlap': True,
            'reconnected_visitor_recovered_pre_rotation_message': True,
            'new_agent_and_visitor_accepted_after_retirement': True,
            'old_agent_and_visitor_rejected_after_retirement': True,
            'mixed_runtime_hmac_durable_reply': True, 'ai_previous_hmac_key_retired': True}
