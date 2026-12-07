package io.supportflow.tenant.service;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.spring.MybatisSqlSessionFactoryBean;
import com.zaxxer.hikari.HikariConfig;
import com.zaxxer.hikari.HikariDataSource;
import io.supportflow.common.billing.PaidPlanActivation;
import io.supportflow.common.billing.PaidPlanReceipt;
import io.supportflow.common.exception.BizException;
import io.supportflow.common.id.SnowflakeIdGenerator;
import io.supportflow.tenant.mapper.TenantMapper;
import io.supportflow.tenant.mapper.TenantQuotaMapper;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.mybatis.spring.SqlSessionTemplate;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.databind.ObjectMapper;

import java.math.BigDecimal;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;

import static io.supportflow.common.billing.PaidPlanReceipt.Outcome.APPLIED;
import static io.supportflow.common.billing.PaidPlanReceipt.Outcome.SUPERSEDED;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;

@EnabledIfEnvironmentVariable(named = "SUPPORTFLOW_TEST_PAID_PLAN_URL", matches = ".+")
class PaidPlanReceiptPostgresTest {
    private HikariDataSource pool;
    private JdbcTemplate jdbc;
    private TenantPlanService service;
    private TransactionTemplate tx;
    private String tenantCode;

    @BeforeEach
    void setup() throws Exception {
        var config = new HikariConfig();
        config.setJdbcUrl(System.getenv("SUPPORTFLOW_TEST_PAID_PLAN_URL"));
        config.setUsername("supportflow_tenant");
        config.setPassword(System.getenv("SUPPORTFLOW_TEST_PAID_PLAN_PASSWORD"));
        config.setMaximumPoolSize(8);
        pool = new HikariDataSource(config);
        jdbc = new JdbcTemplate(pool);
        tx = new TransactionTemplate(new DataSourceTransactionManager(pool));
        tx.setTimeout(10);

        var configuration = new MybatisConfiguration();
        configuration.setMapUnderscoreToCamelCase(true);
        configuration.addMapper(TenantMapper.class);
        configuration.addMapper(TenantQuotaMapper.class);
        var factory = new MybatisSqlSessionFactoryBean();
        factory.setConfiguration(configuration);
        factory.setDataSource(pool);
        var sql = new SqlSessionTemplate(factory.getObject());
        var ids = new SnowflakeIdGenerator(1);
        service = new TenantPlanService(sql.getMapper(TenantMapper.class), sql.getMapper(TenantQuotaMapper.class),
                ids, jdbc, new ObjectMapper());
        tenantCode = UUID.randomUUID().toString().replace("-", "").substring(0, 16);
        jdbc.update("INSERT INTO tenant(id, tenant_code, enterprise_id) VALUES (?, ?, 1)", ids.nextId(), tenantCode);
    }

    @AfterEach
    void close() {
        if (pool != null) {
            pool.close();
        }
    }

    @Test
    void sharedReceiptSurvivesConcurrentDeliveryAndLostResponse() throws Exception {
        var request = activation(1, Instant.now(), 33, 20);
        var start = new CountDownLatch(1);
        List<Future<PaidPlanReceipt>> attempts = new ArrayList<>();
        try (var workers = Executors.newFixedThreadPool(6)) {
            for (int index = 0; index < 6; index++) {
                attempts.add(workers.submit(() -> {
                    start.await();
                    return deliver(request);
                }));
            }
            start.countDown();
            for (var attempt : attempts) {
                assertEquals(new PaidPlanReceipt(tenantCode, 1, APPLIED), attempt.get(15, TimeUnit.SECONDS));
            }
        }
        var before = tenantPlan();
        assertEquals(APPLIED, deliver(request).outcome());
        assertEquals(before, tenantPlan());
        assertEquals(1, receiptCount());
        assertEquals(20, storedQps());
    }

    @Test
    void laterPaymentStaysActiveAndPayloadMismatchCannotChangeQuota() {
        Instant paidAt = Instant.now().truncatedTo(ChronoUnit.MICROS);
        assertEquals(APPLIED, deliver(activation(3, paidAt, 33, 20)).outcome());
        assertEquals(SUPERSEDED, deliver(activation(2, paidAt, 22, 80)).outcome());
        assertEquals(SUPERSEDED, deliver(activation(5, paidAt.minusSeconds(1), 25, 100)).outcome());
        var conflict = assertThrows(BizException.class, () -> deliver(activation(3, paidAt, 33, 90)));
        assertEquals(40901, conflict.getCode());
        assertEquals(33L, tenantPlan().get("plan_id"));
        assertEquals(20, storedQps());
        assertEquals(3, receiptCount());
    }

    @Test
    void rollbackRevertsBothThePlanAndTheReceipt() {
        var request = activation(7, Instant.now(), 33, 20);
        tx.executeWithoutResult(status -> {
            assertEquals(APPLIED, service.applyPaidPlan(tenantCode, request).outcome());
            status.setRollbackOnly();
        });
        assertEquals(0, receiptCount());
        assertEquals(0, jdbc.queryForObject("SELECT count(*) FROM tenant_quota WHERE tenant_code=?", Integer.class, tenantCode));
        assertNull(tenantPlan().get("plan_id"));

        assertEquals(APPLIED, deliver(request).outcome());
        assertEquals(1, receiptCount());
    }

    private PaidPlanActivation activation(long order, Instant paidAt, long plan, int qps) {
        return new PaidPlanActivation(order, paidAt, plan, "Sandbox test", 2, new BigDecimal("49.00"), qps, 10, 20, 30);
    }

    private PaidPlanReceipt deliver(PaidPlanActivation request) {
        return tx.execute(status -> service.applyPaidPlan(tenantCode, request));
    }

    private Map<String, Object> tenantPlan() {
        return jdbc.queryForMap("SELECT plan_id, expire_time, update_time FROM tenant WHERE tenant_code=?", tenantCode);
    }

    private int receiptCount() {
        return jdbc.queryForObject("SELECT count(*) FROM paid_plan_receipt WHERE tenant_code=?", Integer.class, tenantCode);
    }

    private int storedQps() {
        return jdbc.queryForObject("SELECT qps_limit FROM tenant_quota WHERE tenant_code=?", Integer.class, tenantCode);
    }
}
