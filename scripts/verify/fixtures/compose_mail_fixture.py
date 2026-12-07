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
FAULT_HOST = 'synthetic-mail-ack-loss'
DOMAIN = 'supportflow.test'
SMTP_PORT = 3465
IMAP_PORT = 3993
STORE_PASSWORD = 'fixture-only'
IMAGE = 'greenmail/standalone@sha256:6922187fce3d4947e558f13e19f0902344506361f45aa765f952d42c0b508a3a'


def override(directory, ai_image):
    server = directory / 'mail-server.p12'
    trust = directory / 'mail-trust.p12'
    certificate = directory / 'mail-certificate.pem'
    key = directory / 'mail-key.pem'

    def keytool(*args):
        subprocess.run(['keytool', *map(str, args)], check=True, capture_output=True)

    # A separate, short-lived trust root for this isolated test. Neither the cert nor the key is reused.
    keytool('-genkeypair', '-alias', 'mail-fixture', '-dname', f'CN={HOST}', '-keyalg', 'RSA', '-validity', '2',
            '-ext', f'SAN=dns:{HOST},dns:{FAULT_HOST},ip:127.0.0.1',
            '-storetype', 'PKCS12', '-keystore', server, '-storepass', STORE_PASSWORD)
    keytool('-exportcert', '-alias', 'mail-fixture', '-keystore', server, '-storepass', STORE_PASSWORD,
            '-rfc', '-file', certificate)
    keytool('-importcert', '-alias', 'mail-fixture', '-file', certificate, '-keystore', trust,
            '-storetype', 'PKCS12', '-storepass', STORE_PASSWORD, '-noprompt')
    subprocess.run(['openssl', 'pkcs12', '-in', str(server), '-nocerts', '-nodes', '-out', str(key),
                    '-passin', f'pass:{STORE_PASSWORD}'], check=True, capture_output=True)
    for file in (server, trust, key):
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
        FAULT_HOST: {
            'image': ai_image,
            'healthcheck': {'disable': True},
            'command': ['python', '/tmp/smtps_ack_loss_fixture.py'],
            'volumes': [{'type': 'bind', 'source': str(source), 'target': target, 'read_only': True} for source, target in (
                (certificate, '/tmp/mail-certificate.pem'), (key, '/tmp/mail-key.pem'),
                (Path(__file__).with_name('smtps_ack_loss_fixture.py'), '/tmp/smtps_ack_loss_fixture.py'),
            )],
            'networks': ['supportflow-internal'],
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

    def accepted_receipts(sender, address, thread_id):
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
                if received['In-Reply-To'] == thread_id:
                    messages.append(received)
            return messages

    for _tenant, _channel_id, sender, address, message in mailboxes:
        deliver(sender, message)
        wait_for(lambda: accepted_receipts(sender, address, message_id), 'SMTP receipt observed in the visitor IMAP mailbox', seconds=70)
        deliver(sender, message)

    def repeated_mail_polled():
        logs = docker('logs', '--no-color', 'customer-service', capture_output=True, profile='runtime').stdout
        return all(any(f'tenant={tenant} channelId={channel_id} 检查 2 封、新建 0 封、之前已处理 2 封' in line
                       for line in logs.splitlines()) for tenant, channel_id, *_ in mailboxes)

    wait_for(repeated_mail_polled, 'both repeated messages classified as duplicates by the IMAP poller', seconds=70)
    outcomes = []
    for tenant, channel_id, sender, address, message in mailboxes:
        receipts = accepted_receipts(sender, address, message_id)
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
            delivery, = database.execute('''
                SELECT id FROM mail_receipt_delivery WHERE tenant_code=%s AND ticket_no=%s AND state='ACCEPTED'
                  AND recipient IS NULL AND subject IS NULL AND body IS NULL AND attempts=1
                ''', (tenant, ticket_no)).fetchone()
            assert receipt['Message-ID'] == f'<supportflow-receipt-{delivery}@supportflow.invalid>'
        outcomes.append({'tenant_code': tenant, 'inbound_rows': 1, 'tickets': 1, 'receipts_delivered': 1})
    recovery = verify_recovery(client, docker, dsn, tenants, mailboxes[0], deliver, accepted_receipts)
    return {'provider': 'greenmail_local', 'authenticated_tls': ['imaps', 'smtps'], 'shared_message_id': True,
            'retransmissions': len(mailboxes), 'mailboxes': outcomes, 'receipt_recovery': recovery}


def verify_recovery(client, docker, dsn, tenants, mailbox, deliver, accepted_receipts):
    import psycopg
    from fixtures.compose_hitl_fixture import invite

    tenant, channel_id, sender, address, _original = mailbox
    account = tenants[0][0]
    other_account = tenants[1][0]
    native = f'/customer/channels/{channel_id}/native'
    for owner in (account, other_account):
        assert client.api('GET', '/user/members/access', owner)['roleCode'] == 'ADMIN'
    agent = invite(client, account, 'AGENT')

    def message_for(scenario):
        message = EmailMessage()
        message['From'], message['To'] = sender, address
        message['Message-ID'] = f'<{scenario}-{secrets.token_hex(8)}@{DOMAIN}>'
        message['Subject'] = 'Mail recovery ' + secrets.token_hex(8)
        message.set_content('Body for ' + message['Subject'])
        return message

    with psycopg.connect(dbname='customer_db', **dsn, autocommit=True) as database:
        def read(message):
            return database.execute('''
                SELECT t.ticket_no, r.state, r.attempts, r.result_code FROM ticket t
                JOIN mail_receipt_delivery r ON t.tenant_code=r.tenant_code AND t.ticket_no=r.ticket_no
                WHERE t.tenant_code=%s AND t.title=%s AND r.channel_id=%s
                ''', (tenant, str(message['Subject']), channel_id)).fetchone()

        def state_is(message, state, code=None):
            row = read(message)
            return row and row[1] == state and (code is None or row[3] == code)

        rollback = message_for('rollback')
        database.execute('CREATE SEQUENCE check_mail_receipt_insert_rollback')
        database.execute('GRANT USAGE ON SEQUENCE check_mail_receipt_insert_rollback TO supportflow_customer_tenant')
        database.execute('''
            CREATE FUNCTION check_mail_receipt_insert_rollback() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM nextval('check_mail_receipt_insert_rollback');
                RAISE EXCEPTION 'synthetic queue insert failure';
            END $$
            ''')
        database.execute('''
            CREATE TRIGGER check_mail_receipt_insert_rollback BEFORE INSERT ON mail_receipt_delivery
            FOR EACH ROW EXECUTE FUNCTION check_mail_receipt_insert_rollback()
            ''')
        try:
            deliver(sender, rollback)
            wait_for(lambda: database.execute('SELECT is_called FROM check_mail_receipt_insert_rollback').fetchone()[0],
                     'inbound transaction attempted to insert receipt')
            assert not database.execute('SELECT 1 FROM ticket WHERE title=%s', (str(rollback['Subject']),)).fetchone()
            assert not database.execute('SELECT 1 FROM channel_inbound_log WHERE channel_id=%s AND dedupe_key=%s',
                                        (channel_id, 'mail:' + str(rollback['Message-ID']))).fetchone()
            assert not accepted_receipts(sender, address, rollback['Message-ID'])
        finally:
            database.execute('DROP TRIGGER check_mail_receipt_insert_rollback ON mail_receipt_delivery')
            database.execute('DROP FUNCTION check_mail_receipt_insert_rollback()')
            database.execute('DROP SEQUENCE check_mail_receipt_insert_rollback')
        wait_for(lambda: state_is(rollback, 'ACCEPTED'), 'mail redelivery after the inbound transaction rolled back')
        assert len(accepted_receipts(sender, address, rollback['Message-ID'])) == 1

        retry = message_for('retry')
        client.api('PUT', native, account, data={'smtpPort': '3466'})
        deliver(sender, retry)
        wait_for(lambda: state_is(retry, 'PENDING', 'SMTP_NOT_CONNECTED'), 'retry after known pre-send connection failure')
        assert read(retry)[2] == 1 and not accepted_receipts(sender, address, retry['Message-ID'])
        retry_ticket = read(retry)[0]
        assert database.execute('''
            UPDATE mail_receipt_delivery SET due_at=clock_timestamp()+interval '3 minutes'
            WHERE tenant_code=%s AND ticket_no=%s AND state='PENDING' AND attempts=1
            ''', (tenant, retry_ticket)).rowcount == 1
        # The next customer-service process must pick up the committed pending row.
        client.api('PUT', native, account, data={'smtpPort': str(SMTP_PORT)})
        service_id = docker('ps', '-q', 'customer-service', capture_output=True).stdout.strip()
        docker('kill', '-s', 'SIGKILL', 'customer-service')
        docker('up', '-d', '--wait', '--wait-timeout', '120', '--no-deps', '--no-build', '--force-recreate',
               '--scale', 'customer-service=2', 'customer-service', profile='runtime')
        instances = docker('ps', '-q', 'customer-service', capture_output=True).stdout.splitlines()
        assert len(instances) == 2 and service_id not in instances
        assert database.execute('''
            UPDATE mail_receipt_delivery SET due_at=clock_timestamp()
            WHERE tenant_code=%s AND ticket_no=%s AND state='PENDING' AND attempts=1
            ''', (tenant, retry_ticket)).rowcount == 1
        wait_for(lambda: state_is(retry, 'ACCEPTED'), 'pending delivery recovered by the replacement process')
        assert read(retry)[2] == 2 and len(accepted_receipts(sender, address, retry['Message-ID'])) == 1

        unknown = message_for('ack-loss')
        client.api('PUT', native, account, data={'smtpHost': FAULT_HOST})
        deliver(sender, unknown)
        wait_for(lambda: state_is(unknown, 'UNKNOWN'), 'lost SMTP confirmation persisted as unknown')
        ticket_no, _, attempts, code = read(unknown)
        assert (attempts, code) == (1, 'UNKNOWN')
        assert len(accepted_receipts(sender, address, unknown['Message-ID'])) == 1
        endpoint = f'{native}/mail-receipts/{ticket_no}'
        assert client.api('GET', endpoint, other_account, want_failure=True) == 40401
        assert client.api('POST', endpoint + '/resolve', other_account, data={'decision': 'DISMISSED', 'note': 'fixture'},
                          want_failure=True) == 40401
        assert client.api('GET', endpoint, agent, want_failure=True) == 40301
        assert client.api('POST', endpoint + '/resolve', agent, data={'decision': 'DISMISSED', 'note': 'fixture'},
                          want_failure=True) == 40301
        before = client.api('GET', endpoint, account)
        assert before['state'] == 'UNKNOWN' and 'recipient' not in before and 'body' not in before
        assert accepted_receipts(sender, address, unknown['Message-ID'])[0]['Message-ID'] == (
            f"<supportflow-receipt-{before['id']}@supportflow.invalid>")
        resolution = {'decision': 'ACCEPTED', 'note': 'Confirmed in fixture mailbox by stable Message-ID'}
        first = client.api('POST', endpoint + '/resolve', account, data=resolution)
        assert first['state'] == 'ACCEPTED' and first['resolvedBy'] and first['resolvedAt']
        assert client.api('POST', endpoint + '/resolve', account, data=resolution) == first
        assert read(unknown)[2] == 1 and len(accepted_receipts(sender, address, unknown['Message-ID'])) == 1
        client.api('PUT', native, account, data={'smtpHost': HOST})
        docker('up', '-d', '--wait', '--wait-timeout', '120', '--no-deps', '--no-build', '--scale',
               'customer-service=1', 'customer-service', profile='runtime')
    return {'rolled_back_without_sending': True, 'retry_recovered_after_process_replacement': True,
            'known_failure_attempts': 2, 'lost_ack_attempts': 1, 'unknown_resolved_as_accepted': True,
            'replacement_instances': len(instances), 'cross_tenant_lookup_and_resolution_denied': True,
            'agent_lookup_and_resolution_denied': True}
