package io.supportflow.customer.service.bot;

import io.supportflow.customer.dto.session.MessageVO;
import io.supportflow.customer.event.AgentReplyPublishedEvent;
import io.supportflow.customer.internal.AgentReplyRealtimePublisher;
import io.supportflow.customer.internal.RealtimeNotifyClient;
import io.supportflow.customer.testkit.RuntimeReceiverStub;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.TransactionStatus;
import org.springframework.transaction.support.SimpleTransactionStatus;

import java.time.LocalDateTime;
import java.util.List;
import java.util.UUID;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

class AgentDurableWorkflowTest {

    private static final String SECRET = "durable-workflow-test-secret-0123456789abcdef01";

    private static PlatformTransactionManager noopTx() {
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
    void durableRoutingPolicyEvaluatesFlagsWildcardsAndTenantAllowlists() {
        var disabled = new AgentDurableRoutingPolicy(false, "*");
        assertFalse(disabled.isDurableReplyTenant("TENANT_A"));

        var allTenants = new AgentDurableRoutingPolicy(true, "");
        assertTrue(allTenants.isDurableReplyTenant("TENANT_A"));
        assertTrue(allTenants.isDurableReplyTenant("TENANT_B"));
        assertFalse(allTenants.isDurableReplyTenant("PLATFORM"));
        assertFalse(allTenants.isDurableReplyTenant("INVALID+TENANT"));

        var subset = new AgentDurableRoutingPolicy(true, "TENANT_A, TENANT_C");
        assertTrue(subset.isDurableReplyTenant("TENANT_A"));
        assertFalse(subset.isDurableReplyTenant("TENANT_B"));
        assertTrue(subset.isDurableReplyTenant("TENANT_C"));
    }

    @Test
    void cancelRunAndSessionCancellationServiceDispatchSignedPost() throws Exception {
        UUID runId = UUID.randomUUID();
        AgentEventOutbox outbox = mock(AgentEventOutbox.class);
        when(outbox.listDeliveredRunIdsForSession("TENANT_A", "S1", 5)).thenReturn(List.of(runId));

        try (var receiver = new RuntimeReceiverStub(req -> {
            assertEquals("POST", req.method());
            assertEquals("/api/ai/v1/runtime/runs/" + runId + "/cancel", req.rawPath());
            assertEquals("TENANT_A", req.headers().get("X-Tenant-Code").getFirst());
            return new RuntimeReceiverStub.Reply(200, "{\"state\":\"CANCELLED\"}");
        }); var client = new AgentRuntimeClient(receiver.endpoint(), SECRET)) {
            AgentSessionCancellationService cancellation = new AgentSessionCancellationService(
                    outbox, noopTx(), client, null);
            cancellation.cancelSessionRuns("TENANT_A", "S1");
            assertEquals(1, receiver.calls.get());
        }

        try (var notFoundReceiver = new RuntimeReceiverStub(req -> new RuntimeReceiverStub.Reply(404, "{\"detail\":\"not found\"}"));
             var client = new AgentRuntimeClient(notFoundReceiver.endpoint(), SECRET)) {
            assertFalse(client.cancelRun("TENANT_A", runId));
        }

        try (var errorReceiver = new RuntimeReceiverStub(req -> new RuntimeReceiverStub.Reply(503, "{\"detail\":\"down\"}"));
             var client = new AgentRuntimeClient(errorReceiver.endpoint(), SECRET)) {
            var failure = assertThrows(AgentRuntimeClient.DeliveryFailure.class, () -> client.cancelRun("TENANT_A", runId));
            assertTrue(failure.retryable());
            assertEquals("CANCEL_HTTP_503", failure.code());
        }
    }

    @Test
    void replyRealtimePublisherForwardsCommittedMessageView() {
        RealtimeNotifyClient notifyClient = mock(RealtimeNotifyClient.class);
        AgentReplyRealtimePublisher publisher = new AgentReplyRealtimePublisher(notifyClient);
        MessageVO msg = new MessageVO("10", "MSG10", "agent-run:r1", 3L, 1L,
                3, null, 1, "durable reply", 1, LocalDateTime.of(2026, 12, 4, 10, 0));

        publisher.publish(new AgentReplyPublishedEvent("TENANT_A", "S1", msg));
        verify(notifyClient).notifyMessage(eq("TENANT_A"), eq("S1"), argThat(map ->
                "10".equals(map.get("msgId")) && "durable reply".equals(map.get("content"))), eq(true));
    }
}
