"""Drive the unified Agent Loop through live browser-facing HTTP and WebSocket endpoints."""
import json
import secrets

import psycopg

from fixtures.compose_agent_routing_fixture import await_state


def verify_agent_loop(client, dsn, agent, tenant, channel, observed_tokens):
    app_key = channel['appKey']
    question = 'followupacceptance：请查看我的会员等级和历史会话。若历史记录有工单号，就查工单进度。'
    cases = []

    with client.socket(agent) as staff:
        client.recv(staff, 'CONNECTED')
        client.api('PUT', '/customer/agent-status', agent, data={'status': 2})
        for level, has_ticket in ((3, True), (1, False)):
            prior = client.open_visitor(app_key, f'Follow-up fixture {level}')
            prior_no = prior['sessionNo']
            observed_tokens.extend((prior['visitorToken'], prior['visitorIdentityToken']))
            profile = client.api('POST', f"/customer/customers/{prior['customerNo']}/profile",
                                 agent, data={'level': level})['customer']
            assert profile['level'] == level
            client.send(staff, 'CLAIM', prior_no)
            client.recv(staff, 'SESSION', lambda frame: frame['sessionNo'] == prior_no and frame['data']['status'] == 3)
            ticket = None
            public_text = 'previous public transcript: no follow-up reference was issued.'
            if has_ticket:
                created = client.api('POST', '/customer/tickets', agent,
                                     data={'title': 'Follow-up acceptance ticket', 'sessionNo': prior_no, 'priority': 2})
                ticket = client.api('POST', f"/customer/tickets/{created['ticketNo']}/status", agent,
                                    data={'status': 2, 'remark': 'Case triaged'})['ticket']
                assert ticket['status'] == 2
                public_text = f"previous public transcript: please refer to {ticket['ticketNo']} for the next update."
            client.message(staff, prior_no, public_text, secrets.token_hex(12))
            note_key = secrets.token_hex(12)
            note = f'private-agent-note-{note_key}'
            client.send(staff, 'NOTE', prior_no, clientMsgNo=note_key, msgType=1, content=note)
            note_ack = client.recv(staff, 'ACK', lambda frame: frame['clientMsgNo'] == note_key)
            assert note_ack['data']['visibleTo'] == 2
            client.send(staff, 'CLOSE_SESSION', prior_no)
            client.recv(staff, 'SESSION', lambda frame: frame['sessionNo'] == prior_no and frame['data']['status'] == 4)
            cases.append((prior, level, ticket, public_text, note))

    reads = ['get_customer_profile', 'get_session_history']
    results = []
    with (psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as customer,
          psycopg.connect(dbname='ai_db', autocommit=True, **dsn) as runtime):
        for prior, level, ticket, public_text, note in cases:
            following = client.api('POST', '/customer/sessions/open', data={
                'appKey': app_key, 'visitorToken': prior['visitorIdentityToken'],
            })
            number = following['sessionNo']
            assert following['created'] and number != prior['sessionNo']
            assert following['customerNo'] == prior['customerNo']
            observed_tokens.extend((following['visitorToken'], following['visitorIdentityToken']))

            def run_state():
                return runtime.execute("""
                    SELECT run_id,source_event_id,state,model_calls,tool_calls,step_count,error_code,trace_id
                      FROM agent_run WHERE tenant_code=%s AND session_no=%s
                    """, (tenant, number)).fetchone()

            with client.socket(following['visitorToken']) as visitor:
                client.recv(visitor, 'CONNECTED')
                client.message(visitor, number, question, secrets.token_hex(12))
                try:
                    reply = client.recv(visitor, 'MESSAGE', lambda frame: frame['data']['senderType'] == 3,
                                        seconds=25)['data']
                except AssertionError as err:
                    row = run_state()
                    detail = None if row is None else row[2:7]
                    failures = [] if row is None else runtime.execute("""
                        SELECT intent_ref->>'operation',state,result_ref->>'error_code'
                          FROM agent_step WHERE tenant_code=%s AND run_id=%s AND state <> 'SUCCEEDED'
                         ORDER BY step_no DESC LIMIT 6
                        """, (tenant, row[0])).fetchall()
                    raise AssertionError(f'Agent Loop reply missing; runtime state={detail}, failed steps={failures}') from err
            await_state(lambda: run_state() is not None and run_state()[2] == 'SUCCEEDED',
                        10, 'The worker published a reply without reaching SUCCEEDED')
            run_id, event_id, _, model_calls, tool_calls, step_count, error, trace_id = run_state()
            assert error is None and model_calls == (4 if ticket else 3)

            steps = runtime.execute("""
                SELECT s.intent_ref->>'operation',s.kind,s.effect,s.state,s.result_ref,p.payload_json
                  FROM agent_step s LEFT JOIN agent_payload p
                    ON p.tenant_code=s.tenant_code AND p.run_id=s.run_id AND p.step_no=s.step_no
                 WHERE s.tenant_code=%s AND s.run_id=%s ORDER BY s.step_no
                """, (tenant, run_id)).fetchall()
            assert len(steps) == step_count and all(row[3] == 'SUCCEEDED' for row in steps)
            route, = [row[4] for row in steps if row[0] == 'intent.route']
            assert route['outcome'] == 'AGENT_LOOP' and route['resource_ref'] == 'multi_tool_business_task'
            expected_reads = reads + (['get_ticket_status'] if ticket else [])
            executed = [row[0] for row in steps if row[0] in expected_reads and row[5] is not None]
            assert executed == expected_reads
            assert [row[0] for row in steps if row[2] == 'WRITE'] == ['session.reply']
            assert tool_calls == sum(row[1] == 'TOOL' for row in steps)
            for operation in expected_reads:
                assert sum(row[0] == operation and row[4].get('outcome') == 'authorized' for row in steps) == 2

            report, = [json.loads(row[5]) for row in steps if row[0] == 'customer.report']
            evidence = {item['tool']: item['projection'] for item in report['evidence']}
            assert list(evidence) == expected_reads and note not in json.dumps(evidence)
            assert evidence['get_customer_profile']['level'] == level
            assert evidence['get_customer_profile']['customer_no'] == prior['customerNo']
            history = evidence['get_session_history']['sessions']
            assert {item['session_no'] for item in history} == {number, prior['sessionNo']}
            previous = next(item for item in history if item['session_no'] == prior['sessionNo'])
            assert public_text in [item['content'] for item in previous['messages']]
            assert report['summary'] == reply['content'] and f'会员等级 {level}' in reply['content']
            if ticket:
                status = evidence['get_ticket_status']
                assert (status['ticket_no'], status['status']) == (ticket['ticketNo'], ticket['status'])
                assert ticket['ticketNo'] in reply['content'] and ticket['statusText'] in reply['content']
            else:
                assert not any(row[0] == 'get_ticket_status' for row in steps)
                assert '历史会话没有可跟进工单' in reply['content']

            persisted = customer.execute("""
                SELECT e.run_id,e.event_id,e.trace_id,r.operation,r.message_no,m.content
                  FROM agent_event_outbox e JOIN agent_result_receipt r
                    ON r.tenant_code=e.tenant_code AND r.run_id=e.run_id
                  JOIN session_message m ON m.tenant_code=r.tenant_code AND m.id=r.message_id
                 WHERE e.tenant_code=%s AND e.session_no=%s
                """, (tenant, number)).fetchall()
            assert persisted == [(run_id, event_id, trace_id, 'session.reply', reply['msgNo'], reply['content'])]
            results.append({'case': 'history_with_ticket' if ticket else 'history_without_ticket',
                            'run_id': str(run_id), 'model_calls': model_calls, 'tool_steps': tool_calls,
                            'steps': step_count, 'business_reads': expected_reads, 'reply_receipts': 1})

    return {'same_visitor_question': True, 'actual_customer_session_and_ticket_reads': True,
            'private_agent_note_excluded': True, 'fresh_read_authorizations_verified': True, 'cases': results}
