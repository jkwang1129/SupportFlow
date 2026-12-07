"""Run paid plan receipt tests with the production runtime role and disposable PostgreSQL 17."""
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts' / 'lib'))
from isolated_postgres import disposable_postgres
from migration_engine import load_plan, run_plan


def main():
    maven = shutil.which('mvn')
    if not maven:
        raise RuntimeError('Maven and JDK 25 are required')
    with disposable_postgres() as (connect, environment):
        plans = load_plan()
        for database, plan in plans.items():
            with connect(database) as connection:
                run_plan(connection, plan[:-1] if database == 'tenant_db' else plan)
        roles = ('USER', 'TENANT', 'CUSTOMER', 'BILLING', 'OPS', 'AI', 'KB', 'CUSTOMER_PLATFORM', 'ID_LEASE')
        passwords = {f'SUPPORTFLOW_{role}_DB_PASSWORD': secrets.token_hex(24) for role in roles}
        variables = [part for key in passwords for part in ('-e', key)]
        command = ['docker', 'exec', '-i', '-e', 'PGPASSWORD', *variables,
                   environment['SUPPORTFLOW_TEST_PG_CONTAINER'], 'psql', '-wXq', '-h', '127.0.0.1',
                   '-U', 'supportflow', '-d', 'postgres', '-v', 'ON_ERROR_STOP=1']
        grants = (ROOT / 'backend/deploy/db-init/40-runtime-roles.sql').read_bytes()
        grant_env = {**os.environ, **passwords, 'PGPASSWORD': environment['SUPPORTFLOW_DB_PASSWORD']}
        subprocess.run(command, input=grants, env=grant_env, check=True, timeout=90)
        with connect('tenant_db') as connection:
            run_plan(connection, plans['tenant_db'])
        subprocess.run(command, input=grants, env=grant_env, check=True, timeout=90)
        with connect('tenant_db') as connection:
            assert connection.execute("""SELECT has_table_privilege('supportflow_tenant', 'paid_plan_receipt', 'SELECT'),
                has_table_privilege('supportflow_tenant', 'paid_plan_receipt', 'INSERT'),
                has_table_privilege('supportflow_tenant', 'paid_plan_receipt', 'UPDATE, DELETE')""").fetchone() == (True, True, False)
        port = environment['SUPPORTFLOW_DB_PORT']
        subprocess.run([maven, '-B', '-f', 'backend/pom.xml', '-pl', 'supportflow-tenant-service', '-am',
                        '-Dtest=PaidPlanReceiptPostgresTest', '-Dsurefire.failIfNoSpecifiedTests=false', 'test'],
                       cwd=ROOT, env={**os.environ, 'SUPPORTFLOW_TEST_PAID_PLAN_PASSWORD': passwords['SUPPORTFLOW_TENANT_DB_PASSWORD'],
                                      'SUPPORTFLOW_TEST_PAID_PLAN_URL': f'jdbc:postgresql://127.0.0.1:{port}/tenant_db?connectTimeout=2'},
                       check=True, timeout=180)


if __name__ == '__main__':
    main()
