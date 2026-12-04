package io.supportflow.user.controller;

import io.supportflow.common.auth.InternalBodyHashFilter;
import io.supportflow.common.auth.InternalReplayCache;
import io.supportflow.common.auth.InternalServiceAccessInterceptor;
import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.GlobalExceptionHandler;
import io.supportflow.user.service.MemberInviteService;
import io.supportflow.user.service.UserInternalService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.util.List;
import java.util.Map;
import java.util.Set;

import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.put;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class UserInternalControllerAuthTest {

    private static final String TENANT_SECRET = "user-test-tenant-secret-0123456789abcdef012345";
    private static final String CUSTOMER_SECRET = "user-test-customer-secret-0123456789abcdef0123";

    private MockMvc mockMvc;

    @BeforeEach
    void setUp() {
        UserInternalService userInternalService = mock(UserInternalService.class);
        MemberInviteService memberInviteService = mock(MemberInviteService.class);
        when(userInternalService.userNames("1")).thenReturn(List.of());
        when(memberInviteService.roleCodesOf("TENANT_A", 7L)).thenReturn(List.of("ADMIN"));

        UserInternalController controller = new UserInternalController(userInternalService, memberInviteService);
        var interceptor = new InternalServiceAccessInterceptor(
                "user",
                Map.of("TENANT", TENANT_SECRET, "CUSTOMER", CUSTOMER_SECRET),
                new InternalReplayCache(),
                Set.of()
        );
        mockMvc = MockMvcBuilders.standaloneSetup(controller)
                .setControllerAdvice(new GlobalExceptionHandler())
                .addFilters(new InternalBodyHashFilter())
                .addMappedInterceptors(new String[]{"/api/user/internal/**"}, interceptor)
                .build();
    }

    @Test
    void enforcesCallerScopeTenantAndReplayOnUserInternalEndpoints() throws Exception {
        byte[] body = "{\"tenantCode\":\"TENANT_A\"}".getBytes(StandardCharsets.UTF_8);

        // Anonymous rejected
        mockMvc.perform(put("/api/user/internal/users/7/tenant-code")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isUnauthorized());

        // CUSTOMER cannot call TENANT-only backfill endpoint (403)
        String customerToken = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "user", "TENANT_A",
                "PUT", "/api/user/internal/users/7/tenant-code", null,
                body, "user:tenant-code:write", "nonce-user-001", Clock.systemUTC());
        mockMvc.perform(put("/api/user/internal/users/7/tenant-code")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, customerToken)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isForbidden());

        // TENANT valid call succeeds and replay is blocked
        String tenantToken = InternalServiceAuth.sign(
                TENANT_SECRET, "TENANT", "user", "TENANT_A",
                "PUT", "/api/user/internal/users/7/tenant-code", null,
                body, "user:tenant-code:write", "nonce-user-002", Clock.systemUTC());
        mockMvc.perform(put("/api/user/internal/users/7/tenant-code")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, tenantToken)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.code").value(0));

        mockMvc.perform(put("/api/user/internal/users/7/tenant-code")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, tenantToken)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isUnauthorized());

        // Roles endpoint enforces query tenantCode == signed header tenantCode
        String rolesToken = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "user", "TENANT_A",
                "GET", "/api/user/internal/users/7/roles", "tenantCode=TENANT_B",
                new byte[0], "user:roles:read", "nonce-user-003", Clock.systemUTC());
        mockMvc.perform(get("/api/user/internal/users/7/roles?tenantCode=TENANT_B")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, rolesToken))
                .andExpect(jsonPath("$.code").value(40303));

        // Valid CUSTOMER roles query succeeds
        String validRolesToken = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "user", "TENANT_A",
                "GET", "/api/user/internal/users/7/roles", "tenantCode=TENANT_A",
                new byte[0], "user:roles:read", "nonce-user-004", Clock.systemUTC());
        mockMvc.perform(get("/api/user/internal/users/7/roles?tenantCode=TENANT_A")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, validRolesToken))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.data[0]").value("ADMIN"));
    }
}
