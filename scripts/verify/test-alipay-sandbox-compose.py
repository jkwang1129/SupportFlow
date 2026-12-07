"""Exercise production Compose with an isolated, signing Alipay protocol fixture."""
from __future__ import annotations

import argparse
import base64
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import runpy
import secrets
import shutil
import ssl
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
import time
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_HOST = 'openapi-sandbox.dl.alipaydev.com'
APP = '2026000100110001'
SELLER = '2088000100110001'
CALLBACK = '/billing/public/alipay-sandbox/notify'
KEYS = Path('/fixtures')


def canonical(fields, *, notification=False):
    excluded = {'sign', 'sign_type'} if notification else {'sign'}
    return '&'.join(f'{key}={value}' for key, value in sorted(fields.items()) if key not in excluded and value)


def fixture():
    trades = {}
    guard = Lock()

    def sign(value):
        signature = subprocess.check_output(['openssl', 'dgst', '-sha256', '-sign', str(KEYS / 'vendor.pem')],
                                            input=value.encode())
        return base64.b64encode(signature).decode()

    class AlipayFixture(BaseHTTPRequestHandler):
        def do_POST(self):
            path = urlsplit(self.path)
            body = self.rfile.read(int(self.headers.get('Content-Length', '0'))).decode()
            with guard:
                if path.path == '/fixture/scan':
                    order = trades[json.loads(body)['merchant_order_no']]
                    order['state'] = 'TRADE_SUCCESS'
                    order['paid_at'] = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')
                    fields = {'app_id': APP, 'seller_id': SELLER, 'out_trade_no': order['merchant_order_no'],
                              'trade_no': order['trade_no'], 'trade_status': order['state'],
                              'total_amount': order['amount'], 'gmt_payment': order['paid_at'], 'sign_type': 'RSA2'}
                    fields['sign'] = sign(canonical(fields, notification=True))
                    self.reply(fields)
                    return
                if path.path != '/gateway.do':
                    self.send_error(404)
                    return
                request = dict(parse_qsl(path.query) + parse_qsl(body))
                with NamedTemporaryFile() as signature:
                    signature.write(base64.b64decode(request['sign'], validate=True))
                    signature.flush()
                    checked = subprocess.run(['openssl', 'dgst', '-sha256', '-verify', str(KEYS / 'app-public.pem'),
                                              '-signature', signature.name], input=canonical(request).encode(),
                                             stdout=subprocess.DEVNULL, check=False)
                assert checked.returncode == 0 and request['app_id'] == APP and request['sign_type'] == 'RSA2'
                data = json.loads(request['biz_content'])
                merchant = data['out_trade_no']
                method = request['method']
                response = {'code': '10000', 'msg': 'Success', 'out_trade_no': merchant}
                if method == 'alipay.trade.precreate':
                    assert data['seller_id'] == SELLER and request['notify_url'] == 'https://pay.example.test/api' + CALLBACK
                    order = trades.setdefault(merchant, {'merchant_order_no': merchant, 'amount': data['total_amount'],
                                                         'trade_no': f'20261207000000{len(trades) + 1:012d}',
                                                         'state': 'WAIT_BUYER_PAY'})
                    assert order['amount'] == data['total_amount']
                    response['qr_code'] = 'https://qr.example.test/sandbox/' + merchant
                else:
                    assert method == 'alipay.trade.query'
                    order = trades[merchant]
                    response.update(trade_no=order['trade_no'], total_amount=order['amount'], trade_status=order['state'])
                    if 'paid_at' in order:
                        response['send_pay_date'] = order['paid_at']
                signed = json.dumps(response, separators=(',', ':'))
                self.reply({method.replace('.', '_') + '_response': response, 'sign': sign(signed)})

        def reply(self, value):
            payload = json.dumps(value, separators=(',', ':')).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json;charset=UTF-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            return

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(KEYS / 'tls.pem', KEYS / 'tls-key.pem')
    with ThreadingHTTPServer(('0.0.0.0', 443), AlipayFixture) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


def create_fixture_keys(directory):
    openssl, keytool = shutil.which('openssl'), shutil.which('keytool')
    if not openssl or not keytool:
        raise RuntimeError('OpenSSL and JDK keytool are required')
    for name in ('app', 'vendor'):
        subprocess.run([openssl, 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048', '-out', f'{name}.pem'],
                       cwd=directory, check=True, capture_output=True)
        subprocess.run([openssl, 'pkey', '-in', f'{name}.pem', '-pubout', '-out', f'{name}-public.pem'],
                       cwd=directory, check=True, capture_output=True)
    (directory / 'openssl-fixture.conf').write_text(
        f'[req]\nprompt = no\ndistinguished_name = dn\nx509_extensions = tls\n'
        f'[dn]\nCN = {FIXTURE_HOST}\n[tls]\nsubjectAltName = DNS:{FIXTURE_HOST},IP:127.0.0.1\n', encoding='ascii')
    subprocess.run([openssl, 'req', '-new', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
                    '-config', 'openssl-fixture.conf',
                    '-keyout', 'tls-key.pem', '-out', 'tls.pem'], cwd=directory, check=True, capture_output=True)
    subprocess.run([keytool, '-importcert', '-noprompt', '-alias', 'local-alipay-fixture', '-file', 'tls.pem',
                    '-keystore', 'trust.p12', '-storepass', 'changeit'], cwd=directory, check=True, capture_output=True)
    # The temporary host directory is private. Its bind-mounted test key must be readable as UID 10001.
    (directory / 'app.pem').chmod(0o644)


def run(options, directory):
    import httpx
    import psycopg

    smoke = runpy.run_path(str(Path(__file__).with_name('test-production-compose-smoke.py')))
    project = 'supportflow-alipay-test-' + secrets.token_hex(5)
    environment = smoke['test_environment']()
    create_fixture_keys(directory)
    environment.update(SUPPORTFLOW_ALIPAY_SANDBOX_APP_ID=APP, SUPPORTFLOW_ALIPAY_SANDBOX_SELLER_ID=SELLER,
                       SUPPORTFLOW_ALIPAY_SANDBOX_GATEWAY=f'https://{FIXTURE_HOST}/gateway.do',
                       SUPPORTFLOW_ALIPAY_SANDBOX_NOTIFY_URL='https://pay.example.test/api' + CALLBACK,
                       SUPPORTFLOW_ALIPAY_SANDBOX_APP_PRIVATE_KEY_PATH=(directory / 'app.pem').as_posix(),
                       SUPPORTFLOW_ALIPAY_SANDBOX_PLATFORM_PUBLIC_KEY_PATH=(directory / 'vendor-public.pem').as_posix())
    env_file = directory / 'empty.env'
    env_file.touch()
    override = directory / 'overrides.json'
    images = (*smoke['SERVICES'], 'db-migrate')
    patched = ('tenant-service', 'billing-service', 'db-migrate', 'frontend')
    services = {name: {'image': f'{options.image_project if name in patched else options.baseline_image_project}-{name}'}
                for name in images}
    services['postgres'] = {'ports': ['127.0.0.1::5432'], 'networks': ['supportflow-internal', 'test-edge']}
    services['frontend']['networks'] = ['supportflow-internal', 'test-edge']
    services['gateway']['networks'] = ['supportflow-internal', 'test-edge']
    services['user-service']['environment'] = {'SUPPORTFLOW_CAPTCHA_DEBUG': 'true', 'SUPPORTFLOW_REGISTER_CODE_DEBUG': 'true'}
    services['billing-service'].update(
        environment={'JAVA_TOOL_OPTIONS': '-Djavax.net.ssl.trustStore=/app/alipay-trust.p12 -Djavax.net.ssl.trustStorePassword=changeit'},
        volumes=[{'type': 'bind', 'source': (directory / 'trust.p12').as_posix(), 'target': '/app/alipay-trust.p12', 'read_only': True}])
    fixture_files = ('vendor.pem', 'app-public.pem', 'tls.pem', 'tls-key.pem')
    fixture_script = '/app/scripts/verify/alipay-fixture.py'
    services['synthetic-alipay'] = {
        'image': services['ai-service']['image'], 'user': '0:0',
        'healthcheck': {'test': ['CMD', 'python', '-c', 'import socket; socket.create_connection(("127.0.0.1", 443), 1).close()'],
                        'interval': '2s', 'timeout': '2s', 'retries': 5},
        'command': ['python', fixture_script, '--fixture'], 'ports': ['127.0.0.1::443'],
        'networks': {'supportflow-internal': {'aliases': [FIXTURE_HOST]}, 'test-edge': {}},
        'volumes': [{'type': 'bind', 'source': str(Path(__file__).resolve()), 'target': fixture_script, 'read_only': True},
                    *({'type': 'bind', 'source': (directory / name).as_posix(), 'target': f'/fixtures/{name}', 'read_only': True}
                      for name in fixture_files)],
    }
    override.write_text(json.dumps({'services': services, 'networks': {'supportflow-internal': {'internal': True},
                                                                     'test-edge': {}}}), encoding='utf-8')
    compose = ['docker', 'compose', '--project-name', project, '--env-file', str(env_file),
               '-f', 'compose.production.yaml', '-f', 'compose.alipay-sandbox.yaml', '-f', str(override)]

    def docker(*args, check=True, **kwargs):
        return subprocess.run([*compose, *args], cwd=ROOT, env=environment, check=check, text=True, **kwargs)

    def port(service, number):
        return int(docker('port', service, str(number), capture_output=True).stdout.strip().rsplit(':', 1)[1])

    sys.path.insert(0, str(ROOT / 'scripts' / 'security'))
    import acceptance_client as client

    try:
        docker('up', '-d', '--wait', '--wait-timeout', '25', '--no-build', 'synthetic-alipay')
        docker('up', '-d', '--wait', '--wait-timeout', '240', '--no-build', 'frontend', 'billing-service')
        database_port = port('postgres', 5432)
        provider_port = port('synthetic-alipay', 443)
        front_port = port('frontend', 8080)
        admin_password = secrets.token_urlsafe(28) + 'A9'
        subprocess.run([sys.executable, '-c', 'import getpass,runpy,sys; secret=sys.stdin.readline().strip(); '
                       'getpass.getpass=lambda _: secret; runpy.run_path("scripts/create-platform-admin.py",run_name="__main__")',
                       '--email', smoke['ADMIN_EMAIL']], input=admin_password + '\n', cwd=ROOT, check=True, text=True,
                       env={**environment, 'SUPPORTFLOW_DB_PORT': str(database_port), 'SUPPORTFLOW_DB_HOST': '127.0.0.1',
                            'SUPPORTFLOW_DB_USER': 'supportflow', 'SUPPORTFLOW_USER_DB': 'user_db', 'PYTHONPATH': str(ROOT / 'scripts')})
        client.client.close()
        ssl_context = ssl.create_default_context(cafile=directory / 'tls.pem')
        with (httpx.Client(base_url=f'http://127.0.0.1:{front_port}/api', timeout=45, trust_env=False) as client.client,
              httpx.Client(base_url=f'https://127.0.0.1:{provider_port}', verify=ssl_context, trust_env=False) as provider):
            admin = client.login(smoke['ADMIN_EMAIL'], admin_password)
            tenant = client.enroll(admin, 'alipay')
            tenant_code = client.api('GET', '/user/auth/me', tenant)['tenantCode']
            plan = next(item for item in client.api('GET', '/billing/plans', tenant) if item['planCode'] == 'STANDARD')
            ds = {'host': '127.0.0.1', 'port': database_port, 'user': 'supportflow', 'password': environment['SUPPORTFLOW_DB_PASSWORD']}
            return verify_orders(client, provider, psycopg, admin, tenant, tenant_code, plan, ds)
    except Exception:
        logs = docker('logs', '--no-color', '--tail', '30', 'synthetic-alipay', 'billing-service', 'tenant-service',
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False).stdout
        for key, value in environment.items():
            if key.startswith('SUPPORTFLOW_') and key.endswith(('_PASSWORD', '_SECRET', '_KEY')) and len(value) >= 24:
                logs = logs.replace(value, '[redacted]')
        print(logs, file=sys.stderr)
        raise
    finally:
        docker('down', '--volumes', '--remove-orphans')


def verify_orders(client, provider, pg, admin, tenant, tenant_code, plan, ds):
    settings = '/billing/platform/settings/payment-config'

    def enable_channel(enabled):
        client.api('PUT', settings, admin, {'onlinePayEnabled': enabled, 'alipayMerchantId': SELLER})

    results = []
    for confirmation in ('callback', 'query'):
        enable_channel(True)
        order = client.api('POST', '/billing/orders', tenant, {'planId': plan['id'], 'cycle': 2})
        order_no = order['orderNo']
        endpoint = f'/billing/orders/{order_no}/alipay-sandbox'
        started = client.api('POST', endpoint, tenant)
        assert started == client.api('POST', endpoint, tenant) and started['orderStatus'] == 1
        merchant = started['qrCode'].split('/')[-1]
        form = provider.post('/fixture/scan', json={'merchant_order_no': merchant}).raise_for_status().json()
        enable_channel(False)
        if confirmation == 'callback':
            for _ in range(2):
                assert client.client.post(CALLBACK, data=form).raise_for_status().text == 'success'
        else:
            receipt = client.api('POST', endpoint + '/reconcile', admin, params={'tenantCode': tenant_code})
            assert receipt['orderStatus'] == 2

        for _ in range(60):
            receipt = client.api('GET', endpoint, tenant)
            if receipt['activationStatus'] == 'APPLIED':
                break
            time.sleep(1)
        else:
            raise AssertionError(f'Plan activation did not finish for {confirmation}')
        assert receipt['orderStatus'] == 2 and receipt['qrCode'] is None
        with pg.connect(dbname='billing_db', **ds) as connection:
            order_id, pay_no, total, count = connection.execute('''
                SELECT o.id, p.pay_no, p.amount, count(*) OVER ()
                FROM billing_order o JOIN payment_record p ON p.order_id=o.id
                WHERE o.tenant_code=%s AND o.order_no=%s AND o.status=2 AND o.pay_method=1
                ''', (tenant_code, order_no)).fetchone()
            assert pay_no == form['trade_no'] and str(total) == form['total_amount'] and count == 1
        with pg.connect(dbname='tenant_db', **ds) as connection:
            current = connection.execute('''
                SELECT t.plan_id, r.outcome, q.qps_limit
                FROM tenant t JOIN paid_plan_receipt r ON r.tenant_code=t.tenant_code
                JOIN tenant_quota q ON q.tenant_code=t.tenant_code AND NOT q.is_deleted
                WHERE t.tenant_code=%s AND r.billing_order_id=%s
                ''', (tenant_code, order_id)).fetchone()
            assert current and current[:2] == (int(plan['id']), 'APPLIED') and current[2] > 0
        results.append({'confirmation': confirmation, 'order_no': order_no, 'merchant_order_no': merchant,
                        'provider_trade_no': pay_no, 'amount': str(total), 'ledger_records': count,
                        'tenant_receipt': current[1], 'qps_limit': current[2]})
    return {'provider': 'local_signed_alipay_fixture', 'checkout_disabled_during_confirmation': True, 'orders': results}


if __name__ == '__main__':
    if sys.argv[1:] == ['--fixture']:
        fixture()
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--image-project', required=True, help='Local images for billing, tenant, migration and frontend')
        parser.add_argument('--baseline-image-project', required=True, help='Local images for the remaining services')
        parser.add_argument('--output', type=Path, required=True)
        args = parser.parse_args()
        for project in (args.image_project, args.baseline_image_project):
            if not re.fullmatch(r'[a-z0-9][a-z0-9_-]+', project):
                parser.error('Invalid local image project name')
        artifacts = ROOT / '.local' / 'verification'
        artifacts.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='supportflow-alipay-fixture-', dir=artifacts) as temp:
            report = run(args, Path(temp))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(report, indent=2))
