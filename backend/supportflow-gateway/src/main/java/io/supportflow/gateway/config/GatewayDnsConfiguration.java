package io.supportflow.gateway.config;

import java.time.Duration;

import org.springframework.cloud.gateway.config.HttpClientCustomizer;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

@Configuration(proxyBeanMethods = false)
class GatewayDnsConfiguration {
    @Bean
    HttpClientCustomizer boundedDnsCache() {
        return client -> client.resolver(resolver -> resolver
                .cacheMaxTimeToLive(Duration.ofSeconds(2))
                .cacheNegativeTimeToLive(Duration.ZERO));
    }
}
