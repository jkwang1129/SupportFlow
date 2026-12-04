package io.supportflow.customer.service.bot;

import io.micrometer.core.instrument.MeterRegistry;
import io.supportflow.common.context.TenantContext;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.util.UUID;
import java.util.concurrent.ThreadLocalRandom;
import java.util.function.IntUnaryOperator;
import java.util.function.Supplier;

/** One-slot delivery of persisted events, with both transactions outside the HTTP call. */
public final class AgentEventDispatcher {
    public enum Result { IDLE, BUSY, DELIVERED, RETRY, HELD, STALE, INTERRUPTED }
    private final AgentEventOutbox outbox;
    private final AgentRuntimeClient client;
    private final TransactionTemplate transaction;
    private final IntUnaryOperator retryDelaySeconds;
    private final MeterRegistry metrics;
    private final String owner = "dispatcher-" + UUID.randomUUID();
    private final java.util.concurrent.locks.ReentrantLock slot = new java.util.concurrent.locks.ReentrantLock();

    public AgentEventDispatcher(AgentEventOutbox outbox, PlatformTransactionManager manager, AgentRuntimeClient client) {
        this(outbox, manager, client, AgentEventDispatcher::jitteredBackoffSeconds, null);
    }

    public AgentEventDispatcher(AgentEventOutbox outbox, PlatformTransactionManager manager, AgentRuntimeClient client,
                                IntUnaryOperator retryDelaySeconds, MeterRegistry metrics) {
        this.outbox = outbox;
        this.client = client;
        this.transaction = new TransactionTemplate(manager);
        this.retryDelaySeconds = retryDelaySeconds == null ? AgentEventDispatcher::jitteredBackoffSeconds : retryDelaySeconds;
        this.metrics = metrics;
        transaction.setTimeout(10);
    }

    static int jitteredBackoffSeconds(int attempt) {
        int base = Math.min(60, 1 << Math.min(6, Math.max(0, attempt - 1)));
        int minDelay = Math.max(1, (base + 1) / 2);
        int span = Math.max(1, base - minDelay + 1);
        return Math.min(60, minDelay + ThreadLocalRandom.current().nextInt(span));
    }

    public Result dispatchOne(String tenant) {
        if (TransactionSynchronizationManager.isActualTransactionActive())
            throw new IllegalStateException("Dispatch must run outside the business transaction");
        if (tenant == null || !tenant.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}") || tenant.equalsIgnoreCase("PLATFORM")
                || TenantContext.get() != null && !tenant.equals(TenantContext.get()))
            throw new IllegalArgumentException("Expected a trusted dispatcher tenant");
        if (Thread.currentThread().isInterrupted()) return recordMetric(Result.INTERRUPTED);
        if (!slot.tryLock()) return recordMetric(Result.BUSY);
        try { return recordMetric(deliver(tenant)); }
        finally { slot.unlock(); }
    }

    private Result deliver(String tenant) {
        var lease = tx(tenant, () -> outbox.claim(tenant, owner, 30));
        if (lease == null) return Result.IDLE;
        if (Thread.currentThread().isInterrupted()) return Result.INTERRUPTED;
        try {
            var receipt = client.enqueue(lease);
            if (Thread.currentThread().isInterrupted()) return Result.INTERRUPTED;
            tx(tenant, () -> { outbox.acknowledge(lease, receipt.eventId(), receipt.runId()); return null; });
            return Result.DELIVERED;
        } catch (AgentRuntimeClient.DeliveryFailure failure) {
            if (Thread.currentThread().isInterrupted()) return Result.INTERRUPTED; // leave durable lease for takeover
            try {
                boolean[] heldAfterRetry = { false };
                tx(tenant, () -> {
                    if (failure.retryable()) {
                        int delay = Math.max(0, Math.min(300, retryDelaySeconds.applyAsInt(lease.attempts())));
                        outbox.retry(lease, failure.code(), delay);
                        var updated = outbox.getByEventId(tenant, lease.eventId());
                        heldAfterRetry[0] = updated != null && "HELD".equals(updated.state());
                    } else {
                        outbox.hold(lease, failure.code());
                        heldAfterRetry[0] = true;
                    }
                    return null;
                });
                return heldAfterRetry[0] ? Result.HELD : Result.RETRY;
            } catch (AgentEventOutbox.DeliveryLeaseLost stale) { return Result.STALE; }
        } catch (AgentEventOutbox.DeliveryLeaseLost stale) { return Result.STALE; }
    }

    private Result recordMetric(Result result) {
        if (metrics != null && result != Result.IDLE) {
            metrics.counter("supportflow.outbox.dispatch.total", "result", result.name()).increment();
        }
        return result;
    }

    private <T> T tx(String tenant, Supplier<T> action) {
        return TenantContext.bind(tenant, () -> transaction.execute(status -> action.get()));
    }
}
