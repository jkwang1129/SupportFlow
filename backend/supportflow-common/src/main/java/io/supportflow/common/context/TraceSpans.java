package io.supportflow.common.context;

import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.api.trace.SpanContext;
import io.opentelemetry.api.trace.SpanKind;
import io.opentelemetry.api.trace.StatusCode;
import io.opentelemetry.api.trace.TraceFlags;
import io.opentelemetry.api.trace.TraceState;
import io.opentelemetry.api.trace.Tracer;
import io.opentelemetry.context.Context;
import io.opentelemetry.exporter.otlp.http.trace.OtlpHttpSpanExporter;
import io.opentelemetry.sdk.resources.Resource;
import io.opentelemetry.sdk.trace.SdkTracerProvider;
import io.opentelemetry.sdk.trace.export.BatchSpanProcessor;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

import java.time.Duration;

/** Exports fixed-name spans without URLs, keys, message text or exception details. */
public final class TraceSpans implements AutoCloseable {
    private static final TraceSpans DISABLED = new TraceSpans(null, null);

    private final Tracer tracer;
    private final SdkTracerProvider provider;

    private TraceSpans(Tracer tracer, SdkTracerProvider provider) {
        this.tracer = tracer;
        this.provider = provider;
    }

    public static TraceSpans disabled() {
        return DISABLED;
    }

    public Operation start(String name, SpanKind kind, String upstream) {
        if (tracer == null) {
            return new Operation(Span.getInvalid());
        }
        var builder = tracer.spanBuilder(name).setSpanKind(kind);
        if (TraceContext.isValidTraceParent(upstream)) {
            String header = upstream.trim();
            var parent = SpanContext.createFromRemoteParent(header.substring(3, 35), header.substring(36, 52),
                    TraceFlags.fromHex(header, 53), TraceState.getDefault());
            builder.setParent(Context.root().with(Span.wrap(parent)));
        } else {
            builder.setNoParent();
        }
        return new Operation(builder.startSpan());
    }

    @Override
    public void close() {
        if (provider != null) {
            provider.close();
        }
    }

    public record Operation(Span span) implements AutoCloseable {
        public String traceparent() {
            var identity = span.getSpanContext();
            if (!identity.isValid()) {
                return null;
            }
            return "00-" + identity.getTraceId() + "-" + identity.getSpanId() + "-" + identity.getTraceFlags().asHex();
        }

        public void responseStatus(int status) {
            span.setAttribute("http.response.status_code", status);
            if (status >= 500) {
                failure();
            }
        }

        public void failure() {
            span.setStatus(StatusCode.ERROR);
        }

        @Override
        public void close() {
            span.end();
        }
    }

    @Configuration(proxyBeanMethods = false)
    static class ConfigurationForExport {
        @Bean(destroyMethod = "close")
        TraceSpans traceSpans(@Value("${SUPPORTFLOW_OTEL_TRACES_ENDPOINT:}") String endpoint,
                             @Value("${spring.application.name:supportflow-java}") String service) {
            if (endpoint.isBlank()) {
                return disabled();
            }
            var exporter = OtlpHttpSpanExporter.builder().setEndpoint(endpoint.trim())
                    .setTimeout(Duration.ofSeconds(2)).build();
            var processor = BatchSpanProcessor.builder(exporter).setMaxQueueSize(512).setMaxExportBatchSize(64)
                    .setScheduleDelay(Duration.ofMillis(500)).setExporterTimeout(Duration.ofSeconds(2)).build();
            var provider = SdkTracerProvider.builder()
                    .setResource(Resource.create(Attributes.of(AttributeKey.stringKey("service.name"), service)))
                    .addSpanProcessor(processor).build();
            return new TraceSpans(provider.get("io.supportflow"), provider);
        }
    }
}
