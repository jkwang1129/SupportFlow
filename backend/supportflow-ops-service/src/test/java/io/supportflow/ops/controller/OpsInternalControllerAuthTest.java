package io.supportflow.ops.controller;

import io.supportflow.common.auth.InternalBodyHashFilter;
import io.supportflow.common.auth.InternalReplayCache;
import io.supportflow.common.auth.InternalServiceAccessInterceptor;
import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.GlobalExceptionHandler;
import io.supportflow.ops.dto.CostGuardVO;
import io.supportflow.ops.dto.LoginPolicyVO;
import io.supportflow.ops.service.AuditLogService;
import io.supportflow.ops.service.ExportApprovalService;
import io.supportflow.ops.service.ObservabilityService;
import io.supportflow.ops.service.PlatformSettingsService;
import io.supportflow.ops.service.SecurityPolicyService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.util.Map;
import java.util.Optional;
import java.util.Set;

import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class OpsInternalControllerAuthTest {

    private static final String USER_SECRET = "ops-test-user-secret-0123456789abcdef01234567";
    private static final String CUSTOMER_SECRET = "ops-test-customer-secret-0123456789abcdef0123";

    private MockMvc mockMvc;

    @BeforeEach
    void setUp() {
        SecurityPolicyService securityPolicyService = mock(SecurityPolicyService.class);
        when(securityPolicyService.loginPolicy()).thenReturn(new LoginPolicyVO(5, 15, false, "", false, 1));
        ObservabilityService observabilityService = mock(ObservabilityService.class);
        when(observabilityService.costGuard("TENANT_A"))
                .thenReturn(Optional.of(new CostGuardVO(1, "normal", true, false,
                        BigDecimal.ZERO, BigDecimal.TEN, BigDecimal.ZERO, true, "ok")));

        var interceptor = new InternalServiceAccessInterceptor(
                "ops",
                Map.of("USER", USER_SECRET, "CUSTOMER", CUSTOMER_SECRET),
                new InternalReplayCache(),
                Set.of()
        );
        mockMvc = MockMvcBuilders.standaloneSetup(
                        new InternalAuditLogController(mock(AuditLogService.class)),
                        new InternalObservabilityController(observabilityService),
                        new InternalSecurityController(securityPolicyService, mock(ExportApprovalService.class),
                                mock(PlatformSettingsService.class)))
                .setControllerAdvice(new GlobalExceptionHandler())
                .addFilters(new InternalBodyHashFilter())
                .addMappedInterceptors(new String[]{"/api/ops/internal/**"}, interceptor)
                .build();
    }

    @Test
    void enforcesAuthScopeAndTenantOnOpsInternalEndpoints() throws Exception {
        // Unsigned login policy rejected (401)
        mockMvc.perform(get("/api/ops/internal/security/login-policy"))
                .andExpect(status().isUnauthorized());

        // CUSTOMER cannot read USER-only login-policy (403)
        String customerLoginPolicy = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "ops", null,
                "GET", "/api/ops/internal/security/login-policy", null,
                new byte[0], "ops:security:login-policy:read", "nonce-ops-001", Clock.systemUTC());
        mockMvc.perform(get("/api/ops/internal/security/login-policy")
                        .header(InternalServiceAuth.HEADER, customerLoginPolicy))
                .andExpect(status().isForbidden());

        // USER can read login-policy
        String userLoginPolicy = InternalServiceAuth.sign(
                USER_SECRET, "USER", "ops", null,
                "GET", "/api/ops/internal/security/login-policy", null,
                new byte[0], "ops:security:login-policy:read", "nonce-ops-002", Clock.systemUTC());
        mockMvc.perform(get("/api/ops/internal/security/login-policy")
                        .header(InternalServiceAuth.HEADER, userLoginPolicy))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.code").value(0));

        // Cost-guard enforces query tenant == signed header tenant
        String costGuardAuth = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "ops", "TENANT_A",
                "GET", "/api/ops/internal/observability/cost-guard", "tenantCode=TENANT_A",
                new byte[0], "ops:cost-guard:read", "nonce-ops-003", Clock.systemUTC());
        mockMvc.perform(get("/api/ops/internal/observability/cost-guard?tenantCode=TENANT_A")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, costGuardAuth))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.data.mode").value(1));

        // Audit log body tampering fails HMAC check (401)
        byte[] signedBody = "{\"tenantCode\":\"TENANT_A\",\"action\":\"EXPORT\"}".getBytes(StandardCharsets.UTF_8);
        byte[] tamperedBody = "{\"tenantCode\":\"TENANT_B\",\"action\":\"EXPORT\"}".getBytes(StandardCharsets.UTF_8);
        String auditAuth = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "ops", null,
                "POST", "/api/ops/internal/audit-logs", null,
                signedBody, "ops:audit:write", "nonce-ops-004", Clock.systemUTC());
        mockMvc.perform(post("/api/ops/internal/audit-logs")
                        .header(InternalServiceAuth.HEADER, auditAuth)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(tamperedBody))
                .andExpect(status().isUnauthorized());
    }
}
