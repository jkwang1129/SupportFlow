"""Cross the real Runtime deadline and exercise its operator recovery endpoint."""
import secrets
import time

import httpx
import psycopg

from fixtures.compose_hitl_fixture import invite
from fixtures.compose_ops_schedule_fixture import await_value


def open_visitor(client, channel, tokens):
    visitor = client.open_visitor(channel['appKey'], 'Runtime lifecycle fixture')
    tokens.extend((visitor['visitorToken'], visitor['visitorIdentityToken']))
    return visitor


def recover_held_event(client, proxy, runtime, customer, operator, tenant, channel, tokens):
    gate = '/test-admission-fault'
    visitor = open_visitor(client, channel, tokens)
    session = visitor['sessionNo']
    with client.socket(visitor['visitorToken']) as ws:
        client.recv(ws, 'CONNECTED')
        proxy.post(gate, json={'enabled': True}).raise_for_status()
        try:
            client.message(ws, session, '你好', secrets.token_hex(12))
            event_id, attempts, error = await_value(lambda: customer.execute("""
                SELECT event_id,attempts,error_code FROM agent_event_outbox
                 WHERE tenant_code=%s AND session_no=%s AND state='HELD'
            """, (tenant, session)).fetchone(), 'Rejected admission never reached the dead-letter queue', seconds=12)
            assert (attempts, error) == (1, 'RECEIVER_HTTP_422')
            assert proxy.get(gate).raise_for_status().json() == [str(event_id)]
            assert runtime.execute('SELECT run_id FROM agent_run WHERE tenant_code=%s AND source_event_id=%s',
                                   (tenant, event_id)).fetchone() is None
            held, = [row for row in client.api('GET', '/customer/agent/outbox/held', operator)
                     if row['eventId'] == str(event_id)]
            assert (held['sessionNo'], held['errorCode'], held['state']) == (session, error, 'HELD')
        finally:
            proxy.post(gate, json={'enabled': False}).raise_for_status()

        reason = 'Restore admission after correcting the fixture receiver'
        endpoint = f'/customer/agent/outbox/{event_id}/requeue'
        requeued = client.api('POST', endpoint, operator, data={'reason': reason})
        assert requeued['state'] == 'PENDING' and not requeued['reconciled']
        reply = client.recv(ws, 'MESSAGE', lambda frame: frame['data'].get('senderType') == 3, seconds=25)['data']

    run_id, state, attempts = customer.execute("""
        SELECT run_id,state,attempts FROM agent_event_outbox WHERE tenant_code=%s AND event_id=%s
    """, (tenant, event_id)).fetchone()
    assert (state, attempts) == ('DELIVERED', 2)
    await_value(lambda: runtime.execute("""
        SELECT run_id FROM agent_run WHERE tenant_code=%s AND source_event_id=%s AND state='SUCCEEDED'
    """, (tenant, event_id)).fetchall() == [(run_id,)], 'Requeued event did not finish as one Run', seconds=12)
    assert customer.execute("""
        SELECT operation,message_no FROM agent_result_receipt WHERE tenant_code=%s AND run_id=%s
    """, (tenant, run_id)).fetchall() == [('session.reply', reply['msgNo'])]
    # A repeated operator command cannot create a second admission or receipt.
    assert client.api('POST', endpoint, operator, data={'reason': reason}, want_failure=True) == 40901
    audit, = customer.execute("""
        SELECT action,from_state,to_state,operator_ref,reason FROM agent_outbox_operator_audit
         WHERE tenant_code=%s AND event_id=%s
    """, (tenant, event_id)).fetchall()
    assert audit[:3] == ('REQUEUE', 'HELD', 'PENDING') and audit[3].startswith('staff:') and audit[4] == reason
    return {'initial_admission_status': 422, 'dispatch_attempts': attempts, 'successful_runs': 1,
            'requeue_audit_records': 1, 'reply_receipts': 1, 'duplicate_requeue_rejected': True}


def wait_for_real_deadline(docker, client, runtime, customer, tenant, channel, tokens, up):
    docker('stop', 'ai-worker', profile='runtime')
    try:
        visitor = open_visitor(client, channel, tokens)
        session = visitor['sessionNo']
        with client.socket(visitor['visitorToken']) as ws:
            client.recv(ws, 'CONNECTED')
            message = client.message(ws, session, '你好', secrets.token_hex(12))
            run_id, deadline = await_value(lambda: runtime.execute("""
                SELECT run_id,deadline_at FROM agent_run WHERE tenant_code=%s AND session_no=%s AND state='PENDING'
            """, (tenant, session)).fetchone(), 'Runtime did not admit the normal visitor request', seconds=12)
            # Keep visitor WS alive across the 120s deadline so realtime-service offline sweep does not cancel it.
            wait_limit = time.monotonic() + 132
            next_ping = time.monotonic() + 15
            while not runtime.execute('SELECT clock_timestamp()>=%s', (deadline,)).fetchone()[0]:
                if time.monotonic() >= wait_limit:
                    raise AssertionError('The normal persisted runtime deadline did not elapse')
                if time.monotonic() >= next_ping:
                    client.send(ws, 'PING', session)
                    next_ping = time.monotonic() + 15
                time.sleep(1)
            assert runtime.execute('SELECT state,attempt FROM agent_run WHERE run_id=%s', (run_id,)).fetchone() == ('PENDING', 0)
    finally:
        docker(*up, 'ai-worker', profile='runtime')
    state, attempt, step_count, elapsed, lateness = await_value(lambda: runtime.execute("""
        SELECT error_code,attempt,step_count,extract(epoch FROM deadline_at-created_at),
               extract(epoch FROM finished_at-deadline_at)
          FROM agent_run WHERE tenant_code=%s AND run_id=%s AND state='FAILED'
    """, (tenant, run_id)).fetchone(), 'Worker did not close the expired Run', seconds=12)
    assert (state, attempt, step_count) == ('DEADLINE_EXCEEDED', 0, 0)
    assert 118 <= elapsed <= 121 and 0 <= lateness < 30
    assert customer.execute('SELECT 1 FROM agent_result_receipt WHERE tenant_code=%s AND run_id=%s',
                            (tenant, run_id)).fetchone() is None
    assert customer.execute("""
        SELECT 1 FROM session_message m JOIN session s ON s.id=m.session_id AND s.tenant_code=m.tenant_code
         WHERE s.tenant_code=%s AND s.session_no=%s AND m.sender_type=3 AND m.seq>%s
    """, (tenant, session, message['seq'])).fetchone() is None
    return {'terminal_code': state, 'admission_deadline_seconds': float(elapsed), 'execution_attempts': attempt,
            'terminal_after_deadline_ms': round(lateness * 1000), 'reply_receipts': 0}


def verify_runtime_lifecycle(docker, proxy_port, client, environment, dsn, owner, tenant, channel, tokens):
    up = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '90')
    operator = invite(client, owner, 'SUPERVISOR')
    tokens.append(operator)
    with (httpx.Client(base_url=f'http://127.0.0.1:{proxy_port}', timeout=4, trust_env=False) as proxy,
          psycopg.connect(dbname='ai_db', autocommit=True, **dsn) as runtime,
          psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as customer):
        environment['SUPPORTFLOW_ACCEPTANCE_ADMISSION_URL'] = 'http://synthetic-model:9088'
        try:
            docker(*up, 'customer-service')
            recovered = recover_held_event(client, proxy, runtime, customer, operator, tenant, channel, tokens)
        finally:
            environment.pop('SUPPORTFLOW_ACCEPTANCE_ADMISSION_URL')
            docker(*up, 'customer-service')
        return {'dead_letter': recovered,
                'queued_deadline': wait_for_real_deadline(docker, client, runtime, customer, tenant, channel, tokens, up)}
