package io.supportflow.common.id;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.springframework.boot.health.contributor.Status;

import java.sql.DriverManager;
import java.sql.SQLException;
import java.time.Duration;
import java.util.List;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.stream.IntStream;

import static org.junit.jupiter.api.Assertions.*;

@EnabledIfEnvironmentVariable(named = "SUPPORTFLOW_TEST_ID_LEASE_URL", matches = "jdbc:postgresql://127[.]0[.]0[.]1:[0-9]+/ops_db.*")
class PostgresSnowflakeLeaseTest {

    @Test
    void concurrentWorkersUseDistinctIdsAndReusedWorkerStartsAfterPersistedRange() throws Exception {
        String url = System.getenv("SUPPORTFLOW_TEST_ID_LEASE_URL");
        String password = System.getenv("SUPPORTFLOW_TEST_ID_LEASE_PASSWORD");
        String adminPassword = System.getenv("SUPPORTFLOW_TEST_ID_LEASE_ADMIN_PASSWORD");
        try (var first = new PostgresSnowflakeLease(url, password);
             var second = new PostgresSnowflakeLease(url, password)) {
            var firstGenerator = new SnowflakeIdGenerator(1, first);
            var secondGenerator = new SnowflakeIdGenerator(1, second);
            long oldId = firstGenerator.nextId();
            long peerId = secondGenerator.nextId();
            int worker = workerOf(oldId);
            assertNotEquals(worker, workerOf(peerId));
            assertTrue(worker >= 64 && worker <= 1_023);
            assertEquals(Status.UP, firstGenerator.health().getStatus());

            var ids = ConcurrentHashMap.<Long>newKeySet();
            try (var executor = Executors.newFixedThreadPool(2)) {
                var tasks = List.of(firstGenerator, secondGenerator).stream()
                        .map(generator -> executor.submit(() -> IntStream.range(0, 10_000)
                                .forEach(ignored -> assertTrue(ids.add(generator.nextId()))))).toList();
                for (var task : tasks) {
                    task.get(10, TimeUnit.SECONDS);
                }
            }
            assertEquals(20_000, ids.size());

            try (var restricted = DriverManager.getConnection(url, "supportflow_id_lease", password)) {
                try (var roles = restricted.createStatement()) {
                    var denied = assertThrows(SQLException.class,
                            () -> roles.executeQuery("SELECT holder FROM public.snowflake_worker_lease"));
                    assertEquals("42501", denied.getSQLState());
                }
            }
            long previousHighWater;
            // Only this disposable database is modified. Expire one slot and reserve all other free slots.
            try (var admin = DriverManager.getConnection(url, "supportflow", adminPassword)) {
                try (var fixed = admin.createStatement()) {
                    fixed.executeUpdate("UPDATE public.snowflake_worker_lease SET lease_expires_at='infinity' WHERE holder IS NULL");
                }
                try (var expired = admin.prepareStatement("""
                        UPDATE public.snowflake_worker_lease SET lease_expires_at=clock_timestamp()-interval '1 second'
                         WHERE worker_id=? RETURNING reserved_through_ms
                        """)) {
                    expired.setInt(1, worker);
                    try (var rows = expired.executeQuery()) {
                        assertTrue(rows.next());
                        previousHighWater = rows.getLong(1);
                    }
                }
            }
            try (var replacement = new PostgresSnowflakeLease(url, password)) {
                var nextGenerator = new SnowflakeIdGenerator(1, replacement);
                assertEquals(worker, workerOf(nextGenerator.nextId()));
                assertTrue(replacement.requireWindow().firstMs() > previousHighWater);
                assertTimeoutPreemptively(Duration.ofSeconds(15), () -> {
                    while (first.isValid()) {
                        Thread.sleep(100);
                    }
                });
                assertEquals(Status.DOWN, firstGenerator.health().getStatus());
                assertThrows(IllegalStateException.class, firstGenerator::nextId);
                assertEquals(Status.UP, secondGenerator.health().getStatus());
            }
        }
    }

    private static int workerOf(long id) {
        return Math.toIntExact((id >>> 12) & 1023);
    }
}
