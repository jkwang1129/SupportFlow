"""Tenant-bound durable execution primitives. All writes are fenced, not an Agent Loop."""
from contextlib import contextmanager
from datetime import timedelta
import json
from uuid import UUID, uuid4

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..core.db import connect
from ..core.telemetry import SpanLink, start_span
from .types import (RunInput, Limits, Lease, tenant_code, identifier, fingerprint, reference,
                    RuntimeConflict, LostLease, BudgetExceeded, ModelCapacityBusy, ModelTokenQuotaExceeded,
                    ModelCostRejected, QueueFull, ActionDenied)
from .payloads import SCHEMAS, StepPayload, encode as encode_payload, decode as decode_payload
from .reply import reply_operation
from .model_usage import MODEL_OPERATIONS, payload_usage, summarize as summarize_model_usage
from .usage_pricing import parse_price_book

TERMINAL = {'SUCCEEDED', 'FAILED', 'CANCELLED'}
TRACE_LOOKUP_LIMIT = 20


class RuntimeStore:
    def __init__(self, connector=None, *, backlog_limit=500):
        if type(backlog_limit) is not int or not 1 <= backlog_limit <= 10000:
            raise ValueError('Invalid tenant backlog limit')
        self.connector = connector or (lambda: connect(connect_timeout=2))
        self.backlog_limit = backlog_limit

    @contextmanager
    def _scope(self, tenant, *, read_committed=False, trace_read_only=False):
        tenant_code(tenant)
        with self.connector() as connection:
            connection.row_factory = dict_row
            with connection.transaction():
                if trace_read_only:
                    connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                elif read_committed:
                    connection.execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
                connection.execute(
                    "SELECT set_config('app.tenant_code',%s,true),set_config('lock_timeout','2000',true),set_config('statement_timeout','5000',true)", (tenant,))
                yield connection

    def enqueue(self, input: RunInput, limits=Limits(), *, execution_limits: Limits | None = None):
        # A receiver-owned policy can change without changing the wire request.
        # Keep the v1 digest compatible with receivers running during a rollback.
        digest = input.hash(limits)
        limits = limits if execution_limits is None else execution_limits
        with self._scope(input.tenant) as connection:
            # A short per-tenant admission lock makes the backlog limit atomic;
            # execution/heartbeats never hold this lock.
            key = int.from_bytes(bytes.fromhex(fingerprint(['admit', input.tenant]))[:8], 'big', signed=True)
            connection.execute('SELECT pg_advisory_xact_lock(%s)', (key,))
            existing = connection.execute('SELECT * FROM agent_run WHERE tenant_code=%s AND source_event_id=%s',
                                          (input.tenant, input.source_event_id)).fetchone()
            if existing:
                if existing['input_hash'] != digest:
                    raise RuntimeConflict('Input event content changed')
                return existing
            if connection.execute('SELECT 1 FROM agent_run WHERE tenant_code=%s AND session_no=%s AND event_seq>=%s LIMIT 1',
                                  (input.tenant, input.session_no, input.event_seq)).fetchone():
                raise RuntimeConflict('Source events must be admitted in increasing session order')
            pending = connection.execute(
                "SELECT count(*) AS n FROM agent_run WHERE tenant_code=%s AND state NOT IN ('SUCCEEDED','FAILED','CANCELLED')", (input.tenant,)).fetchone()['n']
            if pending >= self.backlog_limit:
                raise QueueFull('Tenant runtime backlog is full')
            if input.traceparent is not None:
                row = connection.execute("""INSERT INTO agent_run
                    (tenant_code,run_id,source_event_id,session_no,event_seq,message_id,principal_ref,trace_id,runtime_version,input_hash,
                     max_steps,max_model_calls,max_tool_calls,max_retries,deadline_at,traceparent)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+%s*interval '1 second',%s)
                    ON CONFLICT DO NOTHING RETURNING *""", (input.tenant, uuid4(), input.source_event_id, input.session_no, input.event_seq,
                                                            input.message_id, input.principal_ref, input.trace_id, input.runtime_version, digest, limits.max_steps,
                                                            limits.max_model_calls, limits.max_tool_calls, limits.max_retries, limits.wall_seconds,
                                                            input.traceparent)).fetchone()
            else:
                row = connection.execute("""INSERT INTO agent_run
                    (tenant_code,run_id,source_event_id,session_no,event_seq,message_id,principal_ref,trace_id,runtime_version,input_hash,
                     max_steps,max_model_calls,max_tool_calls,max_retries,deadline_at)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+%s*interval '1 second')
                    ON CONFLICT DO NOTHING RETURNING *""", (input.tenant, uuid4(), input.source_event_id, input.session_no, input.event_seq,
                                                            input.message_id, input.principal_ref, input.trace_id, input.runtime_version, digest, limits.max_steps,
                                                            limits.max_model_calls, limits.max_tool_calls, limits.max_retries, limits.wall_seconds)).fetchone()
            if not row:
                raise RuntimeConflict('Session event sequence already reserved by another event')
            return row

    def get(self, tenant, run_id):
        with self._scope(tenant) as connection:
            return connection.execute('SELECT * FROM agent_run WHERE tenant_code=%s AND run_id=%s', (tenant, UUID(str(run_id)))).fetchone()

    def get_by_source_event(self, tenant, source_event_id):
        with self._scope(tenant) as connection:
            return connection.execute('SELECT * FROM agent_run WHERE tenant_code=%s AND source_event_id=%s',
                                      (tenant, UUID(str(source_event_id)))).fetchone()

    def steps(self, tenant, run_id):
        with self._scope(tenant) as connection:
            return connection.execute('SELECT * FROM agent_step WHERE tenant_code=%s AND run_id=%s ORDER BY step_no', (tenant, UUID(str(run_id)))).fetchall()

    def lookup_trace(self, tenant, trace_id):
        """Find candidate runs for one exact trace ID under the supplied tenant."""
        trace_id = identifier(trace_id)
        with self._scope(tenant) as connection:
            runs = connection.execute("""
                SELECT run_id,state,error_code,created_at,finished_at FROM agent_run
                WHERE tenant_code=%s AND trace_id=%s
                ORDER BY created_at DESC,run_id DESC LIMIT %s
                """, (tenant, trace_id, TRACE_LOOKUP_LIMIT + 1)).fetchall()
        return {'schema_version': 'runtime-trace-lookup-v1', 'trace_id': trace_id,
                'runs': runs[:TRACE_LOOKUP_LIMIT], 'truncated': len(runs) > TRACE_LOOKUP_LIMIT}

    def trace_snapshot(self, tenant, run_id):
        """Export one tenant-bound trace without loading checkpoint or business content."""
        result = self._trace_snapshot(tenant, 'run_id', run_id)
        return result['trace'] if result else None

    def trace_delivery_snapshot(self, tenant, reference_id, *, by_event=False):
        """Read one consistent trace and the immutable columns used to correlate Outbox delivery."""
        return self._trace_snapshot(tenant, 'source_event_id' if by_event else 'run_id', reference_id, timeline=True)

    def _trace_snapshot(self, tenant, column, reference_id, *, timeline=False):
        reference_id = UUID(str(reference_id))
        with self._scope(tenant, trace_read_only=True) as connection:
            # Repeatable read keeps the Run and Steps consistent without locking a worker's row.
            run = connection.execute(sql.SQL("""SELECT run_id,source_event_id,message_id,event_seq,
                    trace_id,runtime_version,state,error_code,attempt,step_count,model_calls,tool_calls,
                    retry_count,cancel_requested,created_at,finished_at,deadline_at
                FROM agent_run WHERE tenant_code=%s AND {}=%s""").format(sql.Identifier(column)), (tenant, reference_id)).fetchone()
            if run is None:
                return None
            details = sql.SQL(",intent_ref->>'operation' AS operation,intent_ref->>'version' AS version,"
                              "result_ref->>'error_code' AS error_code") if timeline else sql.SQL('')
            steps = connection.execute(sql.SQL("""SELECT step_no,kind,effect,state,created_at,completed_at{}
                FROM agent_step WHERE tenant_code=%s AND run_id=%s ORDER BY step_no LIMIT 101""").format(details),
                                       (tenant, run['run_id'])).fetchall()
            if len(steps) != run['step_count'] or len(steps) > 100:
                raise RuntimeConflict('Runtime trace steps are inconsistent')
            delivery = {key: run.pop(key) for key in ('source_event_id', 'message_id', 'event_seq')}
            snapshot = {'trace': {'schema_version': 'runtime-trace-v1',
                                  'run': run, 'steps': steps}, 'delivery': delivery}
            if timeline:
                snapshot['approval'] = connection.execute("""SELECT status,requested_at,expires_at,
                        decided_at,closed_at,consumed_at,consumed_step_no FROM agent_approval
                    WHERE tenant_code=%s AND run_id=%s""", (tenant, run['run_id'])).fetchone()
            return snapshot

    def model_usage(self, tenant, run_id, *, price_book=None):
        """Observe model attempts without calling the provider or altering accounting state."""
        if price_book is not None and price_book.tenant != tenant:
            raise ValueError('Price book targets another tenant')
        run_id = UUID(str(run_id))
        with self._scope(tenant) as connection:
            run = connection.execute("""SELECT run_id,model_calls FROM agent_run
                WHERE tenant_code=%s AND run_id=%s FOR SHARE""", (tenant, run_id)).fetchone()
            if run is None:
                return None
            steps = connection.execute("""SELECT s.state,s.effect,s.fence,s.intent_ref,s.intent_hash,s.result_ref,
                    p.payload_id,p.fence AS payload_fence,p.payload_schema,p.payload_json,p.payload_hash,
                    u.payload_id AS usage_payload_id,u.fence AS usage_fence,u.intent_hash AS usage_intent_hash,
                    u.payload_hash AS usage_payload_hash,u.input_tokens AS usage_input_tokens,
                    u.chat_output_tokens AS usage_chat_output_tokens
                FROM agent_step s LEFT JOIN agent_payload p ON p.tenant_code=s.tenant_code
                    AND p.run_id=s.run_id AND p.step_no=s.step_no AND p.expires_at>statement_timestamp()
                LEFT JOIN agent_model_usage u ON u.tenant_code=s.tenant_code AND u.run_id=s.run_id AND u.step_no=s.step_no
                WHERE s.tenant_code=%s AND s.run_id=%s AND s.kind='MODEL' ORDER BY s.step_no LIMIT 101""",
                                       (tenant, run_id)).fetchall()
        return summarize_model_usage(run, steps, price_book=price_book)

    @staticmethod
    def _confirmed_reconciliation(connection, run, operation, version, audit_table):
        query = sql.SQL('SELECT * FROM {} WHERE tenant_code=%s AND run_id=%s').format(sql.Identifier(audit_table))
        audit = connection.execute(query, (run['tenant_code'], run['run_id'])).fetchone()
        if audit is None:
            return None
        step = connection.execute(
            'SELECT * FROM agent_step WHERE tenant_code=%s AND run_id=%s AND step_no=%s FOR SHARE',
            (run['tenant_code'], run['run_id'], audit['step_no']),
        ).fetchone()
        is_session_operation = audit_table == 'agent_reply_reconciliation'
        if is_session_operation and operation is None:
            checkpoint = step and step['intent_ref']
            try:
                version = checkpoint['version']
                operation = reply_operation(version)
            except (TypeError, KeyError, ValueError):
                raise RuntimeConflict('Reply reconciliation ledger is inconsistent') from None
        intent = dict(operation=operation, version=version, resource_ref=run['principal_ref'],
                      input_ref=str(audit['snapshot_id']), arguments_sha256=audit['arguments_sha256'])
        expected = intent.copy()
        if is_session_operation:
            expected.update(outcome='reply-committed', business_ref='message:' + str(audit['message_id']),
                            resource_ref=audit['message_no'])
        else:
            if audit['operation'] != operation or audit['schema_version'] != version:
                raise RuntimeConflict('Ticket reconciliation ledger is inconsistent')
            expected.update(outcome='ticket-committed', business_ref='ticket:' + str(audit['ticket_id']),
                            resource_ref=audit['ticket_no'])
        if (run['state'] != 'FAILED' or run['error_code'] != 'SIDE_EFFECT_CONFIRMED' or
                run['owner'] is not None or run['lease_until'] is not None
                or run['fence'] != audit['observed_fence'] + 1 or run['source_event_id'] != audit['source_event_id']
                or run['runtime_version'] != 'runtime-v1' or run['result_ref'] != expected
                or not step or step['kind'] != 'TOOL' or step['effect'] != 'WRITE' or step['state'] != 'SUCCEEDED'
                or step['intent_ref'] != intent or step['intent_hash'] != audit['intent_hash']
                or step['intent_hash'] != fingerprint(dict(kind='TOOL', effect='WRITE', intent=intent))
                or step['result_ref'] != expected):
            raise RuntimeConflict('Reconciliation ledger is inconsistent')
        return audit

    def _read_reconciliation(self, tenant, run_id, operation, version, audit_table):
        with self._scope(tenant) as connection:
            run = connection.execute('SELECT * FROM agent_run WHERE tenant_code=%s AND run_id=%s FOR SHARE',
                                     (tenant, UUID(str(run_id)))).fetchone()
            if run is None:
                return None
            return self._confirmed_reconciliation(connection, run, operation, version, audit_table)

    def reply_reconciliation(self, tenant, run_id):
        return self._read_reconciliation(tenant, run_id, None, None, 'agent_reply_reconciliation')

    def ticket_reconciliation(self, tenant, run_id):
        return self._read_reconciliation(tenant, run_id, 'ticket.create', 'ticket-create-v1', 'agent_ticket_reconciliation')

    def confirm_reply_commit(self, candidate, receipt, operator_ref):
        from .reconciliation import HandoffRecoveryCandidate, ReplyRecoveryCandidate
        from .result import receipt_reference
        if type(candidate) not in (ReplyRecoveryCandidate, HandoffRecoveryCandidate):
            raise ValueError('Typed reply recovery observation required')
        result = receipt_reference(receipt, candidate.source, candidate.run_id,
                                   candidate.snapshot_id, candidate.arguments_sha256, version=candidate.version)
        facts = dict(message_id=receipt.message_id, message_no=receipt.message_no, message_seq=receipt.sequence)
        return self._confirm_commit(candidate, result, facts, operator_ref, 'agent_reply_reconciliation')

    def confirm_ticket_commit(self, candidate, receipt, operator_ref):
        from .reconciliation import TicketRecoveryCandidate
        from .ticket_creation import receipt_reference
        if type(candidate) is not TicketRecoveryCandidate:
            raise ValueError('Typed ticket recovery observation required')
        result = receipt_reference(receipt, candidate.source, candidate.run_id,
                                   candidate.snapshot_id, candidate.arguments_sha256)
        facts = dict(ticket_id=receipt.ticket_id, ticket_no=receipt.ticket_no,
                     operation='ticket.create', schema_version='ticket-create-v1')
        return self._confirm_commit(candidate, result, facts, operator_ref, 'agent_ticket_reconciliation')

    def _confirm_commit(self, candidate, result, facts, operator_ref, audit_table):
        """Record a matched historical receipt without granting a lease or updating budgets."""
        identifier(operator_ref)
        tenant = candidate.source.tenant
        with self._scope(tenant) as connection:
            run = connection.execute('SELECT * FROM agent_run WHERE tenant_code=%s AND run_id=%s FOR UPDATE',
                                     (tenant, candidate.run_id)).fetchone()
            if not run:
                raise RuntimeConflict('Recovery run is unavailable')
            previous = self._confirmed_reconciliation(
                connection, run, candidate.operation, candidate.version, audit_table)
            if previous is not None:
                source = RunInput(run['tenant_code'], run['source_event_id'], run['session_no'], run['event_seq'],
                                  run['message_id'], run['principal_ref'], run['trace_id'], run['runtime_version'])
                key = connection.execute('SELECT step_key FROM agent_step WHERE tenant_code=%s AND run_id=%s AND step_no=%s',
                                         (tenant, candidate.run_id, previous['step_no'])).fetchone()['step_key']
                if (previous['observed_fence'] != candidate.fence or previous['step_no'] != candidate.step_no
                        or candidate.source != source or candidate.step_key != key
                        or previous['intent_hash'] != candidate.intent_hash or previous['source_event_id'] != candidate.source.source_event_id
                        or previous['snapshot_id'] != candidate.snapshot_id or previous['arguments_sha256'] != candidate.arguments_sha256
                        or any(previous[name] != value for name, value in facts.items())):
                    raise RuntimeConflict('Recovery proof changed')
                return previous
            steps = connection.execute('SELECT * FROM agent_step WHERE tenant_code=%s AND run_id=%s ORDER BY step_no FOR UPDATE',
                                       (tenant, candidate.run_id)).fetchall()
            if type(candidate).from_rows(run, steps) != candidate:
                raise RuntimeConflict('Recovery observation is stale')
            step = next(row for row in steps if row['step_no'] == candidate.step_no)
            audit_fields = dict(tenant_code=tenant, run_id=candidate.run_id, step_no=candidate.step_no,
                                observed_fence=candidate.fence, source_event_id=candidate.source.source_event_id,
                                snapshot_id=candidate.snapshot_id, arguments_sha256=candidate.arguments_sha256,
                                intent_hash=candidate.intent_hash, operator_ref=operator_ref, original_error_code='SIDE_EFFECT_UNKNOWN',
                                original_step_result=Jsonb(reference(step['result_ref']))) | facts
            insert = sql.SQL('INSERT INTO {} ({}) VALUES ({}) RETURNING *').format(
                sql.Identifier(audit_table), sql.SQL(',').join(map(sql.Identifier, audit_fields)),
                sql.SQL(',').join(sql.Placeholder() for _ in audit_fields),
            )
            audit = connection.execute(insert, list(audit_fields.values())).fetchone()
            # The audit keeps the original completion times and budgets intact.
            connection.execute("UPDATE agent_step SET state='SUCCEEDED',result_ref=%s WHERE tenant_code=%s AND run_id=%s AND step_no=%s",
                               (Jsonb(result), tenant, candidate.run_id, candidate.step_no))
            connection.execute("""UPDATE agent_run SET error_code='SIDE_EFFECT_CONFIRMED',result_ref=%s,fence=fence+1,
                updated_at=clock_timestamp() WHERE tenant_code=%s AND run_id=%s""", (Jsonb(result), tenant, candidate.run_id))
            return audit

    def due_tenants(self, limit=32):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid queue discovery limit')
        with self.connector() as connection:
            connection.row_factory = dict_row
            connection.execute(
                "SELECT set_config('statement_timeout','5000',true),set_config('lock_timeout','2000',true)")
            return [row['tenant_code'] for row in connection.execute('SELECT * FROM public.supportflow_agent_due_tenants(%s)', (limit,))]

    @staticmethod
    def _unknown(connection, row):
        connection.execute("""UPDATE agent_step SET state='UNKNOWN',completed_at=clock_timestamp(),result_ref='{"error_code":"WORKER_LOST"}'
            WHERE tenant_code=%s AND run_id=%s AND state='RESERVED'""", (row['tenant_code'], row['run_id']))

    @staticmethod
    def _unknown_write(connection, row):
        return connection.execute("""SELECT 1 FROM agent_step WHERE tenant_code=%s AND run_id=%s
            AND effect='WRITE' AND state IN ('RESERVED','UNKNOWN') LIMIT 1""", (row['tenant_code'], row['run_id'])).fetchone() is not None

    @staticmethod
    def _terminal(connection, row, state, error=None, result=None):
        return connection.execute("""UPDATE agent_run SET state=%s,error_code=%s,result_ref=%s,
            owner=NULL,lease_until=NULL,fence=fence+1,updated_at=clock_timestamp(),finished_at=clock_timestamp()
            WHERE tenant_code=%s AND run_id=%s RETURNING *""",
                                  (state, error, Jsonb(result or {}), row['tenant_code'], row['run_id'])).fetchone()

    @staticmethod
    def _owned(connection, lease):
        row = connection.execute("""SELECT * FROM agent_run WHERE tenant_code=%s AND run_id=%s
            AND state='RUNNING' AND owner=%s AND fence=%s FOR UPDATE""",
                                 (lease.tenant, lease.run_id, lease.owner, lease.fence)).fetchone()
        # Time predicates are checked AFTER acquiring the row lock. A SELECT's
        # initial predicate can become stale while waiting for another transaction.
        if not row or not connection.execute('SELECT %s>clock_timestamp() AND %s>clock_timestamp() AS valid',
                                             (row['lease_until'], row['deadline_at'])).fetchone()['valid']:
            raise LostLease('Execution lease is no longer valid')
        return row

    def claim_next(self, tenant, owner, *, lease_seconds=30, approval_mode='any'):
        identifier(owner)
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 60:
            raise ValueError('Invalid lease duration')
        approval_filters = {
            'any': sql.SQL(''),
            'without_approval': sql.SQL(
                'AND NOT EXISTS(SELECT 1 FROM agent_approval a WHERE a.tenant_code=r.tenant_code AND a.run_id=r.run_id)'),
            'approved_only': sql.SQL(
                "AND EXISTS(SELECT 1 FROM agent_approval a WHERE a.tenant_code=r.tenant_code AND a.run_id=r.run_id "
                "AND a.status IN ('APPROVED','CONSUMED'))"),
        }
        if type(approval_mode) is not str or approval_mode not in approval_filters:
            raise ValueError('Approval routing must be explicit')
        with self._scope(tenant) as connection:
            candidates = connection.execute(sql.SQL("""SELECT r.run_id FROM agent_run r WHERE r.tenant_code=%s AND
                ((r.state IN ('PENDING','RETRY_WAIT') AND r.ready_at<=clock_timestamp())
                  OR (r.state='RUNNING' AND (r.lease_until<=clock_timestamp() OR r.deadline_at<=clock_timestamp())))
                {approval_filter}
                AND NOT EXISTS(SELECT 1 FROM agent_run earlier WHERE earlier.tenant_code=r.tenant_code AND earlier.session_no=r.session_no
                    AND earlier.run_id<>r.run_id AND (earlier.state='RUNNING' OR
                       (earlier.event_seq<r.event_seq AND (earlier.state NOT IN ('SUCCEEDED','FAILED','CANCELLED') OR earlier.error_code='SIDE_EFFECT_UNKNOWN'))))
                ORDER BY r.created_at,r.event_seq,r.run_id LIMIT 32""").format(
                approval_filter=approval_filters[approval_mode]), (tenant,)).fetchall()
            for candidate in candidates:
                row = connection.execute("""SELECT r.*,r.deadline_at<=clock_timestamp() AS timed_out FROM agent_run r
                    WHERE r.tenant_code=%s AND r.run_id=%s AND ((r.state IN ('PENDING','RETRY_WAIT') AND r.ready_at<=clock_timestamp())
                        OR (r.state='RUNNING' AND (r.lease_until<=clock_timestamp() OR r.deadline_at<=clock_timestamp())))
                    FOR UPDATE SKIP LOCKED""", (tenant, candidate['run_id'])).fetchone()
                if not row:
                    continue
                # Re-read the approval after locking the Run. A concurrent pause
                # and decision may have returned it to PENDING after discovery.
                if approval_mode != 'any':
                    approval = connection.execute('SELECT status FROM agent_approval WHERE tenant_code=%s AND run_id=%s',
                                                  (tenant, row['run_id'])).fetchone()
                    if approval_mode == 'without_approval' and approval is not None:
                        continue
                    if approval_mode == 'approved_only' and (approval is None or approval['status'] not in ('APPROVED', 'CONSUMED')):
                        continue
                session_lock = int.from_bytes(bytes.fromhex(fingerprint(
                    ['session', tenant, row['session_no']]))[:8], 'big', signed=True)
                if not connection.execute('SELECT pg_try_advisory_xact_lock(%s) AS locked', (session_lock,)).fetchone()['locked']:
                    continue
                if row['state'] == 'RUNNING' or row['timed_out']:
                    self._unknown(connection, row)
                    if self._unknown_write(connection, row):
                        self._terminal(connection, row, 'FAILED', 'SIDE_EFFECT_UNKNOWN')
                        continue
                    if row['timed_out']:
                        self._terminal(connection, row, 'FAILED', 'DEADLINE_EXCEEDED')
                        continue
                    if row['retry_count'] >= row['max_retries']:
                        self._terminal(connection, row, 'FAILED', 'RETRY_EXHAUSTED')
                        continue
                blocked = connection.execute("""SELECT 1 FROM agent_run WHERE tenant_code=%s AND session_no=%s AND run_id<>%s
                    AND (state='RUNNING' OR (event_seq<%s AND (state NOT IN ('SUCCEEDED','FAILED','CANCELLED') OR error_code='SIDE_EFFECT_UNKNOWN'))) LIMIT 1""",
                                             (tenant, row['session_no'], row['run_id'], row['event_seq'])).fetchone()
                if blocked:
                    continue
                return connection.execute("""UPDATE agent_run SET state='RUNNING',owner=%s,fence=fence+1,
                    lease_until=least(deadline_at,clock_timestamp()+%s*interval '1 second'),attempt=attempt+1,
                    retry_count=retry_count+%s,updated_at=clock_timestamp() WHERE tenant_code=%s AND run_id=%s RETURNING *""",
                                          (owner, lease_seconds, 1 if row['state'] == 'RUNNING' else 0, tenant, row['run_id'])).fetchone()
            return None

    def heartbeat(self, lease: Lease, *, lease_seconds=30):
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 60:
            raise ValueError('Invalid lease duration')
        with self._scope(lease.tenant) as connection:
            self._owned(connection, lease)
            return connection.execute("""UPDATE agent_run SET lease_until=least(deadline_at,clock_timestamp()+%s*interval '1 second'),
                updated_at=clock_timestamp() WHERE tenant_code=%s AND run_id=%s RETURNING *""",
                                      (lease_seconds, lease.tenant, lease.run_id)).fetchone()

    def authorize_reply(self, tenant, run_id, source_event_id, owner, fence, snapshot_id, arguments_hash):
        return self._authorize_action(tenant, run_id, source_event_id, owner, fence, snapshot_id, arguments_hash, 'session.reply', 'reply-v1')

    def authorize_handoff(self, tenant, run_id, source_event_id, owner, fence, snapshot_id, arguments_hash):
        return self._authorize_action(tenant, run_id, source_event_id, owner, fence, snapshot_id, arguments_hash,
                                      'session.handoff', 'handoff-v1')

    def authorize_ticket_create(self, tenant, run_id, source_event_id, owner, fence, snapshot_id, arguments_hash,
                                *, require_approval=False):
        return self._authorize_action(tenant, run_id, source_event_id, owner, fence, snapshot_id, arguments_hash,
                                      'ticket.create', 'ticket-create-v1', require_approval=require_approval)

    def _authorize_action(self, tenant, run_id, source_event_id, owner, fence, snapshot_id, arguments_hash, operation, version,
                          *, require_approval=False):
        if (operation, version) not in (('session.reply', 'reply-v1'), ('session.handoff', 'handoff-v1'),
                                        ('ticket.create', 'ticket-create-v1')):
            raise ValueError('Unsupported action authority operation')
        identifier(owner)
        if type(fence) is not int or fence < 1 or not isinstance(arguments_hash, str) or len(arguments_hash) != 64 or any(c not in '0123456789abcdef' for c in arguments_hash):
            raise ValueError('Invalid action authority references')
        run_id, source_event_id, snapshot_id = (UUID(str(value))
                                                for value in (run_id, source_event_id, snapshot_id))
        with self._scope(tenant) as connection:
            row = connection.execute(
                'SELECT * FROM agent_run WHERE tenant_code=%s AND run_id=%s FOR SHARE', (tenant, run_id)).fetchone()
            if row is None:
                return None
            if (row['state'] != 'RUNNING' or row['cancel_requested'] or row['owner'] != owner or row['fence'] != fence
                    or row['source_event_id'] != source_event_id or row['runtime_version'] != 'runtime-v1'):
                raise ActionDenied('Action is not authorized')
            expected = dict(operation=operation, resource_ref=row['principal_ref'], input_ref=str(snapshot_id),
                            arguments_sha256=arguments_hash, version=version)
            approval = None
            if operation == 'ticket.create':
                approval = connection.execute("""SELECT * FROM agent_approval
                    WHERE tenant_code=%s AND run_id=%s FOR SHARE""", (tenant, run_id)).fetchone()
            if require_approval and approval is None:
                raise ActionDenied('Action approval is not authorized')
            steps = connection.execute("""SELECT step_key,step_no FROM agent_step WHERE tenant_code=%s AND run_id=%s
                 AND fence=%s AND state='RESERVED' AND kind='TOOL' AND effect='WRITE' AND intent_ref=%s
                 ORDER BY step_no LIMIT 2 FOR SHARE""", (tenant, run_id, fence, Jsonb(expected))).fetchall()
            # Database time is checked after ALL row locks, so waiting cannot
            # resurrect execution authority. This operation never charges/reset budgets.
            now = connection.execute('SELECT clock_timestamp() AS now').fetchone()['now']
            if len(steps) != 1 or row['lease_until'] <= now or row['deadline_at'] <= now:
                raise ActionDenied('Action is not authorized')
            expires = min(row['lease_until'], row['deadline_at'], now + timedelta(seconds=5))
            if approval is not None:
                if (approval['status'] != 'CONSUMED' or approval['snapshot_id'] != snapshot_id
                        or approval['principal_ref'] != row['principal_ref'] or approval['operation'] != operation
                        or approval['schema_version'] != version or approval['arguments_sha256'] != arguments_hash
                        or approval['consumed_step_no'] != steps[0]['step_no'] or approval['expires_at'] <= now):
                    raise ActionDenied('Action approval is not authorized')
                expires = min(expires, approval['expires_at'])
            expires -= timedelta(milliseconds=100)
            if expires <= now:
                raise ActionDenied('Action authority is too close to expiry')
            step = steps[0]
            return dict(version='action-v2' if require_approval else 'action-v1', tenant_code=tenant, run_id=str(run_id), source_event_id=str(source_event_id),
                        owner=owner, fence=fence, step_key=step['step_key'], step_no=step['step_no'], operation=operation,
                        snapshot_id=str(snapshot_id), arguments_sha256=arguments_hash, expires_at_ms=int(expires.timestamp() * 1000))

    @staticmethod
    def _lock_model_budget(connection, tenant):
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('supportflow:model-capacity:' || %s,0))", (tenant,))

    @staticmethod
    def _check_model_capacity(connection, tenant, intent):
        # Serialize admission, receipt settlement and operator policy changes per tenant.
        RuntimeStore._lock_model_budget(connection, tenant)
        quota = connection.execute('''SELECT max_active_steps,daily_token_limit,monthly_token_limit,tokens_per_attempt,
            daily_cost_limit_picos,monthly_cost_limit_picos,price_book
            FROM agent_model_quota WHERE tenant_code=%s''', (tenant,)).fetchone()
        if quota is None:
            return None
        limit = quota['max_active_steps']
        active = connection.execute("""SELECT count(*) AS count FROM (
            SELECT 1 FROM agent_step WHERE tenant_code=%s AND kind='MODEL' AND state='RESERVED' LIMIT %s
            ) AS active_steps""", (tenant, limit)).fetchone()['count']
        if active >= limit:
            raise ModelCapacityBusy('Tenant model capacity is full')
        allowance = quota['tokens_per_attempt']
        if allowance is None:
            return None
        budget_day = connection.execute(
            "SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date AS day").fetchone()['day']
        daily_limit, monthly_limit = quota['daily_token_limit'], quota['monthly_token_limit']
        if daily_limit is not None or monthly_limit is not None:
            RuntimeStore._check_token_allowance(connection, tenant, budget_day,
                                                allowance, daily_limit, monthly_limit)
        price = None
        if quota['price_book'] is not None:
            price = RuntimeStore._check_cost_allowance(connection, tenant, budget_day, intent, quota)
        return budget_day, allowance, price

    @staticmethod
    def _check_token_allowance(connection, tenant, budget_day, allowance, daily_limit, monthly_limit):
        first_day = budget_day if monthly_limit is None else budget_day.replace(day=1)
        totals = connection.execute('''SELECT coalesce(max(charged_tokens) FILTER (WHERE budget_day=%s),0) AS today,
            coalesce(sum(charged_tokens),0) AS month_to_date
            FROM agent_model_token_day WHERE tenant_code=%s AND budget_day BETWEEN %s AND %s''',
                                    (budget_day, tenant, first_day, budget_day)).fetchone()
        if daily_limit is not None and int(totals['today']) + allowance > daily_limit:
            raise ModelTokenQuotaExceeded('Tenant daily model Token allowance is exhausted')
        if monthly_limit is not None and int(totals['month_to_date']) + allowance > monthly_limit:
            raise ModelTokenQuotaExceeded('Tenant monthly model Token allowance is exhausted')

    @staticmethod
    def _check_cost_allowance(connection, tenant, budget_day, intent, quota):
        try:
            book = parse_price_book(quota['price_book'].encode('utf-8'))
        except (ValueError, RecursionError):
            raise ModelCostRejected('MODEL_COST_POLICY_INVALID') from None
        if book.tenant != tenant:
            raise ModelCostRejected('MODEL_COST_POLICY_INVALID')
        operation = intent.get('operation')
        price = book.reservation_price(intent.get('input_ref'), chat=operation == 'model.chat')
        if operation not in MODEL_OPERATIONS or price is None:
            raise ModelCostRejected('MODEL_PRICE_UNAVAILABLE')
        totals = connection.execute('''SELECT coalesce(sum(charged_picos) FILTER (WHERE budget_day=%s),0) AS today,
            coalesce(sum(charged_picos),0) AS month_to_date,
            coalesce(bool_or(currency<>%s),false) AS currency_conflict
            FROM agent_model_cost_day WHERE tenant_code=%s AND budget_day BETWEEN %s AND %s''',
                                    (budget_day, price.currency, tenant, budget_day.replace(day=1), budget_day)).fetchone()
        if totals['currency_conflict']:
            raise ModelCostRejected('MODEL_COST_CURRENCY_CONFLICT')
        reserved = price.reserve_picos(quota['tokens_per_attempt'])
        daily_limit, monthly_limit = quota['daily_cost_limit_picos'], quota['monthly_cost_limit_picos']
        if ((daily_limit is not None and int(totals['today']) + reserved > daily_limit)
                or (monthly_limit is not None and int(totals['month_to_date']) + reserved > monthly_limit)):
            raise ModelCostRejected('MODEL_COST_QUOTA_EXCEEDED')
        return price

    def reserve_step(self, lease: Lease, step_key, kind, effect, intent_ref):
        identifier(step_key)
        intent_ref = reference(intent_ref)
        if kind not in ('MODEL', 'TOOL', 'INTERNAL') or effect not in (('READ', 'WRITE') if kind == 'TOOL' else ('NONE',)):
            raise ValueError('Invalid step kind/effect')
        digest = fingerprint({'kind': kind, 'effect': effect, 'intent': intent_ref})
        exhausted = False
        with self._scope(lease.tenant, read_committed=(kind == 'MODEL')) as connection:
            run = self._owned(connection, lease)
            existing = connection.execute('SELECT * FROM agent_step WHERE tenant_code=%s AND run_id=%s AND step_key=%s',
                                          (lease.tenant, lease.run_id, step_key)).fetchone()
            if existing:
                if existing['intent_hash'] != digest:
                    raise RuntimeConflict('Step intent changed')
                return existing, False
            approval = None
            if kind == 'TOOL' and effect == 'WRITE' and intent_ref.get('operation') == 'ticket.create':
                approval = connection.execute("""SELECT * FROM agent_approval
                    WHERE tenant_code=%s AND run_id=%s FOR UPDATE""", (lease.tenant, lease.run_id)).fetchone()
                if approval is not None:
                    expected_approval = dict(operation=approval['operation'], version=approval['schema_version'],
                                             resource_ref=approval['principal_ref'], input_ref=str(
                                                 approval['snapshot_id']),
                                             arguments_sha256=approval['arguments_sha256'])
                    now = connection.execute('SELECT clock_timestamp() AS now').fetchone()['now']
                    if (approval['status'] != 'APPROVED' or intent_ref != expected_approval
                            or approval['principal_ref'] != run['principal_ref']
                            or now >= min(approval['expires_at'], run['lease_until'], run['deadline_at'])):
                        raise ActionDenied('Approval is unavailable for this write')
            if (run['step_count'] >= run['max_steps'] or
                (kind == 'MODEL' and run['model_calls'] >= run['max_model_calls']) or
                    (kind == 'TOOL' and run['tool_calls'] >= run['max_tool_calls'])):
                self._unknown(connection, run)
                self._terminal(connection, run, 'FAILED', 'SIDE_EFFECT_UNKNOWN' if self._unknown_write(
                    connection, run) else 'BUDGET_EXHAUSTED')
                exhausted = True
            else:
                token_reservation = None
                if kind == 'MODEL':
                    token_reservation = self._check_model_capacity(connection, lease.tenant, intent_ref)
                    self._owned(connection, lease)  # Capacity locking may have waited past the lease deadline.
                updated = connection.execute("""UPDATE agent_run SET step_count=step_count+1,
                    model_calls=model_calls+%s,tool_calls=tool_calls+%s,updated_at=clock_timestamp()
                    WHERE tenant_code=%s AND run_id=%s RETURNING step_count""",
                                             (1 if kind == 'MODEL' else 0, 1 if kind == 'TOOL' else 0, lease.tenant, lease.run_id)).fetchone()
                step = connection.execute("""INSERT INTO agent_step(tenant_code,run_id,step_no,step_key,kind,effect,intent_hash,intent_ref,fence)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                                          (lease.tenant, lease.run_id, updated['step_count'], step_key, kind, effect, digest, Jsonb(intent_ref), lease.fence)).fetchone()
                if token_reservation is not None:
                    budget_day, allowance, price = token_reservation
                    cost_values = (*price, price.reserve_picos(allowance)) if price is not None else (None,) * 6
                    connection.execute('''INSERT INTO agent_model_token_reservation
                        (tenant_code,run_id,step_no,budget_day,reserved_tokens,price_book_version,price_book_sha256,
                         currency,input_rate,output_rate,reserved_cost_picos) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                                       (lease.tenant, lease.run_id, step['step_no'], budget_day, allowance, *cost_values))
                if approval is not None:
                    outcome = connection.execute("""UPDATE agent_approval SET status='CONSUMED',consumed_step_no=%s,
                        consumed_at=clock_timestamp() WHERE tenant_code=%s AND run_id=%s AND expires_at>clock_timestamp()""",
                                                 (step['step_no'], lease.tenant, lease.run_id))
                    if outcome.rowcount != 1:
                        raise ActionDenied('Approval expired before step reservation')
        # Raise after the terminal transition commits, not inside a rolled-back transaction.
        if exhausted:
            raise BudgetExceeded('Runtime call/step budget exhausted')
        return step, True

    def complete_payload_step(self, lease: Lease, step_key, schema, value):
        identifier(step_key)
        raw, digest = encode_payload(schema, value)
        with self._scope(lease.tenant, read_committed=(schema == 'model-output-v1')) as connection:
            self._owned(connection, lease)
            step = connection.execute('SELECT * FROM agent_step WHERE tenant_code=%s AND run_id=%s AND step_key=%s FOR UPDATE',
                                      (lease.tenant, lease.run_id, step_key)).fetchone()
            if not step or step['fence'] != lease.fence:
                raise LostLease('Payload step belongs to another attempt')
            if (step['kind'], step['effect']) != SCHEMAS[schema]:
                raise RuntimeConflict('Payload schema does not match step kind')
            previous = connection.execute('SELECT * FROM agent_payload WHERE tenant_code=%s AND run_id=%s AND step_no=%s',
                                          (lease.tenant, lease.run_id, step['step_no'])).fetchone()
            self._owned(connection, lease)  # Recheck DB time after all row locks.
            if previous:
                result = {'resource_ref': 'payload:' + str(previous['payload_id'])}
                if (previous['payload_schema'] != schema or previous['payload_hash'] != digest or previous['payload_json'] != raw
                        or step['state'] != 'SUCCEEDED' or step['result_ref'] != result):
                    raise RuntimeConflict('Persisted step payload changed')
                return result
            if step['state'] != 'RESERVED':
                raise RuntimeConflict('Payload step is not reserved')
            input_tokens = output_tokens = None
            if schema == 'model-output-v1' and step['intent_ref'].get('operation') in MODEL_OPERATIONS:
                input_tokens, output_tokens = payload_usage(step['intent_ref'], json.loads(raw))
                if input_tokens is not None and connection.execute('''SELECT 1 FROM agent_model_token_reservation
                    WHERE tenant_code=%s AND run_id=%s AND step_no=%s''',
                                                                   (lease.tenant, lease.run_id, step['step_no'])).fetchone():
                    # Publishing a receipt can decrease or increase this day's charge.
                    self._lock_model_budget(connection, lease.tenant)
                    self._owned(connection, lease)
            payload_id = uuid4()
            result = {'resource_ref': 'payload:' + str(payload_id)}
            connection.execute('''INSERT INTO agent_payload(tenant_code,payload_id,run_id,step_no,fence,payload_schema,payload_json,payload_hash)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''', (lease.tenant, payload_id, lease.run_id, step['step_no'], lease.fence, schema, raw, digest))
            if input_tokens is not None:
                connection.execute("""INSERT INTO agent_model_usage
                    (tenant_code,run_id,step_no,fence,intent_hash,payload_id,payload_hash,input_tokens,chat_output_tokens)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (lease.tenant, lease.run_id, step['step_no'],
                                                            lease.fence, step['intent_hash'], payload_id, digest, input_tokens, output_tokens))
            connection.execute("""UPDATE agent_step SET state='SUCCEEDED',result_ref=%s,completed_at=clock_timestamp()
                WHERE tenant_code=%s AND run_id=%s AND step_no=%s""", (Jsonb(result), lease.tenant, lease.run_id, step['step_no']))
            self._owned(connection, lease)
            return result

    def payload(self, tenant, run_id, payload_id):
        with self._scope(tenant) as connection:
            return self._payload(connection, tenant, run_id, payload_id)

    @staticmethod
    def _payload(connection, tenant, run_id, payload_id):
        row = connection.execute('''SELECT * FROM agent_payload WHERE tenant_code=%s AND run_id=%s AND payload_id=%s
            AND expires_at>clock_timestamp()''', (tenant, UUID(str(run_id)), UUID(str(payload_id)))).fetchone()
        if row is None:
            return None
        try:
            value = decode_payload(row['payload_schema'], row['payload_json'], row['payload_hash'])
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise RuntimeConflict('Persisted payload is invalid') from None
        return StepPayload(row['payload_id'], row['run_id'], row['step_no'], row['payload_schema'], row['payload_hash'], value, row['created_at'], row['expires_at'])

    def complete_step(self, lease: Lease, step_key, state, result_ref):
        identifier(step_key)
        result_ref = reference(result_ref)
        if state not in ('SUCCEEDED', 'FAILED', 'UNKNOWN'):
            raise ValueError('Invalid step result')
        with self._scope(lease.tenant) as connection:
            self._owned(connection, lease)
            step = connection.execute('SELECT * FROM agent_step WHERE tenant_code=%s AND run_id=%s AND step_key=%s',
                                      (lease.tenant, lease.run_id, step_key)).fetchone()
            if not step or step['fence'] != lease.fence:
                raise LostLease('Step belongs to a different execution attempt')
            if step['state'] != 'RESERVED':
                if step['state'] == state and step['result_ref'] == result_ref:
                    return step
                raise RuntimeConflict('Step result changed')
            return connection.execute("""UPDATE agent_step SET state=%s,result_ref=%s,completed_at=clock_timestamp()
                WHERE tenant_code=%s AND run_id=%s AND step_key=%s RETURNING *""",
                                      (state, Jsonb(result_ref), lease.tenant, lease.run_id, step_key)).fetchone()

    def release_unused_reservation(self, tenant: str, run_id: object, step_no: int, reason: str) -> bool:
        """Release an unsettled model token/cost reservation before dispatch or via explicit operator reconciliation."""
        tenant_code(tenant)
        if type(step_no) is not int or step_no < 1:
            raise ValueError('Invalid step number')
        reason_text = (reason or '').strip()[:64]
        if not reason_text:
            raise ValueError('Release reason is required')
        with self._scope(tenant) as connection:
            self._lock_model_budget(connection, tenant)
            reservation = connection.execute(
                'SELECT 1 FROM agent_model_token_reservation WHERE tenant_code=%s AND run_id=%s AND step_no=%s',
                (tenant, UUID(str(run_id)), step_no),
            ).fetchone()
            if reservation is None:
                return False
            inserted = connection.execute(
                """INSERT INTO agent_model_reservation_release(tenant_code,run_id,step_no,reason)
                   VALUES(%s,%s,%s,%s) ON CONFLICT (tenant_code,run_id,step_no) DO NOTHING""",
                (tenant, UUID(str(run_id)), step_no, reason_text),
            )
            return inserted.rowcount == 1

    def finish(self, lease: Lease, result_ref):
        result_ref = reference(result_ref)
        with self._scope(lease.tenant) as connection:
            row = self._owned(connection, lease)
            if self._unknown_write(connection, row):
                self._unknown(connection, row)
                return self._terminal(connection, row, 'FAILED', 'SIDE_EFFECT_UNKNOWN')
            if connection.execute("SELECT 1 FROM agent_step WHERE tenant_code=%s AND run_id=%s AND state='RESERVED' LIMIT 1", (lease.tenant, lease.run_id)).fetchone():
                raise RuntimeConflict('An execution step is still in progress')
            return self._terminal(connection, row, 'SUCCEEDED', result=result_ref)

    def retry(self, lease: Lease, error_code, *, delay_seconds=1):
        identifier(error_code)
        if type(delay_seconds) is not int or not 0 <= delay_seconds <= 300:
            raise ValueError('Invalid retry delay')
        return self._reschedule(lease, error_code, delay_seconds, consumes_retry=True)

    def defer_model_capacity(self, lease: Lease, error_code):
        identifier(error_code)
        return self._reschedule(lease, error_code, 1, consumes_retry=False)

    def _reschedule(self, lease, error_code, delay_seconds, *, consumes_retry):
        with self._scope(lease.tenant) as connection:
            row = self._owned(connection, lease)
            self._unknown(connection, row)
            if self._unknown_write(connection, row):
                return self._terminal(connection, row, 'FAILED', 'SIDE_EFFECT_UNKNOWN')
            if consumes_retry and row['retry_count'] >= row['max_retries']:
                return self._terminal(connection, row, 'FAILED', 'RETRY_EXHAUSTED')
            return connection.execute("""UPDATE agent_run SET state='RETRY_WAIT',retry_count=retry_count+%s,error_code=%s,
                owner=NULL,lease_until=NULL,fence=fence+1,ready_at=least(deadline_at,clock_timestamp()+%s*interval '1 second'),
                updated_at=clock_timestamp() WHERE tenant_code=%s AND run_id=%s RETURNING *""",
                                      (int(consumes_retry), error_code, delay_seconds, lease.tenant, lease.run_id)).fetchone()

    def fail(self, lease: Lease, error_code):
        identifier(error_code)
        with self._scope(lease.tenant) as connection:
            row = self._owned(connection, lease)
            self._unknown(connection, row)
            return self._terminal(connection, row, 'FAILED', 'SIDE_EFFECT_UNKNOWN' if self._unknown_write(connection, row) else error_code)

    def cancel(self, tenant, run_id):
        with self._scope(tenant) as connection:
            row = connection.execute(
                'SELECT * FROM agent_run WHERE tenant_code=%s AND run_id=%s FOR UPDATE', (tenant, UUID(str(run_id)))).fetchone()
            if not row or row['state'] in TERMINAL:
                return row
            return self._cancel_locked(connection, row, 'system:run-cancel')

    def _cancel_locked(self, connection, row, actor):
        tenant, run_id = row['tenant_code'], row['run_id']
        parent = row.get('traceparent')
        links = [SpanLink.from_traceparent(parent, attributes={'link.type': 'run_cancel'})] if parent else None
        with start_span('agent.run.cancel', links=links, attributes={
            'agent.run_id': str(run_id), 'agent.tenant_code': tenant,
        }) as span:
            if row['result_ref'].get('outcome') == 'waiting-approval':
                connection.execute("""UPDATE agent_approval SET status='CANCELLED',closed_by=%s,closed_at=clock_timestamp()
                    WHERE tenant_code=%s AND run_id=%s AND status IN ('PENDING','APPROVED')""", (actor, tenant, run_id))
            connection.execute(
                'UPDATE agent_run SET cancel_requested=true WHERE tenant_code=%s AND run_id=%s', (tenant, run_id))
            self._unknown(connection, row)
            unknown = self._unknown_write(connection, row)
            result = self._terminal(connection, row, 'FAILED' if unknown else 'CANCELLED',
                                    'SIDE_EFFECT_UNKNOWN' if unknown else 'CANCELLED_BY_USER')
            span.set_attribute('agent.state', result['state'])
            return result
