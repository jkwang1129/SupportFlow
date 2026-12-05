"""Run the Java worker lease acceptance test with a disposable PostgreSQL 17 cluster."""
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts' / 'lib'))
from database_init import initialize_databases
from isolated_postgres import disposable_postgres


def run():
    maven = shutil.which('mvn')
    if not maven:
        raise RuntimeError('Maven and JDK 25 are required')
    with disposable_postgres(initialize=False) as (_, settings):
        initialize_databases(settings)
        port = settings['SUPPORTFLOW_DB_PORT']
        password = secrets.token_hex(24)
        roles = ('USER', 'TENANT', 'CUSTOMER', 'BILLING', 'OPS', 'AI', 'KB', 'CUSTOMER_PLATFORM')
        role_passwords = {f'SUPPORTFLOW_{role}_DB_PASSWORD': secrets.token_hex(24) for role in roles}
        role_passwords['SUPPORTFLOW_ID_LEASE_DB_PASSWORD'] = password
        variables = [part for key in role_passwords for part in ('-e', key)]
        subprocess.run([
            'docker', 'exec', '-i', '-e', 'PGPASSWORD', *variables,
            settings['SUPPORTFLOW_TEST_PG_CONTAINER'], 'psql', '-wXq', '-h', '127.0.0.1',
            '-U', 'supportflow', '-d', 'postgres', '-v', 'ON_ERROR_STOP=1',
        ], input=(ROOT / 'backend/deploy/db-init/40-runtime-roles.sql').read_bytes(), check=True, timeout=90,
            env={**os.environ, **role_passwords, 'PGPASSWORD': settings['SUPPORTFLOW_DB_PASSWORD']})
        subprocess.run([maven, '-B', '-f', 'backend/pom.xml', '-pl', 'supportflow-common', '-am',
                        '-Dtest=PostgresSnowflakeLeaseTest', 'test'], cwd=ROOT, check=True, timeout=180,
                       env={**os.environ, 'SUPPORTFLOW_TEST_ID_LEASE_PASSWORD': password,
                            'SUPPORTFLOW_TEST_ID_LEASE_URL': f'jdbc:postgresql://127.0.0.1:{port}/ops_db?connectTimeout=2',
                            'SUPPORTFLOW_TEST_ID_LEASE_ADMIN_PASSWORD': settings['SUPPORTFLOW_DB_PASSWORD']})


if __name__ == '__main__':
    run()
