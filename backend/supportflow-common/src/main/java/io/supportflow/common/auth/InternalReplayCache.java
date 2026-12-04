package io.supportflow.common.auth;

import org.springframework.core.env.Environment;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.time.Clock;
import java.util.HexFormat;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Bounded in-memory nonce replay cache for internal service requests.
 */
public final class InternalReplayCache {

    private static final int DEFAULT_MAX_ENTRIES = 100_000;
    private final ConcurrentHashMap<String, Long> seen = new ConcurrentHashMap<>();
    private final int maxEntries;
    private final Clock clock;
    private final String jdbcUrl;
    private final String databasePassword;

    public static InternalReplayCache configured(Environment config) {
        String url = config.getProperty("SUPPORTFLOW_INTERNAL_REPLAY_JDBC_URL", "");
        if (url.isBlank()) return new InternalReplayCache();
        String password = config.getProperty("SUPPORTFLOW_INTERNAL_REPLAY_DB_PASSWORD", "");
        if (password.length() < 24) {
            throw new IllegalArgumentException("A dedicated replay storage credential is required");
        }
        return new InternalReplayCache(DEFAULT_MAX_ENTRIES, Clock.systemUTC(), url, password);
    }

    public static final class Unavailable extends RuntimeException {
        private Unavailable() {
            super("Internal request replay storage unavailable");
        }
    }

    public InternalReplayCache() {
        this(DEFAULT_MAX_ENTRIES, Clock.systemUTC());
    }

    public InternalReplayCache(int maxEntries, Clock clock) {
        this(maxEntries, clock, null, null);
    }

    private InternalReplayCache(int maxEntries, Clock clock, String jdbcUrl, String databasePassword) {
        this.maxEntries = maxEntries;
        this.clock = clock;
        this.jdbcUrl = jdbcUrl;
        this.databasePassword = databasePassword;
    }

    /**
     * Records a nonce if unseen and unexpired.
     *
     * @return {@code true} if fresh; {@code false} if replayed or capacity-exhausted after eviction.
     */
    public boolean tryConsume(String caller, String target, String nonce, long expiresAtEpochSeconds) {
        long now = clock.instant().getEpochSecond();
        if (expiresAtEpochSeconds <= now) return false;
        String key = caller + ":" + target + ":" + nonce;
        if (jdbcUrl != null) return consumeInPostgres(key, expiresAtEpochSeconds);
        if (seen.size() >= maxEntries) {
            evictExpired(now);
            if (seen.size() >= maxEntries) {
                return false;
            }
        }
        Long existing = seen.putIfAbsent(key, expiresAtEpochSeconds);
        if (existing == null) {
            return true;
        }
        if (existing < now) {
            return seen.replace(key, existing, expiresAtEpochSeconds);
        }
        return false;
    }

    private boolean consumeInPostgres(String key, long expiresAt) {
        String digest;
        try {
            digest = HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256")
                    .digest(key.getBytes(StandardCharsets.UTF_8)));
        } catch (GeneralSecurityException impossible) {
            throw new IllegalStateException("SHA-256 unavailable", impossible);
        }
        try (var connection = DriverManager.getConnection(jdbcUrl, "supportflow_nonce", databasePassword);
             var statement = connection.prepareStatement("SELECT public.supportflow_consume_internal_nonce(?, ?)")) {
            statement.setQueryTimeout(3);
            statement.setString(1, digest);
            statement.setLong(2, expiresAt);
            try (var rows = statement.executeQuery()) {
                if (!rows.next()) throw new Unavailable();
                return rows.getBoolean(1);
            }
        } catch (SQLException unavailable) {
            throw new Unavailable();
        }
    }

    private void evictExpired(long nowEpochSeconds) {
        for (Map.Entry<String, Long> entry : seen.entrySet()) {
            if (entry.getValue() < nowEpochSeconds) {
                seen.remove(entry.getKey(), entry.getValue());
            }
        }
    }
}
