package io.supportflow.common.auth;

import java.lang.annotation.ElementType;
import java.lang.annotation.Retention;
import java.lang.annotation.RetentionPolicy;
import java.lang.annotation.Target;

/**
 * Declares explicit caller allowlist, operation scope, tenant boundary, and replay policy
 * for an internal service controller endpoint.
 */
@Target({ElementType.METHOD, ElementType.TYPE})
@Retention(RetentionPolicy.RUNTIME)
public @interface InternalServiceEndpoint {

    String target();

    String[] callers();

    String scope();

    boolean tenantScoped() default true;

    boolean replayProtected() default false;
}
