package io.supportflow.billing.dto;

import java.math.BigDecimal;
import java.time.LocalDate;
import java.util.List;

/** Daily usage reconciliation report comparing immutable batch ledger vs daily rollup table. */
public record UsageReconcileVO(
        String tenantCode,
        LocalDate fromDate,
        LocalDate toDate,
        boolean repaired,
        int checkedDays,
        int driftedDays,
        List<DayDriftVO> drifts
) {
    public record DayDriftVO(
            LocalDate statDate,
            long expectedSessions,
            long actualSessions,
            long expectedMessages,
            long actualMessages,
            long expectedAiCalls,
            long actualAiCalls,
            int expectedSeats,
            int actualSeats,
            BigDecimal expectedStorageGb,
            BigDecimal actualStorageGb
    ) {
    }
}
