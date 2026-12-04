package io.supportflow.customer.service.bot;

import io.supportflow.common.context.TenantContext;
import io.supportflow.common.context.TraceContext;
import io.supportflow.common.exception.BizException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionSynchronizationManager;

import java.sql.Timestamp;
import java.time.Instant;
import java.util.List;
import java.util.Set;
import java.util.UUID;

/** Durable source-event storage. Tenant context precedes the transaction; delivery runs after commit. */
@Component
public class AgentEventOutbox {
    public static final class DeliveryLeaseLost extends IllegalStateException {
        DeliveryLeaseLost() { super("Event delivery lease was lost"); }
    }

    public record Event(String tenant, UUID eventId, long messageId, String sessionNo, long sequence,
                        String principalRef, String traceId, String runtimeVersion, String state,
                        int attempts, long fence, String owner, Instant leaseUntil, UUID runId, String traceparent) {
        public Event(String tenant, UUID eventId, long messageId, String sessionNo, long sequence,
                     String principalRef, String traceId, String runtimeVersion, String state,
                     int attempts, long fence, String owner, Instant leaseUntil, UUID runId) {
            this(tenant, eventId, messageId, sessionNo, sequence, principalRef, traceId, runtimeVersion,
                    state, attempts, fence, owner, leaseUntil, runId, null);
        }
    }

    public record HeldEvent(String tenant, UUID eventId, long messageId, String sessionNo, long sequence,
                            String runtimeVersion, String state, int attempts, int retryBudget,
                            String errorCode, Instant createdAt, Instant heldAt, Instant resolvedAt,
                            String resolvedBy, String resolutionNote, UUID runId) {}

    public record OutboxStats(long pending, long sending, long held, long quarantined, long skipped,
                              long archived, long delivered, long oldestPendingSeconds, long oldestHeldSeconds) {}

    private static final RowMapper<Event> ROW = (row, index) -> {
        Timestamp lease = row.getTimestamp("lease_until");
        return new Event(row.getString("tenant_code"), row.getObject("event_id", UUID.class), row.getLong("message_id"),
                row.getString("session_no"), row.getLong("event_seq"), row.getString("principal_ref"), row.getString("trace_id"),
                row.getString("runtime_version"), row.getString("state"), row.getInt("attempts"), row.getLong("fence"),
                row.getString("owner"), lease == null ? null : lease.toInstant(), row.getObject("run_id", UUID.class),
                row.getString("traceparent"));
    };

    private static final RowMapper<HeldEvent> HELD_ROW = (row, index) -> new HeldEvent(
            row.getString("tenant_code"),
            row.getObject("event_id", UUID.class),
            row.getLong("message_id"),
            row.getString("session_no"),
            row.getLong("event_seq"),
            row.getString("runtime_version"),
            row.getString("state"),
            row.getInt("attempts"),
            row.getInt("retry_budget"),
            row.getString("error_code"),
            instant(row.getTimestamp("created_at")),
            instant(row.getTimestamp("held_at")),
            instant(row.getTimestamp("resolved_at")),
            row.getString("resolved_by"),
            row.getString("resolution_note"),
            row.getObject("run_id", UUID.class)
    );

    private final JdbcTemplate jdbc;

    public AgentEventOutbox(JdbcTemplate jdbc) { this.jdbc = jdbc; }

    public Event enqueue(String tenant, long messageId, String runtimeVersion, int backlogLimit) {
        return enqueue(tenant, messageId, runtimeVersion, backlogLimit, false);
    }

    public Event enqueueVisitorText(String tenant, long messageId, int backlogLimit) {
        return enqueue(tenant, messageId, "runtime-v1", backlogLimit, true);
    }

    private Event enqueue(String tenant, long messageId, String runtimeVersion, int backlogLimit, boolean requireActiveText) {
        requireScope(tenant);
        requireId(runtimeVersion, 32);
        if (messageId <= 0 || backlogLimit < 1 || backlogLimit > 10000) throw new IllegalArgumentException("Invalid event admission");
        // Serializes only tenant admission, never network delivery or model work.
        jdbc.queryForObject("SELECT 1 FROM pg_advisory_xact_lock(hashtextextended(?,0))", Integer.class, "agent-admit:" + tenant);
        Event previous = getByMessage(tenant, messageId);
        if (previous != null) {
            if (!previous.runtimeVersion().equals(runtimeVersion)) throw new BizException(40901, "事件版本冲突");
            return previous;
        }
        Integer count = jdbc.queryForObject(
                "SELECT count(*) FROM agent_event_outbox WHERE tenant_code=? AND state IN ('PENDING','SENDING','HELD')",
                Integer.class, tenant);
        if (count != null && count >= backlogLimit) throw new BizException(42901, "智能任务队列已满，请稍后重试");
        String trace = TraceContext.getOrCreate();
        if (!validId(trace, 64)) trace = TraceContext.newTraceId();
        String traceparent = TraceContext.getTraceParent();
        if (!TraceContext.isValidTraceParent(traceparent)) traceparent = null;
        var rows = jdbc.query("""
                INSERT INTO agent_event_outbox(tenant_code,event_id,message_id,session_id,session_no,event_seq,principal_ref,trace_id,runtime_version,traceparent)
                SELECT m.tenant_code,CAST(? AS uuid),m.id,s.id,s.session_no,m.seq,'visitor-session:'||s.id,?,?,?
                FROM session_message m JOIN session s ON s.id=m.session_id AND s.tenant_code=m.tenant_code
                WHERE m.tenant_code=? AND m.id=? AND m.sender_type=1 AND m.visible_to=1
                  AND m.is_deleted=false AND s.is_deleted=false
                  AND (NOT ? OR (m.msg_type=1 AND octet_length(m.content) BETWEEN 1 AND 8192
                       AND s.agent_id IS NULL AND s.status IN (1,2)))
                RETURNING *
                """, ROW, UUID.randomUUID().toString(), trace, runtimeVersion, traceparent, tenant, messageId, requireActiveText);
        if (rows.size() != 1) throw new BizException(40401, "可用的访客消息不存在");
        return rows.getFirst();
    }

    public Event getByMessage(String tenant, long messageId) {
        requireScope(tenant);
        return jdbc.query("SELECT * FROM agent_event_outbox WHERE tenant_code=? AND message_id=?", ROW, tenant, messageId)
                .stream().findFirst().orElse(null);
    }

    public Event getByEventId(String tenant, UUID eventId) {
        requireScope(tenant);
        if (eventId == null) throw new IllegalArgumentException("Event ID required");
        return jdbc.query("SELECT * FROM agent_event_outbox WHERE tenant_code=? AND event_id=CAST(? AS uuid)",
                ROW, tenant, eventId.toString()).stream().findFirst().orElse(null);
    }

    public List<UUID> listDeliveredRunIdsForSession(String tenant, String sessionNo, int limit) {
        requireScope(tenant);
        if (sessionNo == null || sessionNo.isBlank()) {
            return List.of();
        }
        int bounded = Math.max(1, Math.min(20, limit));
        return jdbc.queryForList("""
                SELECT run_id FROM agent_event_outbox
                WHERE tenant_code=? AND session_no=? AND state='DELIVERED' AND run_id IS NOT NULL
                ORDER BY event_seq DESC
                LIMIT ?
                """, UUID.class, tenant, sessionNo, bounded);
    }

    public List<HeldEvent> listHeld(String tenant, int limit) {
        requireScope(tenant);
        int bounded = Math.max(1, Math.min(200, limit));
        return jdbc.query("""
                SELECT tenant_code,event_id,message_id,session_no,event_seq,runtime_version,state,attempts,
                       retry_budget,error_code,created_at,held_at,resolved_at,resolved_by,resolution_note,run_id
                FROM agent_event_outbox
                WHERE tenant_code=? AND state IN ('HELD','QUARANTINED')
                ORDER BY created_at ASC, event_seq ASC
                LIMIT ?
                """, HELD_ROW, tenant, bounded);
    }

    public OutboxStats stats(String tenant) {
        requireScope(tenant);
        return jdbc.queryForObject("""
                SELECT
                  count(*) FILTER (WHERE state='PENDING') AS pending_cnt,
                  count(*) FILTER (WHERE state='SENDING') AS sending_cnt,
                  count(*) FILTER (WHERE state='HELD') AS held_cnt,
                  count(*) FILTER (WHERE state='QUARANTINED') AS quarantined_cnt,
                  count(*) FILTER (WHERE state='SKIPPED') AS skipped_cnt,
                  count(*) FILTER (WHERE state='ARCHIVED') AS archived_cnt,
                  count(*) FILTER (WHERE state='DELIVERED') AS delivered_cnt,
                  COALESCE(floor(extract(epoch FROM (clock_timestamp() - MIN(created_at) FILTER (WHERE state IN ('PENDING','SENDING'))))), 0)::bigint AS oldest_pending_s,
                  COALESCE(floor(extract(epoch FROM (clock_timestamp() - MIN(COALESCE(held_at, created_at)) FILTER (WHERE state='HELD')))), 0)::bigint AS oldest_held_s
                FROM agent_event_outbox
                WHERE tenant_code=?
                """, (row, index) -> new OutboxStats(
                row.getLong("pending_cnt"),
                row.getLong("sending_cnt"),
                row.getLong("held_cnt"),
                row.getLong("quarantined_cnt"),
                row.getLong("skipped_cnt"),
                row.getLong("archived_cnt"),
                row.getLong("delivered_cnt"),
                Math.max(0L, row.getLong("oldest_pending_s")),
                Math.max(0L, row.getLong("oldest_held_s"))
        ), tenant);
    }

    public Event claim(String tenant, String owner, int leaseSeconds) {
        requireScope(tenant); requireId(owner, 64);
        if (leaseSeconds < 1 || leaseSeconds > 60) throw new IllegalArgumentException("Invalid event lease");
        // A lost response is safely retransmitted with the same persisted event ID.
        // Exhaustion is retained/held, never silently discarded or auto-acknowledged.
        jdbc.update("""
                UPDATE agent_event_outbox
                SET state='HELD',owner=NULL,lease_until=NULL,fence=fence+1,
                    error_code='DELIVERY_EXHAUSTED',held_at=COALESCE(held_at,clock_timestamp())
                WHERE tenant_code=? AND attempts>=retry_budget AND (state='PENDING' OR (state='SENDING' AND lease_until<=clock_timestamp()))
                """, tenant);
        return jdbc.query("""
                WITH candidate AS (
                 SELECT e.event_id FROM agent_event_outbox e WHERE e.tenant_code=? AND e.attempts<e.retry_budget AND
                   ((e.state='PENDING' AND e.ready_at<=clock_timestamp()) OR (e.state='SENDING' AND e.lease_until<=clock_timestamp()))
                   AND NOT EXISTS(SELECT 1 FROM agent_event_outbox earlier WHERE earlier.tenant_code=e.tenant_code
                     AND earlier.session_no=e.session_no AND earlier.event_seq<e.event_seq
                     AND earlier.state IN ('PENDING','SENDING','HELD'))
                 ORDER BY e.created_at,e.event_seq,e.event_id FOR UPDATE SKIP LOCKED LIMIT 1
                ) UPDATE agent_event_outbox e SET state='SENDING',owner=?,fence=fence+1,attempts=attempts+1,
                    lease_until=clock_timestamp()+?*interval '1 second'
                 FROM candidate c WHERE e.tenant_code=? AND e.event_id=c.event_id RETURNING e.*
                """, ROW, tenant, owner, leaseSeconds, tenant).stream().findFirst().orElse(null);
    }

    public void acknowledge(Event lease, UUID acceptedEventId, UUID runId) {
        requireScope(lease.tenant());
        if (!lease.eventId().equals(acceptedEventId) || runId == null) throw new IllegalArgumentException("AI receipt does not match source event");
        owned(lease);
        jdbc.update("""
                UPDATE agent_event_outbox SET state='DELIVERED',run_id=CAST(? AS uuid),delivered_at=clock_timestamp(),
                  owner=NULL,lease_until=NULL,fence=fence+1,error_code=NULL WHERE tenant_code=? AND event_id=CAST(? AS uuid)
                """, runId.toString(), lease.tenant(), lease.eventId().toString());
    }

    public void retry(Event lease, String errorCode, int delaySeconds) {
        requireScope(lease.tenant()); requireId(errorCode, 64);
        if (delaySeconds < 0 || delaySeconds > 300) throw new IllegalArgumentException("Invalid retry delay");
        owned(lease);
        jdbc.update("""
                UPDATE agent_event_outbox SET
                  state=CASE WHEN attempts>=retry_budget THEN 'HELD' ELSE 'PENDING' END,
                  owner=NULL,lease_until=NULL,fence=fence+1,error_code=?,
                  held_at=CASE WHEN attempts>=retry_budget THEN COALESCE(held_at,clock_timestamp()) ELSE held_at END,
                  ready_at=clock_timestamp()+?*interval '1 second'
                  WHERE tenant_code=? AND event_id=CAST(? AS uuid)
                """, errorCode, delaySeconds, lease.tenant(), lease.eventId().toString());
    }

    public void hold(Event lease, String errorCode) {
        requireScope(lease.tenant()); requireId(errorCode, 64);
        owned(lease);
        jdbc.update("""
                UPDATE agent_event_outbox SET state='HELD',owner=NULL,lease_until=NULL,fence=fence+1,
                  error_code=?,held_at=COALESCE(held_at,clock_timestamp())
                WHERE tenant_code=? AND event_id=CAST(? AS uuid)
                """, errorCode, lease.tenant(), lease.eventId().toString());
    }

    public Event reconcileDelivered(String tenant, UUID eventId, UUID runId, String operatorRef, String reason) {
        requireScope(tenant);
        if (eventId == null || runId == null) throw new IllegalArgumentException("Event ID and Run ID required");
        String actor = requireText(operatorRef, 64, "操作人不能为空");
        String note = requireText(reason, 256, "请填写操作原因");
        Event current = lockForOperator(tenant, eventId);
        if (current.runId() != null) {
            throw new BizException(40901, "事件已绑定运行记录，无需核销");
        }
        if (!Set.of("HELD", "QUARANTINED").contains(current.state())) {
            throw new BizException(40901, "当前状态不允许核销：" + current.state());
        }
        Event updated = jdbc.queryForObject("""
                UPDATE agent_event_outbox
                SET state='DELIVERED',run_id=CAST(? AS uuid),delivered_at=clock_timestamp(),
                    resolved_at=clock_timestamp(),resolved_by=?,resolution_note=?,
                    owner=NULL,lease_until=NULL,fence=fence+1,error_code=NULL
                WHERE tenant_code=? AND event_id=CAST(? AS uuid)
                RETURNING *
                """, ROW, runId.toString(), actor, note, tenant, eventId.toString());
        recordAudit(tenant, eventId, "RECONCILE", current.state(), "DELIVERED", actor, note, runId);
        return updated;
    }

    public Event retryHeld(String tenant, UUID eventId, String operatorRef, String reason, int extraAttempts, boolean requeue) {
        requireScope(tenant);
        if (eventId == null) throw new IllegalArgumentException("Event ID required");
        if (extraAttempts < 1 || extraAttempts > 16) throw new BizException(40001, "重试次数增量必须在 1 到 16 之间");
        String actor = requireText(operatorRef, 64, "操作人不能为空");
        String note = requireText(reason, 256, "请填写操作原因");
        Event current = lockForOperator(tenant, eventId);
        if (!Set.of("HELD", "QUARANTINED").contains(current.state()) || current.runId() != null) {
            throw new BizException(40901, "仅未交付的 HELD/QUARANTINED 事件允许重试或重入队");
        }
        if (current.attempts() >= 64) {
            throw new BizException(40901, "事件重试次数已达上限(64)，请人工隔离或跳过");
        }
        Event updated = jdbc.queryForObject("""
                UPDATE agent_event_outbox
                SET state='PENDING',
                    retry_budget=LEAST(64, GREATEST(retry_budget, attempts) + ?),
                    ready_at=clock_timestamp(),
                    resolved_at=NULL,
                    resolved_by=?,
                    resolution_note=?,
                    owner=NULL,lease_until=NULL,fence=fence+1
                WHERE tenant_code=? AND event_id=CAST(? AS uuid)
                RETURNING *
                """, ROW, extraAttempts, actor, note, tenant, eventId.toString());
        recordAudit(tenant, eventId, requeue ? "REQUEUE" : "RETRY", current.state(), "PENDING", actor, note, null);
        return updated;
    }

    public Event quarantine(String tenant, UUID eventId, String operatorRef, String reason) {
        return transitionResolved(tenant, eventId, "QUARANTINE", Set.of("HELD"), "QUARANTINED", operatorRef, reason);
    }

    public Event skip(String tenant, UUID eventId, String operatorRef, String reason) {
        return transitionResolved(tenant, eventId, "SKIP", Set.of("HELD", "QUARANTINED"), "SKIPPED", operatorRef, reason);
    }

    public Event archive(String tenant, UUID eventId, String operatorRef, String reason) {
        return transitionResolved(tenant, eventId, "ARCHIVE", Set.of("HELD", "QUARANTINED", "SKIPPED"), "ARCHIVED", operatorRef, reason);
    }

    private Event transitionResolved(String tenant, UUID eventId, String action, Set<String> allowedFrom,
                                     String targetState, String operatorRef, String reason) {
        requireScope(tenant);
        if (eventId == null) throw new IllegalArgumentException("Event ID required");
        String actor = requireText(operatorRef, 64, "操作人不能为空");
        String note = requireText(reason, 256, "请填写操作原因");
        Event current = lockForOperator(tenant, eventId);
        if (!allowedFrom.contains(current.state()) || current.runId() != null) {
            throw new BizException(40901, "当前事件状态不允许执行 " + action + "：" + current.state());
        }
        Event updated = jdbc.queryForObject("""
                UPDATE agent_event_outbox
                SET state=?,resolved_at=clock_timestamp(),resolved_by=?,resolution_note=?,
                    owner=NULL,lease_until=NULL,fence=fence+1
                WHERE tenant_code=? AND event_id=CAST(? AS uuid)
                RETURNING *
                """, ROW, targetState, actor, note, tenant, eventId.toString());
        recordAudit(tenant, eventId, action, current.state(), targetState, actor, note, null);
        return updated;
    }

    private Event lockForOperator(String tenant, UUID eventId) {
        var rows = jdbc.query("""
                SELECT * FROM agent_event_outbox
                WHERE tenant_code=? AND event_id=CAST(? AS uuid)
                FOR UPDATE
                """, ROW, tenant, eventId.toString());
        if (rows.size() != 1) {
            throw new BizException(40401, "未找到对应的 Outbox 事件");
        }
        return rows.getFirst();
    }

    private void recordAudit(String tenant, UUID eventId, String action, String fromState, String toState,
                             String operatorRef, String reason, UUID reconciledRunId) {
        jdbc.update("""
                INSERT INTO agent_outbox_operator_audit
                  (tenant_code,event_id,action,from_state,to_state,operator_ref,reason,reconciled_run_id)
                VALUES (?,CAST(? AS uuid),?,?,?,?,?,?)
                """, tenant, eventId.toString(), action, fromState, toState, operatorRef, reason, reconciledRunId);
    }

    private void owned(Event lease) {
        // Recheck the database clock after locking, so waiting cannot revive a lease.
        var rows = jdbc.query("""
                SELECT * FROM agent_event_outbox WHERE tenant_code=? AND event_id=CAST(? AS uuid)
                  AND state='SENDING' AND owner=? AND fence=? FOR UPDATE
                """, ROW, lease.tenant(), lease.eventId().toString(), lease.owner(), lease.fence());
        if (rows.size() != 1 || !Boolean.TRUE.equals(jdbc.queryForObject("SELECT ?::timestamptz>clock_timestamp()", Boolean.class,
                Timestamp.from(rows.getFirst().leaseUntil())))) throw new DeliveryLeaseLost();
    }

    private void requireScope(String tenant) {
        if (tenant == null || !tenant.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}") || tenant.equalsIgnoreCase("PLATFORM")
                || !tenant.equals(TenantContext.get()) || !TransactionSynchronizationManager.isActualTransactionActive())
            throw new IllegalStateException("Bind the trusted tenant before opening the event transaction");
        jdbc.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='5s'");
    }

    private static Instant instant(Timestamp ts) { return ts == null ? null : ts.toInstant(); }

    private static String requireText(String value, int max, String message) {
        String trimmed = value == null ? "" : value.trim();
        if (trimmed.isEmpty()) throw new BizException(40001, message);
        return trimmed.length() <= max ? trimmed : trimmed.substring(0, max);
    }

    private static boolean validId(String value, int max) {
        return value != null && value.length() <= max && value.matches("[A-Za-z0-9][A-Za-z0-9_.:-]*");
    }

    private static void requireId(String value, int max) {
        if (!validId(value, max)) throw new IllegalArgumentException("Invalid event reference");
    }
}
