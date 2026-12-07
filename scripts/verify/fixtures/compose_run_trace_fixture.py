"""Verify original and linked traces for three asynchronous runtime branches."""
import secrets

import httpx
import psycopg

from fixtures.compose_ops_schedule_fixture import await_value


def collected(model):
    return model.get('/test-otlp-traces').raise_for_status().json()


def completed_step_before_crash(model, run_id):
    spans = [span for span in collected(model) if span['attributes'].get('agent.run_id') == str(run_id)]
    first = next((span for span in spans if span['name'] == 'agent.run'
                  and span['attributes'].get('agent.attempt') == 1), None)
    return first and any(span['name'] == 'agent.step' and span['parent_id'] == first['span_id'] for span in spans)


def verify_trace(model, runtime, tenant, run_id, expected_attempts, expected_results, *, linked_operations=()):
    traceparent, = runtime.execute(
        'SELECT traceparent FROM agent_run WHERE tenant_code=%s AND run_id=%s', (tenant, run_id)).fetchone()
    _, trace_id, source_id, _ = traceparent.split('-')

    def complete():
        spans = collected(model)
        nodes = {span['span_id']: span for span in spans if span['trace_id'] == trace_id}
        anchors = {span['span_id']: span for span in nodes.values() if span['name'] == 'agent.run'}
        attempts = set((span['attributes']['agent.attempt'], span['attributes']['agent.fence'])
                       for span in anchors.values())
        results = {(span['attributes']['agent.attempt'], span['attributes']['agent.state'])
                   for span in nodes.values() if span['name'] == 'agent.run.result'}
        linked = set()
        for span in spans:
            if span['attributes'].get('agent.run_id') != str(run_id):
                continue
            for link in span['links']:
                if (link['trace_id'], link['span_id']) != (trace_id, source_id):
                    continue
                if span['name'] == 'hitl.approval':
                    linked.add((link['type'], span['attributes'].get('hitl.decision')))
                elif span['name'] == 'agent.run.cancel':
                    linked.add((link['type'], span['attributes'].get('agent.state')))
        if (len(anchors) != expected_attempts or results != set(expected_results)
                or not set(linked_operations) <= linked or source_id not in nodes):
            return None
        return nodes, anchors, attempts

    nodes, anchors, attempts = await_value(complete, 'Collector did not receive the expected run branch', seconds=22)
    assert nodes[source_id]['service'] == 'supportflow-customer-service'
    assert nodes[source_id]['name'] == 'http.server'
    assert {anchor['parent_id'] for anchor in anchors.values()} == {source_id}
    assert len({fence for _, fence in attempts}) == expected_attempts
    for result in (node for node in nodes.values() if node['name'] == 'agent.run.result'):
        parent = anchors[result['parent_id']]
        assert result['attributes']['agent.attempt'] == parent['attributes']['agent.attempt']
    for span in nodes.values():
        if span['name'] not in ('agent.step', 'model.invoke', 'tool.execute', 'router.decide', 'hitl.approval'):
            continue
        path = {span['span_id']}
        while span['parent_id'] not in anchors:
            parent = span['parent_id']
            assert parent in nodes and parent not in path, 'Missing or cyclic attempt parent'
            path.add(parent)
            span = nodes[parent]
    return {'attempts': len(anchors), 'verified_outcomes': sorted(expected_results),
            'linked_operations': list(linked_operations)}


def cancel_active_run(client, model, runtime, dsn, owner, tenant, channel, observed_tokens):
    visitor = client.open_visitor(channel['appKey'], 'Cancellation trace fixture')
    observed_tokens.extend((visitor['visitorToken'], visitor['visitorIdentityToken']))
    session = visitor['sessionNo']
    gate = '/test-cancel-provider'
    with client.socket(owner) as agent, client.socket(visitor['visitorToken']) as ws:
        client.recv(agent, 'CONNECTED')
        client.recv(ws, 'CONNECTED')
        request = client.message(ws, session, 'cancelacceptance：请查询我的会员等级和积分。', secrets.token_hex(12))
        try:
            await_value(lambda: model.get(gate).raise_for_status().json()['request_in_flight'],
                        'Worker did not reach the cancellation gate', seconds=14)
            client.send(agent, 'CLAIM', session)
            client.recv(agent, 'SESSION', lambda frame: frame['sessionNo'] == session
                        and frame['data'].get('status') == 3, seconds=6)
            run_id, error = await_value(lambda: runtime.execute("""
                SELECT run_id,error_code FROM agent_run
                 WHERE tenant_code=%s AND session_no=%s AND state='CANCELLED'
                """, (tenant, session)).fetchone(), 'Human claim did not cancel the active Run', seconds=5)
            assert error == 'CANCELLED_BY_USER'
        finally:
            model.post(gate, json={}).raise_for_status()
    trace = verify_trace(model, runtime, tenant, run_id, 1, [(1, 'CANCELLED')],
                         linked_operations=[('run_cancel', 'CANCELLED')])
    with psycopg.connect(dbname='customer_db', **dsn) as customer:
        assert customer.execute('SELECT 1 FROM agent_result_receipt WHERE tenant_code=%s AND run_id=%s',
                                (tenant, run_id)).fetchone() is None
        assert customer.execute("""
            SELECT 1 FROM session_message m JOIN session s ON s.tenant_code=m.tenant_code AND s.id=m.session_id
             WHERE s.tenant_code=%s AND s.session_no=%s AND m.sender_type=3 AND m.seq>%s
            """, (tenant, session, request['seq'])).fetchone() is None
    return trace


def verify_run_branches(model_port, client, dsn, owner, tenant, channel, observed_tokens, hitl, recovery):
    with (httpx.Client(base_url=f'http://127.0.0.1:{model_port}', timeout=4, trust_env=False) as model,
          psycopg.connect(dbname='ai_db', autocommit=True, **dsn) as runtime):
        evidence = {'cancelled': cancel_active_run(client, model, runtime, dsn, owner, tenant, channel, observed_tokens)}
        if hitl:
            cases = hitl['decision_run_ids']
            evidence['approved'] = verify_trace(model, runtime, tenant, cases['approve'], 2,
                                                [(1, 'WAITING_APPROVAL'), (2, 'SUCCEEDED')],
                                                linked_operations=[('hitl_resume', 'APPROVED')])
            evidence['denied'] = verify_trace(model, runtime, tenant, cases['deny'], 1,
                                              [(1, 'WAITING_APPROVAL')],
                                              linked_operations=[('hitl_resume', 'DENIED')])
            evidence['revoked'] = verify_trace(model, runtime, tenant, cases['revoke'], 1,
                                               [(1, 'WAITING_APPROVAL')],
                                               linked_operations=[('hitl_resume', 'APPROVED'),
                                                                  ('hitl_revoke', 'REVOKED')])
        if recovery:
            evidence['worker_takeover'] = verify_trace(model, runtime, tenant, recovery['run_id'], 2,
                                                       [(2, 'SUCCEEDED')])
        return evidence
