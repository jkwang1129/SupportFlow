package io.supportflow.common.auth;

import io.supportflow.common.context.TenantContext;
import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.web.method.HandlerMethod;

import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.Map;
import java.util.Set;

import static org.junit.jupiter.api.Assertions.*;

class InternalServiceAuthTest {

    private static final String SECRET_CUSTOMER = "test-secret-customer-0123456789abcdef0123456789";
    private static final String SECRET_TENANT = "test-secret-tenant-0123456789abcdef0123456789ab";
    private static final Clock FIXED_CLOCK = Clock.fixed(Instant.ofEpochSecond(1_750_000_000L), ZoneOffset.UTC);

    static class SampleController {
        @InternalServiceEndpoint(
                target = "ops",
                callers = {"CUSTOMER"},
                scope = "ops:cost-guard:read",
                tenantScoped = true
        )
        public void tenantEndpoint() {
        }

        @InternalServiceEndpoint(
                target = "ops",
                callers = {"CUSTOMER", "TENANT"},
                scope = "ops:audit:write",
                tenantScoped = false,
                replayProtected = true
        )
        public void platformEndpoint() {
        }

        public void unannotatedInternal() {
        }
    }

    @Test
    void signAndVerifyBindsAllFields() {
        byte[] body = "{\"tenantCode\":\"TENANT_A\"}".getBytes(StandardCharsets.UTF_8);
        String header = InternalServiceAuth.sign(
                SECRET_CUSTOMER, "CUSTOMER", "ops", "TENANT_A",
                "POST", "/api/ops/internal/exports/consume", "type=1",
                body, "ops:security:export:consume", "nonce-12345678", FIXED_CLOCK
        );
        InternalServiceAuth.ParsedHeader parsed = InternalServiceAuth.parse(header);
        assertNotNull(parsed);
        assertTrue(InternalServiceAuth.verify(
                parsed, SECRET_CUSTOMER, "ops", "ops:security:export:consume",
                "TENANT_A", "POST", "/api/ops/internal/exports/consume", "type=1",
                body, FIXED_CLOCK
        ));

        // Tampering any bound field fails verification
        assertFalse(InternalServiceAuth.verify(
                parsed, SECRET_TENANT, "ops", "ops:security:export:consume",
                "TENANT_A", "POST", "/api/ops/internal/exports/consume", "type=1", body, FIXED_CLOCK));
        assertFalse(InternalServiceAuth.verify(
                parsed, SECRET_CUSTOMER, "ops", "ops:security:export:consume",
                "TENANT_B", "POST", "/api/ops/internal/exports/consume", "type=1", body, FIXED_CLOCK));
        assertFalse(InternalServiceAuth.verify(
                parsed, SECRET_CUSTOMER, "ops", "ops:security:export:consume",
                "TENANT_A", "POST", "/api/ops/internal/exports/consume", "type=2", body, FIXED_CLOCK));
        assertFalse(InternalServiceAuth.verify(
                parsed, SECRET_CUSTOMER, "ops", "ops:security:export:consume",
                "TENANT_A", "POST", "/api/ops/internal/exports/consume", "type=1",
                "{\"tenantCode\":\"TENANT_B\"}".getBytes(StandardCharsets.UTF_8), FIXED_CLOCK));
        assertFalse(InternalServiceAuth.verify(
                parsed, SECRET_CUSTOMER, "ops", "ops:other:scope",
                "TENANT_A", "POST", "/api/ops/internal/exports/consume", "type=1", body, FIXED_CLOCK));
        assertFalse(InternalServiceAuth.verify(
                parsed, SECRET_CUSTOMER, "ops", "ops:security:export:consume",
                "TENANT_A", "POST", "/api/ops/internal/exports/consume", "type=1", body,
                Clock.fixed(Instant.ofEpochSecond(1_750_000_035L), ZoneOffset.UTC)));
    }

    @Test
    void interceptorEnforcesCallerScopeTenantAndReplay() throws Exception {
        var interceptor = new InternalServiceAccessInterceptor(
                "ops",
                Map.of("CUSTOMER", SECRET_CUSTOMER, "TENANT", SECRET_TENANT),
                new InternalReplayCache(100, FIXED_CLOCK),
                Set.of(),
                FIXED_CLOCK
        );
        var controller = new SampleController();
        var tenantMethod = new HandlerMethod(controller, SampleController.class.getMethod("tenantEndpoint"));
        var platformMethod = new HandlerMethod(controller, SampleController.class.getMethod("platformEndpoint"));
        var unannotated = new HandlerMethod(controller, SampleController.class.getMethod("unannotatedInternal"));

        // 1. Unannotated /internal/ endpoint fails closed with 404
        var reqUnannotated = new MockHttpServletRequest("GET", "/api/ops/internal/unknown");
        var respUnannotated = new MockHttpServletResponse();
        assertFalse(interceptor.preHandle(reqUnannotated, respUnannotated, unannotated));
        assertEquals(404, respUnannotated.getStatus());

        // 2. Valid tenant-scoped request succeeds and sets InternalCallerContext
        var reqValid = new MockHttpServletRequest("GET", "/api/ops/internal/observability/cost-guard");
        reqValid.setQueryString("tenantCode=TENANT_A");
        reqValid.addHeader(TenantContext.HEADER_TENANT_CODE, "TENANT_A");
        reqValid.addHeader(InternalServiceAuth.HEADER, InternalServiceAuth.sign(
                SECRET_CUSTOMER, "CUSTOMER", "ops", "TENANT_A",
                "GET", "/api/ops/internal/observability/cost-guard", "tenantCode=TENANT_A",
                new byte[0], "ops:cost-guard:read", "nonce-valid-001", FIXED_CLOCK));
        var respValid = new MockHttpServletResponse();
        assertTrue(interceptor.preHandle(reqValid, respValid, tenantMethod));
        assertEquals("TENANT_A", InternalCallerContext.from(reqValid).tenantCode());

        // 3. Unauthorized caller (TENANT calling CUSTOMER-only endpoint) -> 403
        var reqWrongCaller = new MockHttpServletRequest("GET", "/api/ops/internal/observability/cost-guard");
        reqWrongCaller.addHeader(TenantContext.HEADER_TENANT_CODE, "TENANT_A");
        reqWrongCaller.addHeader(InternalServiceAuth.HEADER, InternalServiceAuth.sign(
                SECRET_TENANT, "TENANT", "ops", "TENANT_A",
                "GET", "/api/ops/internal/observability/cost-guard", null,
                new byte[0], "ops:cost-guard:read", "nonce-wrong-001", FIXED_CLOCK));
        var respWrongCaller = new MockHttpServletResponse();
        assertFalse(interceptor.preHandle(reqWrongCaller, respWrongCaller, tenantMethod));
        assertEquals(403, respWrongCaller.getStatus());

        // 4. Platform endpoint rejects arbitrary tenant header -> 403
        byte[] body = "{\"action\":\"AUDIT\"}".getBytes(StandardCharsets.UTF_8);
        var reqPlatformWithTenant = new MockHttpServletRequest("POST", "/api/ops/internal/audit-logs");
        reqPlatformWithTenant.setAttribute(InternalBodyHashFilter.CACHED_BODY_ATTRIBUTE, body);
        reqPlatformWithTenant.addHeader(TenantContext.HEADER_TENANT_CODE, "TENANT_A");
        reqPlatformWithTenant.addHeader(InternalServiceAuth.HEADER, InternalServiceAuth.sign(
                SECRET_CUSTOMER, "CUSTOMER", "ops", "TENANT_A",
                "POST", "/api/ops/internal/audit-logs", null,
                body, "ops:audit:write", "nonce-plat-001", FIXED_CLOCK));
        var respPlatformWithTenant = new MockHttpServletResponse();
        assertFalse(interceptor.preHandle(reqPlatformWithTenant, respPlatformWithTenant, platformMethod));
        assertEquals(403, respPlatformWithTenant.getStatus());

        // 5. Replay protection rejects duplicate nonce on mutating/replayProtected endpoint
        String replayToken = InternalServiceAuth.sign(
                SECRET_CUSTOMER, "CUSTOMER", "ops", null,
                "POST", "/api/ops/internal/audit-logs", null,
                body, "ops:audit:write", "nonce-replay-001", FIXED_CLOCK);
        var reqPost1 = new MockHttpServletRequest("POST", "/api/ops/internal/audit-logs");
        reqPost1.setAttribute(InternalBodyHashFilter.CACHED_BODY_ATTRIBUTE, body);
        reqPost1.addHeader(InternalServiceAuth.HEADER, replayToken);
        assertTrue(interceptor.preHandle(reqPost1, new MockHttpServletResponse(), platformMethod));

        var reqPost2 = new MockHttpServletRequest("POST", "/api/ops/internal/audit-logs");
        reqPost2.setAttribute(InternalBodyHashFilter.CACHED_BODY_ATTRIBUTE, body);
        reqPost2.addHeader(InternalServiceAuth.HEADER, replayToken);
        var respPost2 = new MockHttpServletResponse();
        assertFalse(interceptor.preHandle(reqPost2, respPost2, platformMethod));
        assertEquals(401, respPost2.getStatus());
    }
}
