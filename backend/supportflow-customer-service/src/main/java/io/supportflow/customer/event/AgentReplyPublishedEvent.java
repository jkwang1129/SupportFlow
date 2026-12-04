package io.supportflow.customer.event;

import io.supportflow.customer.dto.session.MessageVO;

/** Published inside the reply commit transaction so WebSocket push only fires AFTER_COMMIT. */
public record AgentReplyPublishedEvent(String tenantCode, String sessionNo, MessageVO message) {}
