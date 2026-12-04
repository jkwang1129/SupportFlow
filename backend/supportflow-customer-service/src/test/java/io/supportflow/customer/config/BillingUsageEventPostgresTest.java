package io.supportflow.customer.config;

import com.zaxxer.hikari.HikariConfig;
import com.zaxxer.hikari.HikariDataSource;
import io.supportflow.common.billing.UsageBatch;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.BizException;
import io.supportflow.customer.internal.BillingUsageClient;
import io.supportflow.customer.internal.TenantListClient;
import io.supportflow.customer.mapper.AgentStatusMapper;
import io.supportflow.customer.mapper.FileMetaMapper;
import io.supportflow.customer.service.metrics.BillingUsageCollector;
import io.supportflow.customer.service.metrics.BillingUsageEventStore;
import io.supportflow.customer.service.metrics.BillingUsageOutbox;
import io.supportflow.customer.service.metrics.BillingUsageReporter;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.dao.DataAccessException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.math.BigDecimal;
import java.time.Clock;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.*;

@EnabledIfEnvironmentVariable(named = "SUPPORTFLOW_USAGE_TEST_CUSTOMER_URL", matches = ".+")
class BillingUsageEventPostgresTest {

    private HikariDataSource pool;
    private JdbcTemplate jdbc;
    private TransactionTemplate tx;
    private BillingUsageOutbox outbox;
    private String tenant;

    @BeforeEach
    void setup() {
        var config = new HikariConfig();
        config.setJdbcUrl(System.getenv("SUPPORTFLOW_USAGE_TEST_CUSTOMER_URL"));
        config.setUsername("usage_test_customer");
        config.setPassword(System.getenv("SUPPORTFLOW_USAGE_TEST_CUSTOMER_PASSWORD"));
        config.setMaximumPoolSize(5);
        pool = new HikariDataSource(config);
        var source = new TenantRlsConfig.TenantRlsDataSource(pool);
        jdbc = new JdbcTemplate(source);
        tx = new TransactionTemplate(new DataSourceTransactionManager(source));
        tx.setTimeout(10);
        outbox = new BillingUsageOutbox(jdbc);
        tenant = "UE" + UUID.randomUUID().toString().substring(0, 8);
    }

    @AfterEach
    void close() {
        if (pool != null) {
            pool.close();
        }
    }

    @Test
    void persistsAcrossCrashAndRollsBackWithTransactionAndDeduplicatesIdempotencyKey() {
        Clock dayClock = Clock.fixed(Instant.parse("2026-11-18T12:00:00Z"), ZoneOffset.UTC);
        var store = new BillingUsageEventStore(jdbc, tx.getTransactionManager(), dayClock);
        var collector = new BillingUsageCollector(provider(store));
        assertTrue(collector.persistsInTransaction());

        // Committed transaction persists events + idempotency key prevents duplicate billing
        TenantContext.run(tenant, () -> tx.execute(status -> {
            collector.countSession(tenant, "session:101");
            collector.countSession(tenant, "session:101");
            collector.countMessage(tenant, "msg:201");
            collector.countAiCall(tenant, null);
            return null;
        }));

        // Rolled back transaction must drop usage events atomically
        TenantContext.run(tenant, () -> tx.execute(status -> {
            collector.countSession(tenant, "session:rolled-back");
            collector.countMessage(tenant, "msg:rolled-back");
            status.setRollbackOnly();
            return null;
        }));

        // Recreate store + collector + reporter (simulates process restart before flush)
        var restartedStore = new BillingUsageEventStore(jdbc, tx.getTransactionManager(), dayClock);
        var client = mock(BillingUsageClient.class);
        List<UsageBatch> delivered = new ArrayList<>();
        when(client.report(any())).thenAnswer(inv -> {
            delivered.add(inv.getArgument(0));
            return true;
        });

        reporter(new BillingUsageCollector(provider(restartedStore)), client, outbox, restartedStore, dayClock, 5, 0).flush();
        assertEquals(1, delivered.size());
        UsageBatch batch = delivered.getFirst();
        assertEquals(LocalDate.of(2026, 11, 18), batch.statDate());
        assertEquals(1, batch.sessions());
        assertEquals(1, batch.messages());
        assertEquals(1, batch.aiCalls());
        assertNull(outbox.pending(tenant));
        TenantContext.run(tenant, () -> assertEquals(0, jdbc.queryForObject(
                "SELECT count(*) FROM billing_usage_event WHERE batch_id IS NULL", Integer.class)));
    }

    @Test
    void sealsCrossMidnightUtcDatesIndependentlyAndFailedDay1DoesNotBlockDay2() {
        Clock day1 = Clock.fixed(Instant.parse("2026-11-18T23:59:50Z"), ZoneOffset.UTC);
        Clock day2 = Clock.fixed(Instant.parse("2026-11-19T00:00:05Z"), ZoneOffset.UTC);

        var storeDay1 = new BillingUsageEventStore(jdbc, tx.getTransactionManager(), day1);
        storeDay1.recordEvent(tenant, BillingUsageEventStore.EventType.SESSION, 2, "d1-s");

        var storeDay2 = new BillingUsageEventStore(jdbc, tx.getTransactionManager(), day2);
        storeDay2.recordEvent(tenant, BillingUsageEventStore.EventType.MESSAGE, 3, "d2-m");

        var client = mock(BillingUsageClient.class);
        when(client.report(any())).thenAnswer(inv -> {
            UsageBatch b = inv.getArgument(0);
            return LocalDate.of(2026, 11, 19).equals(b.statDate());
        });

        reporter(new BillingUsageCollector(provider(storeDay2)), client, outbox, storeDay2, day2, 5, 0).flush();

        // Day 2 succeeded and acknowledged while Day 1 stays pending without blocking Day 2
        UsageBatch remaining = outbox.pending(tenant);
        assertNotNull(remaining);
        assertEquals(LocalDate.of(2026, 11, 18), remaining.statDate());
        assertEquals(2, remaining.sessions());
        assertNull(outbox.pendingForDate(tenant, LocalDate.of(2026, 11, 19)));
    }

    @Test
    void exhaustedRetriesMoveBatchToHeldUnblockingSameDayEventsAndRequeueRecoversIt() {
        Clock day = Clock.fixed(Instant.parse("2026-11-18T10:00:00Z"), ZoneOffset.UTC);
        var store = new BillingUsageEventStore(jdbc, tx.getTransactionManager(), day);
        store.recordEvent(tenant, BillingUsageEventStore.EventType.SESSION, 1, "first-day-batch");

        var client = mock(BillingUsageClient.class);
        when(client.report(any())).thenReturn(false);

        var rep = reporter(new BillingUsageCollector(provider(store)), client, outbox, store, day, 2, 0);
        // Attempt 1 fails -> stays PENDING; Attempt 2 fails -> transitions to HELD
        rep.flush();
        rep.flush();

        var held = outbox.listHeld(tenant, 10);
        assertEquals(1, held.size());
        assertEquals("HELD", held.getFirst().state());
        assertEquals(2, held.getFirst().attempts());
        assertNull(outbox.pendingForDate(tenant, LocalDate.of(2026, 11, 18)));

        // New event on the same date is NOT blocked by HELD batch and succeeds once transport recovers
        store.recordEvent(tenant, BillingUsageEventStore.EventType.MESSAGE, 4, "same-day-new");
        when(client.report(any())).thenReturn(true);
        rep.flush();

        assertNull(outbox.pendingForDate(tenant, LocalDate.of(2026, 11, 18)));

        // Requeue HELD batch and deliver it cleanly
        outbox.requeueHeld(tenant, held.getFirst().batch().batchId());
        rep.flush();
        assertTrue(outbox.listHeld(tenant, 10).isEmpty());
        assertNull(outbox.pending(tenant));
    }

    @Test
    void enforcesRlsIsolationAndAppendOnlyDeleteProhibitionOnUsageEvents() {
        String other = "OT_" + tenant.substring(2);
        Clock day = Clock.fixed(Instant.parse("2026-11-18T12:00:00Z"), ZoneOffset.UTC);
        var store = new BillingUsageEventStore(jdbc, tx.getTransactionManager(), day);
        store.recordEvent(tenant, BillingUsageEventStore.EventType.AI_CALL, 1, "iso-1");
        store.recordEvent(other, BillingUsageEventStore.EventType.AI_CALL, 1, "iso-2");

        // Unbound context reads 0 rows and refuses insert
        assertEquals(0, jdbc.queryForObject("SELECT count(*) FROM billing_usage_event", Integer.class));
        assertThrows(DataAccessException.class, () -> jdbc.update("""
                INSERT INTO billing_usage_event(event_id,tenant_code,event_type,quantity,stat_date)
                VALUES (CAST(? AS uuid),?,'AI_CALL',1,CURRENT_DATE)
                """, UUID.randomUUID().toString(), tenant));

        // Tenant context only sees own row and cannot write cross-tenant or DELETE
        TenantContext.run(tenant, () -> {
            assertEquals(List.of(tenant), jdbc.queryForList(
                    "SELECT tenant_code FROM billing_usage_event", String.class));
            assertThrows(DataAccessException.class, () -> jdbc.update("""
                    INSERT INTO billing_usage_event(event_id,tenant_code,event_type,quantity,stat_date)
                    VALUES (CAST(? AS uuid),?,'AI_CALL',1,CURRENT_DATE)
                    """, UUID.randomUUID().toString(), other));
            assertThrows(DataAccessException.class, () -> jdbc.update(
                    "DELETE FROM billing_usage_event WHERE tenant_code = ?", tenant));
        });
    }

    private BillingUsageReporter reporter(
            BillingUsageCollector collector,
            BillingUsageClient client,
            BillingUsageOutbox store,
            BillingUsageEventStore eventStore,
            Clock clock,
            int maxAttempts,
            int baseDelaySeconds
    ) {
        var seats = mock(AgentStatusMapper.class);
        var files = mock(FileMetaMapper.class);
        var tenants = mock(TenantListClient.class);
        when(seats.selectCount(any())).thenReturn(0L);
        when(files.sumSizeByTenant(tenant)).thenReturn(0L);
        when(tenants.allTenantCodes()).thenReturn(List.of(tenant));
        return new BillingUsageReporter(
                collector, client, seats, files, store, tenants, eventStore, clock, maxAttempts, baseDelaySeconds);
    }

    @SuppressWarnings("unchecked")
    private static <T> ObjectProvider<T> provider(T value) {
        ObjectProvider<T> p = mock(ObjectProvider.class);
        when(p.getIfAvailable()).thenReturn(value);
        return p;
    }
}
