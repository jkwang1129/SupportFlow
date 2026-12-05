"""Verify the customer scheduler's PostgreSQL lock and ticket SLA takeover."""
import subprocess
from time import monotonic, sleep
from uuid import uuid4

import psycopg


def verify_sla_takeover(docker, dsn, tenant):
    ticket_ids = (801, 802)
    ticket_numbers = (f'SLA-{uuid4().hex}', f'SLA-{uuid4().hex}')
    lock_key = (0x5355464C, 1)

    with psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as customer:
        def seed(database, index):
            database.execute("""
                INSERT INTO public.ticket (id, tenant_code, ticket_no, title, resolve_due)
                VALUES (%s, %s, %s, 'Scheduled SLA fixture', CURRENT_TIMESTAMP - interval '1 hour')
                """, (ticket_ids[index], tenant, ticket_numbers[index]))

        def count(index):
            return customer.execute("""
                SELECT count(*) FROM public.ticket_event WHERE tenant_code=%s AND ticket_id=%s AND event_type=8
                """, (tenant, ticket_ids[index])).fetchone()[0]

        def verify_notification(index):
            deadline = monotonic() + 45
            while monotonic() < deadline:
                events = count(index)
                notices = customer.execute("""
                    SELECT count(*) FROM public.notification
                    WHERE tenant_code=%s AND notify_type=2 AND title LIKE %s
                    """, (tenant, '%' + ticket_numbers[index] + '%')).fetchone()[0]
                if events and notices:
                    assert events == notices == 1
                    assert customer.execute("""
                        SELECT sla_state, sla_alerted FROM public.ticket WHERE tenant_code=%s AND id=%s
                        """, (tenant, ticket_ids[index])).fetchone() == (3, True)
                    return
                sleep(0.3)
            raise AssertionError('Scheduled SLA notification did not complete')

        with customer.transaction():
            assert customer.execute('SELECT pg_try_advisory_xact_lock(%s,%s)', lock_key).fetchone() == (True,)
            with psycopg.connect(dbname='customer_db', **dsn) as writer:
                seed(writer, 0)
            docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
                   '--force-recreate', '--scale', 'customer-service=2', 'customer-service')
            sleep(23)
            assert count(0) == 0
        verify_notification(0)
        replicas = docker('ps', '-q', 'customer-service', capture_output=True).stdout.splitlines()
        assert len(replicas) == 2
        processed = [replica for replica in replicas if ticket_numbers[0] in subprocess.check_output(
            ['docker', 'logs', replica], stderr=subprocess.STDOUT, encoding='utf-8', timeout=12)]
        assert len(processed) == 1
        subprocess.run(['docker', 'stop', '--timeout', '3', processed[0]], check=True, capture_output=True, timeout=15)
        seed(customer, 1)
        verify_notification(1)
        assert count(0) == count(1) == 1
    return {'customer_replicas': 2, 'shared_lock_blocked_sla_scan': True,
            'worker_exit_left_peer_to_process_new_ticket': True, 'single_alert_per_ticket': True}
