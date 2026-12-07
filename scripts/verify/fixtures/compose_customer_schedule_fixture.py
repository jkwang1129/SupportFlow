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
        maintenance = verify_customer_maintenance(customer, dsn, tenant)
        processed = [replica for replica in replicas if ticket_numbers[0] in subprocess.check_output(
            ['docker', 'logs', replica], stderr=subprocess.STDOUT, encoding='utf-8', timeout=12)]
        assert len(processed) == 1
        subprocess.run(['docker', 'stop', '--timeout', '3', processed[0]], check=True, capture_output=True, timeout=15)
        seed(customer, 1)
        verify_notification(1)
        assert count(0) == count(1) == 1
    return {'customer_replicas': 2, 'shared_lock_blocked_sla_scan': True,
            'worker_exit_left_peer_to_process_new_ticket': True, 'single_alert_per_ticket': True,
            'other_maintenance': maintenance}


def verify_customer_maintenance(database, dsn, tenant):
    """Hold each task lock and observe the business result once a replica can claim it."""
    from fixtures.compose_monitoring_fixture import wait_for

    def observed():
        qa = database.execute('SELECT count(*) FROM qa_alert WHERE tenant_code=%s AND message_id=883004 AND rule_id=883003',
                              (tenant,)).fetchone()[0]
        tag = database.execute('SELECT count(*) FROM customer_tag WHERE tenant_code=%s AND customer_id=883001 AND tag_id=883002 AND NOT is_deleted',
                               (tenant,)).fetchone()[0]
        metrics = database.execute('''SELECT session_count, customer_message_count, update_time FROM agent_daily_metric
            WHERE tenant_code=%s AND agent_id=883006 ORDER BY stat_date''', (tenant,)).fetchall()
        return qa, tag, metrics

    with database.transaction():
        for job in (3, 4, 5):
            assert database.execute('SELECT pg_try_advisory_xact_lock(%s,%s)', (0x5355464C, job)).fetchone() == (True,)
        with psycopg.connect(dbname='customer_db', **dsn) as writer:
            writer.execute("""INSERT INTO customer (id,tenant_code,customer_no,name,level,last_active)
                VALUES (883001,%s,'SCHEDULE_C','Scheduled profile',3,now())""", (tenant,))
            writer.execute("""INSERT INTO customer_tag_def (id,tenant_code,tag_code,tag_name,tag_group,tag_type,rule_metric,rule_op,rule_value)
                VALUES (883002,%s,'SCHEDULE_RULE','Scheduled rule','Fixture',2,'LEVEL','GTE',3)""", (tenant,))
            writer.execute("""INSERT INTO qa_rule (id,tenant_code,rule_name,rule_type,rule_content,is_realtime,timeout_seconds)
                VALUES (883003,%s,'Scheduled timeout fixture',5,'Fixture',TRUE,10)""", (tenant,))
            writer.execute("""INSERT INTO session (id,tenant_code,channel_id,session_no,customer_id,agent_id,status,last_msg_seq,start_time)
                VALUES (883005,%s,1,'SCHEDULE_SESSION',883001,883006,3,1,date_trunc('day', now()) - interval '1 hour')""", (tenant,))
            writer.execute("""INSERT INTO session_message (id,tenant_code,session_id,msg_no,seq,msg_type,sender_type,visible_to,content,send_time)
                VALUES (883004,%s,883005,'SCHEDULE_MESSAGE',1,1,1,1,'Synthetic unanswered customer message',date_trunc('day', now()) - interval '1 hour')""", (tenant,))
        sleep(6)
        assert observed() == (0, 0, [])

    try:
        wait_for(lambda: (results := observed())[0:2] == (1, 1) and len(results[2]) == 1,
                 'QA alert, rule tag and agent metric generated by customer scheduler', seconds=32)
    except AssertionError as failure:
        raise AssertionError(f'Customer maintenance rows (QA, tag, metrics): {observed()}') from failure
    _, _, metrics = observed()
    first_update = metrics[0][2]
    wait_for(lambda: (rows := observed()[2]) and rows[0][2] > first_update,
             'customer scheduler completed another aggregation cycle', seconds=20)
    qa, tag, metrics = observed()
    assert (qa, tag) == (1, 1) and [row[:2] for row in metrics] == [(1, 1)]
    return {'locks_blocked_qa_tags_and_metrics': True, 'single_qa_alert': qa,
            'single_active_rule_tag': tag, 'recomputed_agent_days': len(metrics)}
