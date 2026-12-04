package io.supportflow.customer.service.metrics;

import io.supportflow.common.billing.UsageBatch;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.BizException;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.stereotype.Component;

import java.time.LocalDate;
import java.util.List;
import java.util.Objects;
import java.util.function.Supplier;

/**
 * Durable multi-day metering outbox with bounded retry, backoff, and HELD quarantine isolation.
 */
@Component
public class BillingUsageOutbox {

    private static final RowMapper<UsageBatch> BATCH_ROW = (row, index) -> new UsageBatch(
            row.getString("batch_id"),
            row.getString("tenant_code"),
            row.getDate("stat_date").toLocalDate(),
            row.getLong("sessions"),
            row.getLong("messages"),
            row.getLong("ai_calls"),
            row.getInt("seats"),
            row.getBigDecimal("storage_gb")
    );

    private static final RowMapper<OutboxRecord> RECORD_ROW = (row, index) -> new OutboxRecord(
            BATCH_ROW.mapRow(row, index),
            row.getInt("attempts"),
            row.getString("state"),
            row.getString("last_error")
    );

    public record OutboxRecord(UsageBatch batch, int attempts, String state, String lastError) {
    }

    private final JdbcTemplate jdbc;

    public BillingUsageOutbox(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    public UsageBatch pending(String tenantCode) {
        return scoped(tenantCode, () -> jdbc.query("""
                SELECT batch_id::text AS batch_id, tenant_code, stat_date, sessions, messages, ai_calls, seats, storage_gb
                  FROM billing_usage_outbox
                 WHERE tenant_code = ? AND state = 'PENDING'
                 ORDER BY stat_date ASC, create_time ASC
                 LIMIT 1
                """, BATCH_ROW, tenantCode).stream().findFirst().orElse(null));
    }

    public UsageBatch pendingForDate(String tenantCode, LocalDate statDate) {
        if (statDate == null) {
            return pending(tenantCode);
        }
        return scoped(tenantCode, () -> jdbc.query("""
                SELECT batch_id::text AS batch_id, tenant_code, stat_date, sessions, messages, ai_calls, seats, storage_gb
                  FROM billing_usage_outbox
                 WHERE tenant_code = ? AND stat_date = ? AND state = 'PENDING'
                 LIMIT 1
                """, BATCH_ROW, tenantCode, statDate).stream().findFirst().orElse(null));
    }

    public List<UsageBatch> listReadyPending(String tenantCode, int limit) {
        int bounded = Math.max(1, Math.min(100, limit));
        return scoped(tenantCode, () -> jdbc.query("""
                SELECT batch_id::text AS batch_id, tenant_code, stat_date, sessions, messages, ai_calls, seats, storage_gb
                  FROM billing_usage_outbox
                 WHERE tenant_code = ? AND state = 'PENDING' AND ready_at <= clock_timestamp()
                 ORDER BY stat_date ASC, create_time ASC
                 LIMIT ?
                """, BATCH_ROW, tenantCode, bounded));
    }

    public List<OutboxRecord> listHeld(String tenantCode, int limit) {
        int bounded = Math.max(1, Math.min(100, limit));
        return scoped(tenantCode, () -> jdbc.query("""
                SELECT batch_id::text AS batch_id, tenant_code, stat_date, sessions, messages, ai_calls, seats, storage_gb,
                       attempts, state, last_error
                  FROM billing_usage_outbox
                 WHERE tenant_code = ? AND state = 'HELD'
                 ORDER BY stat_date ASC, create_time ASC
                 LIMIT ?
                """, RECORD_ROW, tenantCode, bounded));
    }

    public boolean enqueue(UsageBatch batch) {
        return scoped(batch.tenantCode(), () -> {
            int added = jdbc.update("""
                    INSERT INTO billing_usage_outbox (batch_id, tenant_code, stat_date, sessions, messages, ai_calls, seats, storage_gb)
                    VALUES (CAST(? AS uuid), ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO NOTHING
                    """, batch.batchId(), batch.tenantCode(), batch.statDate(), batch.sessions(), batch.messages(),
                    batch.aiCalls(), batch.seats(), batch.storageGb());
            if (added == 1) {
                return true;
            }
            UsageBatch sameIdentity = jdbc.query("""
                    SELECT batch_id::text AS batch_id, tenant_code, stat_date, sessions, messages, ai_calls, seats, storage_gb
                      FROM billing_usage_outbox
                     WHERE tenant_code = ? AND batch_id = CAST(? AS uuid)
                    """, BATCH_ROW, batch.tenantCode(), batch.batchId()).stream().findFirst().orElse(null);
            if (sameIdentity != null) {
                if (!sameIdentity.equals(batch)) {
                    throw new IllegalStateException("A pending usage batch cannot change contents");
                }
                return true;
            }
            UsageBatch pendingDay = pendingForDate(batch.tenantCode(), batch.statDate());
            return batch.equals(pendingDay);
        });
    }

    public boolean recordFailure(
            String tenantCode,
            String batchId,
            String errorCode,
            int maxAttempts,
            int baseDelaySeconds
    ) {
        int boundedMax = Math.max(1, maxAttempts);
        String code = errorCode == null || errorCode.isBlank() ? "DELIVERY_FAILED" : errorCode.trim();
        if (code.length() > 64) {
            code = code.substring(0, 64);
        }
        String finalCode = code;
        return scoped(tenantCode, () -> {
            Integer currentAttempts = jdbc.queryForObject("""
                    SELECT attempts FROM billing_usage_outbox
                     WHERE tenant_code = ? AND batch_id = CAST(? AS uuid) AND state = 'PENDING'
                    """, Integer.class, tenantCode, batchId);
            int nextAttempts = (currentAttempts == null ? 0 : currentAttempts) + 1;
            int delaySeconds = baseDelaySeconds <= 0
                    ? 0
                    : Math.min(300, baseDelaySeconds * (1 << Math.min(nextAttempts - 1, 6)));
            String nextState = nextAttempts >= boundedMax ? "HELD" : "PENDING";
            jdbc.update("""
                    UPDATE billing_usage_outbox
                       SET attempts = ?,
                           state = ?,
                           ready_at = CASE WHEN ? = 'HELD' THEN ready_at ELSE clock_timestamp() + make_interval(secs => ?) END,
                           last_error = ?
                     WHERE tenant_code = ? AND batch_id = CAST(? AS uuid) AND state = 'PENDING'
                    """, nextAttempts, nextState, nextState, delaySeconds, finalCode, tenantCode, batchId);
            return "HELD".equals(nextState);
        });
    }

    public void requeueHeld(String tenantCode, String batchId) {
        scoped(tenantCode, () -> {
            try {
                int updated = jdbc.update("""
                        UPDATE billing_usage_outbox
                           SET state = 'PENDING',
                               attempts = 0,
                               ready_at = clock_timestamp(),
                               last_error = NULL
                         WHERE tenant_code = ? AND batch_id = CAST(? AS uuid) AND state = 'HELD'
                        """, tenantCode, batchId);
                if (updated == 0) {
                    throw new BizException(40401, "未找到处于 HELD 状态的用量批次");
                }
                return null;
            } catch (DuplicateKeyException conflict) {
                throw new BizException(40901, "该账期日期已存在待上报的用量批次，请先处理当前批次");
            }
        });
    }

    public void acknowledge(UsageBatch batch) {
        scoped(batch.tenantCode(), () -> jdbc.update(
                "DELETE FROM billing_usage_outbox WHERE tenant_code = ? AND batch_id = CAST(? AS uuid)",
                batch.tenantCode(), batch.batchId()));
    }

    private static <T> T scoped(String tenant, Supplier<T> action) {
        String current = TenantContext.get();
        if (current != null && !current.isBlank() && !Objects.equals(current, tenant)) {
            throw new IllegalStateException("Cannot switch metering tenant inside an existing scope");
        }
        return TenantContext.bind(tenant, action::get);
    }
}
