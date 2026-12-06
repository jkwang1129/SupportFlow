"""Exercise alert scheduling, lost receipts, and replica takeover in disposable Compose."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
import subprocess
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit

import httpx
import psycopg


PUBLISH_ALERT = '/api/customer/internal/notifications/publish-alert'


def serve_receipt_proxy():
    attempts = []
    release_receipts = False
    lock = Lock()

    class Proxy(BaseHTTPRequestHandler):
        def respond(self, status, payload=b'{}'):
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path != '/attempts':
                self.respond(404)
                return
            with lock:
                payload = json.dumps(attempts).encode()
            self.respond(200, payload)

        def do_POST(self):
            nonlocal release_receipts
            if self.path == '/release-receipts':
                with lock:
                    release_receipts = True
                self.respond(200)
                return
            if urlsplit(self.path).path != PUBLISH_ALERT:
                self.respond(404)
                return
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 8192:
                self.respond(400)
                return
            body = self.rfile.read(size)
            notice = json.loads(body)
            upstream = HTTPConnection('customer-service', 9093, timeout=3)
            try:
                headers = {name: value for name, value in self.headers.items()
                           if name.lower() not in ('host', 'connection', 'content-length')}
                upstream.request('POST', self.path, body=body, headers=headers)
                receipt = upstream.getresponse()
                status, payload = receipt.status, receipt.read()
            finally:
                upstream.close()
            value = json.loads(payload) if status == 200 else {}
            delivered = value.get('code') == 0 and (value.get('data') or {}).get('delivered') is True
            with lock:
                drop = delivered and not release_receipts
                attempts.append({'event_id': notice['eventId'], 'peer': self.client_address[0],
                                 'delivered': delivered, 'dropped': drop})
            if drop:
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.respond(status, payload)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('0.0.0.0', 9089), Proxy) as server:
        server.serve_forever()


def await_value(probe, description, seconds=100):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if value := probe():
            return value
        sleep(0.4)
    raise AssertionError(description)


def verify_ops_schedule(docker, port, environment, dsn, admin, tenant, control):
    environment.update(
        SUPPORTFLOW_OBSERVABILITY_EVALUATE_MS='1500',
        SUPPORTFLOW_OBSERVABILITY_INITIAL_DELAY_MS='1000',
        SUPPORTFLOW_ACCEPTANCE_OPS_CUSTOMER_URL='http://ops-notice-proxy:9089',
    )
    proxy = f"http://127.0.0.1:{port('ops-notice-proxy', 9089)}"
    rules = (701, 702)
    with (psycopg.connect(dbname='ops_db', autocommit=True, **dsn) as ops,
          psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as customer,
          httpx.Client(timeout=8, trust_env=False) as http):

        def events():
            return ops.execute("""
                SELECT id, rule_id, tenant_code, notified, next_notification_at IS NOT NULL,
                       coalesce(next_notification_at > CURRENT_TIMESTAMP, false)
                  FROM public.observability_alert_event
                 WHERE rule_id IN (%s, %s) AND tenant_code IN (%s, %s)
                 ORDER BY rule_id, tenant_code
                """, (*rules, tenant, control)).fetchall()

        def attempts():
            response = http.get(proxy + '/attempts')
            response.raise_for_status()
            return response.json()

        def notices():
            return customer.execute("""
                SELECT ops_alert_event_id, tenant_code FROM public.notification
                 WHERE title LIKE 'AI %' AND content LIKE 'Ops schedule fixture %'
                 ORDER BY ops_alert_event_id
                """).fetchall()

        def evaluate(index):
            url = f"http://127.0.0.1:{port('ops-service', 9095, index)}/api/ops/platform/observability/evaluate"
            response = http.post(url, headers={'Authorization': 'Bearer ' + admin})
            response.raise_for_status()
            body = response.json()
            assert body['code'] == 0, 'Manual Ops evaluation failed'
            return body['data']

        with ops.transaction():
            assert ops.execute('SELECT pg_try_advisory_xact_lock(%s, %s)', (0x5355464C, 1)).fetchone() == (True,)
            with psycopg.connect(dbname='ai_db', **dsn) as ai:
                ai.execute("""
                    INSERT INTO public.ai_usage_record (id, tenant_code, model_key, scene, input_tokens, stat_date)
                    VALUES (701, %s, 'fixture-ops-metrics', 1, 100, CURRENT_DATE),
                           (702, %s, 'fixture-ops-metrics', 1, 100, CURRENT_DATE)
                    """, (tenant, control))
            with psycopg.connect(dbname='ops_db', **dsn) as writer:
                writer.execute("""
                    INSERT INTO public.observability_alert_rule
                        (id, rule_name, metric, threshold, scope, notify_tenant)
                    VALUES (%s, 'Ops schedule fixture enabled', 4, 1, 2, true),
                           (%s, 'Ops schedule fixture muted', 4, 1, 2, false)
                    """, rules)
            docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
                   '--scale', 'ops-service=2', 'ops-service')
            assert len(set(port('ops-service', 9095, index) for index in (1, 2))) == 2
            for index in (1, 2):
                assert evaluate(index) == {'created': 0, 'notified': 0}
            sleep(3)
            assert not events() and not attempts(), 'Evaluation ran while the shared lock was held'

        def first_pass():
            rows = events()
            calls = attempts()
            enabled = [row for row in rows if row[1] == rules[0]]
            if len(rows) == 4 and all(row[5] for row in enabled) and {
                    row['event_id'] for row in calls if row['dropped']} == {row[0] for row in enabled}:
                return rows, calls
            return None

        first_events, first_attempts = await_value(first_pass, 'Scheduled Ops evaluation or lost receipt never occurred')
        assert all(not row[3] and row[4] == (row[1] == rules[0]) for row in first_events)
        expected = {(row[0], row[2]) for row in first_events if row[1] == rules[0]}
        assert set(notices()) == expected and len(notices()) == 2
        leaders = {row['peer'] for row in first_attempts}
        assert len(leaders) == 1 and all(row['delivered'] and row['dropped'] for row in first_attempts)

        replicas = docker('ps', '-q', 'ops-service', capture_output=True).stdout.splitlines()
        assert len(replicas) == 2 and all(re.fullmatch('[a-f0-9]{12,64}', replica) for replica in replicas)
        peer_ids = {}
        for replica in replicas:
            networks = subprocess.check_output(
                ['docker', 'inspect', '--format', '{{json .NetworkSettings.Networks}}', replica],
                encoding='utf-8', timeout=10,
            )
            peer_ids.update({network['IPAddress']: replica for network in json.loads(networks).values()})
        publisher = next(iter(leaders))
        subprocess.run(['docker', 'kill', '--signal', 'KILL', peer_ids[publisher]],
                       check=True, capture_output=True, timeout=15)
        http.post(proxy + '/release-receipts').raise_for_status()
        await_value(lambda: sum(row[3] for row in events()) == 2, 'Surviving Ops replica did not confirm retries')
        confirmed = {row['event_id'] for row in attempts() if row['delivered'] and not row['dropped']
                     and row['peer'] != publisher}
        assert confirmed == {event_id for event_id, _ in expected}
        assert set(notices()) == expected and len(notices()) == 2, 'Receipt retry inserted duplicate notices'
        assert {(row[0], row[2]) for row in events() if row[3]} == expected
        assert all(not row[4] for row in events()), 'Successful or muted alerts were left eligible for retry'
    return {'ops_replicas': 2, 'manual_and_scheduled_lock': True, 'events_from_ai_usage': 4,
            'muted_events_skipped': 2, 'committed_receipts_lost': 2,
            'recovered_on_surviving_replica': 2, 'committed_notifications': 2}


if __name__ == '__main__':
    serve_receipt_proxy()
