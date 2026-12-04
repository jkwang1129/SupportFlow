package io.supportflow.common.auth;

import io.supportflow.common.context.TenantContext;
import org.springframework.http.client.ClientHttpRequestInterceptor;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.time.Clock;
import java.util.HexFormat;
import java.util.Objects;
import java.util.UUID;
import java.util.function.BiFunction;
import java.util.regex.Pattern;

/**
 * Unified HMAC-SHA256 service-to-service authentication protocol ({@code supportflow-internal:v1}).
 *
 * <p>Binds caller identity, target service, tenant code, HTTP method, canonical path, raw query,
 * SHA-256 request body digest, issued_at, expires_at, nonce, and operation scope.</p>
 */
public final class InternalServiceAuth {

    public static final String HEADER = "X-SupportFlow-Internal-Auth";
    public static final String PROTOCOL_VERSION = "v1";
    private static final String AUDIENCE = "supportflow-internal:v1";
    private static final long DEFAULT_TTL_SECONDS = 30;
    private static final long MAX_TTL_SECONDS = 35;
    private static final long MAX_CLOCK_SKEW_SECONDS = 5;
    private static final int MIN_SECRET_BYTES = 32;

    private static final Pattern IDENTIFIER = Pattern.compile("[A-Za-z0-9][A-Za-z0-9_-]{0,31}");
    private static final Pattern NONCE_PATTERN = Pattern.compile("[A-Za-z0-9_-]{8,64}");
    private static final Pattern SCOPE_PATTERN = Pattern.compile("[a-z0-9][a-z0-9:_-]{1,63}");
    private static final Pattern HEX64 = Pattern.compile("[a-f0-9]{64}");

    private InternalServiceAuth() {
    }

    public record ParsedHeader(
            String version,
            String caller,
            String target,
            long issuedAt,
            long expiresAt,
            String nonce,
            String scope,
            String bodySha256,
            String signatureHex
    ) {
    }

    public static boolean usable(String secret) {
        return secret != null && secret.getBytes(StandardCharsets.UTF_8).length >= MIN_SECRET_BYTES;
    }

    public static String sha256Hex(byte[] body) {
        try {
            byte[] bytes = body == null ? new byte[0] : body;
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(bytes);
            return HexFormat.of().formatHex(digest);
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException("SHA-256 unavailable", e);
        }
    }

    public static ClientHttpRequestInterceptor signer(String secret, String caller, String target, String scope) {
        return signer(secret, caller, target, (method, rawPath) -> scope);
    }

    public static ClientHttpRequestInterceptor signer(
            String secret,
            String caller,
            String target,
            BiFunction<String, String, String> scopeResolver
    ) {
        return (request, body, execution) -> {
            var uri = request.getURI();
            String method = request.getMethod().name();
            String rawPath = uri.getRawPath();
            String scope = scopeResolver.apply(method, rawPath);
            String tenant = request.getHeaders().getFirst(TenantContext.HEADER_TENANT_CODE);
            String credential = sign(
                    secret,
                    caller,
                    target,
                    tenant,
                    method,
                    rawPath,
                    uri.getRawQuery(),
                    body,
                    scope,
                    UUID.randomUUID().toString(),
                    Clock.systemUTC()
            );
            request.getHeaders().set(HEADER, credential);
            return execution.execute(request, body);
        };
    }

    public static String sign(
            String secret,
            String caller,
            String target,
            String tenantCode,
            String method,
            String canonicalPath,
            String rawQuery,
            byte[] body,
            String scope,
            String nonce,
            Clock clock
    ) {
        if (!usable(secret)) {
            throw new IllegalStateException("Internal service secret is not configured for " + caller + " -> " + target);
        }
        String normalizedCaller = requireToken(caller, IDENTIFIER, "caller");
        String normalizedTarget = requireToken(target, IDENTIFIER, "target");
        String normalizedScope = requireToken(scope, SCOPE_PATTERN, "scope");
        String normalizedNonce = requireToken(nonce, NONCE_PATTERN, "nonce");
        String bodyDigest = sha256Hex(body);
        long issuedAt = clock.instant().getEpochSecond();
        long expiresAt = issuedAt + DEFAULT_TTL_SECONDS;
        byte[] mac = hmac(
                secret,
                canonicalString(
                        normalizedCaller,
                        normalizedTarget,
                        tenantCode,
                        method,
                        canonicalPath,
                        rawQuery,
                        bodyDigest,
                        issuedAt,
                        expiresAt,
                        normalizedNonce,
                        normalizedScope
                )
        );
        return String.join(";",
                PROTOCOL_VERSION,
                normalizedCaller,
                normalizedTarget,
                Long.toString(issuedAt),
                Long.toString(expiresAt),
                normalizedNonce,
                normalizedScope,
                bodyDigest,
                HexFormat.of().formatHex(mac)
        );
    }

    public static ParsedHeader parse(String header) {
        if (header == null || header.isBlank()) {
            return null;
        }
        String[] parts = header.split(";", -1);
        if (parts.length != 9) {
            return null;
        }
        String version = parts[0];
        String caller = parts[1];
        String target = parts[2];
        String issuedRaw = parts[3];
        String expiresRaw = parts[4];
        String nonce = parts[5];
        String scope = parts[6];
        String bodySha256 = parts[7];
        String signatureHex = parts[8];

        if (!PROTOCOL_VERSION.equals(version)
                || !IDENTIFIER.matcher(caller).matches()
                || !IDENTIFIER.matcher(target).matches()
                || !NONCE_PATTERN.matcher(nonce).matches()
                || !SCOPE_PATTERN.matcher(scope).matches()
                || !HEX64.matcher(bodySha256).matches()
                || !HEX64.matcher(signatureHex).matches()) {
            return null;
        }
        long issuedAt;
        long expiresAt;
        try {
            issuedAt = Long.parseLong(issuedRaw);
            expiresAt = Long.parseLong(expiresRaw);
        } catch (NumberFormatException e) {
            return null;
        }
        return new ParsedHeader(version, caller, target, issuedAt, expiresAt, nonce, scope, bodySha256, signatureHex);
    }

    public static boolean verify(
            ParsedHeader parsed,
            String secret,
            String expectedTarget,
            String expectedScope,
            String tenantCode,
            String method,
            String canonicalPath,
            String rawQuery,
            byte[] body,
            Clock clock
    ) {
        if (parsed == null || !usable(secret)) {
            return false;
        }
        if (!Objects.equals(expectedTarget, parsed.target()) || !Objects.equals(expectedScope, parsed.scope())) {
            return false;
        }
        long now = clock.instant().getEpochSecond();
        if (parsed.issuedAt() > now + MAX_CLOCK_SKEW_SECONDS) {
            return false;
        }
        if (parsed.expiresAt() <= now || parsed.expiresAt() < parsed.issuedAt()
                || (parsed.expiresAt() - parsed.issuedAt()) > MAX_TTL_SECONDS) {
            return false;
        }
        String actualBodyDigest = sha256Hex(body);
        if (!MessageDigest.isEqual(
                actualBodyDigest.getBytes(StandardCharsets.US_ASCII),
                parsed.bodySha256().getBytes(StandardCharsets.US_ASCII))) {
            return false;
        }
        byte[] expectedMac = hmac(
                secret,
                canonicalString(
                        parsed.caller(),
                        parsed.target(),
                        tenantCode,
                        method,
                        canonicalPath,
                        rawQuery,
                        parsed.bodySha256(),
                        parsed.issuedAt(),
                        parsed.expiresAt(),
                        parsed.nonce(),
                        parsed.scope()
                )
        );
        byte[] actualMac = HexFormat.of().parseHex(parsed.signatureHex());
        return MessageDigest.isEqual(expectedMac, actualMac);
    }

    private static String requireToken(String value, Pattern pattern, String label) {
        if (value == null || !pattern.matcher(value).matches()) {
            throw new IllegalArgumentException("Invalid " + label);
        }
        return value;
    }

    static String canonicalString(
            String caller,
            String target,
            String tenantCode,
            String method,
            String canonicalPath,
            String rawQuery,
            String bodySha256,
            long issuedAt,
            long expiresAt,
            String nonce,
            String scope
    ) {
        return String.join("\n",
                AUDIENCE,
                caller,
                target,
                tenantCode == null ? "" : tenantCode,
                Objects.requireNonNull(method, "method"),
                canonicalPath == null ? "" : canonicalPath,
                rawQuery == null ? "" : rawQuery,
                bodySha256,
                Long.toString(issuedAt),
                Long.toString(expiresAt),
                nonce,
                scope
        );
    }

    private static byte[] hmac(String secret, String message) {
        try {
            var mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
            return mac.doFinal(message.getBytes(StandardCharsets.UTF_8));
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException("Cannot compute internal service HMAC", e);
        }
    }
}
