"""Exercise live routing when the visitor and the assigned agent use different replicas."""
from contextlib import ExitStack
import json
import subprocess
from time import monotonic, sleep

import psycopg
from websockets.sync.client import connect


def await_state(check, seconds, failure):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if check():
            return
        sleep(0.4)
    raise AssertionError(failure)


def verify_agent_routing(docker, port, client, dsn, tenant, other_tenant, channel, other_channel,
                         agent, other_agent, observed_tokens):
    up = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
          '--scale', 'realtime-service=2', 'realtime-service')
    docker(*up)
    ports = [port('realtime-service', 9096, replica) for replica in (1, 2)]
    assert ports[0] != ports[1]
    visitor = client.open_visitor(channel['appKey'], 'Agent routing fixture')
    waiting = client.open_visitor(channel['appKey'], 'Capacity fixture')
    foreign = client.open_visitor(other_channel['appKey'], 'Other tenant fixture')
    session = visitor['sessionNo']
    waiting_no = waiting['sessionNo']

    with psycopg.connect(dbname='customer_db', **dsn) as db:
        assert db.execute('UPDATE public.session SET session_no=%s WHERE tenant_code=%s AND session_no=%s',
                          (session, other_tenant, foreign['sessionNo'])).rowcount == 1

    foreign = client.api('POST', '/customer/sessions/open', data={
        'appKey': other_channel['appKey'], 'visitorToken': foreign['visitorIdentityToken'],
    })
    assert foreign['sessionNo'] == session and not foreign['created']
    observed_tokens.extend((visitor['visitorToken'], foreign['visitorToken'], waiting['visitorToken'], agent, other_agent))

    def open_socket(stack, node, token):
        ws = stack.enter_context(connect(f'ws://127.0.0.1:{ports[node]}/ws/realtime?token={token}',
                                         proxy=None, open_timeout=8))
        return ws, client.recv(ws, 'CONNECTED', seconds=10)['data']

    def reject_assignment(ws, event_types):
        deadline = monotonic() + 1.5
        while monotonic() < deadline:
            try:
                frame = json.loads(ws.recv(timeout=max(0, deadline - monotonic())))
            except TimeoutError:
                return
            assert not (frame.get('sessionNo') == session and frame.get('type') in event_types), (
                'Duplicate or cross-tenant routing event')

    with (ExitStack() as sockets,
          psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as db):
        visitor_ws, _ = open_socket(sockets, 0, visitor['visitorToken'])
        client.recv(visitor_ws, 'JOINED', seconds=10)
        foreign_ws, _ = open_socket(sockets, 0, foreign['visitorToken'])
        client.recv(foreign_ws, 'JOINED', seconds=10)
        other_agent_ws, other_info = open_socket(sockets, 0, other_agent)
        origin, origin_info = open_socket(sockets, 0, agent)
        peer, peer_info = open_socket(sockets, 1, agent)
        agent_id = int(peer_info['id'])
        assert int(origin_info['id']) == agent_id and int(other_info['id']) != agent_id
        client.recv(peer, 'AGENTS',
                    lambda frame: {int(item['agentId']) for item in frame['data']['agents']} == {agent_id},
                    seconds=14)
        assert client.api('PUT', '/customer/agent-status', agent, data={'status': 2, 'maxConcurrency': 1})['connected']

        def lease_count():
            return db.execute("""
                SELECT count(*) FROM public.realtime_agent_lease
                 WHERE tenant_code=%s AND agent_id=%s AND expires_at > statement_timestamp()
                """, (tenant, agent_id)).fetchone()[0]

        assert lease_count() == 2
        origin.close()
        await_state(lambda: lease_count() == 1, 8, 'Closing one socket did not release its own lease')
        assert client.api('GET', '/customer/agent-status', agent)['mine']['connected']
        assert db.execute("""
            UPDATE public.session SET status=1, start_time=CASE WHEN session_no=%s
                   THEN clock_timestamp() - interval '1 minute' ELSE clock_timestamp() END
             WHERE tenant_code=%s AND session_no IN (%s,%s) AND agent_id IS NULL
            """, (session, tenant, session, waiting_no)).rowcount == 2

        db.execute('ALTER ROLE supportflow_realtime_feed NOLOGIN')
        try:
            assert db.execute("""
                SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                 WHERE usename='supportflow_realtime_feed' AND application_name='supportflow-realtime-message-feed'
                """).fetchall() == [(True,), (True,)]
            client.api('PUT', '/customer/agent-status', agent, data={'status': 1})
            assert db.execute("""
                SELECT agent_id FROM public.session WHERE tenant_code=%s AND session_no=%s AND status=3
                """, (tenant, session)).fetchone() == (agent_id,)
            assert db.execute("""
                SELECT agent_id FROM public.realtime_routing_notice WHERE tenant_code=%s AND session_no=%s
                """, (tenant, session)).fetchall() == [(agent_id,)]
        finally:
            db.execute('ALTER ROLE supportflow_realtime_feed LOGIN')

        assigned = client.recv(peer, 'ASSIGNED', lambda frame: frame['sessionNo'] == session, seconds=18)
        assert int(assigned['data']['agentId']) == agent_id
        joined = client.recv(visitor_ws, 'SESSION', lambda frame: frame['sessionNo'] == session, seconds=18)
        assert int(joined['data']['agentId']) == agent_id
        reject_assignment(peer, {'ASSIGNED'})
        reject_assignment(foreign_ws, {'SESSION', 'ASSIGNED'})
        reject_assignment(other_agent_ws, {'SESSION', 'QUEUE', 'ASSIGNED'})
        assert db.execute("""
            SELECT status, agent_id FROM public.session WHERE tenant_code=%s AND session_no=%s
            """, (tenant, waiting_no)).fetchone() == (1, None)

        names = docker('ps', '--format', '{{.ID}} {{.Name}}', 'realtime-service', capture_output=True).stdout
        killed, = [row.split()[0] for row in names.splitlines() if row.split()[-1].endswith('-realtime-service-2')]
        subprocess.run(['docker', 'kill', '--signal', 'KILL', killed],
                       check=True, capture_output=True, timeout=15)
        await_state(lambda: not client.api('GET', '/customer/agent-status', agent)['mine']['connected'],
                    65, 'The surviving realtime node did not expire the crashed agent lease')
        assert lease_count() == 0
        await_state(lambda: db.execute("""
            SELECT NOT is_connected FROM public.agent_status WHERE tenant_code=%s AND agent_id=%s
            """, (tenant, agent_id)).fetchone() == (True,), 15, 'Expired lease was not reconciled')
        assert client.api('GET', '/customer/agent-status', other_agent)['mine']['connected']
        assert db.execute("""
            UPDATE public.agent_status SET is_connected=true WHERE tenant_code=%s AND agent_id=%s
            """, (tenant, agent_id)).rowcount == 1
        assert not client.api('GET', '/customer/agent-status', agent)['mine']['connected']
        assert client.api('GET', '/customer/metrics/realtime', agent)['onlineAgents'] == 0
        client.api('PUT', '/customer/agent-status', agent, data={'status': 1, 'maxConcurrency': 3})
        assert db.execute("""
            SELECT status, agent_id FROM public.session WHERE tenant_code=%s AND session_no=%s
            """, (tenant, waiting_no)).fetchone() == (1, None)
        docker(*up)

    return {'realtime_replicas': 2, 'one_disconnect_did_not_remove_peer': True,
            'routing_notice_recovered_after_listener_loss': True, 'notice_count': 1,
            'visitor_received_assigned_state_on_another_replica': True, 'same_number_foreign_tenant_isolated': True,
            'capacity_and_crashed_agent_excluded_from_further_assignments': True,
            'authoritative_status_and_metrics_ignored_stale_legacy_flag': True}
