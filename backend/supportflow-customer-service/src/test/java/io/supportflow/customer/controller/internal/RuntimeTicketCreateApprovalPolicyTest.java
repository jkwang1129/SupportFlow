package io.supportflow.customer.controller.internal;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.supportflow.customer.security.RuntimeCustomerCall;
import io.supportflow.customer.security.RuntimeTicketCreateCommand;
import io.supportflow.customer.service.bot.AgentActionPermit;
import io.supportflow.customer.service.bot.AgentRuntimeClient;
import io.supportflow.customer.service.bot.AgentTicketArguments;
import io.supportflow.customer.service.ticket.TicketService;
import io.supportflow.customer.testkit.RuntimeReceiverStub;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.support.AbstractPlatformTransactionManager;
import org.springframework.transaction.support.DefaultTransactionStatus;

import java.lang.reflect.Constructor;
import java.lang.reflect.Parameter;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

class RuntimeTicketCreateApprovalPolicyTest {

    private static final ObjectMapper JSON = new ObjectMapper();
    private static final String TEST_SECRET = "0123456789abcdef0123456789abcdef";

    private static PlatformTransactionManager noopTxManager() {
        return new AbstractPlatformTransactionManager() {
            @Override
            protected Object doGetTransaction() {
                return new Object();
            }

            @Override
            protected void doBegin(Object transaction, TransactionDefinition definition) {
            }

            @Override
            protected void doCommit(DefaultTransactionStatus status) {
            }

            @Override
            protected void doRollback(DefaultTransactionStatus status) {
            }
        };
    }

    @Test
    void productionDefaultRequiresApprovalForEveryTenantWithoutCouplingToNoticeTenant() throws Exception {
        Constructor<?> autowiredCtor = java.util.Arrays.stream(RuntimeTicketCreateController.class.getConstructors())
                .filter(c -> c.isAnnotationPresent(Autowired.class))
                .findFirst()
                .orElseThrow();
        Parameter reqApprovalParam = autowiredCtor.getParameters()[6];
        assertEquals("${supportflow.bot.runtime-ticket-require-approval:true}",
                reqApprovalParam.getAnnotation(Value.class).value());

        AtomicReference<JsonNode> capturedRequest = new AtomicReference<>();
        try (var stub = new RuntimeReceiverStub(req -> {
            capturedRequest.set(JSON.readTree(new String(req.body(), StandardCharsets.UTF_8)));
            return new RuntimeReceiverStub.Reply(409, "{\"code\":409}");
        }); var authority = new AgentRuntimeClient(stub.endpoint(), TEST_SECRET)) {

            JdbcTemplate jdbc = mock(JdbcTemplate.class);
            when(jdbc.query(anyString(), any(RowMapper.class), any(), any(), any())).thenReturn(List.of());

            TicketService tickets = mock(TicketService.class);
            UUID eventId = UUID.randomUUID();
            UUID runId = UUID.randomUUID();
            UUID snapshotId = UUID.randomUUID();

            RuntimeTicketCreateController failClosedController = new RuntimeTicketCreateController(
                    jdbc,
                    noopTxManager(),
                    tickets,
                    authority,
                    true
            );

            var args = new AgentTicketArguments("TENANT_ANY", runId, eventId, snapshotId, "Title", "Body");
            var action = new AgentActionPermit.Request(
                    "TENANT_ANY", runId, eventId, "worker", 1L, snapshotId,
                    args.argumentsSha256(), AgentActionPermit.Operation.TICKET_CREATE);
            var call = new RuntimeCustomerCall("TENANT_ANY", eventId, runId);
            var command = new RuntimeTicketCreateCommand(args, action);

            assertThrows(AgentRuntimeClient.DeliveryFailure.class,
                    () -> failClosedController.create(call, command, eventId, runId));

            assertEquals(1, stub.calls.get());
            JsonNode payload = capturedRequest.get();
            assertTrue(payload.path("require_approval").asBoolean(false),
                    "Production fail-closed mode must send require_approval=true regardless of noticeTenant");
        }
    }
}
