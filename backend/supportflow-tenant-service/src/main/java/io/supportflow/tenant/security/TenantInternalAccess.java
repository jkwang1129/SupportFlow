package io.supportflow.tenant.security;

import io.supportflow.common.auth.InternalBodyHashFilter;
import io.supportflow.common.auth.InternalReplayCache;
import io.supportflow.common.auth.InternalServiceAccessInterceptor;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.web.servlet.FilterRegistrationBean;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.env.Environment;
import org.springframework.core.Ordered;
import org.springframework.web.servlet.config.annotation.InterceptorRegistry;
import org.springframework.web.servlet.config.annotation.WebMvcConfigurer;

import java.util.Map;
import java.util.Set;

/**
 * Enforces signed service-to-service authorization on {@code /api/tenant/internal/**}.
 */
@Configuration
public class TenantInternalAccess implements WebMvcConfigurer {

    private final InternalServiceAccessInterceptor interceptor;

    public TenantInternalAccess(
            @Value("${SUPPORTFLOW_TENANT_BILLING_SECRET:}") String billingSecret,
            @Value("${SUPPORTFLOW_TENANT_CUSTOMER_SECRET:}") String customerSecret,
            @Value("${SUPPORTFLOW_TENANT_GATEWAY_SECRET:}") String gatewaySecret,
            @Value("${SUPPORTFLOW_TENANT_USER_SECRET:}") String userSecret,
            Environment environment
    ) {
        this.interceptor = new InternalServiceAccessInterceptor(
                "tenant",
                Map.of(
                        "BILLING", billingSecret,
                        "CUSTOMER", customerSecret,
                        "GATEWAY", gatewaySecret,
                        "USER", userSecret
                ),
                InternalReplayCache.configured(environment),
                Set.of(), environment::getProperty
        );
    }

    @Bean
    public FilterRegistrationBean<InternalBodyHashFilter> tenantInternalBodyHashFilter() {
        var registration = new FilterRegistrationBean<>(new InternalBodyHashFilter());
        registration.setOrder(Ordered.HIGHEST_PRECEDENCE + 10);
        registration.addUrlPatterns("/api/tenant/internal/*");
        return registration;
    }

    @Override
    public void addInterceptors(InterceptorRegistry registry) {
        registry.addInterceptor(interceptor).addPathPatterns("/api/tenant/internal/**");
    }
}
