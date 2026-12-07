package io.supportflow.billing.service;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.spring.MybatisSqlSessionFactoryBean;
import com.zaxxer.hikari.HikariConfig;
import com.zaxxer.hikari.HikariDataSource;
import io.supportflow.billing.internal.TenantPlanClient;
import io.supportflow.billing.mapper.BillingOrderMapper;
import io.supportflow.billing.mapper.PaymentRecordMapper;
import io.supportflow.billing.mapper.PlanMapper;
import io.supportflow.common.billing.PaidPlanActivation;
import io.supportflow.common.billing.PaidPlanReceipt;
import io.supportflow.common.exception.BizException;
import io.supportflow.common.id.SnowflakeIdGenerator;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.mybatis.spring.SqlSessionTemplate;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.databind.ObjectMapper;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

import static io.supportflow.common.billing.PaidPlanReceipt.Outcome.APPLIED;
import static io.supportflow.common.billing.PaidPlanReceipt.Outcome.SUPERSEDED;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

@EnabledIfEnvironmentVariable(named = "SUPPORTFLOW_TEST_SANDBOX_BILLING_URL", matches = ".+")
class AlipaySandboxSettlementPostgresTest {
    private static final String APP_ID = "2026000100110001";
    private static final String SELLER_ID = "2088000100110001";
    private static final BigDecimal AMOUNT = new BigDecimal("598.00");

    private HikariDataSource pool;
    private JdbcTemplate jdbc;
    private TransactionTemplate tx;
    private AlipaySandboxSettlement settlement;
    private PaidPlanDelivery delivery;
    private TenantPlanClient tenantPlans;
    private SnowflakeIdGenerator ids;
    private String tenant;
    private String orderNo;
    private String tradeNo;
    private long orderId;

    @BeforeEach
    void setUp() throws Exception {
        var config = new HikariConfig();
        config.setJdbcUrl(System.getenv("SUPPORTFLOW_TEST_SANDBOX_BILLING_URL"));
        config.setUsername("supportflow_billing");
        config.setPassword(System.getenv("SUPPORTFLOW_TEST_SANDBOX_BILLING_PASSWORD"));
        pool = new HikariDataSource(config);
        jdbc = new JdbcTemplate(pool);
        tx = new TransactionTemplate(new DataSourceTransactionManager(pool));
        tx.setTimeout(10);

        var configuration = new MybatisConfiguration();
        configuration.setMapUnderscoreToCamelCase(true);
        configuration.addMapper(BillingOrderMapper.class);
        configuration.addMapper(PlanMapper.class);
        configuration.addMapper(PaymentRecordMapper.class);
        var factory = new MybatisSqlSessionFactoryBean();
        factory.setConfiguration(configuration);
        factory.setDataSource(pool);
        var sql = new SqlSessionTemplate(factory.getObject());
        ids = new SnowflakeIdGenerator(1);
        var json = new ObjectMapper();
        settlement = new AlipaySandboxSettlement(sql.getMapper(BillingOrderMapper.class), sql.getMapper(PlanMapper.class),
                sql.getMapper(PaymentRecordMapper.class), ids, jdbc, json);
        tenantPlans = mock(TenantPlanClient.class);
        delivery = new PaidPlanDelivery(jdbc, json, tenantPlans);
        tenant = UUID.randomUUID().toString().replace("-", "").substring(0, 16);
        orderNo = "SO" + UUID.randomUUID().toString().replace("-", "");
        orderId = insertOrder(tenant);
        tradeNo = "20261207" + orderId;
    }

    @AfterEach
    void close() {
        if (pool != null) {
            if (orderNo != null) {
                jdbc.update("""
                        UPDATE alipay_sandbox_order SET next_delivery_at = NULL, delivery_outcome = 'APPLIED'
                        WHERE next_delivery_at IS NOT NULL
                          AND billing_order_id IN (SELECT id FROM billing_order WHERE order_no = ?)
                        """, orderNo);
            }
            pool.close();
        }
    }

    @Test
    void sameBusinessOrderNumberIsIndependentlySettledForTwoTenants() {
        var binding = reserve(tenant);
        assertEquals(binding, reserve(tenant));
        var trade = trade(binding, tradeNo, AMOUNT);
        assertEquals(40901, assertThrows(BizException.class,
                () -> confirm(trade(binding, tradeNo, BigDecimal.ONE))).getCode());
        assertEquals(1, orderStatus(orderId));
        assertEquals(0, receiptCount(orderId));

        confirm(trade);
        confirm(trade);
        assertEquals(2, orderStatus(orderId));
        assertEquals(1, receiptCount(orderId));

        String otherTenant = "Other" + tenant.substring(5);
        long other = insertOrder(otherTenant);
        var otherBinding = reserve(otherTenant);
        confirm(trade(otherBinding, tradeNo + "1", AMOUNT));
        assertEquals(2, orderStatus(other));
        assertEquals(1, receiptCount(other));
    }

    @Test
    void settlementRollsBackOrderLedgerAndDispatchTogether() {
        var trade = trade(reserve(tenant), tradeNo, AMOUNT);
        tx.executeWithoutResult(status -> {
            settlement.confirm(trade);
            status.setRollbackOnly();
        });
        assertEquals(1, orderStatus(orderId));
        assertEquals(0, receiptCount(orderId));
        assertNull(settlement.checkout(tenant, orderNo).binding().providerTradeNo());

        confirm(trade);
        String otherTenant = "Other" + tenant.substring(5);
        long other = insertOrder(otherTenant);
        var duplicateTrade = trade(reserve(otherTenant), tradeNo, AMOUNT);
        assertThrows(DuplicateKeyException.class, () -> confirm(duplicateTrade));
        assertEquals(1, orderStatus(other));
        assertEquals(0, receiptCount(other));
        assertNull(settlement.checkout(otherTenant, orderNo).binding().providerTradeNo());
    }

    @Test
    void anotherDeliveryCanReclaimTheLeaseAndOldAttemptCannotOverwriteIt() throws Exception {
        confirm(trade(reserve(tenant), tradeNo, AMOUNT));
        var dispatched = new CountDownLatch(1);
        var finishFirst = new CountDownLatch(1);
        when(tenantPlans.applyPaidPlan(eq(tenant), any(PaidPlanActivation.class))).thenAnswer(invocation -> {
            dispatched.countDown();
            assertTrue(finishFirst.await(10, TimeUnit.SECONDS));
            return Optional.of(new PaidPlanReceipt(tenant, orderId, SUPERSEDED));
        }).thenReturn(Optional.of(new PaidPlanReceipt(tenant, orderId, APPLIED)));

        try (var worker = Executors.newSingleThreadExecutor()) {
            var delayed = worker.submit(delivery::deliverDue);
            try {
                assertTrue(dispatched.await(10, TimeUnit.SECONDS));
                delivery.deliverDue();
                assertEquals(1L, deliveryAttempts());
                jdbc.update("UPDATE alipay_sandbox_order SET next_delivery_at = CURRENT_TIMESTAMP WHERE billing_order_id=?",
                        orderId);
                delivery.deliverDue();
                assertEquals(2L, deliveryAttempts());
            } finally {
                finishFirst.countDown();
            }
            delayed.get(10, TimeUnit.SECONDS);
        }
        assertEquals("APPLIED", settlement.checkout(tenant, orderNo).binding().deliveryOutcome());
    }

    private long insertOrder(String tenantCode) {
        long id = ids.nextId();
        jdbc.update("""
                INSERT INTO billing_order(id, tenant_code, order_no, plan_id, cycle, amount)
                VALUES (?, ?, ?, 940000000000000001, 2, ?)
                """, id, tenantCode, orderNo, AMOUNT);
        return id;
    }

    private AlipaySandboxSettlement.Binding reserve(String tenantCode) {
        return tx.execute(status -> settlement.reserve(tenantCode, orderNo, APP_ID, SELLER_ID)).binding();
    }

    private AlipaySandboxSettlement.ConfirmedTrade trade(AlipaySandboxSettlement.Binding binding, String vendorId,
                                                         BigDecimal amount) {
        return new AlipaySandboxSettlement.ConfirmedTrade(binding.merchantOrderNo(), APP_ID, SELLER_ID, vendorId,
                amount, Instant.now());
    }

    private void confirm(AlipaySandboxSettlement.ConfirmedTrade trade) {
        tx.executeWithoutResult(status -> settlement.confirm(trade));
    }

    private int orderStatus(long id) {
        return jdbc.queryForObject("SELECT status FROM billing_order WHERE id=?", Integer.class, id);
    }

    private int receiptCount(long id) {
        return jdbc.queryForObject("SELECT count(*) FROM payment_record WHERE order_id=?", Integer.class, id);
    }

    private long deliveryAttempts() {
        return jdbc.queryForObject("SELECT delivery_attempts FROM alipay_sandbox_order WHERE billing_order_id=?", Long.class, orderId);
    }
}
