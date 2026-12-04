# Multi-stage non-root build for SupportFlow Spring Boot microservices.
FROM public.ecr.aws/docker/library/maven:3.9-eclipse-temurin-25 AS build
WORKDIR /build
COPY . .
RUN --mount=type=cache,target=/root/.m2/repository mvn -B -DskipTests package

FROM eclipse-temurin:25-jre AS runtime
RUN groupadd -r -g 10001 supportflow \
    && useradd -r -u 10001 -g supportflow -d /app -s /sbin/nologin supportflow
ARG MODULE=supportflow-gateway
ARG SERVER_PORT=9090
ENV SERVER_PORT=${SERVER_PORT}

WORKDIR /app
RUN printf 'networkaddress.cache.ttl=2\nnetworkaddress.cache.negative.ttl=0\n' > /app/container.security
COPY --from=build --chown=10001:10001 /build/${MODULE}/target/*-SNAPSHOT.jar /app/app.jar
USER 10001:10001
EXPOSE ${SERVER_PORT}

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD ["bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/$SERVER_PORT && printf 'GET /actuator/health/readiness HTTP/1.0\\r\\nHost: localhost\\r\\n\\r\\n' >&3 && read -r _ status _ <&3 && test \"$status\" = 200"]

ENTRYPOINT ["java", "-Djava.security.properties=/app/container.security", "-XX:MaxRAMPercentage=75.0", "-jar", "/app/app.jar"]
