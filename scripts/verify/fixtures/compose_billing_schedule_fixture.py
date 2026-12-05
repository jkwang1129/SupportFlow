"""Exercise monthly statement coordination through two scheduled Java services."""
import re
import subprocess
from time import monotonic, sleep

import psycopg


def verify_statement_takeover(docker, environment, dsn, first_tenant, second_tenant):
    take_lock = 'SELECT pg_try_advisory_xact_lock(%s, %s)'
    lock_key = (0x5355464C, 1)
    statement_query = """
        SELECT tenant_code, id, cycle_key, update_time FROM public.billing_statement
        WHERE tenant_code IN (%s, %s) AND NOT is_deleted ORDER BY tenant_code
    """
    tenants = (first_tenant, second_tenant)

    def statements(connection):
        return {row[0]: row[1:] for row in connection.execute(statement_query, tenants)}

    def wait_for_statements(connection, wanted):
        deadline = monotonic() + 35
        while monotonic() < deadline:
            found = statements(connection)
            if set(found) == wanted:
                return found
            sleep(0.25)
        raise AssertionError(f'Expected {len(wanted)} fixture statements, found {len(found)}')

    with (psycopg.connect(dbname='billing_db', autocommit=True, **dsn) as billing,
          psycopg.connect(dbname='tenant_db', autocommit=True, **dsn) as registry):
        plan_id = billing.execute('SELECT min(id) FROM public.plan WHERE NOT is_deleted').fetchone()[0]
        assert plan_id is not None and not statements(billing)
        assert registry.execute("""
            UPDATE public.tenant SET plan_id=CASE WHEN tenant_code=%s THEN %s ELSE NULL END
            WHERE tenant_code IN (%s, %s) AND status=1 AND NOT is_deleted
            """, (first_tenant, plan_id, *tenants)).rowcount == 2
        with billing.transaction():
            assert billing.execute(take_lock, lock_key).fetchone() == (True,)
            environment['SUPPORTFLOW_ACCEPTANCE_STATEMENT_CRON'] = '*/3 * * * * *'
            docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
                   '--scale', 'billing-service=2', 'billing-service')
            sleep(7)
            assert not statements(billing), 'Billing scheduler wrote while the shared lock was held'

        first = wait_for_statements(billing, {first_tenant})
        replicas = docker('ps', '-q', 'billing-service', capture_output=True).stdout.splitlines()
        assert len(replicas) == 2 and all(re.fullmatch('[a-f0-9]{12,64}', replica) for replica in replicas)
        wrote_first = f'生成账单 tenant={first_tenant} cycle='
        owners = [replica for replica in replicas if wrote_first in subprocess.check_output(
            ['docker', 'logs', replica], stderr=subprocess.STDOUT, encoding='utf-8', timeout=12)]
        assert len(owners) == 1
        subprocess.run(['docker', 'stop', '--timeout', '3', owners[0]], check=True, capture_output=True, timeout=15)
        assert registry.execute('UPDATE public.tenant SET plan_id=%s WHERE tenant_code=%s',
                                (plan_id, second_tenant)).rowcount == 1
        both = wait_for_statements(billing, set(tenants))
        assert both[first_tenant] == first[first_tenant]
        assert both[first_tenant][1] == both[second_tenant][1]
        assert ((both[first_tenant][0] >> 12) & 1023) != ((both[second_tenant][0] >> 12) & 1023)
        sleep(7)
        assert statements(billing) == both, 'The next tick recalculated previously issued statements'
    return {'billing_replicas': 2, 'database_lock_blocked_both': True, 'remaining_replica_completed_missing_tenant': True,
            'statements_in_cycle': 2, 'repeated_ticks_preserved_preexisting_statements': True}
