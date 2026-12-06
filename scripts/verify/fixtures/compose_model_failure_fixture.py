"""Exercise the Runtime provider fault and recovery path through browser-facing ingress."""
import secrets
import time

import httpx
import psycopg

from fixtures.compose_ops_schedule_fixture import await_value


def verify_model_failure(docker, model_port, client, dsn, owner, tenant, channel, observed_tokens):
    primary = 'unified-agent-qwen-v1'
    fallback = 'unified-agent-deepseek-v1'
    question = 'provideracceptance：请查询我的会员等级和积分。'
    with (psycopg.connect(dbname='ai_db', autocommit=True, **dsn) as runtime,
          psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as customer,
          httpx.Client(base_url=f'http://127.0.0.1:{model_port}', timeout=3, trust_env=False) as model):
        def run_case(*, expect_reply=True):
            visitor = client.open_visitor(channel['appKey'], 'Model failure visitor')
            number = visitor['sessionNo']
            observed_tokens.extend((visitor['visitorToken'], visitor['visitorIdentityToken']))
            profile = client.api('POST', f"/customer/customers/{visitor['customerNo']}/profile",
                                 owner, data={'level': 3})
            assert profile['customer']['level'] == 3

            def terminal():
                return runtime.execute("""
                    SELECT run_id,state,error_code,model_calls,attempt
                      FROM agent_run WHERE tenant_code=%s AND session_no=%s AND state IN ('SUCCEEDED','FAILED')
                    """, (tenant, number)).fetchone()

            with client.socket(visitor['visitorToken']) as ws:
                client.recv(ws, 'CONNECTED')
                client.message(ws, number, question, secrets.token_hex(12))
                run = await_value(terminal, 'Provider test did not reach a terminal Run', seconds=32)
                run_id, state, error, attempts, run_attempt = run
                assert run_attempt == 1, run
                receipts = customer.execute("""
                    SELECT r.message_no FROM agent_result_receipt r
                     WHERE r.tenant_code=%s AND r.run_id=%s AND r.operation='session.reply'
                    """, (tenant, run_id)).fetchall()
                if expect_reply:
                    assert (state, error) == ('SUCCEEDED', None), run
                    (message_no,), = receipts
                    frame = client.recv(ws, 'MESSAGE', lambda event: event['data'].get('msgNo') == message_no)
                    assert frame['data']['content'] == '已核对会员等级 3。'
                else:
                    assert (state, error, attempts, receipts) == ('FAILED', 'MODEL_AUTHORIZATION_DENIED', 1, []), run
            steps = runtime.execute("""
                SELECT s.intent_ref->>'model',s.state,u.input_tokens,u.chat_output_tokens
                  FROM agent_step s LEFT JOIN agent_model_usage u USING (tenant_code, run_id, step_no)
                 WHERE s.tenant_code=%s AND s.run_id=%s AND s.kind='MODEL' ORDER BY s.step_no
                """, (tenant, run_id)).fetchall()
            assert len(steps) == attempts
            return str(run_id), steps

        def totals():
            return model.get('/test-provider-failure').raise_for_status().json()

        degraded = []
        for expected_dispatches in (2, 4, 5, 5):
            run_id, steps = run_case()
            assert steps == [(primary, 'UNKNOWN', None, None), (fallback, 'SUCCEEDED', 17, 7)] * 2, steps
            assert len(totals()['qwen']) == expected_dispatches
            degraded.append(run_id)
        assert totals() == {'qwen': ['timeout', 429, 503, 503, 503], 'deepseek': [200] * 8}

        model.post('/test-provider-failure', json={'mode': 'healthy'}).raise_for_status()
        # The production breaker is process-local and probes after a 30 second cooldown.
        time.sleep(31)
        recovered_run, steps = run_case()
        assert steps == [(primary, 'SUCCEEDED', 12, 6)] * 2, steps
        assert totals()['qwen'][-2:] == [200, 200] and len(totals()['qwen']) == 7
        assert totals()['deepseek'] == [200] * 8

        model.post('/test-provider-failure', json={'mode': 'deny'}).raise_for_status()
        denied_run, steps = run_case(expect_reply=False)
        assert steps == [(primary, 'UNKNOWN', None, None)]
        provider_calls = totals()
        assert provider_calls == {'qwen': ['timeout', 429, 503, 503, 503, 200, 200, 401], 'deepseek': [200] * 8}

    logs = docker('logs', '--no-color', 'ai-worker', profile='runtime', capture_output=True)
    for code in ('MODEL_TIMEOUT', 'MODEL_RATE_LIMITED', 'MODEL_UNAVAILABLE', 'MODEL_CIRCUIT_OPEN',
                 'MODEL_AUTHORIZATION_DENIED'):
        assert 'code=' + code in logs.stdout + logs.stderr, f'Worker did not observe {code}'
    return {'degraded_runs': degraded, 'recovered_primary_run': recovered_run, 'denied_run': denied_run,
            'provider_dispatches': provider_calls, 'fallback_usage_receipts': 8, 'recovered_primary_usage_receipts': 2,
            'permanent_authorization_failure_not_forwarded': True}
