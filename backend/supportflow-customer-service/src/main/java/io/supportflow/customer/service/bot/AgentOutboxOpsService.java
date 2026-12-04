package io.supportflow.customer.service.bot;

import io.micrometer.core.instrument.MeterRegistry;
import io.supportflow.common.audit.AuditLogClient;
import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.auth.LoginUser;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.BizException;
import jakarta.annotation.PreDestroy;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.net.URI;
import java.time.Duration;
import java.util.List;
import java.util.Objects;
import java.util.UUID;

/**
 * Operator recovery and triage for HELD / QUARANTINED agent outbox events.
 * Reconciles against AI Runtime outside DB transactions before mutating any state.
 */
@Service
public class AgentOutboxOpsService {

    public record OperationResult(UUID eventId, String state, boolean reconciled, UUID runId, int attempts) {}

    private final AgentEventOutbox outbox;
    private final TransactionTemplate transaction;
    private final AgentRuntimeClient runtimeClient;
    private final boolean ownsClient;
    private final AuditLogClient auditLog;
    private final MeterRegistry meterRegistry;

    @Autowired
    public AgentOutboxOpsService(
            AgentEventOutbox outbox,
            PlatformTransactionManager manager,
            AuditLogClient auditLog,
            @Value("${supportflow.ai.bot-base-url:http://127.0.0.1:9100}") String aiBase,
            @Value("${SUPPORTFLOW_AI_CUSTOMER_SECRET:}") String secret,
            @Autowired(required = false) MeterRegistry meterRegistry
    ) {
        this(
                outbox,
                manager,
                InternalServiceAuth.usable(secret)
                        ? new AgentRuntimeClient(URI.create(aiBase.replaceAll("/+$", "") + "/api/ai/v1/runtime/runs"),
                        secret, Duration.ofSeconds(3))
                        : null,
                true,
                auditLog,
                meterRegistry
        );
    }

    AgentOutboxOpsService(
            AgentEventOutbox outbox,
            PlatformTransactionManager manager,
            AgentRuntimeClient runtimeClient,
            AuditLogClient auditLog,
            MeterRegistry meterRegistry
    ) {
        this(outbox, manager, runtimeClient, false, auditLog, meterRegistry);
    }

    private AgentOutboxOpsService(
            AgentEventOutbox outbox,
            PlatformTransactionManager manager,
            AgentRuntimeClient runtimeClient,
            boolean ownsClient,
            AuditLogClient auditLog,
            MeterRegistry meterRegistry
    ) {
        this.outbox = Objects.requireNonNull(outbox);
        this.transaction = new TransactionTemplate(Objects.requireNonNull(manager));
        this.transaction.setTimeout(5);
        this.runtimeClient = runtimeClient;
        this.ownsClient = ownsClient;
        this.auditLog = auditLog;
        this.meterRegistry = meterRegistry;
    }

    public AgentEventOutbox.OutboxStats stats(String tenant) {
        return TenantContext.bind(tenant, () -> transaction.execute(status -> outbox.stats(tenant)));
    }

    public List<AgentEventOutbox.HeldEvent> listHeld(String tenant, int limit) {
        return TenantContext.bind(tenant, () -> transaction.execute(status -> outbox.listHeld(tenant, limit)));
    }

    public OperationResult operate(String tenant, UUID eventId, String action,
                                   LoginUser operator, String reason, int extraAttempts) {
        if (eventId == null) {
            throw new BizException(40001, "缺少事件编号");
        }
        String note = reason == null ? "" : reason.trim();
        if (note.isEmpty()) {
            throw new BizException(40001, "请填写操作原因");
        }
        String operatorRef = operator == null ? "system" : "staff:" + operator.userId();

        AgentEventOutbox.Event snapshot = TenantContext.bind(tenant,
                () -> transaction.execute(status -> outbox.getByEventId(tenant, eventId)));
        if (snapshot == null) {
            throw new BizException(40401, "未找到对应的 Outbox 事件");
        }
        if (snapshot.runId() != null) {
            throw new BizException(40901, "事件已绑定运行记录，不可重复操作");
        }

        // Lookup in AI Runtime OUTSIDE the DB transaction before any state change.
        if (runtimeClient == null) {
            throw new BizException(50303, "无法核实 AI Runtime 状态，禁止跳过或隔离事件");
        }
        AgentRuntimeClient.Receipt existingRun;
        try {
            existingRun = runtimeClient.findBySourceEvent(tenant, eventId);
        } catch (AgentRuntimeClient.DeliveryFailure failure) {
            throw new BizException(50303, "无法核实 AI Runtime 状态，禁止跳过或隔离事件");
        }

        if (existingRun != null) {
            AgentEventOutbox.Event reconciled = TenantContext.bind(tenant,
                    () -> transaction.execute(status -> outbox.reconcileDelivered(
                            tenant, eventId, existingRun.runId(), operatorRef, note)));
            recordAudit(operator, "RECONCILE", eventId, true, "reconciled runId=" + reconciled.runId());
            recordMetric("RECONCILE");
            return new OperationResult(eventId, reconciled.state(), true, reconciled.runId(), reconciled.attempts());
        }

        AgentEventOutbox.Event updated = TenantContext.bind(tenant,
                () -> transaction.execute(status -> switch (action) {
                    case "RETRY" -> outbox.retryHeld(tenant, eventId, operatorRef, note, extraAttempts, false);
                    case "REQUEUE" -> outbox.retryHeld(tenant, eventId, operatorRef, note, extraAttempts, true);
                    case "QUARANTINE" -> outbox.quarantine(tenant, eventId, operatorRef, note);
                    case "SKIP" -> outbox.skip(tenant, eventId, operatorRef, note);
                    case "ARCHIVE" -> outbox.archive(tenant, eventId, operatorRef, note);
                    default -> throw new BizException(40001, "不支持的操作类型");
                }));
        recordAudit(operator, action, eventId, true, "state=" + updated.state());
        recordMetric(action);
        return new OperationResult(eventId, updated.state(), false, updated.runId(), updated.attempts());
    }

    private void recordAudit(LoginUser operator, String action, UUID eventId, boolean success, String detail) {
        if (auditLog != null) {
            auditLog.record(operator, "AGENT_OUTBOX", action, "AGENT_EVENT", eventId.toString(), success, detail);
        }
    }

    private void recordMetric(String action) {
        if (meterRegistry != null) {
            meterRegistry.counter("supportflow.outbox.operator.total", "action", action).increment();
        }
    }

    @PreDestroy
    public void close() {
        if (ownsClient && runtimeClient != null) {
            runtimeClient.close();
        }
    }
}
