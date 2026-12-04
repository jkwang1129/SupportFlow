"""Rehearse a quiesced backup and restore on disposable PostgreSQL and optional RustFS."""
import sys as _sys
from pathlib import Path as _Path
_SCRIPTS_DIR = _Path(__file__).resolve().parents[1]  # SUPPORTFLOW_SCRIPT_PATHS
for _sub in ("lib", "benchmarks", "verify/fixtures"):
    _p = str(_SCRIPTS_DIR / _sub)
    if _p not in _sys.path:
        _sys.path.insert(0, _p)
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryFile
from time import perf_counter
from uuid import uuid4

import psycopg
from psycopg import sql

from database_init import initialize_databases
from isolated_postgres import disposable_postgres
from migration_engine import DATABASES, migrate_databases


ROOT = Path(__file__).resolve().parents[2]
ROLES = ('USER', 'TENANT', 'CUSTOMER', 'BILLING', 'OPS', 'AI', 'KB', 'CUSTOMER_PLATFORM')


def pg(environment, *command, content=None, extra=None, check=True):
    variables = {'PGHOST': '127.0.0.1', 'PGUSER': environment['SUPPORTFLOW_MIGRATION_DB_USER'],
                 'PGPASSWORD': environment['SUPPORTFLOW_DB_PASSWORD'], **(extra or {})}
    invocation = ['docker', 'exec', '-i']
    for name in variables:
        invocation.extend(('-e', name))
    return subprocess.run([*invocation, environment['SUPPORTFLOW_TEST_PG_CONTAINER'], *command],
                          input=content, capture_output=True, check=check, timeout=90, env={**os.environ, **variables})


def provision(environment):
    passwords = {role: secrets.token_hex(24) for role in ROLES}
    config = {f'SUPPORTFLOW_{role}_DB_PASSWORD': value for role, value in passwords.items()}
    script = (ROOT / 'backend/deploy/db-init/40-runtime-roles.sql').read_bytes()
    pg(environment, 'psql', '-wXq', '-d', 'postgres', '-v', 'ON_ERROR_STOP=1', content=script, extra=config)
    return passwords


def seed(connect):
    for index, tenant in enumerate(('RESTORE_A', 'RESTORE_B'), start=1):
        session_id = 7050000 + index * 10
        session_no = 'RESTORE_SESSION_' + str(index)
        run_id, event_id = uuid4(), uuid4()
        principal = 'visitor-session:' + str(session_id)
        with connect('customer_db') as database:
            database.execute('''INSERT INTO session(id,tenant_code,session_no,channel_id,status,last_msg_seq,start_time)
                VALUES(%s,%s,%s,1,2,1,CURRENT_TIMESTAMP)''', (session_id, tenant, session_no))
            database.execute('''INSERT INTO session_message(id,tenant_code,session_id,msg_no,seq,msg_type,sender_type,visible_to,content,send_time)
                VALUES(%s,%s,%s,%s,1,1,1,1,'synthetic restore drill',CURRENT_TIMESTAMP)''', (session_id + 1, tenant, session_id, session_no))
            database.execute('''INSERT INTO agent_event_outbox(tenant_code,event_id,run_id,message_id,session_id,session_no,event_seq,
                principal_ref,trace_id,runtime_version,state,attempts,fence,delivered_at)
                VALUES(%s,%s,%s,%s,%s,%s,1,%s,'restore-drill','runtime-v1','DELIVERED',1,1,clock_timestamp())''',
                             (tenant, event_id, run_id, session_id + 1, session_id, session_no, principal))
        with connect('ai_db') as database:
            database.execute('''INSERT INTO agent_run(tenant_code,run_id,source_event_id,session_no,event_seq,message_id,principal_ref,
                trace_id,runtime_version,input_hash,max_steps,max_model_calls,max_tool_calls,max_retries,deadline_at)
                VALUES(%s,%s,%s,%s,1,%s,%s,'restore-drill','runtime-v1',repeat('a',64),12,4,8,2,clock_timestamp()+interval '1 hour')''',
                             (tenant, run_id, event_id, session_no, session_id + 1, principal))
            # Simulate a completed model step whose transient body has already been cleaned up.
            payload_id = uuid4()
            intent = {'operation': 'model.chat', 'version': 'restore-prompt', 'model': 'fixture-model',
                      'input_ref': 'a' * 64, 'arguments_sha256': 'b' * 64}
            intent_hash = hashlib.sha256(json.dumps({'kind': 'MODEL', 'effect': 'NONE', 'intent': intent},
                                                    sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            database.execute('''INSERT INTO agent_step(tenant_code,run_id,step_no,step_key,kind,effect,intent_hash,intent_ref,
                state,fence,result_ref,completed_at) VALUES(%s,%s,1,'restore-model','MODEL','NONE',%s,%s::jsonb,
                'SUCCEEDED',1,%s::jsonb,clock_timestamp())''',
                             (tenant, run_id, intent_hash, json.dumps(intent), json.dumps({'resource_ref': 'payload:' + str(payload_id)})))
            database.execute("""UPDATE agent_run SET state='SUCCEEDED',fence=1,attempt=1,step_count=1,model_calls=1,
                finished_at=clock_timestamp() WHERE tenant_code=%s AND run_id=%s""", (tenant, run_id))
            database.execute('''INSERT INTO agent_model_usage(tenant_code,run_id,step_no,fence,intent_hash,payload_id,payload_hash,
                input_tokens,chat_output_tokens) VALUES(%s,%s,1,1,%s,%s,repeat('c',64),%s,7)''',
                             (tenant, run_id, intent_hash, payload_id, 12 + index))
            price_book = json.dumps(dict(schema_version='runtime-price-book-v1', tenant=tenant, version='restore-v1',
                                         currency='USD', rates={'a' * 64: {'input_micros_per_million': 2, 'output_micros_per_million': 7}}))
            database.execute('''INSERT INTO agent_model_quota(tenant_code,max_active_steps,daily_token_limit,tokens_per_attempt,
                monthly_token_limit,monthly_cost_limit_picos,price_book) VALUES(%s,%s,100,25,1000,1000,%s)''', (tenant, index, price_book))
            database.execute('''INSERT INTO agent_model_token_reservation(tenant_code,run_id,step_no,budget_day,reserved_tokens,
                price_book_version,price_book_sha256,currency,input_rate,output_rate,reserved_cost_picos)
                VALUES(%s,%s,1,(clock_timestamp() AT TIME ZONE 'UTC')::date,25,'restore-v1',%s,'USD',2,7,175)''',
                             (tenant, run_id, hashlib.sha256(price_book.encode()).hexdigest()))


def projection(connect):
    with connect('customer_db') as database:
        outbox = database.execute(
            """SELECT tenant_code,event_id,run_id,message_id,state,attempts FROM agent_event_outbox
               WHERE tenant_code IN ('RESTORE_A','RESTORE_B') ORDER BY tenant_code""").fetchall()
    with connect('ai_db') as database:
        runs = database.execute(
            """SELECT tenant_code,source_event_id,run_id,message_id,state,model_calls FROM agent_run
               WHERE tenant_code IN ('RESTORE_A','RESTORE_B') ORDER BY tenant_code""").fetchall()
        usages = database.execute('SELECT * FROM agent_model_usage ORDER BY tenant_code,run_id,step_no').fetchall()
        quotas = database.execute('SELECT * FROM agent_model_quota ORDER BY tenant_code').fetchall()
        token_reservations = database.execute(
            'SELECT * FROM agent_model_token_reservation ORDER BY tenant_code').fetchall()
        token_days = database.execute(
            'SELECT * FROM agent_model_token_day ORDER BY tenant_code,budget_day').fetchall()
        cost_days = database.execute(
            'SELECT * FROM agent_model_cost_day ORDER BY tenant_code,budget_day,currency').fetchall()
        run_events = database.execute('SELECT * FROM agent_run_event ORDER BY tenant_code,run_id,seq').fetchall()
    assert len(outbox) == len(runs) == 2
    assert [row[:4] for row in outbox] == [row[:4] for row in runs]
    assert len(usages) == 2
    assert [row[:7] + row[8:] for row in quotas] == [
        ('RESTORE_A', 1, 100, 25, 1000, None, 1000, None, None),
        ('RESTORE_B', 2, 100, 25, 1000, None, 1000, None, None),
    ]
    assert len(token_reservations) == 2
    assert token_days == [('RESTORE_A', token_reservations[0][3], 20), ('RESTORE_B', token_reservations[1][3], 21)]
    assert cost_days == [('RESTORE_A', token_reservations[0][3], 'USD', 75),
                         ('RESTORE_B', token_reservations[1][3], 'USD', 77)]
    assert [row[:4] for row in run_events] == [(row[0], row[2], 1, 'run_completed') for row in runs]
    return outbox, runs, usages, quotas, token_reservations, token_days, cost_days, run_events


def table_counts(connect, name):
    with connect(name, readonly=True) as database:
        names = database.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename").fetchall()
        return {table: database.execute(sql.SQL('SELECT count(*) FROM public.{}').format(sql.Identifier(table))).fetchone()[0]
                for (table,) in names}


def assert_restricted_restored_reads(environment, passwords, *, check_attachments=False):
    for database, role, table in (('ai_db', 'AI', 'agent_run'), ('customer_db', 'CUSTOMER', 'agent_event_outbox')):
        with psycopg.connect(host='127.0.0.1', port=environment['SUPPORTFLOW_DB_PORT'], dbname=database,
                             user='supportflow_' + role.lower(), password=passwords[role], connect_timeout=3) as connection:
            assert connection.execute(
                'SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user').fetchone() == (False,)
            for scope, expected in (('', []), ('RESTORE_A', [('RESTORE_A',)]), ('RESTORE_B', [('RESTORE_B',)]), ('PLATFORM', [])):
                connection.execute("SELECT set_config('app.tenant_code',%s,true)", (scope,))
                rows = connection.execute(sql.SQL('SELECT tenant_code FROM public.{}').format(
                    sql.Identifier(table))).fetchall()
                assert rows == expected
                if role == 'AI':
                    assert connection.execute('SELECT tenant_code FROM agent_model_usage').fetchall() == expected
                    assert connection.execute('SELECT tenant_code FROM agent_model_quota').fetchall() == expected
                    assert connection.execute(
                        'SELECT tenant_code FROM agent_model_token_reservation').fetchall() == expected
                    assert connection.execute(
                        'SELECT tenant_code FROM agent_model_token_day').fetchall() == expected
                    assert connection.execute(
                        'SELECT tenant_code FROM agent_model_cost_day').fetchall() == expected
                    assert connection.execute('SELECT tenant_code FROM agent_run_event').fetchall() == expected
                elif check_attachments:
                    files = connection.execute('SELECT tenant_code FROM file_meta WHERE NOT is_deleted').fetchall()
                    assert files == expected * 2
            assert connection.execute('SELECT has_table_privilege(current_user,%s,%s)',
                                      (table, 'TRUNCATE')).fetchone() == (False,)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--with-attachments', action='store_true',
                        help='also restore the RustFS attachment bucket')
    parser.add_argument('--with-services', action='store_true',
                        help='exercise Java and AI reads against the restored target')
    parser.add_argument('--scale', type=int, default=0,
                        help='synthetic workload multiplier (1 = 50k messages, 10k runs, 5k vectors, 200 objects)')
    parser.add_argument('--output', type=Path, default=ROOT / '.local/verification/database-restore-drill.json')
    args = parser.parse_args(argv)
    if not 0 <= args.scale <= 10:
        parser.error('--scale must be between 0 and 10')
    if (args.with_services or args.scale) and not args.with_attachments:
        parser.error('--with-services and --scale require --with-attachments')
    workload = None
    with ExitStack() as stack:
        source, source_env = stack.enter_context(disposable_postgres(initialize=False))
        target, target_env = stack.enter_context(disposable_postgres(initialize=False))
        names = sorted(DATABASES)
        initialize_databases(source_env)
        source_passwords = provision(source_env)
        seed(source)
        if args.with_attachments:
            from attachment_backup import backup_objects, restore_objects, verify_objects, verify_references
            from attachment_restore_fixture import (BUCKET, IMAGE, disposable_rustfs, live_references,
                                                    reject_corrupted_archive, restored_knowledge, seed_attachments,
                                                    verify_missing_reference_guard, verify_target_guards)
            source_bucket, _, _ = stack.enter_context(disposable_rustfs())
            target_bucket, storage_env, target_rustfs = stack.enter_context(disposable_rustfs())
            object_archive = stack.enter_context(TemporaryFile())
            seed_attachments(source, source_bucket)
            if args.scale:
                from restore_workload_fixture import seed_workload, verify_workload
                workload = seed_workload(source, source_bucket, args.scale)
                verify_workload(source, workload)
            expected_refs = live_references(source)
            expected_knowledge = restored_knowledge(source)
            assert len(expected_refs) == 4 and len(expected_knowledge) == 1 and expected_knowledge[0][-1] == 0
        if args.with_services:
            from restored_service_fixture import seed_secondary_session, verify_restored_services
            seed_secondary_session(source)
        expected_projection = projection(source)
        expected_counts = {name: table_counts(source, name) for name in names}
        backup_started = perf_counter()
        if args.with_attachments:
            records = backup_objects(source_bucket, BUCKET, object_archive, page_size=2)
            assert len(records) == 5 + (workload['objects'] if workload else 0)
            verify_references(expected_refs, records)
        roles = pg(source_env, 'pg_dumpall', '--roles-only', '--no-role-passwords', '-w').stdout
        assert all(value.encode() not in roles for value in source_passwords.values()) and b' PASSWORD ' not in roles
        # The target fixture already owns its own bootstrap login. Retain
        # role attributes and original grantor without replacing its password.
        bootstrap_create = b'\nCREATE ROLE supportflow;\n'
        assert roles.count(bootstrap_create) == 1
        roles = roles.replace(bootstrap_create, b'\n', 1)
        archives = {name: pg(source_env, 'pg_dump', '-Fc', '-w', '-d', name).stdout for name in names}
        backup_ms = round((perf_counter() - backup_started) * 1000, 3)

        if args.with_attachments:
            reject_corrupted_archive(object_archive, target_bucket)
        bad = pg(target_env, 'pg_restore', '--list', content=b'not a PostgreSQL archive', check=False)
        assert bad.returncode != 0
        with target('postgres', readonly=True) as connection:
            assert connection.execute(
                'SELECT datname FROM pg_database WHERE datname=ANY(%s)', (names,)).fetchall() == []
        restore_started = perf_counter()
        pg(target_env, 'psql', '-wXq', '-d', 'postgres', '-v', 'ON_ERROR_STOP=1', content=roles)
        for archive in archives.values():
            pg(target_env, 'pg_restore', '--create', '--exit-on-error', '-w', '-d', 'postgres', content=archive)
        passwords = provision(target_env)
        verified = migrate_databases(target_env, verify=True)
        assert len(verified) == 6 and projection(target) == expected_projection
        assert {name: table_counts(target, name) for name in names} == expected_counts
        assert_restricted_restored_reads(target_env, passwords, check_attachments=args.with_attachments)
        if args.with_attachments:
            assert restore_objects(target_bucket, BUCKET, object_archive) == records
            verify_objects(target_bucket, BUCKET, records)
            restored_refs = live_references(target)
            assert restored_refs == expected_refs and restored_knowledge(target) == expected_knowledge
            matched_references = verify_references(restored_refs, records)
        if workload:
            verify_workload(target, workload)
        restore_and_verify_ms = round((perf_counter() - restore_started) * 1000, 3)
        assert projection(source) == expected_projection

        report = {
            'schema_version': 'supportflow-restore-drill-v1', 'environment': 'DISPOSABLE_POSTGRES_17_SYNTHETIC_DATA',
            'databases': {name: {'archive_bytes': len(archives[name]), 'archive_sha256': hashlib.sha256(archives[name]).hexdigest(),
                                 'tables_checked': len(expected_counts[name]), 'rows_checked': sum(expected_counts[name].values())} for name in names},
            'schema_tables_verified': sum(item['schema_verified']['tables'] for item in verified),
            'matched_outbox_run_pairs': len(expected_projection[0]),
            'matched_model_usage_receipts': len(expected_projection[2]),
            'matched_model_quotas': len(expected_projection[3]),
            'matched_model_token_reservations': len(expected_projection[4]),
            'matched_model_token_days': len(expected_projection[5]),
            'matched_model_cost_days': len(expected_projection[6]),
            'matched_run_events': len(expected_projection[7]),
            'restricted_roles_verified': 2, 'invalid_archive_rejected': True,
        }
        if args.with_attachments:
            verify_target_guards(target_bucket, object_archive, records)
            verify_missing_reference_guard(restored_refs, records)
            verify_objects(source_bucket, BUCKET, records)
            archive_bytes = object_archive.seek(0, os.SEEK_END)
            object_archive.seek(0)
            report['schema_version'] = 'supportflow-restore-drill-v2'
            report['environment'] = 'DISPOSABLE_POSTGRES_17_RUSTFS_SYNTHETIC_DATA'
            report['attachments'] = {
                'image': IMAGE, 'checked_objects': len(records),
                'checked_object_bytes': sum(entry['size'] for entry in records),
                'archive_bytes': archive_bytes, 'archive_sha256': hashlib.file_digest(object_archive, 'sha256').hexdigest(),
                'matched_active_references': matched_references, 'matched_knowledge_vectors': len(expected_knowledge),
                'corrupted_archive_rejected': True, 'nonempty_destination_rejected': True,
                'conditional_overwrite_rejected': True, 'missing_active_reference_rejected': True,
                'anonymous_object_read_rejected': True, 'restored_file_metadata_scope_verified': True,
            }
            report['combined_backup_ms'] = backup_ms
            report['combined_restore_and_verify_ms'] = restore_and_verify_ms
        if workload:
            report['synthetic_workload'] = workload
            report['quiesced_snapshot_rows_preserved'] = True
        if args.with_services:
            report['services'] = verify_restored_services(target, target_env, passwords, storage_env, records,
                                                          expected_projection[1], rustfs=target_rustfs)
            assert migrate_databases(target_env, verify=True) == verified
            assert {name: table_counts(target, name) for name in names} == expected_counts
            assert projection(target) == expected_projection
            assert live_references(target) == expected_refs and restored_knowledge(target) == expected_knowledge
            verify_objects(target_bucket, BUCKET, records)
            report['schema_version'] = 'supportflow-restore-drill-v4'
            report['services']['post_repair_persistence_verified'] = True
            report['combined_restore_and_service_verification_ms'] = round((perf_counter() - restore_started) * 1000, 3)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report), flush=True)


if __name__ == '__main__':
    main()
