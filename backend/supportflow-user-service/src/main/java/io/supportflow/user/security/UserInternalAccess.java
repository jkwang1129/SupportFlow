package io.supportflow.user.security;

import io.supportflow.common.auth.InternalBodyHashFilter;
import io.supportflow.common.auth.InternalReplayCache;
import io.supportflow.common.auth.InternalServiceAccessInterceptor;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.web.servlet.FilterRegistrationBean;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.Ordered;
import org.springframework.web.servlet.config.annotation.InterceptorRegistry;
import org.springframework.web.servlet.config.annotation.WebMvcConfigurer;

import java.util.Map;
import java.util.Set;

/**
 * Enforces signed service-to-service authorization on {@code /api/user/internal/**}.
 */
@Configuration
public class UserInternalAccess implements WebMvcConfigurer {

    private final InternalServiceAccessInterceptor interceptor;

    public UserInternalAccess(
            @Value("${SUPPORTFLOW_USER_TENANT_SECRET:}") String tenantSecret,
            @Value("${SUPPORTFLOW_USER_CUSTOMER_SECRET:}") String customerSecret
    ) {
        this.interceptor = new InternalServiceAccessInterceptor(
                "user",
                Map.of(
                        "TENANT", tenantSecret,
                        "CUSTOMER", customerSecret
                ),
                new InternalReplayCache(),
                Set.of()
        );
    }

    @Bean
    public FilterRegistrationBean<InternalBodyHashFilter> userInternalBodyHashFilter() {
        var registration = new FilterRegistrationBean<>(new InternalBodyHashFilter());
        registration.setOrder(Ordered.HIGHEST_PRECEDENCE + 10);
        registration.addUrlPatterns("/api/user/internal/*");
        return registration;
    }

    @Override
    public void addInterceptors(InterceptorRegistry registry) {
        registry.addInterceptor(interceptor).addPathPatterns("/api/user/internal/**");
    }
}
