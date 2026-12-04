package io.supportflow.realtime.ws;

/**
 * Tenant-scoped WebSocket session identifier.
 *
 * <p>Database {@code session_no} values are only unique per {@code tenant_code};
 * all session subscriptions, presence maps, and offline timers must key on both.</p>
 */
public record SessionKey(String tenantCode, String sessionNo) {

    public SessionKey {
        if (tenantCode == null || tenantCode.isBlank()) {
            throw new IllegalArgumentException("tenantCode must not be blank");
        }
        if (sessionNo == null || sessionNo.isBlank()) {
            throw new IllegalArgumentException("sessionNo must not be blank");
        }
        tenantCode = tenantCode.trim();
        sessionNo = sessionNo.trim();
    }
}
