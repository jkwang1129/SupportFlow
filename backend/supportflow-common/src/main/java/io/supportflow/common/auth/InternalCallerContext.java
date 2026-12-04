package io.supportflow.common.auth;

import jakarta.servlet.http.HttpServletRequest;

/**
 * Authenticated caller identity bound by {@link InternalServiceAccessInterceptor}.
 */
public record InternalCallerContext(
        String caller,
        String target,
        String tenantCode,
        String scope,
        String nonce,
        long issuedAt,
        long expiresAt,
        boolean tenantScoped
) {
    public static final String REQUEST_ATTRIBUTE = InternalCallerContext.class.getName();

    public static InternalCallerContext from(HttpServletRequest request) {
        Object attr = request == null ? null : request.getAttribute(REQUEST_ATTRIBUTE);
        return attr instanceof InternalCallerContext ctx ? ctx : null;
    }
}
