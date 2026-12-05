package io.supportflow.common.id;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.core.env.Environment;

import java.sql.DriverManager;
import java.sql.SQLException;
import java.sql.Types;
import java.time.Duration;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

final class PostgresSnowflakeLease implements AutoCloseable {

    private static final Logger log = LoggerFactory.getLogger(PostgresSnowflakeLease.class);
    // PostgreSQL grants 45 seconds. Start the local deadline before the request and keep a safety margin.
    private static final long LOCAL_VALIDITY_NANOS = Duration.ofSeconds(40).toNanos();
    private static final String LEASE_SQL = "SELECT worker_id, first_ms, last_ms FROM public.supportflow_snowflake_lease(?, ?)";

    private final UUID holder = UUID.randomUUID();
    private final String url;
    private final String password;
    private final ScheduledExecutorService heartbeat;
    private volatile Window window;
    private volatile boolean closed;

    static PostgresSnowflakeLease configured(Environment environment) {
        String url = environment.getProperty("SUPPORTFLOW_ID_LEASE_JDBC_URL", "");
        if (url.isBlank()) {
            return null;
        }
        String password = environment.getProperty("SUPPORTFLOW_ID_LEASE_DB_PASSWORD", "");
        if (password.length() < 24) {
            throw new IllegalStateException("A dedicated Snowflake worker lease credential is required");
        }
        return new PostgresSnowflakeLease(url, password);
    }

    PostgresSnowflakeLease(String url, String password) {
        this.url = url;
        this.password = password;
        try {
            window = request(null);
        } catch (SQLException failure) {
            throw new IllegalStateException("Could not acquire a PostgreSQL Snowflake worker lease");
        }
        if (!isValid()) {
            throw new IllegalStateException("No valid PostgreSQL Snowflake worker lease is available");
        }
        heartbeat = Executors.newSingleThreadScheduledExecutor(work -> {
            Thread thread = new Thread(work, "snowflake-lease-heartbeat");
            thread.setDaemon(true);
            return thread;
        });
        heartbeat.scheduleWithFixedDelay(this::renew, 10, 10, TimeUnit.SECONDS);
    }

    Window requireWindow() {
        Window current = window;
        if (closed || current == null || current.expired()) {
            throw new IllegalStateException("Snowflake worker lease is no longer valid");
        }
        return current;
    }

    boolean isValid() {
        Window current = window;
        return !closed && current != null && !current.expired() && System.currentTimeMillis() <= current.lastMs();
    }

    private void renew() {
        Window previous = window;
        if (closed || previous == null || previous.expired()) {
            return;
        }
        try {
            Window refreshed = request(previous.workerId());
            if (refreshed == null || previous.expired() || refreshed.expired()) {
                window = null;
                log.warn("Snowflake worker {} lost its lease", previous.workerId());
                return;
            }
            window = new Window(refreshed.workerId(), previous.firstMs(), refreshed.lastMs(), refreshed.validUntilNanos());
        } catch (SQLException failure) {
            log.warn("Snowflake worker {} could not renew its lease", previous.workerId());
        }
    }

    private Window request(Short workerId) throws SQLException {
        long startsAt = System.nanoTime();
        try (var connection = DriverManager.getConnection(url, "supportflow_id_lease", password);
             var statement = connection.prepareStatement(LEASE_SQL)) {
            statement.setQueryTimeout(3);
            statement.setObject(1, holder);
            if (workerId == null) {
                statement.setNull(2, Types.SMALLINT);
            } else {
                statement.setShort(2, workerId);
            }
            try (var rows = statement.executeQuery()) {
                if (!rows.next()) {
                    return null;
                }
                return new Window(rows.getShort("worker_id"), rows.getLong("first_ms"), rows.getLong("last_ms"),
                                  startsAt + LOCAL_VALIDITY_NANOS);
            }
        }
    }

    @Override
    public void close() {
        closed = true;
        heartbeat.shutdownNow();
    }

    record Window(short workerId, long firstMs, long lastMs, long validUntilNanos) {
        boolean expired() {
            return System.nanoTime() - validUntilNanos >= 0;
        }
    }
}
