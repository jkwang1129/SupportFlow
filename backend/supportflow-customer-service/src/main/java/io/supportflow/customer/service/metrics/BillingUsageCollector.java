package io.supportflow.customer.service.metrics;

import io.supportflow.customer.dto.metrics.Usage;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Component;

import java.util.HashMap;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;

/**
 * 业务用量采集器。
 *
 * <p>当持久化账本 {@link BillingUsageEventStore} 可用时，用量事件与当前业务事务一起直接写入
 * PostgreSQL {@code billing_usage_event}（事务回滚则同步回滚，进程崩溃不丢失）；
 * 在无数据库组件的纯单元测试模式下自动退回进程内内存计数器。</p>
 */
@Component
public class BillingUsageCollector {

    private final ConcurrentHashMap<String, TenantCounters> counters = new ConcurrentHashMap<>();
    private final Set<String> activeTenants = ConcurrentHashMap.newKeySet();
    private final ObjectProvider<BillingUsageEventStore> eventStoreProvider;

    public BillingUsageCollector() {
        this.eventStoreProvider = null;
    }

    @Autowired
    public BillingUsageCollector(ObjectProvider<BillingUsageEventStore> eventStoreProvider) {
        this.eventStoreProvider = eventStoreProvider;
    }

    public boolean persistsInTransaction() {
        return eventStoreProvider != null && eventStoreProvider.getIfAvailable() != null;
    }

    /** 客户进线开了一次会话 */
    public void countSession(String tenantCode) {
        countSession(tenantCode, null);
    }

    public void countSession(String tenantCode, String idempotencyKey) {
        record(tenantCode, BillingUsageEventStore.EventType.SESSION, idempotencyKey);
    }

    /** 落库了一条消息（客户 / 坐席 / 机器人） */
    public void countMessage(String tenantCode) {
        countMessage(tenantCode, null);
    }

    public void countMessage(String tenantCode, String idempotencyKey) {
        record(tenantCode, BillingUsageEventStore.EventType.MESSAGE, idempotencyKey);
    }

    /** 调了一次 AI 能力（客服大脑 / 质检 / 检索 / 视觉） */
    public void countAiCall(String tenantCode) {
        countAiCall(tenantCode, null);
    }

    public void countAiCall(String tenantCode, String idempotencyKey) {
        record(tenantCode, BillingUsageEventStore.EventType.AI_CALL, idempotencyKey);
    }

    private void record(String tenantCode, BillingUsageEventStore.EventType type, String idempotencyKey) {
        if (!isMeterableTenant(tenantCode)) {
            return;
        }
        activeTenants.add(tenantCode);
        BillingUsageEventStore store = eventStoreProvider == null ? null : eventStoreProvider.getIfAvailable();
        if (store != null) {
            store.recordEvent(tenantCode, type, 1L, idempotencyKey);
            return;
        }
        TenantCounters target = countersOf(tenantCode);
        switch (type) {
            case SESSION -> target.sessions.incrementAndGet();
            case MESSAGE -> target.messages.incrementAndGet();
            case AI_CALL -> target.aiCalls.incrementAndGet();
        }
    }

    public Map<String, Usage> drain() {
        Map<String, Usage> snapshot = new HashMap<>();
        for (Map.Entry<String, TenantCounters> entry : counters.entrySet()) {
            Usage usage = entry.getValue().drain();
            if (!usage.isEmpty()) {
                snapshot.put(entry.getKey(), usage);
            }
        }
        return snapshot;
    }

    /** 已经产生过用量的租户（上报时还要给它们刷新席位与存储快照） */
    public Set<String> knownTenants() {
        return Set.copyOf(activeTenants);
    }

    public Usage drain(String tenantCode) {
        TenantCounters value = counters.get(tenantCode);
        return value == null ? new Usage(0, 0, 0) : value.drain();
    }

    private static boolean isMeterableTenant(String tenantCode) {
        return tenantCode != null && !tenantCode.isBlank()
                && !"PLATFORM".equalsIgnoreCase(tenantCode)
                && tenantCode.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}");
    }

    private TenantCounters countersOf(String tenantCode) {
        if (tenantCode == null || tenantCode.isBlank()) {
            return NOOP;
        }
        return counters.computeIfAbsent(tenantCode, key -> new TenantCounters());
    }

    private static final TenantCounters NOOP = new TenantCounters();

    private static final class TenantCounters {

        private final AtomicLong sessions = new AtomicLong();
        private final AtomicLong messages = new AtomicLong();
        private final AtomicLong aiCalls = new AtomicLong();

        private Usage drain() {
            return new Usage(sessions.getAndSet(0), messages.getAndSet(0), aiCalls.getAndSet(0));
        }
    }
}
