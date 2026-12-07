package io.supportflow.tenant.controller;

import io.supportflow.common.auth.InternalBodyHashFilter;
import io.supportflow.common.auth.InternalReplayCache;
import io.supportflow.common.auth.InternalServiceAccessInterceptor;
import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.billing.PaidPlanReceipt;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.GlobalExceptionHandler;
import io.supportflow.tenant.dto.TenantQuotaVO;
import io.supportflow.tenant.service.TenantIsolationService;
import io.supportflow.tenant.service.TenantPlanService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.time.Clock;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.Set;

import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class TenantInternalControllerAuthTest {

    private static final String BILLING_SECRET = "tenant-test-billing-secret-0123456789abcdef01";
    private static final String CUSTOMER_SECRET = "tenant-test-customer-secret-0123456789abcdef0";
    private static final String GATEWAY_SECRET = "tenant-test-gateway-secret-0123456789abcdef01";

    private MockMvc mockMvc;

    @BeforeEach
    void setUp() {
        TenantPlanService planService = mock(TenantPlanService.class);
        when(planService.tenantCodes()).thenReturn(List.of("TENANT_A"));
        when(planService.applyPaidPlan(eq("TENANT_A"), any())).thenReturn(
                new PaidPlanReceipt("TENANT_A", 11L, PaidPlanReceipt.Outcome.APPLIED));
        TenantIsolationService isolationService = mock(TenantIsolationService.class);
        when(isolationService.quotaForGateway("TENANT_A"))
                .thenReturn(new TenantQuotaVO("TENANT_A", true, 1, 1, true, 50, 10000, 1000, 500));

        var interceptor = new InternalServiceAccessInterceptor(
                "tenant",
                Map.of(
                        "BILLING", BILLING_SECRET,
                        "CUSTOMER", CUSTOMER_SECRET,
                        "GATEWAY", GATEWAY_SECRET
                ),
                new InternalReplayCache(),
                Set.of()
        );
        mockMvc = MockMvcBuilders.standaloneSetup(
                        new InternalTenantPlanController(planService),
                        new InternalTenantIsolationController(isolationService))
                .setControllerAdvice(new GlobalExceptionHandler())
                .addFilters(new InternalBodyHashFilter())
                .addMappedInterceptors(new String[]{"/api/tenant/internal/**"}, interceptor)
                .build();
    }

    @Test
    void billingCanDeliverAnAuthenticatedPaidPlan() throws Exception {
        String path = "/api/tenant/internal/tenants/TENANT_A/paid-plan";
        byte[] body = """
                {"billingOrderId":11,"paidAt":"2026-12-07T00:00:00Z","planId":33,"planName":"Pro",
                 "cycle":2,"amount":49.00,"qpsLimit":20,"dailyRequestLimit":100,
                 "dailySessionLimit":40,"aiDailyLimit":20}
                """.getBytes(StandardCharsets.UTF_8);
        String credential = InternalServiceAuth.sign(BILLING_SECRET, "BILLING", "tenant", "TENANT_A",
                "POST", path, null, body, "tenant:paid-plan:write", "nonce-paid-plan-001", Clock.systemUTC());
        mockMvc.perform(post(path).contentType(MediaType.APPLICATION_JSON).content(body)
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, credential))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.code").value(0))
                .andExpect(jsonPath("$.data.tenantCode").value("TENANT_A"))
                .andExpect(jsonPath("$.data.outcome").value("APPLIED"));
    }

    @Test
    void enforcesCallerScopeAndTenantBoundary() throws Exception {
        // Unsigned rejected
        mockMvc.perform(get("/api/tenant/internal/tenants/codes"))
                .andExpect(status().isUnauthorized());

        // GATEWAY reading quota for TENANT_B using TENANT_A header -> 40303
        String mismatchToken = InternalServiceAuth.sign(
                GATEWAY_SECRET, "GATEWAY", "tenant", "TENANT_A",
                "GET", "/api/tenant/internal/isolation/quota/TENANT_B", null,
                new byte[0], "tenant:quota:read", "nonce-tnt-001", Clock.systemUTC());
        mockMvc.perform(get("/api/tenant/internal/isolation/quota/TENANT_B")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, mismatchToken))
                .andExpect(jsonPath("$.code").value(40303));

        // GATEWAY reading quota for TENANT_A succeeds
        String validQuotaToken = InternalServiceAuth.sign(
                GATEWAY_SECRET, "GATEWAY", "tenant", "TENANT_A",
                "GET", "/api/tenant/internal/isolation/quota/TENANT_A", null,
                new byte[0], "tenant:quota:read", "nonce-tnt-002", Clock.systemUTC());
        mockMvc.perform(get("/api/tenant/internal/isolation/quota/TENANT_A")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, validQuotaToken))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.data.tenantCode").value("TENANT_A"));

        // Platform operation /tenants/codes rejects tenant header (403) and succeeds without it
        String codesWithTenant = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "tenant", "TENANT_A",
                "GET", "/api/tenant/internal/tenants/codes", null,
                new byte[0], "tenant:codes:read", "nonce-tnt-003", Clock.systemUTC());
        mockMvc.perform(get("/api/tenant/internal/tenants/codes")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, codesWithTenant))
                .andExpect(status().isForbidden());

        String validCodes = InternalServiceAuth.sign(
                CUSTOMER_SECRET, "CUSTOMER", "tenant", null,
                "GET", "/api/tenant/internal/tenants/codes", null,
                new byte[0], "tenant:codes:read", "nonce-tnt-004", Clock.systemUTC());
        mockMvc.perform(get("/api/tenant/internal/tenants/codes")
                        .header(InternalServiceAuth.HEADER, validCodes))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.data[0]").value("TENANT_A"));
    }
}
