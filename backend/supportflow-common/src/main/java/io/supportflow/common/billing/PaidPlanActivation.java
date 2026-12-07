package io.supportflow.common.billing;

import java.math.BigDecimal;
import java.time.Instant;

/** Immutable settlement data sent by billing when delivering a paid order. */
public record PaidPlanActivation(long billingOrderId, Instant paidAt, long planId, String planName,
                                 int cycle, BigDecimal amount, int qpsLimit, int dailyRequestLimit,
                                 int dailySessionLimit, int aiDailyLimit) {
}
