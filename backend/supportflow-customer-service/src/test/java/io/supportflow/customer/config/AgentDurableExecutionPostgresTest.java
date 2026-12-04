package io.supportflow.customer.config;

import io.supportflow.common.context.TenantContext;
import io.supportflow.customer.dto.session.MessageVO;
import io.supportflow.customer.event.AgentReplyPublishedEvent;
import io.supportflow.customer.service.bot.*;
import io.supportflow.customer.service.session.SessionService;
import io.supportflow.customer.testkit.RuntimeReceiverStub;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.context.ApplicationEventPublisher;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

import java.sql.DriverManager;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.function.Supplier;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.*;

@EnabledIfEnvironmentVariable(named = "SUPPORTFLOW_RLS_TEST_URL", matches = ".+")
class AgentDurableExecutionPostgresTest extends SessionPostgresFixture {

    private final List<AgentReplyPublishedEvent> publishedReplies = new ArrayList<>();

    private <T> T tx(Supplier<T> action) {
        return scoped(() -> transaction.execute(status -> action.get()));
    }

    private SessionService buildDurableSessionService(
            AgentEventOutbox outbox,
            AgentDurableRoutingPolicy policy,
            AgentSessionCancellationService cancellation
    ) {
        ApplicationEventPublisher publisher = event -> {
            if (event instanceof AgentReplyPublishedEvent replyEvent && TransactionSynchronizationManager.isSynchronizationActive()) {
                TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
                    @Override
                    public void afterCommit() {
                        publishedReplies.add(replyEvent);
                    }
                });
            }
        };
        return new SessionService(
                sessions, messages, sql.getMapper(io.supportflow.customer.mapper.SessionEventMapper.class),
                mock(io.supportflow.customer.mapper.CustomerMapper.class),
                mock(io.supportflow.customer.service.customer.CustomerDynamics.class),
                mock(io.supportflow.customer.mapper.CsatRecordMapper.class), emptyProvider(),
                mock(io.supportflow.customer.mapper.ChannelMapper.class),
                mock(io.supportflow.customer.mapper.ChannelKeyMapper.class),
                null, new io.supportflow.common.id.SnowflakeIdGenerator(39),
                emptyProvider(), emptyProvider(), emptyProvider(), provider(brain), emptyProvider(), null,
                billing, publisher, emptyProvider(),
                provider(outbox), provider(policy), cancellation == null ? emptyProvider() : provider(cancellation));
    }

    @Override
    @AfterEach
    void cleanup() {
        try {
            try (var connection = DriverManager.getConnection(System.getenv("SUPPORTFLOW_RLS_TEST_URL"), "supportflow",
                    System.getenv("SUPPORTFLOW_RLS_TEST_MIGRATION_PASSWORD"));
                 var statement = connection.createStatement()) {
                statement.execute("DELETE FROM agent_result_receipt WHERE event_id IN (SELECT event_id FROM agent_event_outbox WHERE session_id=" + sessionId + ")");
                statement.execute("DELETE FROM agent_source_snapshot WHERE event_id IN (SELECT event_id FROM agent_event_outbox WHERE session_id=" + sessionId + ")");
                statement.execute("DELETE FROM agent_event_outbox WHERE session_id=" + sessionId);
            } catch (Exception ignored) {
            }
        } finally {
            super.cleanup();
        }
    }

    @Test
    void durableFlagRoutesVisitorTextToOutboxWithoutDuplicateBotBrainCallAndRollsBackTogether() {
        AgentEventOutbox outbox = new AgentEventOutbox(jdbc);
        SessionService durableForA = buildDurableSessionService(outbox, new AgentDurableRoutingPolicy(true, "TENANT_A"), null);

        MessageVO msg = tx(() -> durableForA.appendMessage("TENANT_A", sessionNo, 1, null, 1, "durable question", 1, "dur-1"));
        assertNotNull(tx(() -> outbox.getByMessage("TENANT_A", Long.parseLong(msg.msgId()))));
        verify(brain, never()).handleCustomerMessageAsync(anyString(), anyString());

        // Rollback rolls back both session_message and agent_event_outbox
        MessageVO rolledBack = scoped(() -> transaction.execute(status -> {
            var m = durableForA.appendMessage("TENANT_A", sessionNo, 1, null, 1, "rolled back", 1, "dur-rb");
            status.setRollbackOnly();
            return m;
        }));
        assertNull(tx(() -> outbox.getByMessage("TENANT_A", Long.parseLong(rolledBack.msgId()))));
        assertEquals(1, tx(() -> jdbc.queryForObject(
                "SELECT count(*) FROM session_message WHERE session_id=?", Integer.class, sessionId)));

        // Non-durable mode uses legacy BotBrainService and skips outbox
        SessionService legacy = buildDurableSessionService(outbox, new AgentDurableRoutingPolicy(false, "*"), null);
        MessageVO legacyMsg = tx(() -> legacy.appendMessage("TENANT_A", sessionNo, 1, null, 1, "legacy question", 1, "leg-1"));
        assertNull(tx(() -> outbox.getByMessage("TENANT_A", Long.parseLong(legacyMsg.msgId()))));
        verify(brain, times(1)).handleCustomerMessageAsync("TENANT_A", sessionNo);
    }

    @Test
    void toctouHandoffGuardBlocksBotReplyAfterClaimOrClose() {
        SessionService durableService = buildDurableSessionService(new AgentEventOutbox(jdbc), new AgentDurableRoutingPolicy(false, ""), null);
        assertNotNull(tx(() -> durableService.appendBotReplyIfResponsible("TENANT_A", sessionNo, 1, "bot reply while bot-owned")));
        tx(() -> durableService.claimSession("TENANT_A", sessionNo, 77L));
        assertNull(tx(() -> durableService.appendBotReplyIfResponsible("TENANT_A", sessionNo, 1, "must not overwrite human agent")));
        tx(() -> durableService.closeSession("TENANT_A", sessionNo, 77L, "resolved"));
        assertNull(tx(() -> durableService.appendBotReplyIfResponsible("TENANT_A", sessionNo, 1, "must not write after close")));
    }

    @Test
    void agentResultRepliesPublishesRealtimeEventOnlyOnCommitAndClaimTriggersRunCancellation() throws Exception {
        AgentEventOutbox outbox = new AgentEventOutbox(jdbc);
        AgentSourceSnapshots snapshots = new AgentSourceSnapshots(jdbc);
        UUID runId = UUID.randomUUID();

        ApplicationEventPublisher capturePublisher = event -> {
            if (event instanceof AgentReplyPublishedEvent replyEvent && TransactionSynchronizationManager.isSynchronizationActive()) {
                TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
                    @Override
                    public void afterCommit() {
                        publishedReplies.add(replyEvent);
                    }
                });
            }
        };
        AgentResultReplies replies = new AgentResultReplies(jdbc, snapshots, service, capturePublisher);

        var sourceMessage = tx(() -> service.appendMessage("TENANT_A", sessionNo, 1, null, 1, "source prompt", 1, "pub-1"));
        var event = tx(() -> outbox.enqueue("TENANT_A", Long.parseLong(sourceMessage.msgId()), "runtime-v1", 500));
        var lease = tx(() -> outbox.claim("TENANT_A", "wp05-worker", 30));
        tx(() -> { outbox.acknowledge(lease, event.eventId(), runId); return null; });
        var snapshot = tx(() -> snapshots.capture("TENANT_A", event.eventId(), runId));
        var replyArgs = new AgentReplyArguments("TENANT_A", runId, event.eventId(), snapshot.snapshotId(), "durable published answer");
        var permit = AgentActionPermitFixtures.permit(replyArgs, Instant.now().plusSeconds(4));

        // Rolled back reply must NOT publish after-commit WebSocket notification
        scoped(() -> transaction.execute(status -> {
            replies.append(permit, replyArgs);
            status.setRollbackOnly();
            return null;
        }));
        assertTrue(publishedReplies.isEmpty());

        // Committed reply DOES publish AgentReplyPublishedEvent
        tx(() -> replies.append(permit, replyArgs));
        assertEquals(1, publishedReplies.size());
        assertEquals("durable published answer", publishedReplies.getFirst().message().content());

        // Claiming session schedules post-commit runtime run cancellation on an async executor (outside DB TX)
        CountDownLatch cancelled = new CountDownLatch(1);
        try (var receiver = new RuntimeReceiverStub(req -> {
            cancelled.countDown();
            return new RuntimeReceiverStub.Reply(200, "{\"state\":\"CANCELLED\"}");
        });
             var client = new AgentRuntimeClient(receiver.endpoint(), "durable-pg-test-secret-0123456789abcdef01234");
             var executor = Executors.newSingleThreadExecutor()) {
            AgentSessionCancellationService cancellation = new AgentSessionCancellationService(
                    outbox, transaction.getTransactionManager(), client, executor);
            SessionService cancellingService = buildDurableSessionService(outbox, new AgentDurableRoutingPolicy(false, ""), cancellation);

            tx(() -> {
                cancellingService.claimSession("TENANT_A", sessionNo, 88L);
                assertEquals(0, receiver.calls.get(), "Must not call AI cancel before transaction commits");
                return null;
            });
            assertTrue(cancelled.await(5, TimeUnit.SECONDS), "Claim commit must trigger post-commit cancelRun");
            assertEquals(1, receiver.calls.get());
        }
    }
}
