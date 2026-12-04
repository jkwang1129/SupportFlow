package io.supportflow.common.context;

import java.lang.ScopedValue.CallableOp;
import java.util.UUID;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 调用链上下文（{@link ScopedValue}，JDK 25 正式 API）。
 *
 * <p>一次请求一个号：前端发起时带上 {@code X-Request-Id} 与 W3C {@code traceparent}，
 * 网关补齐并透传，各 Java 服务写进日志（MDC）与响应头，调 AI 服务和写入 Outbox 时继续传递，
 * 让请求日志、Outbox、AI Runtime、OpenTelemetry 与 Langfuse 能通过同一条调用链串联。</p>
 *
 * <p>绑定只在 {@link #bind} 的作用域内有效：出了作用域自动失效，不需要（也没法）
 * 手动清理——ThreadLocal 时代"忘了 remove 就把上个请求的号带给下一个请求"这类问题
 * 从结构上消失。</p>
 *
 * <p>仍是"同一线程内有效"：异步线程读不到，要自己显式绑定（与租户上下文同一套约定）。</p>
 */
public final class TraceContext {

    /** 与 AI 服务、网关约定一致的请求头名 */
    public static final String HEADER_REQUEST_ID = "X-Request-Id";

    /** W3C Trace Context 标准请求头名 */
    public static final String HEADER_TRACEPARENT = "traceparent";

    /** 日志里的键名：logging pattern 里用 %X{traceId} 就能打出来 */
    public static final String MDC_KEY = "traceId";

    /** 日志里的 W3C traceparent 键名 */
    public static final String MDC_TRACEPARENT_KEY = "traceparent";

    private static final String ALL_ZERO_TRACE_ID = "00000000000000000000000000000000";
    private static final String ALL_ZERO_SPAN_ID = "0000000000000000";
    private static final Pattern TRACEPARENT_PATTERN =
            Pattern.compile("^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$");

    private static final ScopedValue<String> CURRENT = ScopedValue.newInstance();
    private static final ScopedValue<String> CURRENT_TRACEPARENT = ScopedValue.newInstance();

    private TraceContext() {
    }

    /** 当前调用链号；不在请求线程里时为 null */
    public static String get() {
        return CURRENT.isBound() ? CURRENT.get() : null;
    }

    /** 当前 W3C traceparent；不在请求线程里或未绑定时为 null */
    public static String getTraceParent() {
        return CURRENT_TRACEPARENT.isBound() ? CURRENT_TRACEPARENT.get() : null;
    }

    /** 没有就现生成一个（16 位十六进制，够短且不重复） */
    public static String getOrCreate() {
        String current = get();
        if (current != null && !current.isBlank()) {
            return current;
        }
        return newTraceId();
    }

    /** 没有合法 W3C traceparent 就现生成一个 */
    public static String getOrCreateTraceParent() {
        String current = getTraceParent();
        if (isValidTraceParent(current)) {
            return current.trim();
        }
        return newTraceParent();
    }

    /**
     * 绑定调用链号并执行 action。只给入口过滤器用，业务代码不要调。
     *
     * @param action 作用域内的逻辑；出了这个作用域号就不可见了
     */
    public static <R, X extends Throwable> R bind(String traceId, CallableOp<? extends R, X> action)
            throws X {
        return ScopedValue.where(CURRENT, traceId).call(action);
    }

    /** 同时绑定 X-Request-Id 与 W3C traceparent 并执行 action。 */
    public static <R, X extends Throwable> R bind(String traceId, String traceparent,
                                                  CallableOp<? extends R, X> action)
            throws X {
        if (traceparent == null || traceparent.isBlank()) {
            return ScopedValue.where(CURRENT, traceId).call(action);
        }
        return ScopedValue.where(CURRENT, traceId)
                .where(CURRENT_TRACEPARENT, traceparent.trim())
                .call(action);
    }

    public static boolean isValidTraceParent(String headerValue) {
        if (headerValue == null || headerValue.isBlank()) {
            return false;
        }
        String trimmed = headerValue.trim();
        Matcher matcher = TRACEPARENT_PATTERN.matcher(trimmed);
        if (!matcher.matches()) {
            return false;
        }
        return !ALL_ZERO_TRACE_ID.equals(matcher.group(1))
                && !ALL_ZERO_SPAN_ID.equals(matcher.group(2));
    }

    /** 解析并校验上游 W3C traceparent；缺失或非法时回退生成新根链路。 */
    public static String parseOrCreateTraceParent(String headerValue) {
        if (isValidTraceParent(headerValue)) {
            return headerValue.trim();
        }
        return newTraceParent();
    }

    /** 生成携带相同 trace_id 与 flags、新 span_id 的下游 W3C traceparent。 */
    public static String childTraceParent(String parentTraceParent) {
        if (!isValidTraceParent(parentTraceParent)) {
            return newTraceParent();
        }
        String trimmed = parentTraceParent.trim();
        String traceId = trimmed.substring(3, 35);
        String flags = trimmed.substring(53, 55);
        return "00-" + traceId + "-" + newSpanId() + "-" + flags;
    }

    public static String newTraceId() {
        return UUID.randomUUID().toString().replace("-", "").substring(0, 16);
    }

    public static String newTraceParent() {
        return "00-" + newW3cTraceId() + "-" + newSpanId() + "-01";
    }

    private static String newW3cTraceId() {
        String candidate;
        do {
            candidate = UUID.randomUUID().toString().replace("-", "");
        } while (ALL_ZERO_TRACE_ID.equals(candidate));
        return candidate;
    }

    private static String newSpanId() {
        String candidate;
        do {
            candidate = UUID.randomUUID().toString().replace("-", "").substring(0, 16);
        } while (ALL_ZERO_SPAN_ID.equals(candidate));
        return candidate;
    }
}
