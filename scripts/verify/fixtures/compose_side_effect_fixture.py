"""Lose runtime confirmations around real customer-service writes in disposable Compose."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
import socket
from threading import Lock


RUNTIME_PATH = re.compile(r'/api/customer/internal/runtime/events/[0-9a-f-]{36}/runs/([0-9a-f-]{36})/[^?]+')


def serve_fault_proxy():
    lock = Lock()
    armed = {}
    withheld = {}

    class Proxy(BaseHTTPRequestHandler):
        def respond(self, status, payload=b'{}'):
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def exchange(self):
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 <= size <= 65536:
                self.respond(400)
                return
            body = self.rfile.read(size)
            if self.path == '/faults' and self.command == 'GET':
                with lock:
                    self.respond(200, json.dumps(list(withheld.values())).encode())
                return
            if self.path == '/faults/arm' and self.command == 'POST':
                fault = json.loads(body)
                with lock:
                    armed[fault['operation']] = fault['commit']
                self.respond(200)
                return
            path = RUNTIME_PATH.fullmatch(self.path)
            if not path:
                self.respond(404)
                return
            run = path[1]
            operation = None
            if self.command == 'POST':
                if self.path.endswith('/ticket-create'):
                    operation = 'ticket.create'
                elif self.path.endswith('/reply') and json.loads(body).get('version') == 'handoff-v1':
                    operation = 'session.handoff'

            with lock:
                fault = withheld.get(self.path)
                if fault is None and operation in armed:
                    fault = {'run': run, 'operation': operation, 'commit': armed.pop(operation),
                             'posts': 0, 'receipt_reads': 0, 'upstream_accepted': False}
                    withheld[self.path] = fault
                if fault is not None:
                    fault['posts' if self.command == 'POST' else 'receipt_reads'] += 1
                    forward = self.command == 'POST' and fault['posts'] == 1 and fault['commit']
                else:
                    forward = True

            if forward:
                upstream = HTTPConnection('customer-service', 9093, timeout=5)
                try:
                    headers = {name: value for name, value in self.headers.items()
                               if name.lower() not in ('host', 'connection', 'content-length')}
                    upstream.request(self.command, self.path, body=body, headers=headers)
                    response = upstream.getresponse()
                    status, payload = response.status, response.read()
                finally:
                    upstream.close()
                if fault is None or status != 200 or json.loads(payload).get('code') != 0:
                    self.respond(status, payload)
                    return
                with lock:
                    fault['upstream_accepted'] = True
            if self.command == 'POST':
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.respond(503)

        do_GET = exchange
        do_POST = exchange

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('0.0.0.0', 9097), Proxy) as server:
        server.serve_forever()


def verify_side_effect_recovery(docker, proxy_port, environment, client, dsn, owner, tenant, channel, observed_tokens):
    import httpx
    import psycopg
    from psycopg.rows import dict_row

    from fixtures.compose_hitl_fixture import invite, ticket_facts
    from fixtures.compose_ops_schedule_fixture import await_value

    supervisor = invite(client, owner, 'SUPERVISOR')
    observed_tokens.append(supervisor)
    environment['SUPPORTFLOW_ACCEPTANCE_WORKER_CUSTOMER_URL'] = 'http://runtime-fault-proxy:9097'
    up = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '60')
    docker(*up, 'ai-worker', profile='runtime')
    docker(*up, 'ai-approval-worker', profile='approval')
    prefix = '/customer/agent-approvals'

    with (httpx.Client(base_url=f'http://127.0.0.1:{proxy_port}', timeout=5, trust_env=False) as proxy,
          psycopg.connect(dbname='customer_db', autocommit=True, row_factory=dict_row, **dsn) as customer,
          psycopg.connect(dbname='ai_db', autocommit=True, row_factory=dict_row, **dsn) as db):
        def runtime(run_id):
            return db.execute("""
                SELECT state,error_code,attempt,fence,model_calls,tool_calls,step_count
                  FROM agent_run WHERE tenant_code=%s AND run_id=%s
                """, (tenant, run_id)).fetchone()

        def held(run_id):
            result = runtime(run_id)
            return result if result and result['state'] == 'FAILED' and result['error_code'] == 'SIDE_EFFECT_UNKNOWN' else None

        def new_visitor():
            visitor = client.open_visitor(channel['appKey'], 'Receipt recovery visitor')
            observed_tokens.extend((visitor['visitorToken'], visitor['visitorIdentityToken']))
            return visitor

        def send(ws, number, text):
            ack = client.message(ws, number, text, secrets.token_hex(12))
            sequence = int(ack['seq'])

            def run_id():
                row = db.execute("""
                    SELECT run_id FROM agent_run WHERE tenant_code=%s AND session_no=%s AND event_seq=%s
                    """, (tenant, number, sequence)).fetchone()
                return str(row['run_id']) if row else None

            return await_value(run_id, 'Visitor message did not reach Runtime', seconds=20)

        def fault_for(run_id, operation, committed):
            fault, = [entry for entry in proxy.get('/faults').raise_for_status().json() if entry['run'] == run_id]
            assert fault == {'run': run_id, 'operation': operation, 'commit': committed,
                             'posts': 1, 'receipt_reads': 1, 'upstream_accepted': committed}, fault
            return fault

        def reconcile(run_id, kind, committed):
            command = docker('exec', '-T', 'ai-service', 'python', '-m', 'ai.runtime.reconcile',
                             '--tenant', tenant, '--run', run_id, '--kind', kind, '--operator', 'acceptance:ops',
                             capture_output=True, check=False, timeout=20)
            expected = 'CONFIRMED' if committed else 'RECEIPT_NOT_FOUND'
            assert command.returncode == (0 if committed else 3), (command.returncode, command.stderr)
            assert json.loads(command.stdout) == {'tenant': tenant, 'run_id': run_id, 'kind': kind, 'status': expected}

        def verify_terminal_audit(run_id, before, table):
            result = runtime(run_id)
            assert result == before | {'error_code': 'SIDE_EFFECT_CONFIRMED', 'fence': before['fence'] + 1}
            if table == 'ticket':
                sql = "SELECT ticket_no,operator_ref,original_error_code FROM agent_ticket_reconciliation WHERE tenant_code=%s AND run_id=%s"
            else:
                sql = "SELECT message_no,operator_ref,original_error_code FROM agent_reply_reconciliation WHERE tenant_code=%s AND run_id=%s"
            audit, = db.execute(sql, (tenant, run_id)).fetchall()
            assert audit['operator_ref'] == 'acceptance:ops' and audit['original_error_code'] == 'SIDE_EFFECT_UNKNOWN'
            write, = db.execute("""
                SELECT state FROM agent_step WHERE tenant_code=%s AND run_id=%s AND effect='WRITE'
                """, (tenant, run_id)).fetchall()
            assert write['state'] == 'SUCCEEDED'
            return audit

        def ticket_case(commit):
            visitor = new_visitor()
            number = visitor['sessionNo']
            with client.socket(visitor['visitorToken']) as ws:
                client.recv(ws, 'CONNECTED')
                run_id = send(ws, number, '/ticket-request\n核销验收工单\n访客请求协助处理售后。')
                active = await_value(
                    lambda: client.api('GET', f'{prefix}/sessions/{number}/active', supervisor),
                    'Ticket proposal was not reviewable', seconds=20)
                assert active['run_id'] == run_id and active['status'] == 'PENDING'
                path = f"{prefix}/events/{active['source_event_id']}/runs/{run_id}"
                proposal = client.api('GET', path + '/proposal', supervisor)
                proxy.post('/faults/arm', json={'operation': 'ticket.create', 'commit': commit}).raise_for_status()
                approval = {key: proposal[key] for key in ('approval_id', 'arguments_sha256')}
                assert client.api('POST', path + '/decisions', supervisor,
                                  data=approval | {'decision': 'approve'})['status'] == 'APPROVED'
                before = await_value(lambda: held(run_id), 'Unconfirmed ticket did not hold its sequence', seconds=25)
                facts = ticket_facts(customer, tenant, number, run_id)
                assert [len(items) for items in facts] == [int(commit)] * 3
                fault = fault_for(run_id, 'ticket.create', commit)
                if commit:
                    _, _, (notice,) = facts
                    live = client.recv(ws, 'MESSAGE', lambda frame: frame['data'].get('msgNo') == notice['msg_no'],
                                       seconds=15)
                    assert live['data']['content'] == notice['content']
                followup = send(ws, number, '你好')
                assert (runtime(followup)['state'], runtime(followup)['attempt']) == ('PENDING', 0)
                reconcile(run_id, 'ticket', commit)
                reconcile(run_id, 'ticket', commit)
                if commit:
                    ticket, = facts[0]
                    assert verify_terminal_audit(run_id, before, 'ticket')['ticket_no'] == ticket['ticket_no']
                    await_value(lambda: runtime(followup)['state'] == 'SUCCEEDED',
                                'Following visitor message did not resume after reconciliation', seconds=25)
                else:
                    assert runtime(run_id) == before
                    assert db.execute("""
                        SELECT count(*) AS total FROM agent_ticket_reconciliation WHERE tenant_code=%s AND run_id=%s
                        """, (tenant, run_id)).fetchone()['total'] == 0
                assert ticket_facts(customer, tenant, number, run_id) == facts
                assert fault_for(run_id, 'ticket.create', commit) == fault
                return {'run_id': run_id, 'forwarded_write': fault['upstream_accepted'],
                        'ticket_count': len(facts[0]), 'receipt_count': len(facts[1]), 'notice_count': len(facts[2]),
                        'same_session_followup_state': runtime(followup)['state']}, followup

        missing, blocked = ticket_case(False)
        committed, _ = ticket_case(True)
        visitor = new_visitor()
        number = visitor['sessionNo']
        with client.socket(visitor['visitorToken']) as ws:
            client.recv(ws, 'CONNECTED')
            proxy.post('/faults/arm', json={'operation': 'session.handoff', 'commit': True}).raise_for_status()
            run_id = send(ws, number, '请转人工客服')
            before = await_value(lambda: held(run_id), 'Unconfirmed handoff did not hold its sequence', seconds=25)
            fault = fault_for(run_id, 'session.handoff', True)

            def handoff_facts():
                return customer.execute("""
                    SELECT r.message_no,r.schema_version,s.bot_transfer_reason
                      FROM agent_result_receipt r JOIN agent_event_outbox e USING (tenant_code, run_id)
                      JOIN session s ON s.tenant_code=e.tenant_code AND s.id=e.session_id
                     WHERE r.tenant_code=%s AND r.run_id=%s AND r.operation='session.handoff'
                    """, (tenant, run_id)).fetchall()

            handoff, = handoff_facts()
            assert handoff['schema_version'] == 'handoff-v1' and handoff['bot_transfer_reason']
            assert client.recv(ws, 'MESSAGE', lambda frame: frame['data'].get('msgNo') == handoff['message_no'])
            reconcile(run_id, 'session-result', True)
            reconcile(run_id, 'session-result', True)
            assert verify_terminal_audit(run_id, before, 'session')['message_no'] == handoff['message_no']
            assert handoff_facts() == [handoff] and fault_for(run_id, 'session.handoff', True) == fault
        assert (runtime(blocked)['state'], runtime(blocked)['attempt']) == ('PENDING', 0)
        # Retire the disposable queued followup so a subsequent release rollback
        # can drain. Leave its predecessor and the unknown write intact.
        docker('exec', '-T', 'ai-service', 'python', '-c',
               'import sys; from ai.runtime.store import RuntimeStore; from uuid import UUID; '
               "assert RuntimeStore().cancel(sys.argv[1], UUID(sys.argv[2]))['state'] == 'CANCELLED'",
               tenant, blocked, timeout=15)
        assert held(missing['run_id'])

    docker('stop', 'ai-approval-worker', profile='approval')
    environment.pop('SUPPORTFLOW_ACCEPTANCE_WORKER_CUSTOMER_URL')
    docker(*up, 'ai-worker', profile='runtime')
    return {'committed_ticket': committed, 'missing_ticket_receipt': missing,
            'committed_handoff': {'run_id': run_id, 'receipt_count': 1, 'visitor_message_received': True},
            'repeated_operator_command_idempotent': True, 'missing_receipt_kept_followup_blocked': True}


if __name__ == '__main__':
    serve_fault_proxy()
