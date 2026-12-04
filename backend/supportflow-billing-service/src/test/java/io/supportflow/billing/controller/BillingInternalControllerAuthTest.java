package io.supportflow.billing.controller;

import io.supportflow.billing.dto.FreeTrialVO;
import io.supportflow.billing.service.BillingService;
import io.supportflow.billing.service.BillingStatementBatchService;
import io.supportflow.billing.service.PlatformBillingSettingsService;
import io.supportflow.billing.service.UsageMeterService;
import io.supportflow.common.auth.InternalBodyHashFilter;
import io.supportflow.common.auth.InternalReplayCache;
import io.supportflow.common.auth.InternalServiceAccessInterceptor;
import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.GlobalExceptionHandler;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.time.Clock;
import java.util.Map;
import java.util.Set;

import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class BillingInternalControllerAuthTest {

    private static final String TENANT_SECRET = "billing-test-tenant-secret-0123456789abcdef01";

    private MockMvc mockMvc;

    @BeforeEach
    void setUp() {
        BillingService billingService = mock(BillingService.class);
        when(billingService.startFreeTrial("TENANT_A", 14))
                .thenReturn(new FreeTrialVO("TENANT_A", 1L, "FREE", true, 14, 100, true));

        BillingController controller = new BillingController(
                billingService,
                mock(UsageMeterService.class),
                mock(BillingStatementBatchService.class),
                mock(PlatformBillingSettingsService.class)
        );
        var interceptor = new InternalServiceAccessInterceptor(
                "billing",
                Map.of("TENANT", TENANT_SECRET),
                new InternalReplayCache(),
                Set.of("/api/billing/internal/usage/")
        );
        mockMvc = MockMvcBuilders.standaloneSetup(controller)
                .setControllerAdvice(new GlobalExceptionHandler())
                .addFilters(new InternalBodyHashFilter())
                .addMappedInterceptors(new String[]{"/api/billing/internal/**"}, interceptor)
                .build();
    }

    @Test
    void trialActivationRequiresSignedTenantCallerAndPreventsReplay() throws Exception {
        mockMvc.perform(post("/api/billing/internal/tenants/TENANT_A/trial?days=14"))
                .andExpect(status().isUnauthorized());

        String auth = InternalServiceAuth.sign(
                TENANT_SECRET, "TENANT", "billing", "TENANT_A",
                "POST", "/api/billing/internal/tenants/TENANT_A/trial", "days=14",
                new byte[0], "billing:trial:write", "nonce-bill-001", Clock.systemUTC());

        mockMvc.perform(post("/api/billing/internal/tenants/TENANT_A/trial?days=14")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, auth))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.code").value(0));

        // Replay rejected
        mockMvc.perform(post("/api/billing/internal/tenants/TENANT_A/trial?days=14")
                        .header(TenantContext.HEADER_TENANT_CODE, "TENANT_A")
                        .header(InternalServiceAuth.HEADER, auth))
                .andExpect(status().isUnauthorized());
    }
}
