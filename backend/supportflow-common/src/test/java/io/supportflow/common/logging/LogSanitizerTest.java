package io.supportflow.common.logging;

import org.junit.jupiter.api.Test;

import java.net.URI;

import static org.junit.jupiter.api.Assertions.*;

class LogSanitizerTest {

    @Test
    void stripQueryRemovesSensitiveTokens() {
        URI uri = URI.create("ws://127.0.0.1:9096/ws/realtime?token=eyJhbGciOiJIUzI1NiJ9.secret.sig");
        assertEquals("/ws/realtime", LogSanitizer.stripQuery(uri));
        assertEquals("/api/test", LogSanitizer.stripQuery("/api/test?apiKey=secret&foo=bar#frag"));
    }

    @Test
    void maskSecretsRedactsPiiAndCredentials() {
        String raw = "user alice.smith@example.com phone 13812345678 id 11010119900101123X "
                + "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig sk-testsecret12345678";
        String sanitized = LogSanitizer.maskSecrets(raw);
        assertFalse(sanitized.contains("alice.smith@example.com"));
        assertFalse(sanitized.contains("13812345678"));
        assertFalse(sanitized.contains("11010119900101123X"));
        assertFalse(sanitized.contains("eyJhbGciOiJIUzI1NiJ9"));
        assertFalse(sanitized.contains("sk-testsecret12345678"));
        assertTrue(sanitized.contains("al***@example.com"));
        assertTrue(sanitized.contains("138****5678"));
        assertTrue(sanitized.contains("Bearer [REDACTED]"));
    }

    @Test
    void digestPrefixIsDeterministicAndHidesRawValue() {
        String code = "invite-secret-token-999";
        String prefix = LogSanitizer.digestPrefix(code);
        assertEquals(8, prefix.length());
        assertEquals(prefix, LogSanitizer.digestPrefix(code));
        assertFalse(prefix.contains("invite"));
    }
}
