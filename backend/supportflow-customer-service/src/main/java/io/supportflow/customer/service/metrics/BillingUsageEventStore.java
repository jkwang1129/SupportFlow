package io.supportflow.customer.service.metrics;

import io.supportflow.common.billing.UsageBatch;
import io.supportflow.common.context.TenantContext;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.stereotype.Component;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.math.BigDecimal;
import java.time.Clock;
import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import java.util.Objects;
import java.util.UUID;
import java.util.function.Supplier;

/**
 * Durable event-level metering ledger persisted in PostgreSQL (`billing_usage_event`)
 * with UTC business dates (`stat_date`) and atomic batch sealing into `billing_usage_outbox`.
 */
@Component
public class BillingUsageEventStore {

    public enum EventType {
        SESSION, MESSAGE, AI_CALL
    }

    private static final int SEAL_BATCH_LIMIT = 5000;

    private final JdbcTemplate jdbc;
    private final TransactionTemplate transaction;
    private final Clock clock;

    @Autowired
    public BillingUsageEventStore(JdbcTemplate jdbc, PlatformTransactionManager transactionManager) {
        this(jdbc, transactionManager, Clock.systemUTC());
    }

    public BillingUsageEventStore(JdbcTemplate jdbc) {
        this(jdbc, (PlatformTransactionManager) null, Clock.systemUTC());
    }

    public BillingUsageEventStore(JdbcTemplate jdbc, Clock clock) {
        this(jdbc, (PlatformTransactionManager) null, clock);
    }

    public BillingUsageEventStore(JdbcTemplate jdbc, PlatformTransactionManager transactionManager, Clock clock) {
        this.jdbc = Objects.requireNonNull(jdbc, "jdbc required");
        if (transactionManager != null) {
            this.transaction = new TransactionTemplate(transactionManager);
            this.transaction.setTimeout(10);
        } else if (jdbc.getDataSource() != null) {
            this.transaction = new TransactionTemplate(new DataSourceTransactionManager(jdbc.getDataSource()));
            this.transaction.setTimeout(10);
        } else {
            this.transaction = null;
        }
        this.clock = Objects.requireNonNull(clock, "clock required");
    }

    public boolean recordEvent(String tenantCode, EventType type, long quantity, String idempotencyKey) {
        validateTenant(tenantCode);
        if (type == null || quantity <= 0) {
            throw new IllegalArgumentException("Valid event type and positive quantity are required");
        }
        String key = idempotencyKey == null || idempotencyKey.isBlank() ? null : idempotencyKey.trim();
        if (key != null && key.length() > 128) {
            throw new IllegalArgumentException("Idempotency key exceeds 128 characters");
        }
        LocalDate statDate = LocalDate.now(clock);
        return scoped(tenantCode, () -> {
            int inserted = jdbc.update("""
                    INSERT INTO billing_usage_event
                      (event_id, tenant_code, event_type, quantity, stat_date, idempotency_key)
                    VALUES (CAST(? AS uuid), ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_code, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                    """, UUID.randomUUID().toString(), tenantCode, type.name(), quantity, statDate, key);
            return inserted == 1;
        });
    }

    public List<LocalDate> unbatchedDates(String tenantCode) {
        validateTenant(tenantCode);
        return scoped(tenantCode, () -> jdbc.queryForList("""
                SELECT DISTINCT stat_date
                  FROM billing_usage_event
                 WHERE tenant_code = ? AND batch_id IS NULL
                 ORDER BY stat_date ASC
                """, LocalDate.class, tenantCode));
    }

    public List<UsageBatch> sealPendingBatches(
            String tenantCode,
            int seats,
            BigDecimal storageGb,
            BillingUsageOutbox outbox
    ) {
        validateTenant(tenantCode);
        Objects.requireNonNull(outbox, "outbox required");
        BigDecimal normalizedStorage = storageGb == null ? BigDecimal.ZERO : storageGb;
        return scoped(tenantCode, () -> inTransaction(() -> {
            List<UsageBatch> sealed = new ArrayList<>();
            for (LocalDate date : unbatchedDates(tenantCode)) {
                if (outbox.pendingForDate(tenantCode, date) != null) {
                    continue;
                }
                List<ClaimedRow> rows = jdbc.query("""
                        SELECT event_id::text, event_type, quantity
                          FROM billing_usage_event
                         WHERE tenant_code = ? AND stat_date = ? AND batch_id IS NULL
                         ORDER BY create_time ASC, event_id ASC
                         FOR UPDATE SKIP LOCKED
                         LIMIT ?
                        """, (rs, idx) -> new ClaimedRow(
                        rs.getString(1),
                        EventType.valueOf(rs.getString(2)),
                        rs.getLong(3)
                ), tenantCode, date, SEAL_BATCH_LIMIT);
                if (rows.isEmpty()) {
                    continue;
                }
                long sessions = 0L;
                long messages = 0L;
                long aiCalls = 0L;
                for (ClaimedRow row : rows) {
                    switch (row.type()) {
                        case SESSION -> sessions += row.quantity();
                        case MESSAGE -> messages += row.quantity();
                        case AI_CALL -> aiCalls += row.quantity();
                    }
                }
                String batchId = UUID.randomUUID().toString();
                UsageBatch batch = new UsageBatch(
                        batchId, tenantCode, date, sessions, messages, aiCalls, seats, normalizedStorage);
                if (!outbox.enqueue(batch)) {
                    continue;
                }
                List<Object[]> params = new ArrayList<>(rows.size());
                for (ClaimedRow row : rows) {
                    params.add(new Object[]{batchId, tenantCode, row.eventId()});
                }
                jdbc.batchUpdate("""
                        UPDATE billing_usage_event
                           SET batch_id = CAST(? AS uuid)
                         WHERE tenant_code = ? AND event_id = CAST(? AS uuid) AND batch_id IS NULL
                        """, params);
                sealed.add(batch);
            }
            return sealed;
        }));
    }

    private <T> T inTransaction(Supplier<T> action) {
        if (TransactionSynchronizationManager.isActualTransactionActive() || transaction == null) {
            return action.get();
        }
        return transaction.execute(status -> action.get());
    }

    private static void validateTenant(String tenant) {
        if (tenant == null || !tenant.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}")
                || "PLATFORM".equalsIgnoreCase(tenant)) {
            throw new IllegalArgumentException("Valid business tenant code required");
        }
    }

    private static <T> T scoped(String tenant, Supplier<T> action) {
        String current = TenantContext.get();
        if (current != null && !current.isBlank() && !Objects.equals(current, tenant)) {
            throw new IllegalStateException("Cannot switch metering tenant inside an existing scope");
        }
        return TenantContext.bind(tenant, action::get);
    }

    private record ClaimedRow(String eventId, EventType type, long quantity) {
    }
}
