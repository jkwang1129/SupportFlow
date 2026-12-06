"""Exercise ticket approval through production ingress and two separate Worker roles."""
from contextlib import ExitStack
import json
import secrets

import psycopg
from psycopg.rows import dict_row

from fixtures.compose_agent_routing_fixture import await_state


def invite(client, owner, role):
    email = f'hitl-{secrets.token_hex(6)}@example.test'
    password = secrets.token_urlsafe(20) + 'X9'
    invitation = client.api('POST', '/user/members/invites', owner, data={'email': email, 'roleCode': role})
    client.api('POST', f"/user/members/invites/{invitation['inviteCode']}/accept",
               data={'email': email, 'name': 'Approval fixture staff', 'password': password})
    token = client.login(email, password)
    assert client.api('GET', '/user/members/access', token)['roleCode'] == role
    return token


def run_facts(db, tenant, run_id):
    return db.execute("""
        SELECT r.state,r.owner,r.lease_until,r.fence,r.model_calls,r.error_code,
               a.status,a.snapshot_id,a.arguments_sha256,a.consumed_step_no
          FROM agent_run r JOIN agent_approval a USING (tenant_code, run_id)
         WHERE r.tenant_code=%s AND r.run_id=%s
        """, (tenant, run_id)).fetchone()


def ticket_facts(db, tenant, number, run_id):
    tickets = db.execute("""
        SELECT t.id,t.ticket_no,t.title,t."desc" AS content
          FROM ticket t JOIN session s ON s.tenant_code=t.tenant_code AND s.id=t.source_session_id
         WHERE s.tenant_code=%s AND s.session_no=%s
        """, (tenant, number)).fetchall()
    receipts = db.execute("""
        SELECT event_id,snapshot_id,arguments_sha256,ticket_id,ticket_no,step_no
          FROM agent_ticket_receipt WHERE tenant_code=%s AND run_id=%s
        """, (tenant, run_id)).fetchall()
    notices = db.execute("""
        SELECT m.msg_no,m.seq,m.sender_type,m.msg_type,m.visible_to,m.content
          FROM session_message m JOIN session s ON s.tenant_code=m.tenant_code AND s.id=m.session_id
         WHERE s.tenant_code=%s AND s.session_no=%s AND m.client_msg_no=%s
        """, (tenant, number, f'agent-ticket-notice:{run_id}')).fetchall()
    return tickets, receipts, notices


def timeline_events(client, path, reviewer, cursor=0):
    events = []
    while True:
        page = client.api('GET', path + '/timeline', reviewer, params={'afterSeq': cursor})
        for event in page['events']:
            cursor += 1
            assert int(event['seq']) == cursor
            events.append(event['event_type'])
        assert int(page['next_seq']) == cursor
        if not page['has_more']:
            return events, cursor
        assert page['events'], 'A non-final timeline page must advance its cursor'


def verify_hitl(docker, client, dsn, owner, foreign, tenant, channel, observed_tokens, *, build_images):
    if build_images:
        docker('build', 'ai-approval-worker', profile='approval')
    for account in (owner, foreign):
        assert client.api('GET', '/user/members/access', account)['roleCode'] == 'ADMIN'
    supervisor, agent = (invite(client, owner, role) for role in ('SUPERVISOR', 'AGENT'))
    observed_tokens.extend((supervisor, agent))
    prefix = '/customer/agent-approvals'
    commands = (
        ('deny', '拒绝建单验收', '此提案在写入前被拒绝。', None),
        ('revoke', '撤销建单验收', '此提案在审批后执行前被撤销。', None),
        ('approve', '访客售后工单审批验收', '访客申请售后处理，已核对会员等级 3。',
         'approvalacceptance：请帮我创建工单，申请售后处理。'),
    )
    actions = {'deny': ('deny',), 'revoke': ('approve', 'revoke'), 'approve': ('approve', 'approve')}
    statuses = {'approve': 'APPROVED', 'deny': 'DENIED', 'revoke': 'REVOKED'}
    worker_up = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '90')

    with (ExitStack() as sockets,
          psycopg.connect(dbname='customer_db', autocommit=True, row_factory=dict_row, **dsn) as customer,
          psycopg.connect(dbname='ai_db', autocommit=True, row_factory=dict_row, **dsn) as runtime):
        checks = {}
        for decision, title, body, natural_request in commands:
            visitor = client.open_visitor(channel['appKey'], 'Ticket approval visitor')
            number = visitor['sessionNo']
            observed_tokens.extend((visitor['visitorToken'], visitor['visitorIdentityToken']))
            if natural_request:
                updated = client.api('POST', f"/customer/customers/{visitor['customerNo']}/profile",
                                     owner, data={'level': 3})
                assert updated['customer']['level'] == 3
            ws = sockets.enter_context(client.socket(visitor['visitorToken']))
            client.recv(ws, 'CONNECTED')
            ack = client.message(ws, number, natural_request or f'/ticket-request\n{title}\n{body}',
                                 secrets.token_hex(12))
            active_path = f'{prefix}/sessions/{number}/active'
            reference = None

            def has_proposal():
                nonlocal reference
                reference = client.api('GET', active_path, supervisor)
                return reference and reference['status'] == 'PENDING'

            await_state(has_proposal, 30, f'{decision} did not reach a reviewable proposal')
            event_id, run_id = reference['source_event_id'], reference['run_id']
            path = f'{prefix}/events/{event_id}/runs/{run_id}'
            proposal = client.api('GET', path + '/proposal', supervisor)
            assert (proposal['status'], proposal['title'], proposal['content']) == ('PENDING', title, body)
            paused = run_facts(runtime, tenant, run_id)
            assert (paused['state'], paused['owner'], paused['lease_until'], paused['status']) == (
                'WAITING_APPROVAL', None, None, 'PENDING')
            assert ticket_facts(customer, tenant, number, run_id) == ([], [], [])
            request = {key: proposal[key] for key in ('approval_id', 'arguments_sha256')}

            if decision == 'approve':
                assert paused['model_calls'] == 2
                profile_read, = runtime.execute("""
                    SELECT p.payload_json
                      FROM agent_step s JOIN agent_payload p USING (tenant_code, run_id, step_no)
                     WHERE s.tenant_code=%s AND s.run_id=%s AND s.effect='READ' AND s.state='SUCCEEDED'
                       AND s.intent_ref->>'operation'='get_customer_profile'
                    """, (tenant, run_id)).fetchall()
                profile = json.loads(profile_read['payload_json'])
                assert (profile['customer_no'], profile['level']) == (visitor['customerNo'], 3)
                assert client.api('GET', path + '/progress', supervisor)['state'] == 'WAITING_APPROVAL'
                timeline, cursor = timeline_events(client, path, supervisor)
                assert timeline[-1] == 'approval_required', timeline
                for staff, error in ((agent, 40307), (foreign, 40402)):
                    rejected = client.api('POST', path + '/decisions', staff, want_failure=True,
                                          data=request | {'decision': 'approve'})
                    assert rejected == error, (rejected, error)
                assert client.api('POST', path + '/decisions', supervisor, want_failure=True,
                                  data=request | {'decision': 'approve', 'arguments_sha256': '0' * 64}) == 40907
                docker('stop', 'ai-worker', profile='runtime')

            for action in actions[decision]:
                response = client.api('POST', path + '/decisions', supervisor, data=request | {'decision': action})
                assert response == {'approval_id': proposal['approval_id'], 'status': statuses[action]}
            assert ticket_facts(customer, tenant, number, run_id) == ([], [], [])
            checks[decision] = (number, run_id, statuses[decision])

        docker(*worker_up, 'ai-approval-worker', profile='approval')
        await_state(lambda: run_facts(runtime, tenant, run_id)['state'] == 'SUCCEEDED',
                    25, 'The separate approval Worker did not complete the approved ticket')
        finished = run_facts(runtime, tenant, run_id)
        assert finished['status'] == 'CONSUMED' and finished['model_calls'] == paused['model_calls']
        writes = runtime.execute("""
            SELECT step_no,fence,state,intent_ref->>'operation' AS operation
              FROM agent_step WHERE tenant_code=%s AND run_id=%s AND effect='WRITE'
            """, (tenant, run_id)).fetchall()
        write, = writes
        assert write['fence'] > paused['fence']
        assert (write['state'], write['operation'], write['step_no']) == (
            'SUCCEEDED', 'ticket.create', finished['consumed_step_no'])
        tickets, receipts, notices = ticket_facts(customer, tenant, number, run_id)
        ticket, = tickets
        receipt, = receipts
        notice, = notices
        assert (ticket['title'], ticket['content']) == (title, body)
        assert (str(receipt['event_id']), receipt['snapshot_id'], receipt['arguments_sha256']) == (
            event_id, paused['snapshot_id'], proposal['arguments_sha256'])
        assert (receipt['ticket_id'], receipt['ticket_no'], receipt['step_no']) == (
            ticket['id'], ticket['ticket_no'], write['step_no'])
        assert (notice['sender_type'], notice['msg_type'], notice['visible_to']) == (4, 5, 1)
        assert notice['content'] == f"工单已创建，编号：{ticket['ticket_no']}"
        notice_key = f'agent-ticket-notice:{run_id}'
        live = client.recv(ws, 'MESSAGE', lambda frame: frame['data'].get('clientMsgNo') == notice_key)['data']
        assert (live['msgNo'], live['content']) == (notice['msg_no'], notice['content'])
        ws.close()
        with client.socket(visitor['visitorToken']) as reconnected:
            client.recv(reconnected, 'CONNECTED')
            client.send(reconnected, 'SYNC', number, data={'afterSeq': ack['seq']})
            messages = client.recv(reconnected, 'SYNCED')['data']['messages']
            assert [item['msgNo'] for item in messages if item['clientMsgNo'] == notice_key] == [notice['msg_no']]
        resumed_timeline, _ = timeline_events(client, path, supervisor, cursor)
        assert resumed_timeline[-1] == 'run_completed', resumed_timeline

        docker(*worker_up, '--force-recreate', 'ai-approval-worker', profile='approval')
        assert ticket_facts(customer, tenant, number, run_id) == (tickets, receipts, notices)
        for outcome in ('deny', 'revoke'):
            denied_number, denied_run, status = checks[outcome]
            denied = run_facts(runtime, tenant, denied_run)
            assert (denied['state'], denied['status'], denied['error_code']) == ('FAILED', status, f'APPROVAL_{status}')
            assert ticket_facts(customer, tenant, denied_number, denied_run) == ([], [], [])
            assert not runtime.execute("""
                SELECT 1 FROM agent_step WHERE tenant_code=%s AND run_id=%s AND effect='WRITE'
                """, (tenant, denied_run)).fetchall()

    docker('stop', 'ai-approval-worker', profile='approval')
    docker(*worker_up, 'ai-worker', profile='runtime')
    return {'run_id': run_id, 'source_event_id': event_id, 'proposal_from_real_profile': True,
            'run_state': finished['state'], 'approval_status': finished['status'],
            'separate_worker_new_fence': True, 'ticket_count': len(tickets), 'receipt_count': len(receipts),
            'live_websocket_notice': True, 'reconnect_notice_count': 1, 'duplicate_approval_idempotent': True,
            'staff_role_cross_tenant_and_digest_checked': True, 'denied_and_revoked_without_writes': True}
