package io.supportflow.billing.service;

import io.supportflow.billing.dto.BatchGenerateVO;
import io.supportflow.common.scheduling.PostgresTaskGate;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

import javax.sql.DataSource;
import java.time.YearMonth;

/**
 * 自动出账：每月 1 号凌晨给所有活跃租户生成**上一个自然月**的账单。
 *
 * <p>为什么是上月而不是本月：账单要等账期跑完才有意义——本月还在产生用量，
 * 出了账也会被重算。所以每月 1 号结上一月，账期口径与
 * {@code BillingService.generateStatement} 的 "YYYY-MM" 完全一致。</p>
 *
 * <p>同一账期的账单由自动任务补齐一次。已有账单由人工入口按需重算。
 * tenant-service 暂不可用时由后续周期继续。</p>
 */
@Component
public class BillingStatementScheduler {

    private static final Logger log = LoggerFactory.getLogger(BillingStatementScheduler.class);
    private static final int STATEMENT_TASK = 1;

    private final BillingStatementBatchService batchService;
    private final PostgresTaskGate taskGate;

    public BillingStatementScheduler(BillingStatementBatchService batchService, DataSource dataSource) {
        this.batchService = batchService;
        this.taskGate = new PostgresTaskGate(dataSource);
    }

    /**
     * 每月 1 日 00:10 出账，00:25、00:40、00:55 重试遗漏项。
     *
     * <p>表达式可用 {@code supportflow.billing.statement-cron} 覆盖（默认值见 application.yml）。</p>
     */
    @Scheduled(cron = "${supportflow.billing.statement-cron:0 10,25,40,55 0 1 * ?}")
    public void generateLastMonthStatements() {
        taskGate.tryRun(STATEMENT_TASK, this::generate);
    }

    private void generate() {
        String cycleKey = YearMonth.now().minusMonths(1).toString();
        log.info("月度出账任务开始：账期 {}", cycleKey);
        BatchGenerateVO result = batchService.generateScheduledStatements(cycleKey);
        if (result.tenants() == 0) {
            if (result.error() == null) {
                log.warn("月度出账跳过：平台里还没有「已开通且有套餐」的租户");
            } else {
                log.warn("月度出账跳过：{}", result.error());
            }
        }
    }
}
