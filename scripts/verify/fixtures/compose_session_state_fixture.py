"""Exercise manual session state and recipient isolation on live realtime replicas."""
from contextlib import ExitStack
import json
import secrets
from time import monotonic

import psycopg
from websockets.sync.client import connect

from fixtures.compose_agent_routing_fixture import await_state


def verify_session_state(docker, port, client, dsn, owner, foreign_agent, channel, foreign_channel, observed_tokens):
    docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
           '--scale', 'realtime-service=2', 'realtime-service')
    ports = [port('realtime-service', 9096, replica) for replica in (1, 2)]
    assert ports[0] != ports[1]

    tenant = client.api('GET', '/user/auth/me', owner)['tenantCode']
    foreign_tenant = client.api('GET', '/user/auth/me', foreign_agent)['tenantCode']
    address = f'session-peer-{secrets.token_hex(6)}@example.test'
    password = secrets.token_urlsafe(20) + 'X9'
    invite = client.api('POST', '/user/members/invites', owner, data={'email': address, 'roleCode': 'AGENT'})
    client.api('POST', f"/user/members/invites/{invite['inviteCode']}/accept",
               data={'email': address, 'name': 'Session fixture agent', 'password': password})
    peer = client.login(address, password)
    assert client.api('GET', '/user/auth/me', peer)['tenantCode'] == tenant

    visitor = client.open_visitor(channel['appKey'], 'Manual state visitor')
    foreign_visitor = client.open_visitor(foreign_channel['appKey'], 'Foreign control visitor')
    number = visitor['sessionNo']
    with psycopg.connect(dbname='customer_db', **dsn) as db:
        assert db.execute('UPDATE public.session SET session_no=%s WHERE tenant_code=%s AND session_no=%s',
                          (number, foreign_tenant, foreign_visitor['sessionNo'])).rowcount == 1
    foreign_visitor = client.api('POST', '/customer/sessions/open', data={
        'appKey': foreign_channel['appKey'], 'visitorToken': foreign_visitor['visitorIdentityToken'],
    })
    assert foreign_visitor['sessionNo'] == number and not foreign_visitor['created']
    observed_tokens.extend((visitor['visitorToken'], foreign_visitor['visitorToken'], owner, peer, foreign_agent))

    def open_socket(stack, node, token):
        socket = stack.enter_context(connect(f'ws://127.0.0.1:{ports[node]}/ws/realtime?token={token}',
                                             proxy=None, open_timeout=8))
        return socket, client.recv(socket, 'CONNECTED', seconds=10)['data']

    def reject_frames(socket, event_types):
        deadline = monotonic() + 1.5
        while monotonic() < deadline:
            try:
                frame = json.loads(socket.recv(timeout=max(0, deadline - monotonic())))
            except TimeoutError:
                return
            assert not (frame.get('sessionNo') == number and frame.get('type') in event_types), (
                f"Unexpected {frame['type']} for the session")

    def expect_state(sockets, status, holder):
        for socket in sockets:
            state = client.recv(socket, 'SESSION', lambda frame: frame['sessionNo'] == number, seconds=16)['data']
            assert (state['status'], state.get('agentId')) == (status, holder), 'Wrong committed state on a socket'

    with (ExitStack() as stack, psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as db):
        origin, origin_info = open_socket(stack, 0, owner)
        target, target_info = open_socket(stack, 1, peer)
        foreign, foreign_info = open_socket(stack, 1, foreign_agent)
        visitor_socket, _ = open_socket(stack, 1, visitor['visitorToken'])
        foreign_socket, _ = open_socket(stack, 0, foreign_visitor['visitorToken'])
        client.recv(visitor_socket, 'JOINED', seconds=10)
        client.recv(foreign_socket, 'JOINED', seconds=10)
        sockets = origin, target, visitor_socket
        origin_id, target_id = int(origin_info['id']), int(target_info['id'])
        assert origin_id != target_id
        for token in (owner, peer):
            assert client.api('PUT', '/customer/agent-status', token, data={'status': 2})['connected']

        def notices():
            return db.execute("""
                SELECT event_kind, agent_id FROM public.realtime_routing_notice
                 WHERE tenant_code=%s AND session_no=%s ORDER BY seq
                """, (tenant, number)).fetchall()

        def session():
            return db.execute("""
                SELECT status, agent_id FROM public.session WHERE tenant_code=%s AND session_no=%s
                """, (tenant, number)).fetchone()

        client.send(origin, 'CLAIM', number)
        expect_state(sockets, 3, origin_id)
        client.send(origin, 'RELEASE', number)
        expect_state(sockets, 1, None)
        assert session() == (1, None)
        client.send(origin, 'CLAIM', number)
        expect_state(sockets, 3, origin_id)
        expected = [('CLAIM', origin_id), ('RELEASE', None), ('CLAIM', origin_id)]

        client.send(origin, 'TRANSFER', number, toAgentId=str(foreign_info['id']))
        error = client.recv(origin, 'ERROR', seconds=12)
        assert error['code'] == 40301 and notices() == expected and session() == (3, origin_id)

        db.execute('ALTER ROLE supportflow_realtime_feed NOLOGIN')
        try:
            assert db.execute("""
                SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                 WHERE usename='supportflow_realtime_feed' AND application_name='supportflow-realtime-message-feed'
                """).fetchall() == [(True,), (True,)]
            client.send(origin, 'RELEASE', number)
            await_state(lambda: session() == (1, None), 6, 'Release did not commit during listener outage')
            client.send(origin, 'CLAIM', number)
            await_state(lambda: session() == (3, origin_id), 6, 'Reclaim did not commit during listener outage')
            client.send(origin, 'TRANSFER', number, toAgentId=str(target_id))
            await_state(lambda: session() == (3, target_id), 6, 'Transfer did not commit during listener outage')
            expected += [('RELEASE', None), ('CLAIM', origin_id), ('TRANSFER', target_id)]
            assert notices() == expected
        finally:
            db.execute('ALTER ROLE supportflow_realtime_feed LOGIN')

        expect_state(sockets, 3, target_id)
        assigned = client.recv(target, 'ASSIGNED', lambda frame: frame['sessionNo'] == number, seconds=15)
        assert assigned['data']['agentId'] == target_id and assigned['data']['reason'] == 'transfer'
        reject_frames(origin, {'SESSION', 'ASSIGNED'})
        reject_frames(target, {'SESSION', 'ASSIGNED'})
        reject_frames(visitor_socket, {'SESSION', 'ASSIGNED'})

        client.send(origin, 'RELEASE', number)
        assert client.recv(origin, 'ERROR', seconds=12)['code'] == 40301
        client.send(target, 'CLOSE_SESSION', number)
        expect_state(sockets, 4, target_id)
        client.send(target, 'CLOSE_SESSION', number)
        client.send(target, 'PING', number)
        client.recv(target, 'PONG', seconds=12)
        expected.append(('CLOSE', target_id))
        assert notices() == expected and session() == (4, target_id)
        reject_frames(origin, {'SESSION', 'ASSIGNED'})
        reject_frames(foreign, {'SESSION', 'QUEUE', 'ASSIGNED', 'MESSAGE'})
        reject_frames(foreign_socket, {'SESSION', 'ASSIGNED', 'MESSAGE'})

    return {'realtime_replicas': 2, 'committed_transitions': [kind for kind, _ in expected],
            'release_cleared_owner': True, 'recovered_latest_state_after_listener_loss': True,
            'only_transfer_target_received_assignment': True, 'duplicate_close_did_not_publish_again': True,
            'same_number_foreign_tenant_isolated': True, 'foreign_transfer_target_rejected': True}
