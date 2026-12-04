package io.supportflow.common.auth;

import io.supportflow.common.context.TenantContext;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.web.method.HandlerMethod;
import org.springframework.web.servlet.HandlerInterceptor;
import org.springframework.web.servlet.HandlerMapping;

import java.time.Clock;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;

/**
 * Spring MVC {@link HandlerInterceptor} enforcing {@link InternalServiceEndpoint}
 * authentication, caller/scope allowlists, tenant boundary, body integrity, and replay protection.
 */
public class InternalServiceAccessInterceptor implements HandlerInterceptor {

    private static final Pattern TENANT_PATTERN = Pattern.compile("[A-Za-z0-9][A-Za-z0-9_-]{0,15}");
    private static final Set<String> MUTATING_METHODS = Set.of("POST", "PUT", "PATCH", "DELETE");

    private final String targetService;
    private final Map<String, String> callerSecrets;
    private final InternalReplayCache replayCache;
    private final Set<String> excludedPathPrefixes;
    private final Clock clock;

    public InternalServiceAccessInterceptor(
            String targetService,
            Map<String, String> callerSecrets,
            InternalReplayCache replayCache,
            Set<String> excludedPathPrefixes
    ) {
        this(targetService, callerSecrets, replayCache, excludedPathPrefixes, Clock.systemUTC());
    }

    public InternalServiceAccessInterceptor(
            String targetService,
            Map<String, String> callerSecrets,
            InternalReplayCache replayCache,
            Set<String> excludedPathPrefixes,
            Clock clock
    ) {
        this.targetService = targetService;
        this.callerSecrets = Map.copyOf(callerSecrets);
        this.replayCache = replayCache;
        this.excludedPathPrefixes = excludedPathPrefixes == null ? Set.of() : Set.copyOf(excludedPathPrefixes);
        this.clock = clock;

        List<String> configured = this.callerSecrets.values().stream()
                .filter(InternalServiceAuth::usable)
                .toList();
        if (new HashSet<>(configured).size() != configured.size()) {
            throw new IllegalArgumentException("Internal service caller secrets for " + targetService + " must be distinct");
        }
    }

    @Override
    public boolean preHandle(HttpServletRequest request, HttpServletResponse response, Object handler) {
        String path = request.getRequestURI();
        if (path == null) {
            return true;
        }
        for (String excluded : excludedPathPrefixes) {
            if (path.startsWith(excluded)) {
                return true;
            }
        }
        if (!(handler instanceof HandlerMethod method)) {
            return true;
        }

        InternalServiceEndpoint endpoint = method.getMethodAnnotation(InternalServiceEndpoint.class);
        if (endpoint == null) {
            endpoint = method.getBeanType().getAnnotation(InternalServiceEndpoint.class);
        }
        if (endpoint == null) {
            Object mapping = request.getAttribute(HandlerMapping.BEST_MATCHING_PATTERN_ATTRIBUTE);
            String pattern = mapping == null ? path : mapping.toString();
            if (pattern.startsWith("/api/") && pattern.contains("/internal")) {
                response.setStatus(HttpServletResponse.SC_NOT_FOUND);
                return false;
            }
            return true;
        }

        if (!targetService.equals(endpoint.target())) {
            response.setStatus(HttpServletResponse.SC_FORBIDDEN);
            return false;
        }

        List<String> credentials = Collections.list(request.getHeaders(InternalServiceAuth.HEADER));
        List<String> tenants = Collections.list(request.getHeaders(TenantContext.HEADER_TENANT_CODE));
        if (credentials.size() != 1 || tenants.size() > 1) {
            response.setStatus(credentials.size() > 1 || tenants.size() > 1
                    ? HttpServletResponse.SC_FORBIDDEN
                    : HttpServletResponse.SC_UNAUTHORIZED);
            return false;
        }

        InternalServiceAuth.ParsedHeader parsed = InternalServiceAuth.parse(credentials.getFirst());
        if (parsed == null) {
            response.setStatus(HttpServletResponse.SC_UNAUTHORIZED);
            return false;
        }

        String secret = callerSecrets.get(parsed.caller());
        if (!InternalServiceAuth.usable(secret)) {
            response.setStatus(HttpServletResponse.SC_UNAUTHORIZED);
            return false;
        }

        String tenant = tenants.isEmpty() ? null : tenants.getFirst();
        if (tenant != null && tenant.isBlank()) {
            tenant = null;
        }

        byte[] body = request.getAttribute(InternalBodyHashFilter.CACHED_BODY_ATTRIBUTE) instanceof byte[] cached
                ? cached : new byte[0];

        boolean valid = InternalServiceAuth.verify(
                parsed,
                secret,
                targetService,
                endpoint.scope(),
                tenant,
                request.getMethod(),
                path,
                request.getQueryString(),
                body,
                clock
        );
        if (!valid) {
            response.setStatus(HttpServletResponse.SC_UNAUTHORIZED);
            return false;
        }

        boolean callerAllowed = Arrays.asList(endpoint.callers()).contains(parsed.caller());
        if (!callerAllowed) {
            response.setStatus(HttpServletResponse.SC_FORBIDDEN);
            return false;
        }

        if (endpoint.tenantScoped()) {
            if (!isValidBusinessTenant(tenant)) {
                response.setStatus(HttpServletResponse.SC_FORBIDDEN);
                return false;
            }
        } else if (tenant != null) {
            // Platform/system-scoped operations cannot be invoked with an arbitrary tenant header.
            response.setStatus(HttpServletResponse.SC_FORBIDDEN);
            return false;
        }

        boolean requireReplay = endpoint.replayProtected() || MUTATING_METHODS.contains(request.getMethod());
        if (requireReplay && !replayCache.tryConsume(parsed.caller(), parsed.target(), parsed.nonce(), parsed.expiresAt())) {
            response.setStatus(HttpServletResponse.SC_UNAUTHORIZED);
            return false;
        }

        request.setAttribute(InternalCallerContext.REQUEST_ATTRIBUTE, new InternalCallerContext(
                parsed.caller(),
                parsed.target(),
                tenant,
                parsed.scope(),
                parsed.nonce(),
                parsed.issuedAt(),
                parsed.expiresAt(),
                endpoint.tenantScoped()
        ));
        return true;
    }

    private static boolean isValidBusinessTenant(String tenant) {
        return tenant != null && !"PLATFORM".equalsIgnoreCase(tenant) && TENANT_PATTERN.matcher(tenant).matches();
    }
}
