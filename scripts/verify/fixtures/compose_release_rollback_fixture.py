"""Verify that previous application images can serve an already migrated database."""
import subprocess
from time import monotonic, sleep

import psycopg


ROLLBACK_APPS = ('user-service', 'customer-service', 'ai-service')


def image_variable(service):
    return 'SUPPORTFLOW_ACCEPTANCE_IMAGE_' + service.upper().replace('-', '_')


def image_id(image_or_container, *, container=False):
    arguments = ['docker', 'container' if container else 'image', 'inspect', '--format',
                 '{{.Image}}' if container else '{{.Id}}', image_or_container]
    return subprocess.check_output(arguments, encoding='utf-8', timeout=15).strip()


def wait_for_drain(dsn):
    deadline = monotonic() + 40
    with (psycopg.connect(dbname='ai_db', autocommit=True, **dsn) as runtime,
          psycopg.connect(dbname='customer_db', autocommit=True, **dsn) as customer):
        while monotonic() < deadline:
            active = runtime.execute("""
                SELECT count(*) FROM public.agent_run WHERE state NOT IN ('SUCCEEDED', 'FAILED', 'CANCELLED')
                """).fetchone()[0]
            outbox = customer.execute("""
                SELECT count(*) FROM public.agent_event_outbox WHERE state NOT IN ('DELIVERED', 'DEAD')
                """).fetchone()[0]
            if active == outbox == 0:
                return
            sleep(0.25)
    raise AssertionError('The disposable Runtime and Outbox did not drain before replacing images')


def verify_previous_images(docker, environment, previous_project, dsn, tenant_code, runtime_runs, ask, channel,
                           login, account, password):
    recreate = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '150')

    def running_ids():
        return {service: image_id(docker('ps', '-q', service, capture_output=True).stdout.strip(), container=True)
                for service in ROLLBACK_APPS}

    def database_proof():
        with psycopg.connect(dbname='customer_db', **dsn) as customer:
            receipts = customer.execute("""
                SELECT run_id, event_id, operation, schema_version, arguments_sha256, message_id
                FROM public.agent_result_receipt
                WHERE tenant_code=%s AND run_id=ANY(%s) ORDER BY run_id
                """, (tenant_code, runtime_runs)).fetchall()
        migrated = {}
        for service in ('ai', 'billing', 'customer', 'ops', 'tenant', 'user'):
            with psycopg.connect(dbname=service + '_db', **dsn) as database:
                migrated[service] = database.execute("""
                    SELECT version, checksum FROM public.supportflow_schema_history ORDER BY version
                    """).fetchall()
        assert len(receipts) == len(runtime_runs) and all(migrated.values())
        return receipts, migrated

    candidate = running_ids()
    previous_refs = {service: f'{previous_project}-{service}' for service in ROLLBACK_APPS}
    previous = {service: image_id(ref) for service, ref in previous_refs.items()}
    replaced = [service for service in ROLLBACK_APPS if previous[service] != candidate[service]]
    assert {'customer-service', 'user-service'} <= set(replaced), replaced
    originals = database_proof()
    # Pin Docker image IDs so local tag changes cannot change the verified rollback artifact.
    variables = {image_variable(service): digest for service, digest in previous.items()}
    environment.update(variables)
    started = monotonic()
    docker(*recreate, *ROLLBACK_APPS)
    assert running_ids() == previous
    assert login(account, password)
    rolled_back = ask(channel, '你好')
    legacy_ready_seconds = monotonic() - started
    assert database_proof() == originals
    with psycopg.connect(dbname='customer_db', **dsn) as customer:
        assert customer.execute("""
            SELECT count(*) FROM public.agent_event_outbox WHERE tenant_code=%s AND session_no=%s
            """, (tenant_code, rolled_back)).fetchone() == (0,)

    for variable in variables:
        environment.pop(variable)
    docker(*recreate, *ROLLBACK_APPS)
    assert running_ids() == candidate and database_proof() == originals
    assert login(account, password)
    return {'candidate_images': candidate, 'previous_images': previous, 'services_with_distinct_images': replaced,
            'preserved_runtime_receipts': len(runtime_runs), 'schema_history_preserved': True,
            'previous_images_handled_login_and_legacy_reply': True, 'candidate_images_restored': True,
            'replacement_to_successful_login_and_reply_seconds': round(legacy_ready_seconds, 3)}
