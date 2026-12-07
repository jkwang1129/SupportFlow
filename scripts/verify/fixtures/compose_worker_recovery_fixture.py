"""Verify real Worker death, lease expiry and fenced resumption in a disposable stack."""
import secrets
import subprocess

import httpx
import psycopg
from psycopg.rows import dict_row

from fixtures.compose_agent_routing_fixture import await_state


CHECK_OLD_LEASE = """
import sys
from uuid import UUID
from ai.runtime.store import RuntimeStore
from ai.runtime.types import Lease, LostLease

tenant, run, owner, fence = sys.argv[1:]
lease = Lease(tenant, UUID(run), owner, int(fence))
store = RuntimeStore()
for mutation in (lambda: store.heartbeat(lease),
                 lambda: store.finish(lease, {'outcome': 'completed'})):
    try:
        mutation()
    except LostLease:
        continue
    raise AssertionError('The expired Worker could still mutate the active run')
"""


def container(*args):
    return subprocess.run(['docker', *args], check=True, text=True, encoding='utf-8',
                          capture_output=True, timeout=8).stdout.strip()


def checkpoints(db, tenant, run_id):
    return db.execute("""
        SELECT s.step_no,s.kind,s.effect,s.state,s.fence,s.intent_ref->>'operation' AS operation,
               s.created_at,p.payload_id,p.payload_schema
          FROM agent_step s LEFT JOIN agent_payload p USING (tenant_code, run_id, step_no)
         WHERE s.tenant_code=%s AND s.run_id=%s ORDER BY s.step_no
        """, (tenant, run_id)).fetchall()


def verify_worker_recovery(docker, model_port, client, dsn, owner, tenant, channel, observed_tokens, *, verify_trace=False):
    up = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '40')
    docker(*up, '--scale', 'ai-worker=2', 'ai-worker', profile='runtime')
    ids = docker('ps', '--quiet', 'ai-worker', profile='runtime', capture_output=True).stdout.split()
    labels = container('inspect', '--format', '{{index .Config.Labels "com.docker.compose.container-number"}} {{.Id}}',
                       *ids)
    replicas = dict(item.split() for item in labels.splitlines())
    primary, survivor = replicas['1'], replicas['2']
    assert len(replicas) == 2 and primary != survivor

    visitor = client.open_visitor(channel['appKey'], 'Worker recovery visitor')
    number = visitor['sessionNo']
    observed_tokens.extend((visitor['visitorToken'], visitor['visitorIdentityToken']))
    profile = client.api('POST', f"/customer/customers/{visitor['customerNo']}/profile", owner, data={'level': 3})
    assert profile['customer']['level'] == 3
    question = 'recoveryacceptance：请查询我的会员等级和积分。'
    summary = '恢复后已核对会员等级 3。'

    with (httpx.Client(base_url=f'http://127.0.0.1:{model_port}', timeout=3, trust_env=False) as model,
          psycopg.connect(dbname='ai_db', autocommit=True, row_factory=dict_row, **dsn) as db,
          client.socket(visitor['visitorToken']) as socket):
        def run_state():
            return db.execute("""
            SELECT run_id,state,attempt,owner,fence,lease_until,model_calls,error_code,
                       lease_until>clock_timestamp() AS active
                  FROM agent_run WHERE tenant_code=%s AND session_no=%s
                """, (tenant, number)).fetchone()

        gate = '/test-worker-recovery'

        def calls():
            return model.get(gate).raise_for_status().json()

        client.recv(socket, 'CONNECTED')
        # Only the first replica accepts the initial task. The peer returns to
        # polling while that task still belongs to the first replica.
        container('pause', survivor)
        try:
            request = client.message(socket, number, question, secrets.token_hex(12))
            await_state(lambda: calls()['report'] == 1, 12, 'The first Worker did not reach the provider gate')
            initial = run_state()
            assert initial['state'] == 'RUNNING' and initial['attempt'] == 1 and initial['active']
            if verify_trace:
                from fixtures.compose_run_trace_fixture import completed_step_before_crash
                await_state(lambda: completed_step_before_crash(model, initial['run_id']), 4,
                            'The Collector had no complete first-attempt parent chain before hard stop')
        finally:
            container('unpause', survivor)

        container('kill', '--signal', 'KILL', primary)
        assert container('inspect', '--format', '{{.State.Running}} {{.State.ExitCode}}', primary) == 'false 137'
        crashed = run_state()
        assert crashed['state'] == 'RUNNING' and crashed['active']
        assert crashed['owner'] == initial['owner'] and crashed['fence'] == initial['fence']
        started = db.execute("""
            SELECT occurred_at FROM agent_run_event
             WHERE tenant_code=%s AND run_id=%s AND event_type='run_started'
            """, (tenant, crashed['run_id'])).fetchone()['occurred_at']
        assert (crashed['lease_until'] - started).total_seconds() > 30
        before = checkpoints(db, tenant, crashed['run_id'])
        committed = [step for step in before if step['state'] == 'SUCCEEDED' and step['payload_id']]
        assert [step['payload_schema'] for step in committed].count('model-output-v1') == 1
        assert sum(step['operation'] == 'get_customer_profile' for step in committed) == 1
        assert [step['kind'] for step in before if step['state'] == 'RESERVED'] == ['MODEL']
        assert not [step for step in before if step['operation'] == 'session.reply']

        try:
            await_state(lambda: calls()['report'] == 2, 42, 'The second Worker did not reach the provider gate')
            resumed = run_state()
            assert resumed['state'] == 'RUNNING' and resumed['attempt'] == 2 and resumed['active']
            assert resumed['run_id'] == crashed['run_id'] and resumed['owner'] != crashed['owner']
            assert resumed['fence'] == crashed['fence'] + 1
            docker('exec', '-T', 'ai-service', 'python', '-c', CHECK_OLD_LEASE, tenant,
                   str(crashed['run_id']), crashed['owner'], str(crashed['fence']), profile='runtime', timeout=7)
            assert run_state()['fence'] == resumed['fence']
        finally:
            model.post(gate, json={}).raise_for_status()

        reply = client.recv(socket, 'MESSAGE', lambda frame: frame['data'].get('senderType') == 3, seconds=18)['data']
        assert reply['content'] == summary
        await_state(lambda: run_state()['state'] == 'SUCCEEDED', 10, 'The resumed Run did not reach SUCCEEDED')
        final = run_state()
        assert final['attempt'] == 2 and final['model_calls'] == 3 and final['error_code'] is None
        provider_calls = calls()
        assert provider_calls == {'profile': 1, 'report': 2}
        after = checkpoints(db, tenant, crashed['run_id'])
        assert all(step in after for step in committed)
        assert sum(step['operation'] == 'get_customer_profile' and step['payload_id'] is not None for step in after) == 1
        assert [step['state'] for step in after if step['kind'] == 'MODEL'] == ['SUCCEEDED', 'UNKNOWN', 'SUCCEEDED']
        takeover_steps = [step for step in after if step['fence'] == resumed['fence']]
        assert min(step['created_at'] for step in takeover_steps) >= crashed['lease_until']
        assert [(step['operation'], step['state'], step['fence']) for step in after if step['effect'] == 'WRITE'] == [
            ('session.reply', 'SUCCEEDED', resumed['fence'])]

    with psycopg.connect(dbname='customer_db', **dsn) as customer:
        receipts = customer.execute("""
            SELECT m.msg_no,m.content FROM agent_result_receipt r
              JOIN session_message m ON m.tenant_code=r.tenant_code AND m.id=r.message_id
             WHERE r.tenant_code=%s AND r.run_id=%s AND r.operation='session.reply'
            """, (tenant, crashed['run_id'])).fetchall()
        assert receipts == [(reply['msgNo'], summary)]
        # Opening a session can already persist a bot greeting. Count every
        # reply after the acknowledged visitor message, whatever its content.
        replies = customer.execute("""
            SELECT m.msg_no,m.content
              FROM session_message m JOIN session s ON s.tenant_code=m.tenant_code AND s.id=m.session_id
             WHERE s.tenant_code=%s AND s.session_no=%s AND m.seq>%s
               AND m.sender_type=3 AND NOT m.is_deleted
            """, (tenant, number, int(request['seq']))).fetchall()
        assert replies == receipts, f'Expected one post-request bot message, found {len(replies)}'

    docker(*up, '--scale', 'ai-worker=1', 'ai-worker', profile='runtime')
    return {'run_id': str(crashed['run_id']), 'worker_exit_code': 137, 'attempts': final['attempt'],
            'old_fence': crashed['fence'], 'takeover_fence': resumed['fence'],
            'lease_renewed_and_naturally_expired': True, 'old_heartbeat_and_finish_rejected': True,
            'completed_payload_checkpoints_reused': len(committed), 'provider_calls': provider_calls,
            'model_attempts': final['model_calls'], 'reply_receipts': len(receipts),
            'post_request_bot_messages': len(replies), 'live_websocket_reply': True}
