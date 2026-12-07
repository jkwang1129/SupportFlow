"""Reconcile the running Worker's budget, model usage, ledger and trace."""
from hashlib import sha256
import json
import secrets
from time import monotonic

import httpx
import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from fixtures.compose_ops_schedule_fixture import await_value


INPUT_RATE, OUTPUT_RATE = 2_000_000, 7_000_000
TOKEN_ALLOWANCE = 128
HOLD = TOKEN_ALLOWANCE * OUTPUT_RATE
PRICE_VERSION = 'acceptance-cost-v1'

OPERATIONS_QUERY = """
import contextlib
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from ai.runtime import trace_export, trace_timeline

request = json.load(sys.stdin)
os.environ.update(request['environment'])
with TemporaryDirectory() as directory:
    price_book = Path(directory) / 'prices.json'
    price_book.write_text(request['price_book'], encoding='utf-8')
    query = ['--tenant', request['tenant'], '--run', request['run']]
    usage_output = io.StringIO()
    with contextlib.redirect_stdout(usage_output):
        assert trace_export.main([*query, '--model-usage', '--price-book', str(price_book)]) == 0
    timeline_output = io.StringIO()
    with contextlib.redirect_stdout(timeline_output):
        assert trace_timeline.main(query) == 0
    print(json.dumps({'usage': json.loads(usage_output.getvalue()), 'timeline': json.loads(timeline_output.getvalue())}))
"""


def read_model_rows(db, tenant, run):
    return db.execute("""
        SELECT s.step_no,s.state,s.intent_ref->>'input_ref' AS profile,u.input_tokens,u.chat_output_tokens,
               r.budget_day,r.reserved_tokens,r.reserved_cost_picos,r.price_book_version,r.price_book_sha256
          FROM agent_step s LEFT JOIN agent_model_token_reservation r USING (tenant_code,run_id,step_no)
          LEFT JOIN agent_model_usage u USING (tenant_code,run_id,step_no)
         WHERE s.tenant_code=%s AND s.run_id=%s AND s.kind='MODEL' ORDER BY s.step_no
    """, (tenant, run['run_id'])).fetchall()


def assert_trace(model, run, steps, *, rejected=False):
    required = {'http.request', 'agent.run', 'agent.run.result', 'agent.step'}
    if not rejected:
        required.update(('model.invoke', 'tool.execute'))

    def exported():
        batches = model.get('/test-exported-traces').raise_for_status().json()
        spans = [event['body'] for batch in batches for event in batch['batch']
                 if event['type'] in ('span-create', 'generation-create')
                 and event['body']['traceId'] == run['traceparent'].split('-')[1]]
        return spans if required <= {span['name'] for span in spans} else None

    spans = await_value(exported, 'Incomplete cost governance trace at the receive endpoint', seconds=20)
    run_span, = [span for span in spans if span['name'] == 'agent.run']
    assert run_span['metadata']['agent.run_id'] == str(run['run_id'])
    assert run_span['parentObservationId'] == run['traceparent'].split('-')[2]
    assert run_span['metadata']['request_id'] == run['trace_id']
    admission, = [span for span in spans if span['name'] == 'http.request'
               and span['metadata'].get('http.route') == '/api/ai/v1/runtime/runs'
               and span['metadata'].get('http.status_code') == 202
               and span['metadata'].get('request_id') == run['trace_id']]
    by_id = {span['id']: span for span in spans}
    assert len(by_id) == len(spans), 'Duplicate observation ID in the run trace'
    model_spans = [span for span in spans if span['name'] == 'model.invoke']
    assert len(model_spans) == len(steps)
    for span in spans:
        if span['name'] in ('agent.run', 'http.request'):
            continue
        ancestors = {span['id']}
        parent = span['parentObservationId']
        while parent != run_span['id']:
            assert parent in by_id and parent not in ancestors, 'Broken or cyclic Worker parent chain'
            ancestors.add(parent)
            parent = by_id[parent]['parentObservationId']
    for span, step in zip(sorted(model_spans, key=lambda item: item['startTime']), steps, strict=True):
        assert by_id[span['parentObservationId']]['name'] == 'agent.step'
        assert (span['metadata']['llm.prompt_tokens'], span['metadata']['llm.completion_tokens']) == (
            step['input_tokens'], step['chat_output_tokens'])

    def matching_native_exports():
        native = model.get('/test-otlp-traces').raise_for_status().json()
        w3c_trace = run['traceparent'].split('-')[1]
        match = {span['span_id']: span for span in native if span['trace_id'] == w3c_trace}
        expected_ids = set(by_id) | {admission['parentObservationId'], run_span['parentObservationId']}
        return match if expected_ids <= match.keys() else None

    native = await_value(matching_native_exports, 'Matching OTLP observation IDs in the deployed API and Worker',
                         seconds=16)
    for span_id, langfuse in by_id.items():
        assert (native[span_id]['parent_id'], native[span_id]['name']) == (
            langfuse['parentObservationId'], langfuse['name'])
    assert native[run_span['id']]['service'] == 'supportflow-ai-worker'
    source = native[run_span['parentObservationId']]
    enqueue = native[admission['parentObservationId']]
    assert (source['service'], source['name']) == ('supportflow-customer-service', 'http.server')
    assert (enqueue['service'], enqueue['name'], enqueue['parent_id']) == (
        'supportflow-customer-service', 'agent.runtime.enqueue', source['span_id'])
    assert native[admission['id']]['service'] == 'SupportFlow AI'
    return len(spans)


def verify_cost_governance(docker, model_port, client, environment, dsn, owner, tenant, channel, observed_tokens):
    up = ('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '60')
    docker(*up, '--scale', 'ai-worker=2', 'ai-worker', profile='runtime')
    gate = '/test-cost-provider'
    try:
        with (psycopg.connect(dbname='ai_db', autocommit=True, row_factory=dict_row, **dsn) as db,
              httpx.Client(base_url=f'http://127.0.0.1:{model_port}', timeout=4, trust_env=False) as model):
            return exercise_cost_budget(docker, client, environment, dsn, owner, tenant, channel, observed_tokens,
                                        gate, model, db)
    finally:
        docker(*up, '--scale', 'ai-worker=1', 'ai-worker', profile='runtime')


def exercise_cost_budget(docker, client, environment, dsn, owner, tenant, channel, observed_tokens, gate, model, db):
    def new_visitor():
        visitor = client.open_visitor(channel['appKey'], 'Model cost fixture')
        observed_tokens.extend((visitor['visitorToken'], visitor['visitorIdentityToken']))
        customer = client.api('POST', f"/customer/customers/{visitor['customerNo']}/profile",
                              owner, data={'level': 3})
        assert customer['customer']['level'] == 3
        return visitor

    def send(ws, visitor, case):
        client.message(ws, visitor['sessionNo'], f'costacceptance {case}：请查询我的会员等级和积分。',
                       secrets.token_hex(12))

    def run_for(visitor, *states):
        return db.execute("""
            SELECT run_id,state,error_code,model_calls,trace_id,traceparent
              FROM agent_run WHERE tenant_code=%s AND session_no=%s AND state=ANY(%s)
        """, (tenant, visitor['sessionNo'], list(states))).fetchone()

    def receive(ws):
        reply = client.recv(ws, 'MESSAGE', lambda frame: frame['data'].get('senderType') == 3, seconds=22)['data']
        assert reply['content'] == '已核对会员等级 3。'
        return reply

    def dispatches():
        return model.get(gate).raise_for_status().json()

    warmup = new_visitor()
    with client.socket(warmup['visitorToken']) as ws:
        client.recv(ws, 'CONNECTED')
        send(ws, warmup, 'warmup')
        receive(ws)
    ready = await_value(lambda: run_for(warmup, 'SUCCEEDED'), 'Warmup did not finish', seconds=12)
    profiles = {step['profile'] for step in read_model_rows(db, tenant, ready)}
    assert profiles and ready['model_calls'] == 2

    book = json.dumps({'schema_version': 'runtime-price-book-v1', 'tenant': tenant, 'version': PRICE_VERSION,
                       'currency': 'USD', 'rates': {profile: {'input_micros_per_million': INPUT_RATE,
                                                             'output_micros_per_million': OUTPUT_RATE}
                                                    for profile in profiles}}, sort_keys=True)
    digest = sha256(book.encode()).hexdigest()
    # The first reservation fits. The budget blocks another while it is held,
    # then leaves room for a second step once the actual first charge settles.
    expected_charge = 12 * INPUT_RATE + 6 * OUTPUT_RATE
    db.execute("""
        INSERT INTO agent_model_quota(
            tenant_code,max_active_steps,tokens_per_attempt,daily_cost_limit_picos,price_book
        ) VALUES (%s,4,%s,%s,%s)
    """, (tenant, TOKEN_ALLOWANCE, HOLD + expected_charge, book))
    allowed, refused = new_visitor(), new_visitor()
    with client.socket(allowed['visitorToken']) as approved_ws, client.socket(refused['visitorToken']) as denied_ws:
        client.recv(approved_ws, 'CONNECTED')
        client.recv(denied_ws, 'CONNECTED')
        send(approved_ws, allowed, 'accepted')
        try:
            await_value(lambda: any(call['case'] == 'accepted' for call in dispatches()),
                        'The live Worker did not reach its first paid request', seconds=12)
            active = run_for(allowed, 'RUNNING')
            reservation, = read_model_rows(db, tenant, active)
            assert (reservation['state'], reservation['reserved_tokens'], reservation['reserved_cost_picos'],
                    reservation['input_tokens']) == ('RESERVED', TOKEN_ALLOWANCE, HOLD, None)
            assert db.execute("""
                SELECT charged_picos FROM agent_model_cost_day
                 WHERE tenant_code=%s AND budget_day=%s AND currency='USD'
            """, (tenant, reservation['budget_day'])).fetchone()['charged_picos'] == HOLD
            send(denied_ws, refused, 'rejected')
            denied = await_value(lambda: run_for(refused, 'FAILED'), 'Concurrent Run did not fail at cost admission',
                                 seconds=6)
            assert denied['error_code'] == 'MODEL_COST_QUOTA_EXCEEDED' and denied['model_calls'] == 0
            assert not read_model_rows(db, tenant, denied)
            assert [call['action'] for call in dispatches() if call['case'] == 'accepted'] == ['tool']
        finally:
            model.post(gate, json={}).raise_for_status()
        reply = receive(approved_ws)
    accepted = await_value(lambda: run_for(allowed, 'SUCCEEDED'), 'Budgeted Run did not finish', seconds=12)
    rows = read_model_rows(db, tenant, accepted)
    observed = [call for call in dispatches() if call['case'] != 'warmup']
    assert [call['case'] for call in observed] == ['accepted', 'accepted']
    assert [call['action'] for call in observed] == ['tool', 'report']
    assert all(row['state'] == 'SUCCEEDED' and row['price_book_version'] == PRICE_VERSION
               and row['price_book_sha256'] == digest and row['reserved_cost_picos'] == HOLD for row in rows)
    assert [(row['input_tokens'], row['chat_output_tokens']) for row in rows] == [
        (call['input_tokens'], call['output_tokens']) for call in observed]
    charges = db.execute("""
        SELECT budget_day,currency,charged_picos FROM agent_model_cost_day WHERE tenant_code=%s
    """, (tenant,)).fetchall()
    observed_cost = sum(call['input_tokens'] * INPUT_RATE + call['output_tokens'] * OUTPUT_RATE for call in observed)
    assert charges == [{'budget_day': rows[0]['budget_day'], 'currency': 'USD', 'charged_picos': observed_cost}]
    db.execute('DELETE FROM agent_model_quota WHERE tenant_code=%s', (tenant,))

    with psycopg.connect(dbname='customer_db', row_factory=dict_row, **dsn) as customer:
        receipt, = customer.execute("""
            SELECT e.event_id,e.trace_id,e.traceparent,r.message_no
              FROM agent_event_outbox e JOIN agent_result_receipt r USING (tenant_code,run_id)
             WHERE e.tenant_code=%s AND e.run_id=%s AND r.operation='session.reply'
        """, (tenant, accepted['run_id'])).fetchall()
        assert (receipt['trace_id'], receipt['traceparent'], receipt['message_no']) == (
            accepted['trace_id'], accepted['traceparent'], reply['msgNo'])
        assert customer.execute("""
            SELECT count(*) AS receipts FROM agent_result_receipt WHERE tenant_code=%s AND run_id=%s
        """, (tenant, denied['run_id'])).fetchone()['receipts'] == 0

    operator = {
        'SUPPORTFLOW_TRACE_CUSTOMER_DB_DSN': make_conninfo(host='postgres',
            dbname='customer_db', user='supportflow_customer', password=environment['SUPPORTFLOW_CUSTOMER_DB_PASSWORD']),
        'SUPPORTFLOW_TRACE_AI_DB_DSN': make_conninfo(host='postgres', dbname='ai_db',
            user='supportflow_ai', password=environment['SUPPORTFLOW_AI_DB_PASSWORD']),
    }
    output = docker('exec', '-T', 'ai-service', 'python', '-c', OPERATIONS_QUERY, input=json.dumps({
        'environment': operator, 'price_book': book, 'tenant': tenant, 'run': str(accepted['run_id']),
    }), capture_output=True, timeout=10)
    query = json.loads(output.stdout)
    observed_amount = f'{observed_cost // 10**12}.{observed_cost % 10**12:012d}'
    assert query['usage']['cost_estimate']['observed_priced_amount'] == observed_amount
    assert query['usage']['attempts_with_observed_usage'] == len(observed)
    assert query['usage']['attempts_without_observed_usage'] == 0
    assert query['timeline']['binding_status'] == 'matched'
    assert query['timeline']['event_id'] == str(receipt['event_id'])
    assert query['timeline']['python_runtime']['run']['state'] == 'SUCCEEDED'

    observations = {'budgeted': assert_trace(model, accepted, rows),
                    'denied': assert_trace(model, denied, [], rejected=True)}

    def business_run(visitor):
        with client.socket(visitor['visitorToken']) as ws:
            client.recv(ws, 'CONNECTED')
            send(ws, visitor, 'warmup')
            receive(ws)
        return await_value(lambda: run_for(visitor, 'SUCCEEDED'), 'Run failed while exercising Collector availability',
                           seconds=12)

    outage_visitor = new_visitor()
    docker('stop', '--timeout', '5', 'otel-collector')
    try:
        assert not docker('ps', '--status', 'running', '--quiet', 'otel-collector', capture_output=True).stdout.strip()
        started = monotonic()
        during_outage = business_run(outage_visitor)
        outage_business_ms = round((monotonic() - started) * 1000)
        assert not docker('ps', '--status', 'running', '--quiet', 'otel-collector', capture_output=True).stdout.strip()
        assert during_outage['model_calls'] == 2
    finally:
        docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '30', 'otel-collector')
    restored = business_run(new_visitor())
    observations['after_collector_restart'] = assert_trace(model, restored, read_model_rows(db, tenant, restored))

    return {'held_cost_picos_before_provider_confirmed': HOLD, 'provider_dispatches_in_budgeted_run': len(observed),
            'concurrent_run_rejected_before_dispatch': True, 'cost_ledger_picos': observed_cost,
            'operator_usage_amount_usd': observed_amount, 'operator_timeline_matched': True,
            'native_otlp_and_langfuse_ids_matched': True,
            'collector_received_java_admission_and_worker_parent_chain': True,
            'completed_business_run_while_collector_stopped_ms': outage_business_ms,
            'exported_observations': observations}
