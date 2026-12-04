package io.supportflow.customer.service.bot;

import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.context.TenantContext;
import jakarta.annotation.PreDestroy;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.net.URI;
import java.time.Duration;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

/**
 * Best-effort asynchronous cancellation of active durable agent runs when a session is claimed
 * by a human agent or closed. Never blocks or rolls back the session state transition.
 */
@Service
public class AgentSessionCancellationService {

    private static final Logger log = LoggerFactory.getLogger(AgentSessionCancellationService.class);
    private static final int MAX_RECENT_RUNS = 5;

    private final AgentEventOutbox outbox;
    private final TransactionTemplate transaction;
    private final AgentRuntimeClient runtimeClient;
    private final boolean ownsClient;
    private final ExecutorService executor;

    @Autowired
    public AgentSessionCancellationService(
            AgentEventOutbox outbox,
            PlatformTransactionManager manager,
            @Value("${supportflow.ai.bot-base-url:http://127.0.0.1:9100}") String aiBase,
            @Value("${SUPPORTFLOW_AI_CUSTOMER_SECRET:}") String secret
    ) {
        this(
                outbox,
                manager,
                InternalServiceAuth.usable(secret)
                        ? new AgentRuntimeClient(URI.create(aiBase.replaceAll("/+$", "") + "/api/ai/v1/runtime/runs"),
                        secret, Duration.ofSeconds(3))
                        : null,
                true,
                Executors.newFixedThreadPool(2, runnable -> {
                    Thread thread = new Thread(runnable, "agent-session-cancel");
                    thread.setDaemon(true);
                    return thread;
                })
        );
    }

    public AgentSessionCancellationService(
            AgentEventOutbox outbox,
            PlatformTransactionManager manager,
            AgentRuntimeClient runtimeClient,
            ExecutorService executor
    ) {
        this(outbox, manager, runtimeClient, false, executor);
    }

    private AgentSessionCancellationService(
            AgentEventOutbox outbox,
            PlatformTransactionManager manager,
            AgentRuntimeClient runtimeClient,
            boolean ownsClient,
            ExecutorService executor
    ) {
        this.outbox = outbox;
        this.transaction = new TransactionTemplate(manager);
        this.transaction.setTimeout(5);
        this.runtimeClient = runtimeClient;
        this.ownsClient = ownsClient;
        this.executor = executor;
    }

    public void cancelSessionRunsAfterCommit(String tenantCode, String sessionNo) {
        if (runtimeClient == null || tenantCode == null || tenantCode.isBlank()
                || "PLATFORM".equalsIgnoreCase(tenantCode) || sessionNo == null || sessionNo.isBlank()) {
            return;
        }
        Runnable task = () -> cancelSessionRuns(tenantCode, sessionNo);
        if (TransactionSynchronizationManager.isSynchronizationActive()) {
            TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
                @Override
                public void afterCommit() {
                    submit(task, tenantCode, sessionNo);
                }
            });
            return;
        }
        submit(task, tenantCode, sessionNo);
    }

    private void submit(Runnable task, String tenantCode, String sessionNo) {
        if (executor == null) {
            task.run();
            return;
        }
        try {
            executor.execute(task);
        } catch (RuntimeException rejected) {
            log.warn("提交会话运行取消任务失败 tenant={} sessionNo={} errorType={}",
                    tenantCode, sessionNo, rejected.getClass().getSimpleName());
        }
    }

    void cancelSessionRuns(String tenantCode, String sessionNo) {
        if (runtimeClient == null) {
            return;
        }
        try {
            List<UUID> runIds = TenantContext.bind(tenantCode,
                    () -> transaction.execute(status -> outbox.listDeliveredRunIdsForSession(
                            tenantCode, sessionNo, MAX_RECENT_RUNS)));
            if (runIds == null || runIds.isEmpty()) {
                return;
            }
            for (UUID runId : runIds) {
                try {
                    runtimeClient.cancelRun(tenantCode, runId);
                } catch (Exception failure) {
                    log.warn("取消会话持久化运行失败 tenant={} sessionNo={} runId={} errorType={}",
                            tenantCode, sessionNo, runId, failure.getClass().getSimpleName());
                }
            }
        } catch (Exception failure) {
            log.warn("查询待取消持久化运行失败 tenant={} sessionNo={} errorType={}",
                    tenantCode, sessionNo, failure.getClass().getSimpleName());
        }
    }

    @PreDestroy
    public void close() {
        if (executor != null) {
            executor.shutdown();
            try {
                if (!executor.awaitTermination(3, TimeUnit.SECONDS)) {
                    executor.shutdownNow();
                }
            } catch (InterruptedException interrupted) {
                executor.shutdownNow();
                Thread.currentThread().interrupt();
            }
        }
        if (ownsClient && runtimeClient != null) {
            runtimeClient.close();
        }
    }
}
