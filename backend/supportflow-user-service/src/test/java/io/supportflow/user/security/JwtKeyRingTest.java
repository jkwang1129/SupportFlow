package io.supportflow.user.security;

import io.jsonwebtoken.ExpiredJwtException;
import io.jsonwebtoken.JwtException;
import io.jsonwebtoken.Jwts;
import io.supportflow.common.auth.JwtKeyRing;
import org.junit.jupiter.api.Test;

import java.time.Instant;
import java.util.Date;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

class JwtKeyRingTest {
    private static final String OLD = "o".repeat(48);
    private static final String NEW = "n".repeat(48);

    @Test
    void verifierFirstRolloutAcceptsBothSignersThenRetiresTheOldKey() {
        var oldSigner = new JwtKeyRing(OLD, "");
        var verifierFirst = new JwtKeyRing(OLD, NEW);
        var newSigner = new JwtKeyRing(NEW, OLD);
        var rotated = new JwtKeyRing(NEW, "");
        Instant future = Instant.now().plusSeconds(120);
        String oldToken = issue(oldSigner, future);
        String newToken = issue(newSigner, future);

        assertEquals("fixture-subject", verifierFirst.verify(newToken).getSubject());
        assertEquals("fixture-subject", newSigner.verify(oldToken).getSubject());
        assertEquals("fixture-subject", rotated.verify(newToken).getSubject());
        assertThrows(JwtException.class, () -> rotated.verify(oldToken));
        assertThrows(ExpiredJwtException.class,
                () -> newSigner.verify(issue(oldSigner, Instant.now().minusSeconds(60))));
    }

    private static String issue(JwtKeyRing keyRing, Instant expiry) {
        return Jwts.builder()
                .subject("fixture-subject")
                .expiration(Date.from(expiry))
                .signWith(keyRing.signingKey())
                .compact();
    }
}
