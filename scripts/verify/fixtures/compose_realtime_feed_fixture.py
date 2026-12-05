"""Exercise committed chat streams on two real realtime nodes."""
from contextlib import ExitStack
import secrets
from time import monotonic

import psycopg
from websockets.sync.client import connect


def verify_realtime_feed(docker, port, client, environment, dsn, tenant, other_tenant, channel, other_channel,
                         agent, observed_tokens):
    docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
           '--scale', 'realtime-service=2', 'realtime-service')
    ports = [port('realtime-service', 9096, replica) for replica in (1, 2)]
    assert ports[0] != ports[1]
    visitor = client.open_visitor(channel['appKey'], 'Message feed fixture')
    foreign = client.open_visitor(other_channel['appKey'], 'Other tenant fixture')
    session = visitor['sessionNo']
    with psycopg.connect(dbname='customer_db', **dsn) as admin:
        assert admin.execute('UPDATE public.session SET session_no=%s WHERE tenant_code=%s AND session_no=%s',
                             (session, other_tenant, foreign['sessionNo'])).rowcount == 1
        assert admin.execute('SELECT count(*) FROM public.session WHERE session_no=%s AND tenant_code IN (%s,%s)',
                             (session, tenant, other_tenant)).fetchone() == (2,)
    # The normal resume endpoint issues a valid, tenant-bound token for the fixture's same-number session.
    foreign = client.api('POST', '/customer/sessions/open', data={
        'appKey': other_channel['appKey'], 'visitorToken': foreign['visitorIdentityToken'],
    })
    assert foreign['sessionNo'] == session and not foreign['created']
    observed_tokens.extend((visitor['visitorToken'], foreign['visitorToken'], agent))

    def socket(stack, node, token, *, visitor_socket):
        ws = stack.enter_context(connect(f'ws://127.0.0.1:{ports[node]}/ws/realtime?token={token}',
                                        proxy=None, open_timeout=8))
        client.recv(ws, 'CONNECTED', seconds=10)
        if not visitor_socket:
            client.send(ws, 'JOIN', session)
        client.recv(ws, 'JOINED', lambda frame: frame['sessionNo'] == session, seconds=10)
        return ws

    def receive(ws, expected):
        return client.recv(ws, 'MESSAGE', lambda frame: frame.get('data', {}).get('content') == expected,
                           seconds=14)['data']

    def exclude(ws, markers, seconds=1.4):
        deadline = monotonic() + seconds
        while monotonic() < deadline:
            try:
                raw = ws.recv(timeout=max(0, deadline - monotonic()))
            except TimeoutError:
                return
            assert not any(marker in raw for marker in markers), 'A duplicate or unauthorized message was delivered'

    def send_message(ws, kind, content, key=None):
        key = key or secrets.token_hex(12)
        client.send(ws, kind, session, clientMsgNo=key, msgType=1, content=content)
        return client.recv(ws, 'ACK', lambda frame: frame.get('clientMsgNo') == key, seconds=14)['data']

    ordinary = 'Cross-node chat ' + secrets.token_hex(10)
    note = 'Internal note ' + secrets.token_hex(10)
    missed_wakeup = 'Listener recovery ' + secrets.token_hex(10)
    offline = 'Reconnect history ' + secrets.token_hex(10)
    with ExitStack() as sockets:
        origin = socket(sockets, 0, visitor['visitorToken'], visitor_socket=True)
        visitor_peer = socket(sockets, 1, visitor['visitorToken'], visitor_socket=True)
        foreign_peer = socket(sockets, 1, foreign['visitorToken'], visitor_socket=True)
        agent_origin = socket(sockets, 0, agent, visitor_socket=False)
        agent_peer = socket(sockets, 1, agent, visitor_socket=False)

        key = secrets.token_hex(12)
        first = send_message(origin, 'SEND', ordinary, key)
        assert receive(visitor_peer, ordinary)['msgNo'] == first['msgNo']
        assert receive(agent_peer, ordinary)['msgNo'] == first['msgNo']
        assert send_message(origin, 'SEND', ordinary, key)['msgNo'] == first['msgNo']
        exclude(visitor_peer, (ordinary,))

        sent_note = send_message(agent_origin, 'NOTE', note)
        assert receive(agent_peer, note)['msgNo'] == sent_note['msgNo']
        assert sent_note['visibleTo'] == 2
        exclude(visitor_peer, (note,))
        exclude(foreign_peer, (ordinary, note))

        with psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as admin:
            admin.execute('ALTER ROLE supportflow_realtime_feed NOLOGIN')
            try:
                readers = admin.execute("""
                    SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename='supportflow_realtime_feed'
                    """).fetchall()
                assert readers == [(True,), (True,)]
                saved = send_message(origin, 'SEND', missed_wakeup)
            finally:
                admin.execute('ALTER ROLE supportflow_realtime_feed LOGIN')
        assert receive(visitor_peer, missed_wakeup)['msgNo'] == saved['msgNo']
        assert receive(agent_peer, missed_wakeup)['msgNo'] == saved['msgNo']
        exclude(foreign_peer, (missed_wakeup,))
        visitor_peer.close()

        sent_offline = send_message(origin, 'SEND', offline)
        assert receive(agent_peer, offline)['msgNo'] == sent_offline['msgNo']
        visitor_peer = socket(sockets, 1, visitor['visitorToken'], visitor_socket=True)
        client.send(visitor_peer, 'SYNC', session, data={'afterSeq': first['seq']})
        recovered = client.recv(visitor_peer, 'SYNCED', seconds=14)['data']['messages']
        assert sum(item['msgNo'] == sent_offline['msgNo'] for item in recovered) == 1
        assert all(item['visibleTo'] == 1 for item in recovered)
        assert all(item['content'] != note for item in recovered)
        exclude(foreign_peer, (offline,))

    feed_settings = {**dsn, 'user': 'supportflow_realtime_feed',
                     'password': environment['SUPPORTFLOW_REALTIME_FEED_DB_PASSWORD']}
    with psycopg.connect(dbname='customer_db', **feed_settings) as restricted:
        assert restricted.execute("""
            SELECT has_table_privilege(current_user,'public.realtime_message_head','SELECT'),
                   has_table_privilege(current_user,'public.realtime_message_head','INSERT,UPDATE,DELETE'),
                   has_table_privilege(current_user,'public.session_message','SELECT')
            """).fetchone() == (True, False, False)
    return {'realtime_replicas': 2, 'same_session_number_isolated_by_tenant': True, 'cross_node_ordinary_message': True,
            'same_key_retry_did_not_rebroadcast': True, 'internal_note_delivered_only_to_agent': True,
            'committed_message_recovered_after_listen_disconnect': True, 'reconnect_sync_excluded_notes': True,
            'database_reader_could_not_read_message_content': True}
