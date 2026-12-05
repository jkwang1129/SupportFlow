"""Exercise mixed issuer/verifier versions on the disposable Compose stack."""
import json
import secrets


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


def rotate_jwt(docker, environment, java_services, client, admin_email, admin_password, old, old_runtime):
    recreate = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '150')
    previous = environment['SUPPORTFLOW_JWT_SECRET']
    current = secrets.token_hex(24)
    environment['SUPPORTFLOW_JWT_SECONDARY_SECRET'] = current
    docker(*recreate, *java_services)
    environment['SUPPORTFLOW_JWT_SECRET'] = current
    environment['SUPPORTFLOW_JWT_SECONDARY_SECRET'] = previous
    docker(*recreate, 'user-service')
    issued = client.login(admin_email, admin_password)
    assert issued != old
    assert client.api('GET', '/user/auth/me', old) == client.api('GET', '/user/auth/me', issued)

    environment['SUPPORTFLOW_JWT_SECONDARY_SECRET'] = ''
    environment['SUPPORTFLOW_AI_CUSTOMER_SECONDARY_SECRET'] = ''
    docker(*recreate, *java_services, 'ai-service')
    assert client.api('GET', '/user/auth/me', issued)
    assert client.api('GET', '/user/auth/me', old, want_failure=True)
    docker('exec', '-T', 'ai-service', 'python', '-c', CHECK_AI_RETIREMENT,
           input=json.dumps((environment['SUPPORTFLOW_AI_CUSTOMER_SECRET'], old_runtime)))
    return {'jwt_old_and_new_accepted_during_overlap': True, 'jwt_old_key_retired': True,
            'mixed_runtime_hmac_durable_reply': True, 'ai_previous_hmac_key_retired': True}
