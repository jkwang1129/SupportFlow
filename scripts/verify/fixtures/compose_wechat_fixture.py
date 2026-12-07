"""Exercise the public WeChat callbacks and the actual outbound HTTP client."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import socket
import subprocess
from threading import Lock
from time import monotonic, sleep, time
from urllib.parse import parse_qs, urlsplit


def provider():
    secret = os.environ['SUPPORTFLOW_SMOKE_WECHAT_APP_SECRET']
    generations, tokens, calls = {}, {}, []
    mutex = Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path)
            with mutex:
                if path.path == '/observed':
                    self.reply({'token_requests': generations, 'calls': calls})
                    return
                if path.path != '/cgi-bin/token':
                    self.send_error(404)
                    return
                query = parse_qs(path.query)
                if query.get('secret') != [secret] or query.get('grant_type') != ['client_credential']:
                    self.reply({'errcode': 40001})
                    return
                app_id, = query['appid']
                generation = generations.get(app_id, 0) + 1
                generations[app_id] = generation
                token = secrets.token_hex(20)
                tokens[token] = (app_id, generation)
                self.reply({'access_token': token, 'expires_in': 7200})

        def do_POST(self):
            path = urlsplit(self.path)
            if path.path != '/cgi-bin/message/custom/send':
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            token, = parse_qs(path.query)['access_token']
            with mutex:
                app_id, generation = tokens[token]
                text = body['text']['content']
                outcome = 'expired' if generation == 1 else 'accepted'
                if text.startswith('Unconfirmed delivery '):
                    outcome = 'response_lost'
                calls.append({'app_id': app_id, 'generation': generation, 'recipient': body['touser'],
                              'content': text, 'type': body['msgtype'], 'outcome': outcome})
                if outcome == 'response_lost':
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.reply({'errcode': 42001 if outcome == 'expired' else 0})

        def reply(self, value):
            encoded = json.dumps(value).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(('0.0.0.0', 9089), Handler) as server:
        server.serve_forever()


def callback(client, app_id, key, token, mini_app, openid, message_id):
    xml = (f'<xml><ToUserName>{app_id}</ToUserName><FromUserName>{openid}</FromUserName>'
           f'<MsgType>text</MsgType><Content>你好</Content><MsgId>{message_id}</MsgId></xml>').encode()
    plain = secrets.token_bytes(16) + len(xml).to_bytes(4, 'big') + xml + app_id.encode()
    padding = 32 - len(plain) % 32
    encrypted = subprocess.run(['openssl', 'enc', '-aes-256-cbc', '-K', key.hex(), '-iv', key[:16].hex(), '-nopad'],
                               input=plain + bytes([padding]) * padding, capture_output=True, check=True).stdout
    ciphertext = base64.b64encode(encrypted).decode()
    timestamp, nonce = str(int(time())), secrets.token_hex(10)
    signature = hashlib.sha1(''.join(sorted((token, timestamp, nonce, ciphertext))).encode()).hexdigest()
    endpoint = f'/customer/wechat/{app_id}/' + ('miniapp' if mini_app else 'callback')
    params = {'timestamp': timestamp, 'nonce': nonce, 'msg_signature': signature}
    if mini_app:
        response = client.client.post(endpoint, params=params, json={'Encrypt': ciphertext})
    else:
        response = client.client.post(endpoint, params=params, content=f'<xml><Encrypt>{ciphertext}</Encrypt></xml>',
                                      headers={'Content-Type': 'application/xml'})
    assert response.status_code == 200 and response.text == 'success', 'WeChat callback did not acknowledge'


def verify_wechat_channels(client, dsn, fixture_port, app_secret, primary, primary_code, other, other_code):
    import httpx
    import psycopg

    def observed():
        return httpx.get(f'http://127.0.0.1:{fixture_port}/observed', timeout=5, trust_env=False).raise_for_status().json()

    def received(predicate):
        deadline = monotonic() + 45
        while monotonic() < deadline:
            matches = [row for row in observed()['calls'] if predicate(row)]
            if matches:
                return matches[0]
            sleep(.25)
        raise AssertionError('Expected delivery did not reach the WeChat protocol fixture')

    report = []
    openid = 'shared-test-openid'
    message_id = '57284330000001001'
    for mini_app, account, tenant in ((False, primary, primary_code), (True, other, other_code)):
        app_id, token = 'wx' + secrets.token_hex(8), secrets.token_hex(12)
        key = secrets.token_bytes(32)
        channel = client.api('POST', '/customer/channels', account,
                             data={'name': 'WeChat protocol fixture', 'channelType': 2})
        if channel['status'] != 1:
            client.api('POST', f"/customer/channels/{channel['id']}/status", account, data={'enabled': True})
        client.api('PUT', f"/customer/channels/{channel['id']}/wechat", account, data={
            'appId': app_id, 'appSecret': app_secret, 'token': token,
            'aesKey': base64.b64encode(key).decode().rstrip('='), 'platform': 2 if mini_app else 1,
        })
        for _attempt in range(2):
            callback(client, app_id, key, token, mini_app, openid, message_id)
        reply = received(lambda row: row['app_id'] == app_id and row['outcome'] == 'accepted')
        assert reply['recipient'] == openid and reply['type'] == 'text'
        with psycopg.connect(dbname='customer_db', **dsn) as database:
            session_no, = database.execute('SELECT session_no FROM wechat_customer_bind WHERE tenant_code=%s AND app_id=%s',
                                           (tenant, app_id)).fetchone()
            assert database.execute('''SELECT count(*) FROM wechat_inbound_log
                                       WHERE tenant_code=%s AND app_id=%s AND msg_id=%s''',
                                    (tenant, app_id, message_id)).fetchone() == (1,)
            assert database.execute('''
                SELECT count(*) FILTER (WHERE m.sender_type=1),
                       count(*) FILTER (WHERE m.sender_type=3 AND m.content=%s),
                       (SELECT count(*) FROM agent_result_receipt r WHERE r.tenant_code=s.tenant_code
                          AND EXISTS (SELECT 1 FROM session_message result WHERE result.session_id=s.id AND result.id=r.message_id))
                FROM session s JOIN session_message m ON m.tenant_code=s.tenant_code AND m.session_id=s.id
                WHERE s.tenant_code=%s AND s.session_no=%s GROUP BY s.tenant_code, s.id
                ''', (reply['content'], tenant, session_no)).fetchone() == (1, 1, 0 if mini_app else 1)
        calls = [row for row in observed()['calls'] if row['app_id'] == app_id]
        assert [row['outcome'] for row in calls] == ['expired', 'accepted']
        assert all(row['content'] == reply['content'] for row in calls)
        report.append({'platform': 'mini_program' if mini_app else 'public_account', 'session_no': session_no,
                       'app_id': app_id, 'duplicate_callbacks': 1, 'confirmed_bot_deliveries': 1,
                       'token_requests': observed()['token_requests'][app_id], 'durable_result_receipts': 0 if mini_app else 1})

    app_id, session_no = (report[0][field] for field in ('app_id', 'session_no'))
    with psycopg.connect(dbname='customer_db', **dsn) as database:
        assert database.execute('''
            INSERT INTO wechat_customer_bind(id,tenant_code,app_id,openid,customer_id,customer_no,session_no)
            SELECT 850000000000000001,tenant_code,app_id,'other-session-openid',customer_id,customer_no,'CLOSED_OTHER_SESSION'
            FROM wechat_customer_bind WHERE tenant_code=%s AND app_id=%s AND session_no=%s
            ''', (primary_code, app_id, session_no)).rowcount == 1
    normal = 'Agent reply ' + secrets.token_hex(8)
    private = 'Internal note ' + secrets.token_hex(8)
    unknown = 'Unconfirmed delivery ' + secrets.token_hex(8)
    with client.socket(primary) as ws:
        client.recv(ws, 'CONNECTED', seconds=15)
        client.send(ws, 'JOIN', session_no)
        client.recv(ws, 'JOINED', seconds=15)
        for kind, value in (('NOTE', private), ('SEND', normal), ('SEND', unknown)):
            key = secrets.token_hex(12)
            client.send(ws, kind, session_no, clientMsgNo=key, msgType=1, content=value)
            client.recv(ws, 'ACK', lambda frame: frame.get('clientMsgNo') == key, seconds=15)
    attempts = [row for row in observed()['calls'] if row['content'] in (normal, private, unknown)]
    assert [(row['app_id'], row['content'], row['outcome']) for row in attempts] == [
        (app_id, normal, 'accepted'), (app_id, unknown, 'response_lost')]
    assert all(row['recipient'] == openid for row in attempts)
    with psycopg.connect(dbname='customer_db', **dsn) as database:
        persisted = database.execute('''
            SELECT m.content,m.visible_to FROM session_message m JOIN session s
            ON s.tenant_code=m.tenant_code AND s.id=m.session_id
            WHERE s.tenant_code=%s AND s.session_no=%s AND m.content IN (%s,%s,%s) ORDER BY m.seq
            ''', (primary_code, session_no, private, normal, unknown)).fetchall()
        assert persisted == [(private, 2), (normal, 1), (unknown, 1)]
    return {'provider': 'local_wechat_protocol_fixture', 'channels': report, 'shared_openid_and_message_id': True,
            'confirmed_agent_deliveries': 1, 'internal_notes_sent': 0, 'unknown_attempts': 1,
            'different_session_binding_ignored': True, 'agent_messages_persisted': len(persisted)}


if __name__ == '__main__':
    provider()
