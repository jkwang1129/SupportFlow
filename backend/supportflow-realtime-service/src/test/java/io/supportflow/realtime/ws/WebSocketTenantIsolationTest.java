package io.supportflow.realtime.ws;

import io.supportflow.common.exception.BizException;
import io.supportflow.realtime.client.SessionApiClient;
import io.supportflow.realtime.config.RealtimeProperties;
import io.supportflow.realtime.dto.MessageView;
import io.supportflow.realtime.dto.SessionInfo;
import io.supportflow.realtime.security.RealtimePrincipal;
import org.junit.jupiter.api.Test;
import org.springframework.web.socket.CloseStatus;
import org.springframework.web.socket.TextMessage;
import org.springframework.web.socket.WebSocketSession;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

class WebSocketTenantIsolationTest {

    private static final String SHARED_SESSION_NO = "S202612040001";

    @Test
    void twoTenantsWithIdenticalSessionNoAreStrictlyIsolatedAcrossAllFlows() throws Exception {
        ConnectionRegistry registry = new ConnectionRegistry();
        SessionApiClient sessionApi = mock(SessionApiClient.class);
        RealtimeProperties properties = new RealtimeProperties();
        RealtimeWebSocketHandler handler = new RealtimeWebSocketHandler(
                registry, sessionApi, properties, new PostgresMessageFeed("", "", false, false, registry, sessionApi, null),
                new PostgresSocketPresence(false, false, "", "", registry), 1);

        SessionInfo sessionA = new SessionInfo(SHARED_SESSION_NO, "TENANT_A", 101L, 2, null, 11L, "2026-12-04T00:00:00", null, 1L);
        SessionInfo sessionB = new SessionInfo(SHARED_SESSION_NO, "TENANT_B", 202L, 2, null, 22L, "2026-12-04T00:00:00", null, 1L);
        when(sessionApi.requireSession("TENANT_A", SHARED_SESSION_NO)).thenReturn(sessionA);
        when(sessionApi.requireSession("TENANT_B", SHARED_SESSION_NO)).thenReturn(sessionB);
        when(sessionApi.history(anyString(), eq(SHARED_SESSION_NO), any(), anyInt(), anyBoolean())).thenReturn(List.of());

        List<String> framesVisitorA = new ArrayList<>();
        List<String> framesVisitorB = new ArrayList<>();
        List<String> framesAgentA = new ArrayList<>();
        List<String> framesAgentB = new ArrayList<>();

        WebSocketSession wsVisitorA = mockSocket("ws-va", new RealtimePrincipal(
                RealtimePrincipal.Identity.VISITOR, 11L, "VisitorA", "TENANT_A", SHARED_SESSION_NO), framesVisitorA);
        WebSocketSession wsVisitorB = mockSocket("ws-vb", new RealtimePrincipal(
                RealtimePrincipal.Identity.VISITOR, 22L, "VisitorB", "TENANT_B", SHARED_SESSION_NO), framesVisitorB);
        WebSocketSession wsAgentA = mockSocket("ws-aa", new RealtimePrincipal(
                RealtimePrincipal.Identity.AGENT, 1001L, "AgentA", "TENANT_A", null), framesAgentA);
        WebSocketSession wsAgentB = mockSocket("ws-ab", new RealtimePrincipal(
                RealtimePrincipal.Identity.AGENT, 2002L, "AgentB", "TENANT_B", null), framesAgentB);

        handler.afterConnectionEstablished(wsVisitorA);
        handler.afterConnectionEstablished(wsVisitorB);
        handler.afterConnectionEstablished(wsAgentA);
        handler.afterConnectionEstablished(wsAgentB);

        // Tenant-scoped CONNECTED count must NOT expose global connections (2 per tenant, not 4)
        assertTrue(framesAgentA.stream().anyMatch(f -> f.contains("\"CONNECTED\"") && f.contains("\"online\":2")));
        assertTrue(framesAgentB.stream().anyMatch(f -> f.contains("\"CONNECTED\"") && f.contains("\"online\":2")));

        // Agents join the identically numbered session in their own tenants
        handler.handleTextMessage(wsAgentA, new TextMessage("{\"type\":\"JOIN\",\"sessionNo\":\"" + SHARED_SESSION_NO + "\"}"));
        handler.handleTextMessage(wsAgentB, new TextMessage("{\"type\":\"JOIN\",\"sessionNo\":\"" + SHARED_SESSION_NO + "\"}"));

        framesVisitorA.clear();
        framesVisitorB.clear();
        framesAgentA.clear();
        framesAgentB.clear();

        // 1. Visitor A sends normal message -> only Agent A receives it, never Tenant B
        when(sessionApi.appendMessage("TENANT_A", SHARED_SESSION_NO, 1, 11L, 1, "msg-for-A", 1, "cmsg-a1"))
                .thenReturn(new MessageView("1", "M1", "cmsg-a1", 2L, 101L, 1, 11L, 1, "msg-for-A", 1, "2026-12-04T00:01:00"));
        handler.handleTextMessage(wsVisitorA, new TextMessage("{\"type\":\"SEND\",\"content\":\"msg-for-A\",\"clientMsgNo\":\"cmsg-a1\"}"));

        assertTrue(framesAgentA.stream().anyMatch(f -> f.contains("msg-for-A")));
        assertTrue(framesVisitorB.stream().noneMatch(f -> f.contains("msg-for-A")));
        assertTrue(framesAgentB.stream().noneMatch(f -> f.contains("msg-for-A")));

        // 2. Bot reply in Tenant A -> only Tenant A receives it, never Tenant B; internal note visibleTo=2 never goes to visitors
        handler.notifyMessage("TENANT_A", SHARED_SESSION_NO, Map.of("msgNo", "M2", "content", "bot-reply-A", "visibleTo", 1), true);
        assertTrue(framesVisitorA.stream().anyMatch(f -> f.contains("bot-reply-A")));
        assertTrue(framesAgentA.stream().anyMatch(f -> f.contains("bot-reply-A")));
        assertTrue(framesVisitorB.stream().noneMatch(f -> f.contains("bot-reply-A")));
        assertTrue(framesAgentB.stream().noneMatch(f -> f.contains("bot-reply-A")));

        framesVisitorA.clear();
        framesAgentA.clear();
        handler.notifyMessage("TENANT_A", SHARED_SESSION_NO, Map.of("msgNo", "M3", "content", "internal-bot-note", "visibleTo", 2), true);
        assertTrue(framesVisitorA.isEmpty(), "Internal note must not be pushed to visitor");
        assertTrue(framesAgentA.stream().anyMatch(f -> f.contains("internal-bot-note")));

        // 3. Ticket notice & alert in Tenant B -> only Tenant B receives it
        framesVisitorA.clear();
        framesVisitorB.clear();
        framesAgentA.clear();
        framesAgentB.clear();
        handler.notifyTicketNotice("TENANT_B", SHARED_SESSION_NO,
                new MessageView("3", "M4", "agent-ticket-notice:run1", 3L, 202L, 4, 0L, 1, "ticket-B-created", 1, "2026-12-04T00:02:00"));
        handler.notifyTicketAlert("TENANT_B", null, Map.of("ticketNo", "TK-B-01"));
        assertTrue(framesVisitorB.stream().anyMatch(f -> f.contains("ticket-B-created")));
        assertTrue(framesAgentB.stream().anyMatch(f -> f.contains("TK-B-01")));
        assertTrue(framesVisitorA.isEmpty());
        assertTrue(framesAgentA.isEmpty());

        // 4. Session claim & typing in Tenant A -> never crosses to Tenant B
        framesVisitorA.clear();
        framesVisitorB.clear();
        framesAgentA.clear();
        framesAgentB.clear();
        SessionInfo claimedA = new SessionInfo(SHARED_SESSION_NO, "TENANT_A", 101L, 3, 1001L, 11L, "2026-12-04T00:00:00", null, 2L);
        when(sessionApi.requireSession("TENANT_A", SHARED_SESSION_NO)).thenReturn(claimedA);
        when(sessionApi.history("TENANT_A", SHARED_SESSION_NO, null, 1, false)).thenReturn(List.of());
        handler.notifyClaimed("TENANT_A", SHARED_SESSION_NO, 1001L);
        handler.notifyTyping("TENANT_A", SHARED_SESSION_NO, "AGENT", true);
        assertTrue(framesVisitorB.isEmpty());
        assertTrue(framesAgentB.isEmpty());

        // 5. Cross-tenant subscription rejected by ConnectionRegistry
        assertThrows(BizException.class, () ->
                registry.subscribe("ws-aa", new SessionKey("TENANT_B", SHARED_SESSION_NO)));
        assertThrows(BizException.class, () ->
                registry.subscribe("ws-va", new SessionKey("TENANT_A", "S_OTHER")));

        // 6. Disconnecting Visitor A does not collide with Visitor B in offlineVisitors
        handler.afterConnectionClosed(wsVisitorA, CloseStatus.NORMAL);
        assertTrue(framesAgentB.isEmpty(), "Visitor A disconnect must not broadcast presence/offline to Tenant B");
    }

    private static WebSocketSession mockSocket(String id, RealtimePrincipal principal, List<String> captured) throws Exception {
        WebSocketSession session = mock(WebSocketSession.class);
        Map<String, Object> attrs = new ConcurrentHashMap<>();
        attrs.put(AuthHandshakeInterceptor.PRINCIPAL_KEY, principal);
        when(session.getId()).thenReturn(id);
        when(session.getAttributes()).thenReturn(attrs);
        when(session.isOpen()).thenReturn(true);
        doAnswer(inv -> {
            TextMessage msg = inv.getArgument(0);
            captured.add(msg.getPayload());
            return null;
        }).when(session).sendMessage(any(TextMessage.class));
        return session;
    }
}
