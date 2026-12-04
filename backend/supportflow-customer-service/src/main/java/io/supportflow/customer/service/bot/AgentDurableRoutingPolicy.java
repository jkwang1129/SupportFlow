package io.supportflow.customer.service.bot;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import java.util.Arrays;
import java.util.Set;
import java.util.stream.Collectors;

/**
 * Controls whether default visitor text replies route through the persisted Agent Outbox/Runtime
 * instead of the in-process BotBrainService executor (strictly mutually exclusive per tenant).
 */
@Component
public class AgentDurableRoutingPolicy {

    private final boolean durableReplyEnabled;
    private final boolean allBusinessTenants;
    private final Set<String> configuredTenants;

    public AgentDurableRoutingPolicy(
            @Value("${supportflow.bot.durable-reply-enabled:false}") boolean durableReplyEnabled,
            @Value("${supportflow.bot.durable-reply-tenants:}") String durableReplyTenants
    ) {
        this.durableReplyEnabled = durableReplyEnabled;
        String raw = durableReplyTenants == null ? "" : durableReplyTenants.trim();
        this.allBusinessTenants = durableReplyEnabled && (raw.isEmpty() || "*".equals(raw));
        this.configuredTenants = allBusinessTenants || raw.isEmpty()
                ? Set.of()
                : Arrays.stream(raw.split(","))
                        .map(String::trim)
                        .filter(code -> !code.isEmpty() && !"PLATFORM".equalsIgnoreCase(code))
                        .collect(Collectors.toUnmodifiableSet());
    }

    public boolean enabled() {
        return durableReplyEnabled;
    }

    public boolean isDurableReplyTenant(String tenantCode) {
        if (!durableReplyEnabled || tenantCode == null || "PLATFORM".equalsIgnoreCase(tenantCode)
                || !tenantCode.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}")) {
            return false;
        }
        return allBusinessTenants || configuredTenants.contains(tenantCode);
    }
}
