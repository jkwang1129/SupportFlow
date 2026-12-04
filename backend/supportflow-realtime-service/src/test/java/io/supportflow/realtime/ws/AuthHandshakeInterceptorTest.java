package io.supportflow.realtime.ws;

import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.core.read.ListAppender;
import io.supportflow.realtime.security.RealtimeTokenParser;
import org.junit.jupiter.api.Test;
import org.slf4j.LoggerFactory;
import org.springframework.http.HttpStatus;
import org.springframework.http.server.ServerHttpRequest;
import org.springframework.http.server.ServerHttpResponse;

import java.net.URI;
import java.util.HashMap;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;

class AuthHandshakeInterceptorTest {

    @Test
    void failedHandshakeNeverLogsRawJwtQueryParameter() {
        RealtimeTokenParser parser = mock(RealtimeTokenParser.class);
        String rawJwt = "eyJhbGciOiJIUzI1NiJ9.secretpayload123456.signatureabcdef";
        when(parser.parse(rawJwt)).thenThrow(new IllegalArgumentException("expired token"));

        AuthHandshakeInterceptor interceptor = new AuthHandshakeInterceptor(parser);
        Logger logger = (Logger) LoggerFactory.getLogger(AuthHandshakeInterceptor.class);
        ListAppender<ILoggingEvent> appender = new ListAppender<>();
        appender.start();
        logger.addAppender(appender);

        try {
            ServerHttpRequest request = mock(ServerHttpRequest.class);
            ServerHttpResponse response = mock(ServerHttpResponse.class);
            when(request.getURI()).thenReturn(URI.create("ws://127.0.0.1:9096/ws/realtime?token=" + rawJwt));

            boolean allowed = interceptor.beforeHandshake(request, response, null, new HashMap<>());
            assertFalse(allowed);
            verify(response).setStatusCode(HttpStatus.UNAUTHORIZED);

            assertFalse(appender.list.isEmpty());
            for (ILoggingEvent event : appender.list) {
                String formatted = event.getFormattedMessage();
                assertFalse(formatted.contains(rawJwt), "Raw JWT leaked in log: " + formatted);
                assertFalse(formatted.contains("?token="), "Query parameter leaked in log: " + formatted);
                assertTrue(formatted.contains("/ws/realtime"));
            }
        } finally {
            logger.detachAppender(appender);
        }
    }
}
