package io.supportflow.billing.service;

import io.supportflow.billing.entity.BillingOrder;
import io.supportflow.billing.entity.Plan;
import io.supportflow.billing.internal.TenantPlanClient;
import io.supportflow.billing.mapper.BillingMapper;
import io.supportflow.billing.mapper.BillingOrderMapper;
import io.supportflow.billing.mapper.BillingStatementMapper;
import io.supportflow.billing.mapper.PlanMapper;
import io.supportflow.common.audit.AuditLogClient;
import io.supportflow.common.exception.BizException;
import io.supportflow.common.id.SnowflakeIdGenerator;
import org.junit.jupiter.api.Test;

import java.math.BigDecimal;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

class BillingPaymentBoundaryTest {
    private final BillingOrderMapper orders = mock(BillingOrderMapper.class);
    private final PlanMapper plans = mock(PlanMapper.class);
    private final TenantPlanClient tenantPlans = mock(TenantPlanClient.class);
    private final PlatformBillingSettingsService settings = mock(PlatformBillingSettingsService.class);
    private final PaymentRecordService payments = mock(PaymentRecordService.class);
    private final BillingService billing = new BillingService(mock(BillingMapper.class),
            mock(BillingStatementMapper.class), orders, plans, mock(UsageMeterService.class),
            tenantPlans, mock(SnowflakeIdGenerator.class), mock(AuditLogClient.class), settings, payments);

    @Test
    void tenantConfirmationCannotSettlePaidOrdersWithoutSimulation() {
        existingOrder(new BigDecimal("49.00"), 1);

        for (int method : new int[]{1, 2, 3}) {
            assertEquals(40302, assertThrows(BizException.class, () -> confirm(method, false)).getCode());
        }
        verifyNoSettlement();
    }

    @Test
    void platformUsesBankConfirmationForPaidOrdersAndNeedsTheChannelEnabled() {
        BillingOrder order = existingOrder(new BigDecimal("49.00"), 1);

        assertEquals(40302, assertThrows(BizException.class, () -> confirm(1, true)).getCode());
        assertEquals(40302, assertThrows(BizException.class, () -> confirm(3, true)).getCode());
        verifyNoSettlement();

        when(settings.channelEnabled(3)).thenReturn(true);
        planExists();
        confirm(3, true);

        assertEquals(2, order.getStatus());
        assertEquals(3, order.getPayMethod());
        verify(orders).updateById(order);
        verify(payments).recordOrder("TENANT_A", 1L, "ORDER_1", 3, order.getAmount(), null, "Operator");
    }

    @Test
    void freeOrderWorksWithPaymentChannelsDisabled() {
        BillingOrder order = existingOrder(BigDecimal.ZERO, 1);
        planExists();

        confirm(3, false);

        assertEquals(2, order.getStatus());
        verify(orders).updateById(order);
        verifyNoInteractions(settings);
    }

    @Test
    void confirmationCannotOverrideThePlanOrCycleAndCannotSettleTwice() {
        BillingOrder order = existingOrder(BigDecimal.ZERO, 1);

        assertEquals(40901, assertThrows(BizException.class, () -> billing.payOrder(
                "TENANT_A", "ORDER_1", 8L, 2, 3, null, "Operator", false)).getCode());
        assertEquals(40901, assertThrows(BizException.class, () -> billing.payOrder(
                "TENANT_A", "ORDER_1", 7L, 1, 3, null, "Operator", false)).getCode());
        order.setStatus(2);
        assertEquals(40901, assertThrows(BizException.class, () -> confirm(3, false)).getCode());
        verifyNoSettlement();
    }

    @Test
    void explicitlyEnabledSimulationStillChecksTheChannel() {
        BillingOrder order = existingOrder(new BigDecimal("49.00"), 1);
        when(settings.simulatedPaymentsEnabled()).thenReturn(true);
        when(settings.channelEnabled(1)).thenReturn(true);
        planExists();

        confirm(1, false);

        assertEquals(2, order.getStatus());
        assertEquals(1, order.getPayMethod());
        verify(orders).updateById(order);
    }

    @Test
    void reservedAlipayOrderCanOnlyBeSettledByItsProvider() {
        BillingOrder order = existingOrder(new BigDecimal("49.00"), 1);
        order.setPayMethod(1);
        when(settings.simulatedPaymentsEnabled()).thenReturn(true);

        assertEquals(40901, assertThrows(BizException.class, () -> confirm(1, false)).getCode());
        assertEquals(40901, assertThrows(BizException.class, () -> confirm(3, true)).getCode());
        verifyNoSettlement();
    }

    private void confirm(int method, boolean platform) {
        billing.payOrder("TENANT_A", "ORDER_1", 7L, 2, method, null, "Operator", platform);
    }

    private BillingOrder existingOrder(BigDecimal amount, int status) {
        BillingOrder order = BillingOrder.builder().id(1L).orderNo("ORDER_1").tenantCode("TENANT_A")
                .planId(7L).cycle(2).amount(amount).status(status).build();
        when(orders.selectOne(any())).thenReturn(order);
        return order;
    }

    private void planExists() {
        Plan plan = new Plan();
        plan.setId(7L);
        plan.setPlanName("Plan");
        when(plans.selectById(7L)).thenReturn(plan);
    }

    private void verifyNoSettlement() {
        verify(orders, never()).updateById(any(BillingOrder.class));
        verifyNoInteractions(plans, tenantPlans, payments);
    }
}
