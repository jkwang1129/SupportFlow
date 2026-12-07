package io.supportflow.billing.service;

import io.supportflow.billing.internal.TenantPlanClient;
import io.supportflow.common.billing.PaidPlanActivation;
import io.supportflow.common.billing.PaidPlanReceipt;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import tools.jackson.databind.ObjectMapper;

import java.util.Optional;

@Component
public class PaidPlanDelivery {
    private static final Logger log = LoggerFactory.getLogger(PaidPlanDelivery.class);

    private final JdbcTemplate jdbc;
    private final ObjectMapper json;
    private final TenantPlanClient tenantPlans;

    public PaidPlanDelivery(JdbcTemplate jdbc, ObjectMapper json, TenantPlanClient tenantPlans) {
        this.jdbc = jdbc;
        this.json = json;
        this.tenantPlans = tenantPlans;
    }

    @Scheduled(fixedDelayString = "${supportflow.billing.paid-plan-delivery-delay-ms:2000}")
    public void deliverDue() {
        for (int attempt = 0; attempt < 8; attempt++) {
            Optional<Delivery> due = claimDue();
            if (due.isEmpty()) {
                return;
            }
            deliver(due.get());
        }
    }

    private Optional<Delivery> claimDue() {
        return jdbc.query("""
                WITH due AS (
                    SELECT billing_order_id FROM public.alipay_sandbox_order
                    WHERE next_delivery_at <= CURRENT_TIMESTAMP
                    ORDER BY next_delivery_at, billing_order_id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE public.alipay_sandbox_order AS payment
                SET next_delivery_at = CURRENT_TIMESTAMP + INTERVAL '1 minute',
                    delivery_attempts = delivery_attempts + 1
                FROM due JOIN public.billing_order AS orders ON orders.id = due.billing_order_id
                WHERE payment.billing_order_id = due.billing_order_id
                RETURNING payment.billing_order_id, orders.tenant_code, payment.delivery_attempts,
                          payment.activation_payload::text
                """, (row, index) -> new Delivery(row.getLong(1), row.getString(2), row.getLong(3), row.getString(4)))
                .stream().findFirst();
    }

    private void deliver(Delivery work) {
        Optional<PaidPlanReceipt> receipt;
        try {
            var activation = json.readValue(work.payload(), PaidPlanActivation.class);
            if (activation.billingOrderId() != work.orderId()) {
                throw new IllegalStateException("Paid plan delivery does not match its billing order");
            }
            receipt = tenantPlans.applyPaidPlan(work.tenantCode(), activation);
        } catch (RuntimeException e) {
            log.warn("Could not deliver paid plan orderId={} error={}", work.orderId(), e.getClass().getSimpleName());
            receipt = Optional.empty();
        }

        if (receipt.isPresent()) {
            jdbc.update("""
                    UPDATE public.alipay_sandbox_order SET delivery_outcome = ?, next_delivery_at = NULL
                    WHERE billing_order_id = ? AND delivery_attempts = ? AND next_delivery_at IS NOT NULL
                    """, receipt.get().outcome().name(), work.orderId(), work.attempt());
        } else {
            long delaySeconds = Math.min(300, 5L << Math.min(work.attempt() - 1, 6));
            jdbc.update("""
                    UPDATE public.alipay_sandbox_order SET next_delivery_at = CURRENT_TIMESTAMP + ? * INTERVAL '1 second'
                    WHERE billing_order_id = ? AND delivery_attempts = ? AND next_delivery_at IS NOT NULL
                    """, delaySeconds, work.orderId(), work.attempt());
        }
    }

    private record Delivery(long orderId, String tenantCode, long attempt, String payload) {}
}
