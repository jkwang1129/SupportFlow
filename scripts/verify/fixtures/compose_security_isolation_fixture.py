"""Verify one same-number, dual-tenant exchange across the deployed services."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import re
import secrets
import subprocess
from time import monotonic

import httpx
import psycopg
from psycopg.rows import dict_row
from websockets.sync.client import connect

from fixtures.compose_ops_schedule_fixture import await_value


class ScopedSocket:
    def __init__(self, socket, forbidden_content):
        self.socket = socket
        self.forbidden_content = forbidden_content

    def send(self, message):
        return self.socket.send(message)

    def recv(self, *, timeout):
        frame = self.socket.recv(timeout=timeout)
        assert all(marker not in frame for marker in self.forbidden_content), 'WebSocket delivered out-of-scope content'
        return frame


def committed_receipts(customer, session, client_key):
    rows = customer.execute("""
        SELECT s.tenant_code, e.run_id, e.trace_id, e.traceparent, r.operation
        FROM session s JOIN session_message m ON m.tenant_code=s.tenant_code AND m.session_id=s.id
        JOIN agent_event_outbox e ON e.tenant_code=m.tenant_code AND e.message_id=m.id
        JOIN agent_result_receipt r ON r.tenant_code=e.tenant_code AND r.run_id=e.run_id
        WHERE s.session_no=%s AND m.client_msg_no=%s
    """, (session, client_key)).fetchall()
    return rows if len(rows) == 2 else None


def verify_database_scopes(dsn, environment, session, receipts):
    run_ids = [row['run_id'] for row in receipts]
    for dbname, role, password_key, table in (
        ('customer_db', 'supportflow_customer', 'SUPPORTFLOW_CUSTOMER_DB_PASSWORD', 'agent_event_outbox'),
        ('customer_db', 'supportflow_customer', 'SUPPORTFLOW_CUSTOMER_DB_PASSWORD', 'agent_result_receipt'),
        ('ai_db', 'supportflow_ai', 'SUPPORTFLOW_AI_DB_PASSWORD', 'agent_run'),
    ):
        settings = {**dsn, 'user': role, 'password': environment[password_key]}
        with psycopg.connect(dbname=dbname, **settings) as scoped:
            query = psycopg.sql.SQL('SELECT tenant_code,run_id FROM {} WHERE run_id=ANY(%s)').format(
                psycopg.sql.Identifier(table)
            )
            assert scoped.execute(query, (run_ids,)).fetchall() == [], f'{table} allowed an unscoped read'
            for own in receipts:
                scoped.execute("SELECT set_config('app.tenant_code', %s, true)", (own['tenant_code'],))
                assert scoped.execute(query, (run_ids,)).fetchall() == [(own['tenant_code'], own['run_id'])], (
                    f'{table} did not return exactly one row for the scoped role'
                )
                if table == 'agent_run':
                    assert scoped.execute("""
                        SELECT session_no,trace_id,traceparent FROM agent_run WHERE run_id=%s
                    """, (own['run_id'],)).fetchone() == (session, own['trace_id'], own['traceparent'])


def verify_exports(model_port, receipts, sensitive_values):
    # The application request ID and the W3C trace ID are independent identifiers.
    w3c_traces = [row['traceparent'].split('-')[1] for row in receipts]
    assert len(set(w3c_traces)) == 2
    with httpx.Client(base_url=f'http://127.0.0.1:{model_port}', timeout=5, trust_env=False) as http:
        def matching_spans():
            response = http.get('/test-exported-traces')
            response.raise_for_status()
            assert all(value not in response.text for value in sensitive_values), 'Trace contains a synthetic secret or PII'
            spans = [event['body'] for batch in response.json() for event in batch['batch']
                     if event['type'] in ('span-create', 'generation-create')]
            groups = [[span for span in spans if span['traceId'] == trace] for trace in w3c_traces]
            required = {'http.request', 'agent.run', 'agent.step'}
            return groups if all(required <= {span['name'] for span in group} for group in groups) else None

        groups = await_value(matching_spans, 'Java-linked API and Worker observations in both tenant traces', seconds=25)
    for receipt, group in zip(receipts, groups, strict=True):
        run, = [span for span in group if span['name'] == 'agent.run']
        assert run['metadata']['agent.run_id'] == str(receipt['run_id'])
        assert run['metadata']['agent.tenant_code'] == receipt['tenant_code']
        assert run['metadata']['request_id'] == receipt['trace_id']
        assert run['parentObservationId'] == receipt['traceparent'].split('-')[2]
        assert any(span['name'] == 'agent.step' and span['parentObservationId'] == run['id'] for span in group)
        assert any(span['name'] == 'http.request'
                   and span['metadata'].get('http.route') == '/api/ai/v1/runtime/runs'
                   and span['metadata'].get('http.status_code') == 202
                   and span['metadata'].get('request_id') == receipt['trace_id']
                   for span in group)
        assert all(span['metadata'].get('agent.tenant_code', receipt['tenant_code']) == receipt['tenant_code']
                   for span in group)
        assert all(span['metadata'].get('agent.run_id', str(receipt['run_id'])) == str(receipt['run_id'])
                   for span in group)
    return sorted(len(group) for group in groups)


def verify_security_isolation(docker, port, client, environment, dsn, tenants, channels, agents, observed_tokens):
    environment['SUPPORTFLOW_BOT_DURABLE_REPLY_TENANTS'] = ','.join(tenants)
    environment['SUPPORTFLOW_AI_RUNTIME_UNIFIED_HOST_TENANTS'] = ','.join(tenants)
    up = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120')
    docker(*up, '--scale', 'realtime-service=2', 'realtime-service', 'ai-service', 'customer-service')
    ports = [port('realtime-service', 9096, index) for index in (1, 2)]
    assert ports[0] != ports[1]
    secondary = docker(
        'run', '--detach', '--no-deps', 'ai-worker', 'python', '-m', 'ai.runtime.ticket_worker',
        '--tenant', tenants[1], '--provider', 'qwen', '--publish-reply', '--ready-file', '/tmp/supportflow-worker.ready',
        profile='runtime', capture_output=True,
    ).stdout.strip()
    assert re.fullmatch(r'[0-9a-f]{64}', secondary), 'Invalid secondary fixture container ID'
    try:
        return verify_exchange(docker, port, client, environment, dsn, tenants, channels, agents,
                               observed_tokens, ports, secondary)
    finally:
        subprocess.run(['docker', 'rm', '--force', secondary], capture_output=True, check=True)


def verify_exchange(docker, port, client, environment, dsn, tenants, channels, agents, observed_tokens, ports, secondary):
    primary, other = [client.open_visitor(channel['appKey'], 'Isolation fixture') for channel in channels]
    session = primary['sessionNo']
    with psycopg.connect(dbname='customer_db', **dsn) as admin:
        # The production identifier generator deliberately avoids collisions. Create one disposable data fixture.
        assert admin.execute('UPDATE session SET session_no=%s WHERE tenant_code=%s AND session_no=%s',
                             (session, tenants[1], other['sessionNo'])).rowcount == 1
    other = client.api('POST', '/customer/sessions/open', data={
        'appKey': channels[1]['appKey'], 'visitorToken': other['visitorIdentityToken'],
    })
    assert other['sessionNo'] == session and not other['created']
    visitor_tokens = (primary['visitorToken'], other['visitorToken'])
    observed_tokens.extend((*visitor_tokens, *agents))
    emails = (f'{secrets.token_hex(6)}@example.test', f'{secrets.token_hex(6)}@example.test')
    phones = tuple(f'139{secrets.randbelow(100_000_000):08d}' for _ in tenants)
    markers = tuple(secrets.token_hex(12) for _ in tenants)
    texts = tuple(f'请转人工客服。{marker} {email} {phone}'
                  for marker, email, phone in zip(markers, emails, phones, strict=True))
    staff_note = 'Private note ' + secrets.token_hex(12)
    key = secrets.token_hex(12)

    with ExitStack() as sockets, ThreadPoolExecutor(max_workers=3) as pool:
        def open_socket(index, token, forbidden, *, staff=False):
            ws = ScopedSocket(sockets.enter_context(connect(
                f'ws://127.0.0.1:{ports[index]}/ws/realtime?token={token}', proxy=None, open_timeout=8,
            )), forbidden)
            client.recv(ws, 'CONNECTED')
            if staff:
                client.send(ws, 'JOIN', session)
            client.recv(ws, 'JOINED', lambda frame: frame['sessionNo'] == session)
            return ws

        customer = open_socket(0, visitor_tokens[0], (markers[1], staff_note))
        retry = open_socket(1, visitor_tokens[0], (markers[1], staff_note))
        foreign = open_socket(1, visitor_tokens[1], (markers[0], staff_note))
        agent = open_socket(1, agents[0], (markers[1],), staff=True)
        other_agent = open_socket(0, agents[1], (markers[0], staff_note), staff=True)

        sends = [pool.submit(client.message, ws, session, text, key)
                 for ws, text in ((customer, texts[0]), (retry, texts[0]), (foreign, texts[1]))]
        first, duplicate, second = [sent.result() for sent in sends]
        assert (first['msgNo'], first['seq']) == (duplicate['msgNo'], duplicate['seq'])
        assert first['msgNo'] != second['msgNo']
        assert first['content'] == duplicate['content'] == texts[0] and second['content'] == texts[1]
        for peer, message in ((agent, first), (other_agent, second)):
            client.recv(peer, 'MESSAGE', lambda frame: frame.get('data', {}).get('msgNo') == message['msgNo'])

        client.send(agent, 'NOTE', session, clientMsgNo=key, msgType=1, content=staff_note)
        denied = client.recv(agent, 'ERROR')
        assert denied['code'] == 40301 and first['msgNo'] not in json.dumps(denied)
        note_key = secrets.token_hex(12)
        client.send(agent, 'NOTE', session, clientMsgNo=note_key, msgType=1, content=staff_note)
        note = client.recv(agent, 'ACK', lambda frame: frame.get('clientMsgNo') == note_key)['data']
        assert note['visibleTo'] == 2

        with psycopg.connect(dbname='customer_db', autocommit=True, row_factory=dict_row, **dsn) as db:
            receipts = await_value(lambda: committed_receipts(db, session, key), 'two tenant-scoped handoff receipts')
            assert {row['tenant_code'] for row in receipts} == set(tenants)
            assert {row['operation'] for row in receipts} == {'session.handoff'}
            assert len({row['trace_id'] for row in receipts}) == 2
            assert db.execute("""
                SELECT count(*) AS messages FROM session_message m JOIN session s
                ON s.tenant_code=m.tenant_code AND s.id=m.session_id
                WHERE s.session_no=%s AND m.client_msg_no=%s
            """, (session, key)).fetchone()['messages'] == 2

        for peer, message in ((customer, first), (retry, first), (foreign, second)):
            client.send(peer, 'SYNC', session, data={'afterSeq': 0})
            recovered = client.recv(peer, 'SYNCED')['data']['messages']
            assert [item['msgNo'] for item in recovered if item['clientMsgNo'] == key] == [message['msgNo']]
            assert all(item['visibleTo'] == 1 for item in recovered)
        # Drain pending pushes on both independent tenant sockets, subject to the same receive checks.
        for peer in (customer, foreign, other_agent):
            deadline = monotonic() + 0.5
            try:
                while monotonic() < deadline:
                    peer.recv(timeout=max(0, deadline - monotonic()))
            except TimeoutError:
                pass

    for index, own in enumerate((first, second)):
        history = client.api('GET', f'/customer/sessions/{session}/messages', agents[index])
        assert [item['msgNo'] for item in history if item['clientMsgNo'] == key] == [own['msgNo']]
        assert (note['msgNo'] in {item['msgNo'] for item in history}) == (index == 0)
        assert markers[1 - index] not in json.dumps(history)

    verify_database_scopes(dsn, environment, session, receipts)
    sensitive = (*emails, *phones, *markers, staff_note, *visitor_tokens, *agents,
                 environment['LANGFUSE_PUBLIC_KEY'], environment['LANGFUSE_SECRET_KEY'],
                 environment['SUPPORTFLOW_SMOKE_INGESTION_AUTH'])
    span_counts = verify_exports(port('synthetic-model', 9088), receipts, sensitive)
    app_logs = docker('logs', '--no-color', profile='runtime', capture_output=True)
    worker_logs = subprocess.run(['docker', 'logs', secondary], check=True, capture_output=True, text=True,
                                 encoding='utf-8')
    for logs in (app_logs, worker_logs):
        assert all(value not in logs.stdout and value not in logs.stderr for value in sensitive), (
            'Application logs contain a synthetic secret or PII'
        )
    return {
        'tenants': 2, 'same_number_sessions': 2, 'realtime_replicas': 2, 'tenant_bound_workers': 2,
        'distinct_committed_visitor_messages': 2, 'committed_handoff_receipts': 2,
        'retry_returned_same_message': True, 'staff_cannot_reuse_visitor_message_key': True,
        'application_history_and_websocket_push_sync_isolated': True, 'note_visible_only_to_own_staff': True,
        'restricted_roles_scoped_outbox_receipts_and_runs': True,
        'java_outbox_correlated_with_python_admission_and_worker_trace': True,
        'python_exported_observations_per_trace': span_counts,
        'synthetic_pii_and_credentials_absent_from_logs_and_export': True,
    }
