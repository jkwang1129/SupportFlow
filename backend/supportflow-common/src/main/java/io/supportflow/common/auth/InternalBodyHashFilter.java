package io.supportflow.common.auth;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ReadListener;
import jakarta.servlet.ServletException;
import jakarta.servlet.ServletInputStream;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletRequestWrapper;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.web.filter.OncePerRequestFilter;

import java.io.BufferedReader;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.Set;

/**
 * Buffers bounded request bodies for {@code /api/{service}/internal/**} endpoints so
 * {@link InternalServiceAccessInterceptor} can verify exact SHA-256 body digests without
 * breaking Spring MVC {@code @RequestBody} deserialization.
 */
public class InternalBodyHashFilter extends OncePerRequestFilter {

    public static final String CACHED_BODY_ATTRIBUTE = InternalBodyHashFilter.class.getName() + ".BODY";
    public static final int DEFAULT_MAX_BYTES = 1024 * 1024; // 1 MiB

    private static final Set<String> EXCLUDED_PREFIXES = Set.of(
            "/api/customer/internal/",
            "/api/billing/internal/usage/",
            "/api/realtime/internal/ticket-notices/"
    );

    private final int maxBytes;

    public InternalBodyHashFilter() {
        this(DEFAULT_MAX_BYTES);
    }

    public InternalBodyHashFilter(int maxBytes) {
        this.maxBytes = maxBytes;
    }

    @Override
    protected boolean shouldNotFilter(HttpServletRequest request) {
        String path = request.getRequestURI();
        if (path == null || !path.startsWith("/api/") || !path.contains("/internal/")) {
            return true;
        }
        for (String excluded : EXCLUDED_PREFIXES) {
            if (path.startsWith(excluded)) {
                return true;
            }
        }
        return false;
    }

    @Override
    protected void doFilterInternal(
            HttpServletRequest request,
            HttpServletResponse response,
            FilterChain filterChain
    ) throws ServletException, IOException {
        byte[] body;
        try {
            body = readBounded(request.getInputStream(), maxBytes);
        } catch (BodyTooLargeException e) {
            response.setStatus(HttpServletResponse.SC_REQUEST_ENTITY_TOO_LARGE);
            return;
        }
        request.setAttribute(CACHED_BODY_ATTRIBUTE, body);
        filterChain.doFilter(new CachedBodyRequestWrapper(request, body), response);
    }

    private static byte[] readBounded(InputStream input, int maxBytes) throws IOException {
        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        byte[] chunk = new byte[4096];
        int total = 0;
        int read;
        while ((read = input.read(chunk)) != -1) {
            total += read;
            if (total > maxBytes) {
                throw new BodyTooLargeException();
            }
            buffer.write(chunk, 0, read);
        }
        return buffer.toByteArray();
    }

    private static final class BodyTooLargeException extends RuntimeException {
    }

    private static final class CachedBodyRequestWrapper extends HttpServletRequestWrapper {

        private final byte[] body;

        CachedBodyRequestWrapper(HttpServletRequest request, byte[] body) {
            super(request);
            this.body = body;
        }

        @Override
        public ServletInputStream getInputStream() {
            ByteArrayInputStream bais = new ByteArrayInputStream(body);
            return new ServletInputStream() {
                @Override
                public boolean isFinished() {
                    return bais.available() == 0;
                }

                @Override
                public boolean isReady() {
                    return true;
                }

                @Override
                public void setReadListener(ReadListener readListener) {
                    // Not used for synchronous servlet reads
                }

                @Override
                public int read() {
                    return bais.read();
                }
            };
        }

        @Override
        public BufferedReader getReader() {
            String enc = getCharacterEncoding();
            var charset = enc == null ? StandardCharsets.UTF_8 : java.nio.charset.Charset.forName(enc);
            return new BufferedReader(new InputStreamReader(getInputStream(), charset));
        }
    }
}
