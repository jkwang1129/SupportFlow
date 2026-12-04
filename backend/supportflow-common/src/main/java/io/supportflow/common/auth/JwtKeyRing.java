package io.supportflow.common.auth;

import io.jsonwebtoken.Claims;
import io.jsonwebtoken.JwtParser;
import io.jsonwebtoken.Jwts;
import io.jsonwebtoken.security.Keys;
import io.jsonwebtoken.security.SignatureException;
import io.jsonwebtoken.security.WeakKeyException;

import javax.crypto.SecretKey;
import java.nio.charset.StandardCharsets;

/** Signs with one key and verifies with at most two explicitly configured keys. */
public final class JwtKeyRing {
    private final SecretKey current;
    private final JwtParser currentParser;
    private final JwtParser secondaryParser;

    public JwtKeyRing(String currentSecret, String secondarySecret) {
        this.current = key(currentSecret);
        this.currentParser = Jwts.parser().verifyWith(current).build();
        this.secondaryParser = secondarySecret == null || secondarySecret.isBlank() || currentSecret.equals(secondarySecret)
                ? null : Jwts.parser().verifyWith(key(secondarySecret)).build();
    }

    public SecretKey signingKey() {
        return current;
    }

    public Claims verify(String token) {
        try {
            return currentParser.parseSignedClaims(token).getPayload();
        } catch (SignatureException | WeakKeyException wrongKey) {
            if (secondaryParser == null) {
                throw wrongKey;
            }
            return secondaryParser.parseSignedClaims(token).getPayload();
        }
    }

    private static SecretKey key(String secret) {
        return Keys.hmacShaKeyFor(secret.getBytes(StandardCharsets.UTF_8));
    }
}
