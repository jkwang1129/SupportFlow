"""TLS mailboxes for the disposable production Compose test stack."""

import imaplib
import secrets
import smtplib
import ssl
import subprocess
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

from fixtures.compose_monitoring_fixture import wait_for


HOST = 'synthetic-mail'
DOMAIN = 'supportflow.test'
SMTP_PORT = 3465
IMAP_PORT = 3993
STORE_PASSWORD = 'fixture-only'
IMAGE = 'greenmail/standalone@sha256:6922187fce3d4947e558f13e19f0902344506361f45aa765f952d42c0b508a3a'


def override(directory):
    server = directory / 'mail-server.p12'
    trust = directory / 'mail-trust.p12'
    certificate = directory / 'mail-certificate.pem'

    def keytool(*args):
        subprocess.run(['keytool', *map(str, args)], check=True, capture_output=True)

    # A separate, short-lived trust root for this isolated test. Neither the cert nor the key is reused.
    keytool('-genkeypair', '-alias', 'mail-fixture', '-dname', f'CN={HOST}', '-keyalg', 'RSA', '-validity', '2',
            '-ext', f'SAN=dns:{HOST},ip:127.0.0.1',
            '-storetype', 'PKCS12', '-keystore', server, '-storepass', STORE_PASSWORD)
    keytool('-exportcert', '-alias', 'mail-fixture', '-keystore', server, '-storepass', STORE_PASSWORD,
            '-rfc', '-file', certificate)
    keytool('-importcert', '-alias', 'mail-fixture', '-file', certificate, '-keystore', trust,
            '-storetype', 'PKCS12', '-storepass', STORE_PASSWORD, '-noprompt')
    for file in (server, trust):
        file.chmod(0o644)  # Disposable bind mounts must be readable by the two non-root images.
    return {
        HOST: {
            'image': IMAGE,
            # The upstream entrypoint echoes its complete Java command, including mailbox passwords.
            'entrypoint': ['/bin/sh', '-c', 'exec java $$GREENMAIL_OPTS -jar greenmail-standalone.jar'],
            'environment': {
                'GREENMAIL_OPTS': (
                    '-Dgreenmail.setup.test.smtps -Dgreenmail.setup.test.imaps -Dgreenmail.hostname=0.0.0.0 '
                    '-Dgreenmail.users.login=email -Dgreenmail.tls.keystore.file=/tmp/mail-server.p12 '
                    f'-Dgreenmail.tls.keystore.password={STORE_PASSWORD} '
                    '-Dgreenmail.users=${SUPPORTFLOW_SMOKE_MAIL_USERS:?}'
                ),
            },
            'volumes': [{'type': 'bind', 'source': str(server), 'target': '/tmp/mail-server.p12', 'read_only': True}],
            'ports': [f'127.0.0.1::{SMTP_PORT}', f'127.0.0.1::{IMAP_PORT}'],
            'networks': ['supportflow-internal', 'smoke-edge'],
        },
        'customer-service': {
            'environment': {
                'SUPPORTFLOW_MAIL_INBOUND_INTERVAL_MS': '2000',
                'JAVA_TOOL_OPTIONS': ('-Djavax.net.ssl.trustStore=/tmp/mail-trust.p12 '
                                      f'-Djavax.net.ssl.trustStorePassword={STORE_PASSWORD}'),
            },
            'volumes': [{'type': 'bind', 'source': str(trust), 'target': '/tmp/mail-trust.p12', 'read_only': True}],
        },
    }


def mailbox_passwords():
    return {f'{name}@{DOMAIN}': secrets.token_hex(20) for name in ('support-a', 'support-b', 'visitor-a', 'visitor-b')}


def verify_mail_channels(client, docker, port, directory: Path, passwords, dsn, tenants):
    import psycopg

    smtp_port, imap_port = port(HOST, SMTP_PORT), port(HOST, IMAP_PORT)
    tls = ssl.create_default_context(cafile=str(directory / 'mail-certificate.pem'))
    message_id = f'<same-{secrets.token_hex(8)}@{DOMAIN}>'
    mailboxes = []

    for (account, tenant), suffix in zip(tenants, ('a', 'b'), strict=True):
        address, sender = f'support-{suffix}@{DOMAIN}', f'visitor-{suffix}@{DOMAIN}'
        channel = client.api('POST', '/customer/channels', account,
                             data={'name': 'Mail protocol fixture', 'channelType': 6})
        config = client.api('PUT', f"/customer/channels/{channel['id']}/native", account, data={
            'imapHost': HOST, 'imapPort': str(IMAP_PORT), 'imapUsername': address, 'imapPassword': passwords[address],
            'smtpHost': HOST, 'smtpPort': str(SMTP_PORT), 'smtpUsername': address, 'smtpPassword': passwords[address],
            'imapSince': '2000-01-01', 'autoReplyTemplate': 'Accepted ticket {ticketNo}',
        })
        assert config['configured']
        if channel['status'] != 1:
            client.api('POST', f"/customer/channels/{channel['id']}/status", account, data={'enabled': True})

        message = EmailMessage()
        message['From'], message['To'], message['Message-ID'] = sender, address, message_id
        message['Subject'] = 'Mail acceptance ' + secrets.token_hex(8)
        message.set_content('Body for ' + message['Subject'])
        mailboxes.append((tenant, int(channel['id']), sender, address, message))

    def deliver(sender, message):
        with smtplib.SMTP_SSL('127.0.0.1', smtp_port, context=tls, timeout=8) as smtp:
            smtp.login(sender, passwords[sender])
            assert not smtp.send_message(message)

    def accepted_receipts(sender, address):
        with imaplib.IMAP4_SSL('127.0.0.1', imap_port, ssl_context=tls, timeout=8) as mailbox:
            mailbox.login(sender, passwords[sender])
            assert mailbox.select(readonly=True)[0] == 'OK'
            status, raw_ids = mailbox.search(None, 'ALL')
            assert status == 'OK'
            messages = []
            for uid in raw_ids[0].split():
                status, raw = mailbox.fetch(uid, '(RFC822)')
                assert status == 'OK'
                received = BytesParser(policy=policy.default).parsebytes(raw[0][1])
                assert received['From'].addresses[0].addr_spec == address
                assert received['To'].addresses[0].addr_spec == sender
                # The normal conversation flow may also send a bot reply. Count threaded ticket receipts here.
                if received['In-Reply-To'] == message_id:
                    messages.append(received)
            return messages

    for _tenant, _channel_id, sender, address, message in mailboxes:
        deliver(sender, message)
        wait_for(lambda: accepted_receipts(sender, address), 'SMTP receipt observed in the visitor IMAP mailbox', seconds=70)
        deliver(sender, message)

    def repeated_mail_polled():
        logs = docker('logs', '--no-color', 'customer-service', capture_output=True, profile='runtime').stdout
        return all(any(f'tenant={tenant} channelId={channel_id} 检查 2 封、新建 0 封、之前已处理 2 封' in line
                       for line in logs.splitlines()) for tenant, channel_id, *_ in mailboxes)

    wait_for(repeated_mail_polled, 'both repeated messages classified as duplicates by the IMAP poller', seconds=70)
    outcomes = []
    for tenant, channel_id, sender, address, message in mailboxes:
        receipts = accepted_receipts(sender, address)
        assert len(receipts) == 1, f'Expected one threaded ticket receipt, got {len(receipts)}'
        receipt = receipts[0]
        assert receipt['References'] == message_id
        assert receipt['X-SupportFlow-Mail'] == 'outbound'
        with psycopg.connect(dbname='customer_db', **dsn) as database:
            assert database.execute('''
                SELECT tenant_code, channel_id FROM channel_inbound_log
                WHERE channel_id=%s AND dedupe_key=%s
                ''', (channel_id, 'mail:' + message_id)).fetchall() == [(tenant, channel_id)]
            tickets = database.execute('SELECT tenant_code, ticket_no, session_no FROM ticket WHERE title=%s',
                                       (str(message['Subject']),)).fetchall()
            assert len(tickets) == 1 and tickets[0][0] == tenant
            _, ticket_no, session_no = tickets[0]
            body = receipt.get_body(preferencelist=('plain',)).get_content()
            assert ticket_no in receipt['Subject'] and f'Accepted ticket {ticket_no}' in body
            assert database.execute('''
                SELECT m.sender_type FROM session_message m JOIN session s ON s.id=m.session_id
                WHERE s.tenant_code=%s AND m.tenant_code=s.tenant_code AND s.session_no=%s AND m.client_msg_no=%s
                ''', (tenant, session_no, 'mail-mail:' + message_id)).fetchall() == [(1,)]
        outcomes.append({'tenant_code': tenant, 'inbound_rows': 1, 'tickets': 1, 'receipts_delivered': 1})
    return {'provider': 'greenmail_local', 'authenticated_tls': ['imaps', 'smtps'], 'shared_message_id': True,
            'retransmissions': len(mailboxes), 'mailboxes': outcomes}
