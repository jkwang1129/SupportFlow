package io.supportflow.customer.service.bot;

import io.micrometer.core.instrument.MeterRegistry;
import io.supportflow.common.context.TraceSpans;
import io.supportflow.customer.internal.TenantListClient;
import jakarta.annotation.PostConstruct;
import jakarta.annotation.PreDestroy;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnExpression;
import org.springframework.stereotype.Component;
import org.springframework.transaction.PlatformTransactionManager;

import java.net.URI;
import java.time.Duration;
import java.util.Arrays;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

/** Delivers persisted source events across configured or durable-enabled business tenants. */
@Component
@ConditionalOnExpression("${supportflow.bot.runtime-dispatch-enabled:false} or ${supportflow.bot.durable-reply-enabled:false}")
public final class AgentDispatchSchedule {
    private static final Logger log = LoggerFactory.getLogger(AgentDispatchSchedule.class);
    private static final int MAX_EVENTS_PER_TENANT_TICK = 8;

    private final String tenant;
    private final Set<String> configuredTenants;
    private final ObjectProvider<TenantListClient> tenantListProvider;
    private final ObjectProvider<AgentDurableRoutingPolicy> durableRoutingProvider;
    private final AgentRuntimeClient client;
    private final AgentEventDispatcher dispatcher;
    private final ScheduledExecutorService scheduler;

    public AgentDispatchSchedule(
            AgentEventOutbox outbox, PlatformTransactionManager manager,
            String tenant, boolean rlsEnabled, String aiBase, String secret) {
        this(outbox, manager, tenant, rlsEnabled, aiBase, secret, null);
    }

    public AgentDispatchSchedule(
            AgentEventOutbox outbox, PlatformTransactionManager manager,
            String tenant, boolean rlsEnabled, String aiBase, String secret, MeterRegistry meterRegistry) {
        this(outbox, manager, tenant, "", null, null, rlsEnabled, aiBase, secret, meterRegistry, TraceSpans.disabled());
    }

    @Autowired
    public AgentDispatchSchedule(
            AgentEventOutbox outbox, PlatformTransactionManager manager,
            @Value("${supportflow.bot.runtime-dispatch-tenant:}") String tenant,
            @Value("${supportflow.bot.runtime-dispatch-tenants:}") String runtimeTenants,
            ObjectProvider<TenantListClient> tenantListProvider,
            ObjectProvider<AgentDurableRoutingPolicy> durableRoutingProvider,
            @Value("${supportflow.tenant.rls-enabled:false}") boolean rlsEnabled,
            @Value("${supportflow.ai.bot-base-url:http://127.0.0.1:9100}") String aiBase,
            @Value("${SUPPORTFLOW_AI_CUSTOMER_SECRET:}") String secret,
            @Autowired(required = false) MeterRegistry meterRegistry,
            TraceSpans spans) {
        if (!rlsEnabled) {
            throw new IllegalArgumentException("Runtime dispatch requires RLS");
        }
        String primary = tenant == null ? "" : tenant.trim();
        if (!primary.isEmpty() && !isValidTenant(primary)) {
            throw new IllegalArgumentException("Runtime dispatch requires a valid business tenant");
        }
        Set<String> explicit = new LinkedHashSet<>();
        if (!primary.isEmpty()) {
            explicit.add(primary);
        }
        if (runtimeTenants != null && !runtimeTenants.isBlank()) {
            Arrays.stream(runtimeTenants.split(","))
                    .map(String::trim)
                    .filter(AgentDispatchSchedule::isValidTenant)
                    .forEach(explicit::add);
        }
        boolean durableEnabled = durableRoutingProvider != null
                && durableRoutingProvider.getIfAvailable() != null
                && durableRoutingProvider.getIfAvailable().enabled();
        if (explicit.isEmpty() && !durableEnabled) {
            throw new IllegalArgumentException("Runtime dispatch requires an explicit business tenant or durable reply mode");
        }
        this.tenant = primary;
        this.configuredTenants = Set.copyOf(explicit);
        this.tenantListProvider = tenantListProvider;
        this.durableRoutingProvider = durableRoutingProvider;
        URI endpoint = URI.create(aiBase.replaceAll("/+$", "") + "/api/ai/v1/runtime/runs");
        client = new AgentRuntimeClient(endpoint, secret, Duration.ofSeconds(3), spans);
        dispatcher = new AgentEventDispatcher(outbox, manager, client, null, meterRegistry);
        scheduler = Executors.newSingleThreadScheduledExecutor(task -> new Thread(task, "agent-event-dispatch"));
    }

    @PostConstruct
    public void start() {
        scheduler.scheduleWithFixedDelay(this::deliver, 1, 1, TimeUnit.SECONDS);
    }

    private void deliver() {
        for (String target : targetTenants()) {
            for (int i = 0; i < MAX_EVENTS_PER_TENANT_TICK; i++) {
                try {
                    AgentEventDispatcher.Result result = dispatcher.dispatchOne(target);
                    if (result == AgentEventDispatcher.Result.IDLE || result == AgentEventDispatcher.Result.BUSY
                            || result == AgentEventDispatcher.Result.INTERRUPTED) {
                        break;
                    }
                } catch (RuntimeException failure) {
                    log.warn("Agent event dispatch interrupted by failure tenant={} type={}",
                            target, failure.getClass().getSimpleName());
                    break;
                }
            }
        }
    }

    private List<String> targetTenants() {
        Set<String> targets = new LinkedHashSet<>(configuredTenants);
        AgentDurableRoutingPolicy policy = durableRoutingProvider == null ? null : durableRoutingProvider.getIfAvailable();
        TenantListClient listClient = tenantListProvider == null ? null : tenantListProvider.getIfAvailable();
        if (policy != null && policy.enabled() && listClient != null) {
            for (String code : listClient.allTenantCodes()) {
                if (policy.isDurableReplyTenant(code)) {
                    targets.add(code);
                }
            }
        }
        return List.copyOf(targets);
    }

    private static boolean isValidTenant(String value) {
        return value != null && value.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}")
                && !"PLATFORM".equalsIgnoreCase(value);
    }

    String tenant() { return tenant; }

    @PreDestroy
    public void stop() {
        scheduler.shutdownNow();
        client.close();
    }
}
