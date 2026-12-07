package io.supportflow.customer.config;

import io.supportflow.customer.entity.ChannelInboundLog;
import io.supportflow.customer.mapper.ChannelInboundLogMapper;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;

import static org.junit.jupiter.api.Assertions.assertEquals;

@EnabledIfEnvironmentVariable(named = "SUPPORTFLOW_RLS_TEST_URL", matches = ".+")
class NativeInboundReceiptPostgresTest extends SessionPostgresFixture {

    @Test
    void duplicateMailReceiptDoesNotAbortTheWriteTransaction() {
        sql.getConfiguration().addMapper(ChannelInboundLogMapper.class);
        var receipts = sql.getMapper(ChannelInboundLogMapper.class);
        String key = "mail:" + sessionId + "@example.test";
        scoped(() -> transaction.execute(status -> {
            assertEquals(1, receipts.insertIfAbsent(receipt(sessionId * 10, key)));
            status.setRollbackOnly();
            return null;
        }));
        scoped(() -> transaction.execute(status -> {
            assertEquals(1, receipts.insertIfAbsent(receipt(sessionId * 10 + 1, key)));
            assertEquals(0, receipts.insertIfAbsent(receipt(sessionId * 10 + 2, key)));
            assertEquals(1, receipts.insertIfAbsent(receipt(sessionId * 10 + 3, key + "-second")));
            return null;
        }));
        assertEquals(2, scoped(() -> jdbc.queryForObject("""
                SELECT count(*) FROM channel_inbound_log WHERE channel_id=900001 AND dedupe_key IN (?, ?)
                """, Integer.class, key, key + "-second")));
    }

    private static ChannelInboundLog receipt(long id, String key) {
        return ChannelInboundLog.builder().id(id).tenantCode("TENANT_A").channelId(900001L)
                .identityType("MAIL").eventType("mail_inbound").dedupeKey(key).build();
    }
}
