"""Fail over a disposable two-node PostgreSQL 17 cluster and measure acknowledged writes."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts' / 'lib'))
from database_init import initialize_databases


IMAGE = 'pgvector/pgvector:pg17'
BOOTSTRAP_STANDBY = """
set -eu
umask 077
printf '%s:*:*:supportflow_replication:%s\\n' "$PRIMARY_HOST" "$REPLICATION_PASSWORD" >/tmp/replication.pgpass
chown postgres:postgres /tmp/replication.pgpass "$PGDATA"
chmod 0700 "$PGDATA"
gosu postgres pg_basebackup -D "$PGDATA" -R -X stream --checkpoint=fast -d "host=$PRIMARY_HOST user=supportflow_replication passfile=/tmp/replication.pgpass application_name=supportflow_standby"
# Keep the base backup's primary_conninfo but remove the source's own sync target.
gosu postgres sed -i -E '/^[[:space:]]*synchronous_standby_names[[:space:]]*=/d' "$PGDATA/postgresql.auto.conf"
exec docker-entrypoint.sh postgres -c hot_standby=on
"""
JDBC_PROBE = """
import java.sql.DriverManager;
class ReadWriteProbe {
    public static void main(String[] args) throws Exception {
        var url = "jdbc:postgresql://127.0.0.1:" + args[0] + ",127.0.0.1:" + args[1]
            + "/customer_db?targetServerType=primary&connectTimeout=2&hostRecheckSeconds=1";
        try (var connection = DriverManager.getConnection(url, "supportflow", System.getenv("PGPASSWORD"));
             var statement = connection.createStatement();
             var rows = statement.executeQuery("SELECT pg_is_in_recovery(), count(*) FROM ha_drill_receipts")) {
            if (!rows.next() || rows.getBoolean(1) || rows.getInt(2) != Integer.parseInt(args[2])) {
                throw new IllegalStateException("JDBC did not reach the writable database with expected receipts");
            }
        }
    }
}
"""


def docker(*args, check=True, extra_env=None, timeout=100):
    return subprocess.run(['docker', *args], check=check, capture_output=True, text=True, encoding='utf-8',
                          env={**os.environ, **(extra_env or {})}, timeout=timeout)


def until(check, message, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except psycopg.OperationalError:
            pass
        time.sleep(0.3)
    raise RuntimeError(message)


def query(connect, statement, values=()):
    with connect() as conn:
        return conn.execute(statement, values).fetchall()


def assert_jdbc(jar, ports, password, count):
    with TemporaryDirectory(prefix='supportflow-ha-jdbc-') as directory:
        source = Path(directory) / 'ReadWriteProbe.java'
        source.write_text(JDBC_PROBE, encoding='utf-8')
        subprocess.run(['java', '-cp', str(jar), str(source), *ports, str(count)], check=True,
                       env={**os.environ, 'PGPASSWORD': password}, timeout=35)


def drill(rows, jdbc_jar):
    prefix = 'supportflow-ha-' + secrets.token_hex(5)
    primary, standby, retired = prefix + '-primary', prefix + '-standby', prefix + '-fenced'
    password, replication_password = secrets.token_hex(24), secrets.token_hex(24)
    # Do not accept container names, existing volumes or a configurable network from the caller.
    with ExitStack() as stack:
        docker('network', 'create', prefix)
        stack.callback(docker, 'network', 'rm', prefix, check=False)
        for name in (retired, primary, standby):
            stack.callback(docker, 'rm', '--force', '--volumes', name, check=False)
        common = ('--network', prefix, '--publish', '127.0.0.1::5432')
        docker('run', '-d', '--name', primary, *common, '-e', 'POSTGRES_USER=supportflow',
               '-e', 'POSTGRES_PASSWORD', IMAGE, '-c', 'wal_level=replica', '-c', 'max_wal_senders=5',
               '-c', 'wal_keep_size=128MB', extra_env={'POSTGRES_PASSWORD': password})

        def port(name):
            return docker('port', name, '5432/tcp').stdout.strip().rsplit(':', 1)[1]

        primary_port = port(primary)

        def connect(database='postgres', *, ports=(primary_port,), read_write=False):
            return psycopg.connect(host=','.join('127.0.0.1' for _ in ports), port=','.join(ports),
                                   user='supportflow', password=password, dbname=database, connect_timeout=2,
                                   target_session_attrs='read-write' if read_write else 'any', autocommit=True,
                                   options='-c statement_timeout=12000')

        until(lambda: query(connect, 'SELECT 1'), 'Primary did not start')
        initialize_databases({
            **os.environ, 'SUPPORTFLOW_DB_HOST': '127.0.0.1', 'SUPPORTFLOW_DB_PORT': primary_port,
            'SUPPORTFLOW_DB_PASSWORD': password, 'SUPPORTFLOW_MIGRATION_DB_USER': 'supportflow',
        })
        with connect() as conn:
            conn.execute("SELECT set_config('password_encryption', 'scram-sha-256', false)")
            # The fixture is random hexadecimal and has no external inputs.
            conn.execute(f"CREATE ROLE supportflow_replication WITH REPLICATION LOGIN PASSWORD '{replication_password}'")
        address = docker('inspect', '-f', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}', primary).stdout.strip()
        subnet = docker('network', 'inspect', '-f', '{{(index .IPAM.Config 0).Subnet}}', prefix).stdout.strip()
        docker('exec', primary, 'sh', '-c',
               'printf "\\nhost replication supportflow_replication %s scram-sha-256\\n" "$1" >> "$PGDATA/pg_hba.conf"',
               'sh', subnet)
        assert query(connect, 'SELECT pg_reload_conf()') == [(True,)]
        docker('run', '-d', '--name', standby, *common, '--entrypoint', '/bin/sh',
               '-e', 'PRIMARY_HOST=' + address, '-e', 'REPLICATION_PASSWORD', IMAGE, '-c', BOOTSTRAP_STANDBY,
               extra_env={'REPLICATION_PASSWORD': replication_password})
        standby_port = port(standby)

        def standby_connection():
            return connect(ports=(standby_port,))

        until(lambda: query(standby_connection, 'SELECT pg_is_in_recovery()') == [(True,)],
              'Standby did not start in recovery')
        with connect() as conn:
            conn.execute("ALTER SYSTEM SET synchronous_standby_names = 'FIRST 1 (supportflow_standby)'")
            conn.execute("ALTER SYSTEM SET synchronous_commit = 'remote_apply'")
            conn.execute('SELECT pg_reload_conf()')
        until(lambda: query(connect, 'SELECT state, sync_state FROM pg_stat_replication') == [('streaming', 'sync')],
              'Standby did not enter synchronous streaming')

        ports = (standby_port, primary_port)
        nonce_password, nonce_digest = secrets.token_hex(24), secrets.token_hex(32)

        with connect() as conn:
            conn.execute(f"ALTER ROLE supportflow_nonce LOGIN PASSWORD '{nonce_password}'")

        def consume_nonce(expiry):
            with psycopg.connect(host='127.0.0.1,127.0.0.1', port=','.join(ports),
                                 user='supportflow_nonce', password=nonce_password, dbname='ops_db',
                                 target_session_attrs='read-write', connect_timeout=2, autocommit=True) as conn:
                assert conn.execute(
                    "SELECT has_table_privilege(current_user,'public.internal_nonce_receipt','SELECT')"
                ).fetchone() == (False,)
                return conn.execute('SELECT public.supportflow_consume_internal_nonce(%s, %s)',
                                    (nonce_digest, expiry)).fetchone()[0]

        def application_connection():
            return connect('customer_db', ports=ports, read_write=True)

        def ops_connection():
            return connect('ops_db', ports=ports, read_write=True)

        worker_owner = uuid4()
        leased_worker, _, reserved_through = query(ops_connection,
            'SELECT * FROM public.supportflow_snowflake_lease(%s, NULL::smallint)', (worker_owner,))[0]

        with application_connection() as writer:
            assert writer.info.port == int(primary_port)
            writer.execute('CREATE TABLE ha_drill_receipts(id bigint PRIMARY KEY, committed_at timestamptz DEFAULT clock_timestamp())')
            for number in range(1, rows + 1):
                writer.execute('INSERT INTO ha_drill_receipts(id) VALUES (%s)', (number,))
            if jdbc_jar is not None:
                assert_jdbc(jdbc_jar, ports, password, rows)
            expiry = int(time.time()) + 30
            with ThreadPoolExecutor(max_workers=2) as pool:
                assert sorted(pool.map(consume_nonce, (expiry, expiry))) == [False, True]
            before = time.monotonic()
            docker('kill', primary)
            assert docker('inspect', '-f', '{{.State.Running}}', primary).stdout.strip() == 'false'
            try:
                writer.execute('SELECT 1')
            except psycopg.OperationalError:
                pass
            else:
                raise AssertionError('Existing primary connection survived fencing')

        try:
            query(connect, 'SELECT 1')
        except psycopg.OperationalError:
            pass
        else:
            raise AssertionError('A new connection reached the fenced primary')

        assert query(standby_connection, 'SELECT pg_promote(wait_seconds => 30)') == [(True,)]
        until(lambda: query(application_connection, 'SELECT pg_is_in_recovery()') == [(False,)],
              'Client could not connect to the promoted primary')
        with application_connection() as conn:
            assert conn.info.port == int(standby_port)
            found = [row[0] for row in conn.execute('SELECT id FROM ha_drill_receipts ORDER BY id').fetchall()]
            assert found == list(range(1, rows + 1)), 'Acknowledged writes lost after promotion'
            conn.execute('INSERT INTO ha_drill_receipts(id) VALUES (%s)', (rows + 1,))
        restored = time.monotonic()
        assert time.time() < expiry and not consume_nonce(expiry)
        assert query(ops_connection, """
            SELECT holder, reserved_through_ms FROM public.snowflake_worker_lease WHERE worker_id = %s
            """, (leased_worker,)) == [(worker_owner, reserved_through)]
        if jdbc_jar is not None:
            assert_jdbc(jdbc_jar, ports, password, rows + 1)

        # The former data volume stays fenced. Rebuild its service identity on a new volume.
        rejoin_started = time.monotonic()
        docker('rename', primary, retired)
        promoted_address = docker('inspect', '-f', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}',
                                  standby).stdout.strip()
        docker('run', '-d', '--name', primary, *common, '--entrypoint', '/bin/sh',
               '-e', 'PRIMARY_HOST=' + promoted_address, '-e', 'REPLICATION_PASSWORD', IMAGE, '-c', BOOTSTRAP_STANDBY,
               extra_env={'REPLICATION_PASSWORD': replication_password})
        rejoined_port = port(primary)

        def rejoined_connection():
            return connect('customer_db', ports=(rejoined_port,))

        until(lambda: query(rejoined_connection, 'SELECT pg_is_in_recovery()') == [(True,)],
              'Former primary did not rejoin as standby')
        with rejoined_connection() as conn:
            try:
                conn.execute('INSERT INTO ha_drill_receipts(id) VALUES (%s)', (rows + 2,))
            except psycopg.errors.ReadOnlySqlTransaction:
                pass
            else:
                raise AssertionError('Rebuilt standby accepted a direct write')

        with standby_connection() as conn:
            conn.execute("ALTER SYSTEM SET synchronous_standby_names = 'FIRST 1 (supportflow_standby)'")
            conn.execute("ALTER SYSTEM SET synchronous_commit = 'remote_apply'")
            conn.execute('SELECT pg_reload_conf()')
        until(lambda: query(standby_connection, 'SELECT state, sync_state FROM pg_stat_replication')
              == [('streaming', 'sync')], 'Rebuilt standby did not return to synchronous streaming')
        rejoined_ports = (rejoined_port, standby_port)
        with connect('customer_db', ports=rejoined_ports, read_write=True) as writer:
            assert writer.info.port == int(standby_port)
            writer.execute('INSERT INTO ha_drill_receipts(id) VALUES (%s)', (rows + 2,))
        assert query(rejoined_connection, 'SELECT count(*) FROM ha_drill_receipts') == [(rows + 2,)]
        active_timeline, = query(standby_connection, 'SELECT timeline_id FROM pg_control_checkpoint()')[0]
        assert active_timeline > 1
        assert query(rejoined_connection, 'SELECT received_tli FROM pg_stat_wal_receiver') == [(active_timeline,)]
        assert docker('inspect', '-f', '{{.State.Running}}', retired).stdout.strip() == 'false'
        if jdbc_jar is not None:
            assert_jdbc(jdbc_jar, rejoined_ports, password, rows + 2)

        return {
            'environment': 'DISPOSABLE_SYNCHRONOUS_PG17_SAME_HOST', 'fenced_primary': True,
            'replication': 'remote_apply', 'application_reconnected': True,
            'jdbc_primary_routing_checked': jdbc_jar is not None,
            'acknowledged_writes': rows, 'acknowledged_writes_lost': rows - len(found),
            'failover_rto_seconds': round(restored - before, 3),
            'post_promotion_write': True, 'shared_nonce_receipt_survived_failover': True,
            'snowflake_reserved_timestamp_survived_failover': True,
            'old_primary_rebuilt_as_read_only_standby': True, 'old_volume_remained_fenced': True,
            'rebuilt_standby_timeline': active_timeline, 'replication_rejoin_seconds': round(time.monotonic() - rejoin_started, 3),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rows', type=int, default=40)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--jdbc-jar', type=Path, help='Run the pgJDBC primary routing check with this local driver')
    args = parser.parse_args()
    if not 1 <= args.rows <= 100000:
        parser.error('--rows must be between 1 and 100000')
    if args.jdbc_jar and not args.jdbc_jar.is_file():
        parser.error('--jdbc-jar must refer to a local PostgreSQL JDBC driver')
    report = json.dumps(drill(args.rows, args.jdbc_jar), indent=2) + '\n'
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding='utf-8')
    print(report, end='')


if __name__ == '__main__':
    main()
