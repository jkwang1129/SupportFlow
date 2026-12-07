package io.supportflow.common.billing;

public record PaidPlanReceipt(String tenantCode, long billingOrderId, Outcome outcome) {
    public enum Outcome {
        APPLIED,
        SUPERSEDED
    }
}
