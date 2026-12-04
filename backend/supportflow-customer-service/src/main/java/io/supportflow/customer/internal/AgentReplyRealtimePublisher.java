package io.supportflow.customer.internal;

import io.supportflow.customer.event.AgentReplyPublishedEvent;
import org.springframework.stereotype.Component;
import org.springframework.transaction.event.TransactionPhase;
import org.springframework.transaction.event.TransactionalEventListener;

/** Pushes persisted durable agent replies to WebSocket subscribers strictly after DB commit. */
@Component
public class AgentReplyRealtimePublisher {

    private final RealtimeNotifyClient notifyClient;

    public AgentReplyRealtimePublisher(RealtimeNotifyClient notifyClient) {
        this.notifyClient = notifyClient;
    }

    @TransactionalEventListener(phase = TransactionPhase.AFTER_COMMIT)
    public void publish(AgentReplyPublishedEvent event) {
        if (event == null || event.message() == null || notifyClient == null) {
            return;
        }
        notifyClient.notifyMessage(event.tenantCode(), event.sessionNo(), event.message().toWireMap(), true);
    }
}
