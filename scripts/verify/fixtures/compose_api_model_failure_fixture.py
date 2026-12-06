"""Exercise tenant-authorized fallback through the real API and its usage ledger."""
import json
import secrets
import time

import httpx
import psycopg


QA_REQUEST = r"""
import hmac, json, os, sys, time, urllib.request
tenant, trace, provider = sys.argv[1:]
path = '/api/ai/v1/qa/evaluate'
expires = str(int(time.time()) + 20)
canonical = '\n'.join(('supportflow-ai:v1', 'customer', expires, 'POST', path, tenant))
key = os.environ['SUPPORTFLOW_AI_CUSTOMER_SECRET'].encode('utf-8')
signature = hmac.digest(key, canonical.encode(), 'sha256').hex()
payload = {'tenantCode': tenant, 'sessionName': 'API acceptance', 'agentName': 'Fixture',
           'transcript': 'apifailoverqa refund handling'}
if provider:
    payload['provider'] = provider
request = urllib.request.Request('http://127.0.0.1:9100' + path, data=json.dumps(payload).encode(), headers={
    'X-SupportFlow-AI-Auth': f'customer:{expires}:{signature}', 'X-Tenant-Code': tenant,
    'X-Request-Id': trace, 'Content-Type': 'application/json',
})
with urllib.request.urlopen(request, timeout=8) as response:
    print(response.read().decode())
"""


def verify_api_model_failure(docker, model_port, environment, client, dsn, owner, control, tenant, control_tenant):
    environment.update(SUPPORTFLOW_AI_LLM_DEFAULT_PROVIDER='qwen', SUPPORTFLOW_AI_LLM_TIMEOUT='4',
                       SUPPORTFLOW_AI_LLM_FALLBACK_PROVIDERS=json.dumps({tenant: {'rag': 'deepseek', 'qa': 'deepseek'}}))
    docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '100', 'ai-service')

    keyword = 'apifailoveranchor'
    for token in (owner, control):
        client.api('GET', '/ai/v1/bot/settings', token)
        client.api('PUT', '/ai/v1/bot/model', token, data={'modelKey': 'qwen-plus', 'provider': 'qwen'})
        uploaded = client.api('POST', '/customer/kb/documents/upload', token, data={'title': 'API fallback reference'},
                              files={'file': ('fallback.md', f'{keyword} 受理时限为三个工作日。'.encode(), 'text/markdown')})
        assert uploaded['indexStatus'] == 3
        published = client.api('POST', f"/customer/kb/documents/{uploaded['id']}/status", token, data={'status': 3})
        assert published['status'] == 3

    with (psycopg.connect(dbname='ai_db', autocommit=True, **dsn) as ai,
          httpx.Client(base_url=f'http://127.0.0.1:{model_port}', timeout=3, trust_env=False) as model):
        def usage(tenant_code, trace):
            return ai.execute("""
                SELECT model_key,is_success,input_tokens,output_tokens,scene
                  FROM ai_usage_record WHERE tenant_code=%s AND request_id=%s ORDER BY id
                """, (tenant_code, trace)).fetchall()

        def ask(token, tenant_code, *, expect_failure=False):
            trace = secrets.token_hex(10)
            response = client.client.post('/customer/kb/ask', json={'question': f'{keyword} 受理时限多久？', 'topK': 3},
                                          headers={'Authorization': 'Bearer ' + token, 'X-Request-Id': trace})
            result = response.raise_for_status().json()
            assert result['code'] == (40001 if expect_failure else 0), result['code']
            return result.get('data'), usage(tenant_code, trace)

        def qa(provider=''):
            trace = secrets.token_hex(10)
            command = docker('exec', '-T', 'ai-service', 'python', '-c', QA_REQUEST, tenant, trace, provider,
                             capture_output=True, timeout=12)
            result = json.loads(command.stdout)
            assert result['code'] == 0
            return result['data'], usage(tenant, trace)

        def calls():
            return model.get('/test-api-provider-failure').raise_for_status().json()

        failed_primary = ('qwen-plus', False, 0, 0, 1)
        served_backup = ('deepseek-chat', True, 17, 7, 1)
        for _ in range(5):
            answer, receipts = ask(owner, tenant)
            assert '备用资料回答' in answer['answer'] and answer['citations'], (answer, receipts)
            assert receipts == [failed_primary, served_backup], receipts
        opened_calls = calls()['qwen']
        assert opened_calls == ['timeout', 429, 503, 503, 503]

        answer, receipts = ask(owner, tenant)
        assert '备用资料回答' in answer['answer'] and answer['citations'] and receipts == [served_backup]
        answer, receipts = ask(control, control_tenant, expect_failure=True)
        assert answer is None and receipts == []
        quality, receipts = qa()
        assert quality['source'] == 'llm-deepseek' and receipts == [('deepseek-chat', True, 17, 7, 2)]
        quality, receipts = qa('deepseek')
        assert quality['source'] == 'fallback-rule' and receipts == []
        assert calls() == {'qwen': opened_calls, 'deepseek': [200] * 7}

        model.post('/test-api-provider-failure', json={'mode': 'healthy'}).raise_for_status()
        time.sleep(31)
        answer, receipts = ask(owner, tenant)
        assert '主路资料回答' in answer['answer'] and answer['citations']
        assert receipts == [('qwen-plus', True, 12, 6, 1)]
        model.post('/test-api-provider-failure', json={'mode': 'deny'}).raise_for_status()
        answer, receipts = ask(owner, tenant, expect_failure=True)
        assert answer is None and receipts == [failed_primary]
        actual = calls()
        assert actual == {'qwen': opened_calls + [200, 401], 'deepseek': [200] * 7}

    return {'provider_dispatches': actual, 'rag_fallback_requests': 6, 'qa_fallback_requests': 1,
            'unauthorized_tenant_and_provider_override_blocked': True,
            'actual_dispatches_matched_usage_records': True, 'primary_recovered': True}
