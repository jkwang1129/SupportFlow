package io.supportflow.common.auth;

import java.time.Clock;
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

    public InternalReplayCache() {
        this(DEFAULT_MAX_ENTRIES, Clock.systemUTC());
    }

    public InternalReplayCache(int maxEntries, Clock clock) {
        this.maxEntries = maxEntries;
        this.clock = clock;
    }

    /**
     * Records a nonce if unseen and unexpired.
     *
     * @return {@code true} if fresh; {@code false} if replayed or capacity-exhausted after eviction.
     */
    public boolean tryConsume(String caller, String target, String nonce, long expiresAtEpochSeconds) {
        long now = clock.instant().getEpochSecond();
        if (seen.size() >= maxEntries) {
            evictExpired(now);
            if (seen.size() >= maxEntries) {
                return false;
            }
        }
        String key = caller + ":" + target + ":" + nonce;
        Long existing = seen.putIfAbsent(key, expiresAtEpochSeconds);
        if (existing == null) {
            return true;
        }
        if (existing < now) {
            return seen.replace(key, existing, expiresAtEpochSeconds);
        }
        return false;
    }

    private void evictExpired(long nowEpochSeconds) {
        for (Map.Entry<String, Long> entry : seen.entrySet()) {
            if (entry.getValue() < nowEpochSeconds) {
                seen.remove(entry.getKey(), entry.getValue());
            }
        }
    }
}
