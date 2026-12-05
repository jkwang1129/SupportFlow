package io.supportflow.common.scheduling;

import javax.sql.DataSource;
import java.sql.SQLException;

/** Serializes one invocation of a scheduled task across replicas using the service's database. */
public final class PostgresTaskGate {

    private static final int NAMESPACE = 0x5355464c;

    private final DataSource dataSource;

    public PostgresTaskGate(DataSource dataSource) {
        this.dataSource = dataSource;
    }

    public boolean tryRun(int taskId, Runnable work) {
        // This connection holds the lock only. Task work keeps its existing transaction boundaries.
        try (var lock = dataSource.getConnection()) {
            lock.setAutoCommit(false);
            try {
                try (var statement = lock.prepareStatement("SELECT pg_try_advisory_xact_lock(?, ?)")) {
                    statement.setInt(1, NAMESPACE);
                    statement.setInt(2, taskId);
                    statement.setQueryTimeout(3);
                    try (var rows = statement.executeQuery()) {
                        if (!rows.next() || !rows.getBoolean(1)) {
                            return false;
                        }
                    }
                }
                work.run();
                return true;
            } finally {
                lock.rollback();
            }
        } catch (SQLException failure) {
            throw new IllegalStateException("PostgreSQL coordination failed for scheduled task " + taskId, failure);
        }
    }
}
