package io.supportflow.ops.security;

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
 * Enforces signed service-to-service authorization on {@code /api/ops/internal/**}.
 */
@Configuration
public class OpsInternalAccess implements WebMvcConfigurer {

    private final InternalServiceAccessInterceptor interceptor;

    public OpsInternalAccess(
            @Value("${SUPPORTFLOW_OPS_USER_SECRET:}") String userSecret,
            @Value("${SUPPORTFLOW_OPS_TENANT_SECRET:}") String tenantSecret,
            @Value("${SUPPORTFLOW_OPS_CUSTOMER_SECRET:}") String customerSecret,
            @Value("${SUPPORTFLOW_OPS_BILLING_SECRET:}") String billingSecret,
            @Value("${SUPPORTFLOW_OPS_GATEWAY_SECRET:}") String gatewaySecret,
            @Value("${SUPPORTFLOW_OPS_OPS_SECRET:}") String opsSecret,
            Environment environment
    ) {
        this.interceptor = new InternalServiceAccessInterceptor(
                "ops",
                Map.of(
                        "USER", userSecret,
                        "TENANT", tenantSecret,
                        "CUSTOMER", customerSecret,
                        "BILLING", billingSecret,
                        "GATEWAY", gatewaySecret,
                        "OPS", opsSecret
                ),
                InternalReplayCache.configured(environment),
                Set.of(), environment::getProperty
        );
    }

    @Bean
    public FilterRegistrationBean<InternalBodyHashFilter> opsInternalBodyHashFilter() {
        var registration = new FilterRegistrationBean<>(new InternalBodyHashFilter());
        registration.setOrder(Ordered.HIGHEST_PRECEDENCE + 10);
        registration.addUrlPatterns("/api/ops/internal/*");
        return registration;
    }

    @Override
    public void addInterceptors(InterceptorRegistry registry) {
        registry.addInterceptor(interceptor).addPathPatterns("/api/ops/internal/**");
    }
}
