"""Restore a PostgreSQL 17 WAL recovery point and its paired RustFS snapshot in isolation."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryFile
from time import monotonic, sleep

import psycopg

ROOT = Path(__file__).resolve().parents[2]
for directory in ('lib', 'verify/fixtures'):
    sys.path.insert(0, str(ROOT / 'scripts' / directory))
from attachment_backup import backup_objects, restore_objects, verify_objects, verify_references
from attachment_restore_fixture import (BUCKET, CHAT_IMAGE_KEY, disposable_rustfs, live_references,
                                        restored_knowledge, seed_attachments)
from database_init import initialize_databases
from migration_engine import migrate_databases
from restore_workload_fixture import seed_workload, verify_workload


IMAGE = 'pgvector/pgvector:pg17'
ARCHIVE_COMMAND = (
    'if test -f /archive/%f; then cmp -s "%p" /archive/%f; '
    'else cp "%p" /archive/%f.tmp && mv /archive/%f.tmp /archive/%f; fi'
)
START_SOURCE = '''
chown postgres:postgres /backup /archive
chmod 0700 /backup /archive
exec docker-entrypoint.sh postgres -c wal_level=replica -c archive_mode=on -c "archive_command=$1"
'''
START_TARGET = r'''
chown postgres:postgres "$PGDATA"
chmod 0700 "$PGDATA"
gosu postgres cp -a /backup/base/. "$PGDATA/"
gosu postgres touch "$PGDATA/recovery.signal"
exec docker-entrypoint.sh postgres -c archive_mode=off -c "restore_command=cp /archive/%f %p" \
  -c "recovery_target_name=$1" -c "recovery_target_timeline=$2" -c recovery_target_action=promote
'''


def docker(*arguments, environment=None, check=True):
    return subprocess.run(['docker', *arguments], check=check, capture_output=True, text=True, encoding='utf-8',
                          timeout=120, env={**os.environ, **(environment or {})})


def eventually(check, failure, seconds=70):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        try:
            if check():
                return
        except psycopg.OperationalError:
            pass
        sleep(0.25)
    raise AssertionError(failure)


def connection_for(name, password):
    port = docker('port', name, '5432/tcp').stdout.strip().rsplit(':', 1)[1]
    environment = {
        'SUPPORTFLOW_DB_HOST': '127.0.0.1', 'SUPPORTFLOW_DB_PORT': port,
        'SUPPORTFLOW_DB_PASSWORD': password, 'SUPPORTFLOW_MIGRATION_DB_USER': 'supportflow',
    }

    def connect(database, *, readonly=False):
        return psycopg.connect(host='127.0.0.1', port=port, dbname=database, user='supportflow',
                               password=password, autocommit=True, connect_timeout=2,
                               options='-c default_transaction_read_only=on' if readonly else '')

    return connect, environment


def scalar(connect, statement, *values):
    with connect('postgres') as connection:
        return connection.execute(statement, values).fetchone()[0]


def drill(scale):
    prefix = 'supportflow-pitr-' + secrets.token_hex(6)
    primary, target = prefix + '-source', prefix + '-target'
    backup, archive = prefix + '-backup', prefix + '-wal'
    password = secrets.token_hex(24)
    point = 'supportflow_joint_restore'
    common = ('--publish', '127.0.0.1::5432', '--entrypoint', '/bin/sh')
    with ExitStack() as cleanup:
        for volume in (backup, archive):
            docker('volume', 'create', volume)
            cleanup.callback(docker, 'volume', 'rm', volume, check=False)
        for container in (primary, target):
            cleanup.callback(docker, 'rm', '--force', '--volumes', container, check=False)
        docker('run', '-d', '--name', primary, *common, '-v', f'{backup}:/backup', '-v', f'{archive}:/archive',
               '-e', 'POSTGRES_USER=supportflow', '-e', 'POSTGRES_PASSWORD', IMAGE, '-ec', START_SOURCE,
               'sh', ARCHIVE_COMMAND, environment={'POSTGRES_PASSWORD': password})
        source, source_env = connection_for(primary, password)
        eventually(lambda: scalar(source, 'SELECT 1') == 1, 'Source PostgreSQL did not start')
        initialize_databases(source_env)
        with source('postgres') as connection:
            connection.execute('CREATE TABLE pitr_acknowledged (id integer PRIMARY KEY, acknowledged_at timestamptz DEFAULT clock_timestamp())')
            connection.execute('INSERT INTO pitr_acknowledged (id) VALUES (1)')
        backup_started = monotonic()
        docker('exec', '-e', 'PGPASSWORD', primary, 'gosu', 'postgres', 'pg_basebackup', '-w',
               '-h', '127.0.0.1', '-U', 'supportflow', '-D', '/backup/base', '-X', 'stream', '--checkpoint=fast',
               environment={'PGPASSWORD': password})
        docker('exec', primary, 'gosu', 'postgres', 'pg_verifybackup', '/backup/base')
        backup_seconds = monotonic() - backup_started

        source_objects, _, _ = cleanup.enter_context(disposable_rustfs())
        object_snapshot = cleanup.enter_context(TemporaryFile())
        # Fixture writes are sequential. The archive and the named WAL point share this quiesced boundary.
        seed_attachments(source, source_objects)
        workload = seed_workload(source, source_objects, scale) if scale else None
        references, knowledge = live_references(source), restored_knowledge(source)
        assert len(references) == 4 and len(knowledge) == 1 and knowledge[0][-1] == 0
        records = backup_objects(source_objects, BUCKET, object_snapshot)
        matched = verify_references(references, records)
        object_snapshot.seek(0)
        digest = hashlib.file_digest(object_snapshot, 'sha256').hexdigest()
        with source('postgres') as connection:
            connection.execute('INSERT INTO pitr_acknowledged (id) VALUES (2)')
            point_at, lsn, timeline = connection.execute(
                'SELECT clock_timestamp(), pg_create_restore_point(%s)::text, timeline_id FROM pg_control_checkpoint()',
                (point,),
            ).fetchone()

        # A later committed write and deleted source object must not appear at the earlier recovery point.
        with source('postgres') as connection:
            connection.execute('INSERT INTO pitr_acknowledged (id) VALUES (3)')
        with source('customer_db') as connection:
            connection.execute("UPDATE file_meta SET is_deleted=TRUE WHERE object_key=%s", (CHAT_IMAGE_KEY,))
        source_objects.delete_object(Bucket=BUCKET, Key=CHAT_IMAGE_KEY)
        assert len(live_references(source)) == len(references) - 1
        fault_at = scalar(source, 'SELECT clock_timestamp()')
        started = monotonic()
        damage_segment = scalar(source, 'SELECT pg_walfile_name(pg_current_wal_insert_lsn())')
        scalar(source, 'SELECT pg_switch_wal()')
        eventually(lambda: docker('exec', primary, 'test', '-s', f'/archive/{damage_segment}',
                                  check=False).returncode == 0, 'WAL did not reach the archive')
        docker('stop', '--timeout', '3', primary)

        docker('run', '-d', '--name', target, *common, '-v', f'{backup}:/backup:ro', '-v', f'{archive}:/archive:ro',
               IMAGE, '-ec', START_TARGET, 'sh', point, str(timeline))
        recovered, recovered_env = connection_for(target, password)
        try:
            eventually(lambda: scalar(recovered, 'SELECT NOT pg_is_in_recovery()') is True,
                       'PostgreSQL did not reach the named WAL point and promote')
        except AssertionError as failure:
            raise AssertionError(docker('logs', '--tail', '18', target, check=False).stderr) from failure
        with recovered('postgres') as connection:
            recovered_lsn, target_timeline, at_target = connection.execute(
                'SELECT pg_last_wal_replay_lsn()::text, timeline_id, pg_last_wal_replay_lsn() >= %s::pg_lsn '
                'FROM pg_control_checkpoint()', (lsn,),
            ).fetchone()
            assert at_target and target_timeline > timeline
            assert connection.execute('SELECT id FROM pitr_acknowledged ORDER BY id').fetchall() == [(1,), (2,)]
        schemas = migrate_databases(recovered_env, verify=True)
        assert len(schemas) == 6
        target_objects, _, _ = cleanup.enter_context(disposable_rustfs())
        assert restore_objects(target_objects, BUCKET, object_snapshot) == records
        verify_objects(target_objects, BUCKET, records)
        assert live_references(recovered) == references and restored_knowledge(recovered) == knowledge
        assert verify_references(live_references(recovered), records) == matched
        if workload is not None:
            verify_workload(recovered, workload)

        return {
            'environment': 'DISPOSABLE_POSTGRES_17_RUSTFS_SYNTHETIC_DATA',
            'base_backup_verified': True, 'base_backup_seconds': round(backup_seconds, 3),
            'restore_point': {'name': point, 'time': point_at.isoformat(), 'timeline': timeline, 'lsn': lsn,
                              'object_archive_sha256': digest, 'objects': records},
            'restored_timeline': target_timeline, 'restored_lsn': recovered_lsn,
            'database_schemas_verified': len(schemas), 'active_object_references_verified': matched,
            'knowledge_vector_restored': True, 'pre_point_acknowledged_writes': 2,
            'pre_point_lost_writes': 0, 'intentional_post_point_writes_excluded': 1,
            'synthetic_rpo_seconds': round((fault_at - point_at).total_seconds(), 3),
            'pitr_and_object_verification_seconds': round(monotonic() - started, 3),
            'synthetic_workload': workload,
        }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / '.local' / 'verification' / 'postgres-pitr.json')
    parser.add_argument('--scale', type=int, default=0,
                        help='synthetic workload multiplier (1 = 50k messages, 10k runs, 5k vectors, 200 objects)')
    options = parser.parse_args()
    if not 0 <= options.scale <= 10:
        parser.error('--scale must be between 0 and 10')
    result = json.dumps(drill(options.scale), indent=2) + '\n'
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(result, encoding='utf-8')
    print(result, end='')
