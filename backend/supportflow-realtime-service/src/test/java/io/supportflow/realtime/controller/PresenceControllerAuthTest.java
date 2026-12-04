package io.supportflow.realtime.controller;

import io.supportflow.common.auth.InternalBodyHashFilter;
import io.supportflow.common.auth.InternalReplayCache;
import io.supportflow.common.auth.InternalServiceAccessInterceptor;
import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.GlobalExceptionHandler;
import io.supportflow.realtime.security.RealtimeTokenParser;
import io.supportflow.realtime.ws.ConnectionRegistry;
import io.supportflow.realtime.ws.RealtimeWebSocketHandler;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.util.Map;
import java.util.Set;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyBoolean;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class PresenceControllerAuthTest {

    private static final String CUSTOMER_SECRET = "realtime-test-customer-secret-0123456789abcdef";

    private MockMvc mockMvc;

    @BeforeEach
    void setUp() {
        RealtimeWebSocketHandler handler = mock(RealtimeWebSocketHandler.class);
        when(handler.notifyMessage(anyString(), anyString(), any(), anyBoolean())).thenReturn(1);
        PresenceController controller = new PresenceController(
                new ConnectionRegistry(),
                mock(RealtimeTokenParser.class),
                handler
        );
        var interceptor = new InternalServiceAccessInterceptor(
                "realtime",
                Map.of("CUSTOMER", CUSTOMER_SECRET),
                new InternalReplayCache(),
                Set.of("/api/realtime/internal/ticket-notices/")
        );
        mockMvc = MockMvcBuilders.standaloneSetup(controller)
                .setControllerAdvice(new GlobalExceptionHandler())
                .addFilters(new InternalBodyHashFilter())
                .addMappedInterceptors(new String[]{"/api/realtime/internal/**"}, interceptor)
                .build();
    }

    @Test
    void enforcesAuthScopeTenantAndReplayOnInternalEndpoints() throws Exception {
        byte[] body = "{\"tenantCode\":\"TENANT_A\",\"sessionNo\":\"S1\",\"message\":{\"msgNo\":\"M1\"},\"refreshAgents\":true}"
                .getBytes(StandardCharsets.UTF_8);

        // Unsigned rejected (401)
        mockMvc.perform(post("/api/realtime/internal/message")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isUnauthorized());

        // Signed valid call succeeds (200) and replays are rejected (401)
        String auth = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "realtime", "TENANT_A",
                "POST", "/api/realtime/internal/message", null,
                body, "realtime:notify:message", "nonce-rt-001", Clock.systemUTC());

        mockMvc.perform(post("/api/realtime/internal/message")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, auth)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.code").value(0));

        mockMvc.perform(post("/api/realtime/internal/message")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, auth)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isUnauthorized());

        // Body tenant mismatch rejected by controller (code 40303)
        byte[] mismatchedBody = "{\"tenantCode\":\"TENANT_B\",\"sessionNo\":\"S1\",\"message\":{\"msgNo\":\"M1\"},\"refreshAgents\":true}"
                .getBytes(StandardCharsets.UTF_8);
        String authMismatch = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "realtime", "TENANT_A",
                "POST", "/api/realtime/internal/message", null,
                mismatchedBody, "realtime:notify:message", "nonce-rt-002", Clock.systemUTC());
        mockMvc.perform(post("/api/realtime/internal/message")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, authMismatch)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(mismatchedBody))
                .andExpect(jsonPath("$.code").value(40303));

        // Health endpoint requires signed CUSTOMER and rejects tenant header
        String healthAuthWithTenant = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "realtime", "TENANT_A",
                "GET", "/api/realtime/internal/health", null,
                new byte[0], "realtime:health:read", "nonce-rt-003", Clock.systemUTC());
        mockMvc.perform(get("/api/realtime/internal/health")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, healthAuthWithTenant))
                .andExpect(status().isForbidden());

        String healthAuth = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "realtime", null,
                "GET", "/api/realtime/internal/health", null,
                new byte[0], "realtime:health:read", "nonce-rt-004", Clock.systemUTC());
        mockMvc.perform(get("/api/realtime/internal/health")
                        .header(InternalServiceAuth.HEADER, healthAuth))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.code").value(0));
    }
}
