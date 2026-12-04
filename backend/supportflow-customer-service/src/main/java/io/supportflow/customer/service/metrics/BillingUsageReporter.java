package io.supportflow.customer.service.metrics;

import com.baomidou.mybatisplus.core.toolkit.Wrappers;
import io.supportflow.common.billing.UsageBatch;
import io.supportflow.common.context.TenantContext;
import io.supportflow.customer.dto.metrics.Usage;
import io.supportflow.customer.entity.AgentStatus;
import io.supportflow.customer.internal.BillingUsageClient;
import io.supportflow.customer.internal.TenantListClient;
import io.supportflow.customer.mapper.AgentStatusMapper;
import io.supportflow.customer.mapper.FileMetaMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.time.Clock;
import java.time.LocalDate;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;

/**
 * 用量上报器：把持久化用量事件与席位/存储快照按 UTC 业务日组成稳定批次并推送至 billing。
 *
 * <p>支持多天积压独立批次回放、有界重试退避与失败超过阈值的 HELD 隔离（避免单个坏批次阻塞新日期与新事件）。</p>
 */
@Component
public class BillingUsageReporter {

    private static final Logger log = LoggerFactory.getLogger(BillingUsageReporter.class);

    private static final BigDecimal BYTES_PER_GB = BigDecimal.valueOf(1024L * 1024 * 1024);
    private static final int FLUSH_BATCH_LIMIT = 20;

    private final BillingUsageCollector collector;
    private final BillingUsageClient client;
    private final AgentStatusMapper agentStatusMapper;
    private final FileMetaMapper fileMetaMapper;
    private final BillingUsageOutbox outbox;
    private final TenantListClient tenants;
    private final BillingUsageEventStore eventStore;
    private final Clock clock;
    private final int maxAttempts;
    private final int retryBaseDelaySeconds;
    private final Map<String, UsageBatch> prepared = new ConcurrentHashMap<>();

    /** 上一次上报的席位/存储快照，用来判断"没变化就不报" */
    private final Map<String, String> lastSnapshot = new ConcurrentHashMap<>();

    public BillingUsageReporter(BillingUsageCollector collector,
                                BillingUsageClient client,
                                AgentStatusMapper agentStatusMapper,
                                FileMetaMapper fileMetaMapper,
                                BillingUsageOutbox outbox,
                                TenantListClient tenants) {
        this(collector, client, agentStatusMapper, fileMetaMapper, outbox, tenants,
                null, Clock.systemUTC(), 10, 0);
    }

    @Autowired
    public BillingUsageReporter(BillingUsageCollector collector,
                                BillingUsageClient client,
                                AgentStatusMapper agentStatusMapper,
                                FileMetaMapper fileMetaMapper,
                                BillingUsageOutbox outbox,
                                TenantListClient tenants,
                                ObjectProvider<BillingUsageEventStore> eventStoreProvider,
                                @Value("${supportflow.billing.usage-max-attempts:10}") int maxAttempts,
                                @Value("${supportflow.billing.usage-retry-base-seconds:5}") int retryBaseDelaySeconds) {
        this(collector, client, agentStatusMapper, fileMetaMapper, outbox, tenants,
                eventStoreProvider == null ? null : eventStoreProvider.getIfAvailable(),
                Clock.systemUTC(), maxAttempts, retryBaseDelaySeconds);
    }

    public BillingUsageReporter(BillingUsageCollector collector,
                                BillingUsageClient client,
                                AgentStatusMapper agentStatusMapper,
                                FileMetaMapper fileMetaMapper,
                                BillingUsageOutbox outbox,
                                TenantListClient tenants,
                                BillingUsageEventStore eventStore,
                                Clock clock,
                                int maxAttempts,
                                int retryBaseDelaySeconds) {
        this.collector = collector;
        this.client = client;
        this.agentStatusMapper = agentStatusMapper;
        this.fileMetaMapper = fileMetaMapper;
        this.outbox = outbox;
        this.tenants = tenants;
        this.eventStore = eventStore;
        this.clock = clock == null ? Clock.systemUTC() : clock;
        this.maxAttempts = Math.max(1, maxAttempts);
        this.retryBaseDelaySeconds = Math.max(0, retryBaseDelaySeconds);
    }

    /** 默认 1 分钟上报一次；`supportflow.billing.usage-report-ms` 可调 */
    @Scheduled(fixedDelayString = "${supportflow.billing.usage-report-ms:60000}",
            initialDelayString = "${supportflow.billing.usage-report-initial-delay-ms:20000}")
    public synchronized void flush() {
        Set<String> tenantCodes = new HashSet<>(tenants.allTenantCodes());
        tenantCodes.addAll(collector.knownTenants());
        tenantCodes.addAll(prepared.keySet());
        for (String tenant : tenantCodes) {
            try {
                flushTenant(tenant);
            } catch (Exception e) {
                log.warn("用量批次保留待重试 tenant={} error={}", tenant, e.getClass().getSimpleName());
            }
        }
    }

    private void flushTenant(String tenant) {
        // 1. 先重试当前已到就绪时间的待发送批次（多天彼此独立）
        for (UsageBatch ready : outbox.listReadyPending(tenant, FLUSH_BATCH_LIMIT)) {
            deliverWithBackoff(ready);
        }

        LocalDate today = LocalDate.now(clock);
        Snapshot snapshot = null;

        // 2. 将持久化事件账本中的未合批事件按真实 UTC 事件日期封口进 Outbox，并尝试立即发送
        if (eventStore != null) {
            snapshot = snapshotOf(tenant);
            List<UsageBatch> sealed = eventStore.sealPendingBatches(
                    tenant, Math.toIntExact(snapshot.seats()), snapshot.storageGb(), outbox);
            for (UsageBatch batch : sealed) {
                deliverWithBackoff(batch);
            }
        }

        // 3. 兼容内存采集模式与日常席位/存储快照变化（当天无 PENDING 阻挡时生成批次）
        if (outbox.pendingForDate(tenant, today) != null) {
            return;
        }
        UsageBatch candidate = prepared.get(tenant);
        if (candidate == null) {
            if (snapshot == null) {
                snapshot = snapshotOf(tenant); // read before draining, so DB failure loses no counters
            }
            String key = snapshotKey(today, snapshot.seats(), snapshot.storageGb());
            Usage usage = collector.drain(tenant);
            boolean snapshotChanged = !key.equals(lastSnapshot.get(tenant));
            if (usage.isEmpty() && (!snapshotChanged || (eventStore != null
                    && snapshot.seats() == 0
                    && snapshot.storageGb().compareTo(BigDecimal.ZERO) == 0))) {
                return;
            }
            candidate = new UsageBatch(
                    UUID.randomUUID().toString(),
                    tenant,
                    today,
                    usage.sessions(),
                    usage.messages(),
                    usage.aiCalls(),
                    Math.toIntExact(snapshot.seats()),
                    snapshot.storageGb()
            );
            prepared.put(tenant, candidate);
        }
        if (!outbox.enqueue(candidate)) {
            return;
        }
        prepared.remove(tenant, candidate);
        deliverWithBackoff(candidate);
    }

    private void deliverWithBackoff(UsageBatch batch) {
        if (deliver(batch)) {
            return;
        }
        boolean held = outbox.recordFailure(
                batch.tenantCode(), batch.batchId(), "DELIVERY_FAILED", maxAttempts, retryBaseDelaySeconds);
        if (held) {
            log.error("用量批次多次上报失败已转为 HELD tenant={} batchId={} statDate={}",
                    batch.tenantCode(), batch.batchId(), batch.statDate());
        }
    }

    private boolean deliver(UsageBatch batch) {
        if (!client.report(batch)) {
            return false;
        }
        outbox.acknowledge(batch); // failed delete leaves the same batch durable for an idempotent retry
        prepared.remove(batch.tenantCode(), batch);
        lastSnapshot.put(batch.tenantCode(), snapshotKey(batch.statDate(), batch.seats(), batch.storageGb()));
        return true;
    }

    private static String snapshotKey(LocalDate day, long seats, BigDecimal storageGb) {
        return day + ":" + seats + ":" + storageGb.toPlainString();
    }

    private Snapshot snapshotOf(String tenantCode) {
        try {
            return TenantContext.bind(tenantCode, () -> {
                Long seats = agentStatusMapper.selectCount(Wrappers.<AgentStatus>lambdaQuery()
                        .eq(AgentStatus::getTenantCode, tenantCode)
                        .eq(AgentStatus::getDeleted, false));
                long bytes = fileMetaMapper.sumSizeByTenant(tenantCode);
                BigDecimal gb = BigDecimal.valueOf(bytes)
                        .divide(BYTES_PER_GB, 2, RoundingMode.HALF_UP);
                return new Snapshot(seats == null ? 0 : seats, gb);
            });
        } catch (Exception e) {
            log.warn("采集席位/存储快照失败 tenant={} error={}", tenantCode, e.getMessage());
            throw new IllegalStateException("Cannot read metering snapshot", e);
        }
    }

    private record Snapshot(long seats, BigDecimal storageGb) {
    }
}
