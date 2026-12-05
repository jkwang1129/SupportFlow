package io.supportflow.ops.internal;

import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

class CustomerNotificationClientTest {
    private final AtomicReference<String> response = new AtomicReference<>();
    private HttpServer server;
    private CustomerNotificationClient client;

    @BeforeEach
    void startReceiver() throws IOException {
        server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/api/customer/internal/notifications", exchange -> {
            exchange.getRequestBody().readAllBytes();
            byte[] json = response.get().getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().set("Content-Type", "application/json");
            exchange.sendResponseHeaders(200, json.length);
            try (var body = exchange.getResponseBody()) {
                body.write(json);
            }
        });
        server.start();
        client = new CustomerNotificationClient("http://127.0.0.1:" + server.getAddress().getPort(),
                "fixture-only-credential-for-notification-tests");
    }

    @AfterEach
    void stopReceiver() {
        server.stop(0);
    }

    @Test
    void publishRequiresApplicationSuccessAndPositiveReceipt() {
        response.set("{\"code\":0,\"data\":{\"delivered\":false}}");
        assertFalse(publish());
        response.set("{\"code\":50000,\"data\":{\"delivered\":true}}");
        assertFalse(publish());
        response.set("{\"code\":0,\"data\":null}");
        assertFalse(publish());
        response.set("{\"code\":0,\"data\":{\"delivered\":true}}");
        assertTrue(publish());
    }

    @Test
    void broadcastReturnsFailureForAnUnsuccessfulEnvelope() {
        response.set("{\"code\":50000,\"data\":{\"delivered\":5}}");
        assertEquals(-1, client.broadcast("Fixture announcement", null, null));
        response.set("{\"code\":0,\"data\":{\"delivered\":0}}");
        assertEquals(0, client.broadcast("Fixture announcement", null, null));
    }

    private boolean publish() {
        return client.publish("TENANT_A", 3, "Fixture alert", null, null);
    }
}
