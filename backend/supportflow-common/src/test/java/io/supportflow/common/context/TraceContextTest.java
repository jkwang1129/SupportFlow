package io.supportflow.common.context;

import io.supportflow.common.auth.AiRequestSigner;
import io.supportflow.common.web.TraceFilter;
import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockFilterChain;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;

import java.net.URI;
import java.net.http.HttpRequest;

import static org.junit.jupiter.api.Assertions.*;

class TraceContextTest {

    private static final String SECRET = "ai-service-test-secret-000000000000000000000000";

    @Test
    void traceparentValidationAndChildGenerationPreserveTraceId() {
        String root = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01";
        assertTrue(TraceContext.isValidTraceParent(root));
        assertFalse(TraceContext.isValidTraceParent("00-00000000000000000000000000000000-00f067aa0ba902b7-01"));
        assertFalse(TraceContext.isValidTraceParent("00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01"));
        assertFalse(TraceContext.isValidTraceParent("00-4BF92F3577B34DA6A3CE929D0E0E4736-00F067AA0BA902B7-01"));

        String child = TraceContext.childTraceParent(root);
        assertTrue(TraceContext.isValidTraceParent(child));
        assertEquals("4bf92f3577b34da6a3ce929d0e0e4736", child.substring(3, 35));
        assertNotEquals(root.substring(36, 52), child.substring(36, 52));
        assertEquals("01", child.substring(53, 55));
    }

    @Test
    void servletFilterAndAiRequestSignerPropagateTraceparentAndRequestId() throws Exception {
        String incomingTp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01";
        var request = new MockHttpServletRequest("POST", "/api/v1/sessions/1/messages");
        request.addHeader(TraceContext.HEADER_REQUEST_ID, "req-wp13-001");
        request.addHeader(TraceContext.HEADER_TRACEPARENT, incomingTp);
        var response = new MockHttpServletResponse();

        final HttpRequest[] signedHolder = new HttpRequest[1];
        var filter = new TraceFilter();
        filter.doFilter(request, response, new MockFilterChain() {
            @Override
            public void doFilter(jakarta.servlet.ServletRequest req, jakarta.servlet.ServletResponse res) {
                assertEquals("req-wp13-001", TraceContext.get());
                assertEquals(incomingTp, TraceContext.getTraceParent());
                HttpRequest raw = HttpRequest.newBuilder(URI.create("http://ai:8000/api/ai/v1/qa/ask"))
                        .POST(HttpRequest.BodyPublishers.noBody())
                        .build();
                signedHolder[0] = AiRequestSigner.sign(raw, SECRET, "customer-service", "TENANT_A");
            }
        });

        assertEquals("req-wp13-001", response.getHeader(TraceContext.HEADER_REQUEST_ID));
        assertEquals(incomingTp, response.getHeader(TraceContext.HEADER_TRACEPARENT));
        assertNull(TraceContext.get());
        assertNull(TraceContext.getTraceParent());

        HttpRequest signed = signedHolder[0];
        assertEquals("req-wp13-001", signed.headers().firstValue(TraceContext.HEADER_REQUEST_ID).orElseThrow());
        String forwardedTp = signed.headers().firstValue(TraceContext.HEADER_TRACEPARENT).orElseThrow();
        assertTrue(TraceContext.isValidTraceParent(forwardedTp));
        assertEquals("4bf92f3577b34da6a3ce929d0e0e4736", forwardedTp.substring(3, 35));
        assertNotEquals(incomingTp.substring(36, 52), forwardedTp.substring(36, 52));
    }
}
