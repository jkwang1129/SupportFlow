package io.supportflow.billing.service;

import io.supportflow.billing.entity.Plan;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;

class BillingQuotaCalculationTest {

    @Test
    void convertsMonthlySessionAndAiQuotasToDailyLimitsWithout30xInflation() {
        Plan pro = new Plan();
        pro.setQuotaRobotSessions(3000);
        pro.setQuotaAiCalls(900);
        pro.setQuotaSeats(20);

        BillingService.PlanQuota quota = BillingService.quotaOf(pro);
        assertEquals(100, quota.dailySessionLimit());
        assertEquals(30, quota.aiDailyLimit());
        assertEquals(30000, quota.dailyRequestLimit());
    }

    @Test
    void enforcesFloorTenForSmallPositiveMonthlyQuotasAndZeroForDisabled() {
        Plan small = new Plan();
        small.setQuotaRobotSessions(60);
        small.setQuotaAiCalls(100);
        BillingService.PlanQuota smallQuota = BillingService.quotaOf(small);
        assertEquals(10, smallQuota.dailySessionLimit());
        assertEquals(10, smallQuota.aiDailyLimit());

        Plan zero = new Plan();
        zero.setQuotaRobotSessions(0);
        zero.setQuotaAiCalls(0);
        BillingService.PlanQuota zeroQuota = BillingService.quotaOf(zero);
        assertEquals(0, zeroQuota.dailySessionLimit());
        assertEquals(0, zeroQuota.aiDailyLimit());
    }
}
