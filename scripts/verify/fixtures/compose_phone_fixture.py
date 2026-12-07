"""Exercise the public hotline webhook and the Java speech adapter without a vendor account."""

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
import secrets
import time
from urllib.parse import urlsplit
import wave


HOST = 'synthetic-phone'
PORT = 9087
RECORDING = f'http://{HOST}:{PORT}/recording.wav'
TRANSCRIPT = '本地热线录音协议验证'


def wav_bytes():
    audio = BytesIO()
    with wave.open(audio, 'wb') as wav:
        wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        wav.writeframes(b'\x00\x00' * 1600)
    return audio.getvalue()


def verify_phone_channels(client, dsn, tenants):
    import psycopg
    from fixtures.compose_monitoring_fixture import wait_for

    call_id = 'local-' + secrets.token_hex(8)
    outcomes = []
    for (account, tenant), index in zip(tenants, (1, 2), strict=True):
        channel = client.api('POST', '/customer/channels', account,
                             data={'name': 'Hotline fixture', 'channelType': 5})
        secret = secrets.token_hex(24)
        client.api('PUT', f"/customer/channels/{channel['id']}/native", account, data={'webhookSecret': secret,
                   'ivrMenu': json.dumps([{'key': '1', 'label': '订单查询', 'action': 'bot'},
                                          {'key': '0', 'label': '人工客服', 'action': 'agent'}])})
        if channel['status'] != 1:
            client.api('POST', f"/customer/channels/{channel['id']}/status", account, data={'enabled': True})
        path = '/customer/native/phone/' + channel['appKey']
        caller = '1700000000' + str(index)

        def callback(payload, kind='event'):
            timestamp = str(time.time_ns() // 1_000_000)
            body = json.dumps(payload, ensure_ascii=False).encode()
            signature = hmac.new(secret.encode(), timestamp.encode() + b'\n' + body, 'sha256').hexdigest()
            response = client.client.post(path + '/' + kind, content=body, headers={
                'Content-Type': 'application/json', 'X-SupportFlow-Timestamp': timestamp,
                'X-SupportFlow-Signature': signature})
            assert response.status_code == 200
            if kind == 'tts':
                assert response.headers.get('Content-Type', '').startswith('audio/wav'), response.text[:200]
                return response.content
            result = response.json()
            assert result['code'] == 0, (payload.get('event'), result['code'])
            return result['data']

        def event(kind, **fields):
            return callback({'event': kind, 'callId': call_id, 'from': caller, **fields})

        incoming = event('incoming')
        assert incoming['action'] == 'play' and incoming['say'] and len(incoming['menu']) == 2
        assert event('incoming')['duplicated']
        assert event('dtmf', digits='1')['action'] == 'play'
        assert event('dtmf', digits='0')['action'] == 'transfer'
        assert event('answered', agentName='Fixture staff')['sessionNo'] == incoming['sessionNo']
        recording = event('recording', recordingUrl=RECORDING)
        assert recording['recordingUrl'] == RECORDING and event('recording', recordingUrl=RECORDING)['duplicated']
        hangup = event('hangup', intent='订单查询', action='已转人工', duration='42')
        assert hangup['ticketNo'] and hangup['sessionNo'] == incoming['sessionNo']
        assert event('hangup', duration='42')['duplicated']
        assert callback({'text': incoming['say'], 'format': 'wav'}, 'tts') == wav_bytes()
        with psycopg.connect(dbname='customer_db', **dsn) as database:
            def recording_transcribed():
                row = database.execute('''SELECT asr_status, asr_text FROM channel_call_record
                    WHERE tenant_code=%s AND channel_id=%s AND call_id=%s''', (tenant, channel['id'], call_id)).fetchone()
                return row == (1, TRANSCRIPT)

            wait_for(recording_transcribed, 'committed call received signed ASR transcript', seconds=35)
            assert database.execute('''SELECT status, duration_seconds, ticket_no FROM channel_call_record
                WHERE tenant_code=%s AND channel_id=%s AND call_id=%s''', (tenant, channel['id'], call_id)).fetchall() == [
                (3, 42, hangup['ticketNo'])]
            assert database.execute('SELECT count(*) FROM ticket WHERE tenant_code=%s AND session_no=%s AND source=2',
                                    (tenant, incoming['sessionNo'])).fetchone() == (1,)
        outcomes.append({'tenant_code': tenant, 'tickets': 1, 'transcript': True, 'tts_wav': True, 'duplicates': 3})
    return {'provider': 'local_signed_speech_protocol_fixture', 'shared_call_id': True, 'channels': outcomes}


if __name__ == '__main__':
    audio = wav_bytes()
    ai_secret = os.environ['SUPPORTFLOW_AI_CUSTOMER_SECRET'].encode()

    class Speech(BaseHTTPRequestHandler):
        def send_payload(self, body, media_type):
            self.send_response(200)
            self.send_header('Content-Type', media_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == '/recording.wav':
                self.send_payload(audio, 'audio/wav')
            else:
                self.send_error(404)

        def do_POST(self):
            target = urlsplit(self.path)
            tenant = self.headers.get('X-Tenant-Code', '')
            auth = self.headers.get('X-SupportFlow-AI-Auth', '').split(':')
            if not tenant or len(auth) != 3 or auth[0] != 'customer' or not auth[1].isdigit():
                self.send_error(401)
                return
            canonical = '\n'.join(('supportflow-ai:v1', 'customer', auth[1], 'POST', target.path, tenant)).encode()
            verified = hmac.compare_digest(auth[2], hmac.new(ai_secret, canonical, hashlib.sha256).hexdigest())
            if not verified or not 0 <= int(auth[1]) - int(time.time()) <= 30:
                self.send_error(401)
                return
            body = self.rfile.read(int(self.headers['Content-Length']))
            if target.path.endswith('/asr') and target.query == 'format=wav&sample_rate=16000' and body == audio:
                self.send_payload(json.dumps({'available': True, 'text': TRANSCRIPT}).encode(), 'application/json')
            elif target.path.endswith('/tts') and (req := json.loads(body)).get('tenant_code') == tenant and req.get('text'):
                self.send_payload(audio, 'audio/wav')
            else:
                self.send_error(400)

        def log_message(self, *_args):
            pass

    ThreadingHTTPServer(('0.0.0.0', PORT), Speech).serve_forever()
