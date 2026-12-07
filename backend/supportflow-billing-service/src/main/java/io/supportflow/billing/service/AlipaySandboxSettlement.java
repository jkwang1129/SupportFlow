package io.supportflow.billing.service;

import com.baomidou.mybatisplus.core.toolkit.Wrappers;
import io.supportflow.billing.entity.BillingOrder;
import io.supportflow.billing.entity.PaymentRecord;
import io.supportflow.billing.entity.Plan;
import io.supportflow.billing.mapper.BillingOrderMapper;
import io.supportflow.billing.mapper.PaymentRecordMapper;
import io.supportflow.billing.mapper.PlanMapper;
import io.supportflow.common.billing.PaidPlanActivation;
import io.supportflow.common.exception.BizException;
import io.supportflow.common.id.SnowflakeIdGenerator;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import tools.jackson.databind.ObjectMapper;

import java.math.BigDecimal;
import java.time.Instant;
import java.time.LocalDateTime;
import java.time.ZoneId;
import java.time.ZoneOffset;
import java.time.temporal.ChronoUnit;

@Service
public class AlipaySandboxSettlement {
    private static final String OPERATOR = "alipay-sandbox";
    private static final RowMapper<Binding> BINDING = (row, index) -> new Binding(row.getLong("billing_order_id"),
            row.getString("merchant_order_no"), row.getString("app_id"), row.getString("seller_id"),
            row.getString("qr_code"), row.getString("provider_trade_no"), row.getString("delivery_outcome"));

    private final BillingOrderMapper orders;
    private final PlanMapper plans;
    private final PaymentRecordMapper payments;
    private final SnowflakeIdGenerator ids;
    private final JdbcTemplate jdbc;
    private final ObjectMapper json;

    public AlipaySandboxSettlement(BillingOrderMapper orders, PlanMapper plans, PaymentRecordMapper payments,
                                   SnowflakeIdGenerator ids, JdbcTemplate jdbc, ObjectMapper json) {
        this.orders = orders;
        this.plans = plans;
        this.payments = payments;
        this.ids = ids;
        this.jdbc = jdbc;
        this.json = json;
    }

    @Transactional
    public Checkout reserve(String tenantCode, String orderNo, String appId, String sellerId) {
        BillingOrder order = requireOrder(orders.selectOne(Wrappers.<BillingOrder>lambdaQuery()
                .eq(BillingOrder::getTenantCode, tenantCode)
                .eq(BillingOrder::getOrderNo, orderNo)
                .eq(BillingOrder::getDeleted, false)
                .last("FOR UPDATE")));
        Binding existing = findByOrderId(order.getId());
        if (existing != null) {
            if (!existing.appId().equals(appId) || !existing.sellerId().equals(sellerId)) {
                throw new BizException(40901, "订单所属沙箱商户配置已变更，请联系平台核对");
            }
            return new Checkout(order.getOrderNo(), order.getAmount(), order.getStatus(), existing);
        }
        if (order.getStatus() != 1 || order.getAmount().signum() <= 0) {
            throw new BizException(40901, "仅待支付的付费订单可开通支付宝收款");
        }

        String merchantOrderNo = "SFTEST" + order.getId();
        jdbc.update("""
                INSERT INTO public.alipay_sandbox_order(billing_order_id, merchant_order_no, app_id, seller_id)
                VALUES (?, ?, ?, ?)
                """, order.getId(), merchantOrderNo, appId, sellerId);
        order.setPayMethod(PaymentRecordService.METHOD_ALIPAY);
        order.setUpdateTime(LocalDateTime.now());
        orders.updateById(order);
        return new Checkout(order.getOrderNo(), order.getAmount(), order.getStatus(),
                new Binding(order.getId(), merchantOrderNo, appId, sellerId, null, null, null));
    }

    public Checkout checkout(String tenantCode, String orderNo) {
        BillingOrder order = requireOrder(orders.selectOne(Wrappers.<BillingOrder>lambdaQuery()
                .eq(BillingOrder::getTenantCode, tenantCode)
                .eq(BillingOrder::getOrderNo, orderNo)
                .eq(BillingOrder::getDeleted, false)));
        Binding binding = findByOrderId(order.getId());
        if (binding == null) {
            throw new BizException(40401, "该订单尚未受理支付宝收款");
        }
        return new Checkout(order.getOrderNo(), order.getAmount(), order.getStatus(), binding);
    }

    public void saveQrCode(long orderId, String qrCode) {
        jdbc.update("""
                UPDATE public.alipay_sandbox_order SET qr_code = ?
                WHERE billing_order_id = ? AND qr_code IS NULL AND provider_trade_no IS NULL
                """, qrCode, orderId);
    }

    /** Called after verification of an Alipay notification or an authenticated query response. */
    @Transactional
    public void confirm(ConfirmedTrade trade) {
        Binding match = jdbc.query("""
                SELECT * FROM public.alipay_sandbox_order WHERE merchant_order_no = ?
                """, BINDING, trade.merchantOrderNo()).stream().findFirst().orElse(null);
        if (match == null || !match.appId().equals(trade.appId()) || !match.sellerId().equals(trade.sellerId())) {
            throw new BizException(40901, "支付宝沙箱商户或订单不匹配");
        }
        BillingOrder order = requireOrder(orders.selectOne(Wrappers.<BillingOrder>lambdaQuery()
                .eq(BillingOrder::getId, match.orderId())
                .eq(BillingOrder::getDeleted, false)
                .last("FOR UPDATE")));
        if (trade.amount() == null || order.getAmount().signum() <= 0
                || order.getAmount().compareTo(trade.amount()) != 0 || trade.providerTradeNo() == null
                || !trade.providerTradeNo().matches("[0-9]{16,64}") || trade.paidAt() == null
                || trade.paidAt().isAfter(Instant.now().plusSeconds(60))) {
            throw new BizException(40901, "支付宝沙箱收款与订单不匹配");
        }
        Binding binding = findByOrderId(order.getId());
        if (order.getStatus() == 2 && trade.providerTradeNo().equals(binding.providerTradeNo())) {
            return;
        }
        if (order.getStatus() != 1 || !Integer.valueOf(PaymentRecordService.METHOD_ALIPAY).equals(order.getPayMethod())) {
            throw new BizException(40901, "订单状态不能确认支付宝收款");
        }
        Plan plan = plans.selectById(order.getPlanId());
        if (plan == null) {
            throw new BizException(40901, "订单套餐不可用，请核对后重试");
        }
        var quota = BillingService.quotaOf(plan);
        Instant paidAt = trade.paidAt().truncatedTo(ChronoUnit.MICROS);
        var activation = new PaidPlanActivation(order.getId(), paidAt, order.getPlanId(), plan.getPlanName(),
                order.getCycle(), order.getAmount(), quota.qpsLimit(), quota.dailyRequestLimit(),
                quota.dailySessionLimit(), quota.aiDailyLimit());
        LocalDateTime recorded = LocalDateTime.now();
        LocalDateTime paidTime = LocalDateTime.ofInstant(paidAt, ZoneId.systemDefault());
        payments.insert(PaymentRecord.builder().id(ids.nextId()).tenantCode(order.getTenantCode())
                .orderId(order.getId()).bizType((short) PaymentRecordService.BIZ_ORDER).bizNo(order.getOrderNo())
                .payNo(trade.providerTradeNo()).payMethod("ALIPAY")
                .payMethodCode((short) PaymentRecordService.METHOD_ALIPAY).amount(order.getAmount()).status((short) 2)
                .payTime(paidTime).createTime(recorded).creator(OPERATOR).build());
        order.setStatus(2);
        order.setPayTime(paidTime);
        order.setUpdateTime(recorded);
        order.setEditor(OPERATOR);
        orders.updateById(order);
        jdbc.update("""
                UPDATE public.alipay_sandbox_order SET provider_trade_no = ?, paid_at = ?,
                    activation_payload = CAST(? AS jsonb), next_delivery_at = CURRENT_TIMESTAMP
                WHERE billing_order_id = ?
                """, trade.providerTradeNo(), paidAt.atOffset(ZoneOffset.UTC), json.writeValueAsString(activation), order.getId());
    }

    private Binding findByOrderId(long id) {
        return jdbc.query("""
                SELECT * FROM public.alipay_sandbox_order WHERE billing_order_id = ?
                """, BINDING, id).stream().findFirst().orElse(null);
    }

    private static BillingOrder requireOrder(BillingOrder order) {
        if (order == null) {
            throw new BizException(40401, "订单不存在");
        }
        return order;
    }

    public record Binding(long orderId, String merchantOrderNo, String appId, String sellerId, String qrCode,
                          String providerTradeNo, String deliveryOutcome) {
    }

    public record Checkout(String orderNo, BigDecimal amount, int orderStatus, Binding binding) {
    }

    public record ConfirmedTrade(String merchantOrderNo, String appId, String sellerId, String providerTradeNo,
                                 BigDecimal amount, Instant paidAt) {
    }
}
