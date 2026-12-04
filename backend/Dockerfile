# Multi-stage non-root build for SupportFlow Spring Boot microservices.
FROM public.ecr.aws/docker/library/maven:3.9-eclipse-temurin-25 AS build
ARG MODULE=supportflow-gateway
WORKDIR /build

COPY pom.xml ./pom.xml
COPY supportflow-common/pom.xml ./supportflow-common/pom.xml
COPY supportflow-gateway/pom.xml ./supportflow-gateway/pom.xml
COPY supportflow-user-service/pom.xml ./supportflow-user-service/pom.xml
COPY supportflow-tenant-service/pom.xml ./supportflow-tenant-service/pom.xml
COPY supportflow-customer-service/pom.xml ./supportflow-customer-service/pom.xml
COPY supportflow-realtime-service/pom.xml ./supportflow-realtime-service/pom.xml
COPY supportflow-billing-service/pom.xml ./supportflow-billing-service/pom.xml
COPY supportflow-ops-service/pom.xml ./supportflow-ops-service/pom.xml

RUN mvn -B -pl "${MODULE}" -am dependency:go-offline

COPY supportflow-common/src ./supportflow-common/src
COPY ${MODULE}/src ./${MODULE}/src
# Gateway depends on common; customer/user/tenant/billing/ops/realtime also depend only on common.
RUN mvn -B -pl "${MODULE}" -am -DskipTests package \
    && cp "${MODULE}/target/"*-SNAPSHOT.jar /build/app.jar

FROM eclipse-temurin:25-jre AS runtime
ARG SERVER_PORT=9090
ENV SERVER_PORT=${SERVER_PORT}
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -r -g 10001 supportflow \
    && useradd -r -u 10001 -g supportflow -d /app -s /sbin/nologin supportflow

WORKDIR /app
COPY --from=build --chown=10001:10001 /build/app.jar /app/app.jar
USER 10001:10001
EXPOSE ${SERVER_PORT}

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD curl -fsS "http://127.0.0.1:${SERVER_PORT}/actuator/health/readiness" || exit 1

ENTRYPOINT ["java", "-XX:MaxRAMPercentage=75.0", "-jar", "/app/app.jar"]
