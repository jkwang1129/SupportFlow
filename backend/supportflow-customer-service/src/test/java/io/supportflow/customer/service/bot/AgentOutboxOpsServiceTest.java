package io.supportflow.customer.service.bot;

import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import io.supportflow.common.audit.AuditLogClient;
import io.supportflow.common.auth.AuthState;
import io.supportflow.common.auth.LoginUser;
import io.supportflow.common.context.LoginUserContext;
import io.supportflow.common.exception.BizException;
import io.supportflow.customer.controller.bot.AgentOutboxOpsController;
import io.supportflow.customer.internal.UserRoleClient;
import io.supportflow.customer.testkit.RuntimeReceiverStub;
import org.junit.jupiter.api.Test;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.TransactionStatus;
import org.springframework.transaction.support.SimpleTransactionStatus;

import java.time.Instant;
import java.util.List;
import java.util.UUID;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

class AgentOutboxOpsServiceTest {

    private static final String SECRET = "outbox-ops-test-secret-0123456789abcdef0123456";

    private static PlatformTransactionManager noopTxManager() {
        return new PlatformTransactionManager() {
            @Override
            public TransactionStatus getTransaction(TransactionDefinition definition) {
                return new SimpleTransactionStatus();
            }

            @Override
            public void commit(TransactionStatus status) {}

            @Override
            public void rollback(TransactionStatus status) {}
        };
    }

    @Test
    void reconcileBeforeSkipPreventsDuplicateOrSkippedLiveRun() throws Exception {
        UUID eventId = UUID.randomUUID();
        UUID existingRunId = UUID.randomUUID();
        LoginUser admin = new LoginUser(10L, "U10", "Admin", 2, "TENANT_A");
        AgentEventOutbox outbox = mock(AgentEventOutbox.class);
        var held = new AgentEventOutbox.Event("TENANT_A", eventId, 55L, "S1", 2L,
                "visitor-session:1", "trace-1", "runtime-v1", "HELD", 8, 9L, null, null, null);
        var reconciled = new AgentEventOutbox.Event("TENANT_A", eventId, 55L, "S1", 2L,
                "visitor-session:1", "trace-1", "runtime-v1", "DELIVERED", 8, 10L, null, null, existingRunId);
        when(outbox.getByEventId("TENANT_A", eventId)).thenReturn(held);
        when(outbox.reconcileDelivered("TENANT_A", eventId, existingRunId, "staff:10", "clear held"))
                .thenReturn(reconciled);

        AuditLogClient audit = mock(AuditLogClient.class);
        SimpleMeterRegistry metrics = new SimpleMeterRegistry();

        try (var receiver = new RuntimeReceiverStub(req -> new RuntimeReceiverStub.Reply(200,
                "{\"tenant_code\":\"TENANT_A\",\"source_event_id\":\"" + eventId + "\",\"run_id\":\"" + existingRunId + "\",\"state\":\"SUCCEEDED\"}"));
             var client = new AgentRuntimeClient(receiver.endpoint(), SECRET)) {
            AgentOutboxOpsService ops = new AgentOutboxOpsService(outbox, noopTxManager(), client, audit, metrics);
            var result = ops.operate("TENANT_A", eventId, "SKIP", admin, "clear held", 4);
            assertTrue(result.reconciled());
            assertEquals("DELIVERED", result.state());
            assertEquals(existingRunId, result.runId());
            verify(outbox, never()).skip(anyString(), any(), anyString(), anyString());
            verify(audit).record(eq(admin), eq("AGENT_OUTBOX"), eq("RECONCILE"), eq("AGENT_EVENT"),
                    eq(eventId.toString()), eq(true), contains(existingRunId.toString()));
            assertEquals(1.0, metrics.counter("supportflow.outbox.operator.total", "action", "RECONCILE").count());
        }
    }

    @Test
    void failClosedWhenRuntimeLookupFailsAndAllowsConfirmedSkip() throws Exception {
        UUID eventId = UUID.randomUUID();
        LoginUser admin = new LoginUser(10L, "U10", "Admin", 2, "TENANT_A");
        AgentEventOutbox outbox = mock(AgentEventOutbox.class);
        var held = new AgentEventOutbox.Event("TENANT_A", eventId, 56L, "S1", 3L,
                "visitor-session:1", "trace-2", "runtime-v1", "HELD", 8, 9L, null, null, null);
        var skipped = new AgentEventOutbox.Event("TENANT_A", eventId, 56L, "S1", 3L,
                "visitor-session:1", "trace-2", "runtime-v1", "SKIPPED", 8, 10L, null, null, null);
        when(outbox.getByEventId("TENANT_A", eventId)).thenReturn(held);
        when(outbox.skip("TENANT_A", eventId, "staff:10", "confirmed none")).thenReturn(skipped);

        try (var downReceiver = new RuntimeReceiverStub(req -> new RuntimeReceiverStub.Reply(503, "{\"detail\":\"down\"}"));
             var downClient = new AgentRuntimeClient(downReceiver.endpoint(), SECRET)) {
            AgentOutboxOpsService ops = new AgentOutboxOpsService(outbox, noopTxManager(), downClient, null, null);
            assertEquals(50303, assertThrows(BizException.class,
                    () -> ops.operate("TENANT_A", eventId, "SKIP", admin, "try skip", 4)).getCode());
            verify(outbox, never()).skip(anyString(), any(), anyString(), anyString());
        }

        try (var missingReceiver = new RuntimeReceiverStub(req -> new RuntimeReceiverStub.Reply(404, "{\"detail\":\"not found\"}"));
             var missingClient = new AgentRuntimeClient(missingReceiver.endpoint(), SECRET)) {
            AgentOutboxOpsService ops = new AgentOutboxOpsService(outbox, noopTxManager(), missingClient, null, null);
            var result = ops.operate("TENANT_A", eventId, "SKIP", admin, "confirmed none", 4);
            assertFalse(result.reconciled());
            assertEquals("SKIPPED", result.state());
        }
    }

    @Test
    void controllerEnforcesOperatorRoleAndJitteredBackoffStaysBounded() {
        AgentOutboxOpsService service = mock(AgentOutboxOpsService.class);
        when(service.stats("TENANT_A")).thenReturn(new AgentEventOutbox.OutboxStats(0, 0, 1, 0, 0, 0, 5, 0, 12));
        UserRoleClient roleClient = mock(UserRoleClient.class);
        when(roleClient.rolesOf(10L, "TENANT_A")).thenReturn(List.of("ADMIN"));
        when(roleClient.rolesOf(11L, "TENANT_A")).thenReturn(List.of("AGENT"));

        AgentOutboxOpsController controller = new AgentOutboxOpsController(service, roleClient);

        var agentDenied = LoginUserContext.bind(AuthState.ok(new LoginUser(11L, "U11", "Agent", 2, "TENANT_A")),
                () -> assertThrows(BizException.class, controller::stats));
        assertEquals(40301, agentDenied.getCode());
        var platformDenied = LoginUserContext.bind(AuthState.ok(new LoginUser(1L, "P1", "Platform", 1, "PLATFORM")),
                () -> assertThrows(BizException.class, controller::stats));
        assertEquals(40301, platformDenied.getCode());

        var allowed = LoginUserContext.bind(AuthState.ok(new LoginUser(10L, "U10", "Admin", 2, "TENANT_A")), controller::stats);
        assertEquals(0, allowed.code());
        assertEquals(1L, allowed.data().held());

        for (int attempt = 1; attempt <= 10; attempt++) {
            int delay = AgentEventDispatcher.jitteredBackoffSeconds(attempt);
            assertTrue(delay >= 1 && delay <= 60, "Delay out of bounds for attempt " + attempt + ": " + delay);
        }
    }
}
