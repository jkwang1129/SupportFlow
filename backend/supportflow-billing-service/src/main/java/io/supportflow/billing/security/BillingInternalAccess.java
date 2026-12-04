package io.supportflow.billing.security;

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
 * Enforces signed service-to-service authorization on {@code /api/billing/internal/**}
 * (excluding {@code /api/billing/internal/usage/**} which uses {@code UsageBatchCredential}).
 */
@Configuration
public class BillingInternalAccess implements WebMvcConfigurer {

    private final InternalServiceAccessInterceptor interceptor;

    public BillingInternalAccess(@Value("${SUPPORTFLOW_BILLING_TENANT_SECRET:}") String tenantSecret, Environment environment) {
        this.interceptor = new InternalServiceAccessInterceptor(
                "billing",
                Map.of("TENANT", tenantSecret),
                InternalReplayCache.configured(environment),
                Set.of("/api/billing/internal/usage/"), environment::getProperty
        );
    }

    @Bean
    public FilterRegistrationBean<InternalBodyHashFilter> billingInternalBodyHashFilter() {
        var registration = new FilterRegistrationBean<>(new InternalBodyHashFilter());
        registration.setOrder(Ordered.HIGHEST_PRECEDENCE + 10);
        registration.addUrlPatterns("/api/billing/internal/*");
        return registration;
    }

    @Override
    public void addInterceptors(InterceptorRegistry registry) {
        registry.addInterceptor(interceptor).addPathPatterns("/api/billing/internal/**");
    }
}
