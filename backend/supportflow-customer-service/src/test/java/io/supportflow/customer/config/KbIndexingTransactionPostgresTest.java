package io.supportflow.customer.config;

import io.supportflow.common.auth.LoginUser;
import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.BizException;
import io.supportflow.common.id.SnowflakeIdGenerator;
import io.supportflow.customer.dto.bot.IndexResult;
import io.supportflow.customer.internal.KbAiClient;
import io.supportflow.customer.mapper.KbChunkMapper;
import io.supportflow.customer.mapper.KbDocumentMapper;
import io.supportflow.customer.service.bot.KbService;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;

import java.sql.DriverManager;
import java.sql.SQLException;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

@EnabledIfEnvironmentVariable(named = "SUPPORTFLOW_RLS_TEST_URL", matches = ".+")
class KbIndexingTransactionPostgresTest extends SessionPostgresFixture {

    private static final LoginUser EDITOR = new LoginUser(101, "U101", "editor", 2, "TENANT_A");
    private static final String OLD_POLICY = "退款在5个工作日内到账。";
    private static final String NEW_POLICY = "退款在2个工作日内到账。";

    private KbAiClient ai;
    private KbService txService;
    private long cleanupDocId;

    @BeforeEach
    void initTxService() {
        ai = mock(KbAiClient.class);
        var txManager = new DataSourceTransactionManager(new TenantRlsConfig.TenantRlsDataSource(pool));
        txService = new KbService(
                sql.getMapper(KbDocumentMapper.class),
                sql.getMapper(KbChunkMapper.class),
                null,
                null,
                ai,
                null,
                new SnowflakeIdGenerator(39),
                txManager);
    }

    @AfterEach
    void cleanUpDoc() {
        if (cleanupDocId == 0) {
            return;
        }
        scoped(() -> {
            jdbc.update("DELETE FROM kb_index_previous WHERE doc_id=?", cleanupDocId);
            jdbc.update("DELETE FROM kb_chunk_stage WHERE doc_id=?", cleanupDocId);
            jdbc.update("DELETE FROM kb_chunk WHERE doc_id=?", cleanupDocId);
            return jdbc.update("DELETE FROM kb_document WHERE id=?", cleanupDocId);
        });
    }

    private void stageChunk(long docId, UUID attempt, String content) throws SQLException {
        try (var connection = DriverManager.getConnection(System.getenv("SUPPORTFLOW_RLS_TEST_URL"), "rls_test_kb",
                System.getenv("SUPPORTFLOW_RLS_TEST_KB_PASSWORD"))) {
            connection.setAutoCommit(false);
            try (var scope = connection.createStatement(); var insert = connection.prepareStatement("""
                    INSERT INTO kb_chunk_stage (id, tenant_code, doc_id, attempt_id, chunk_no, content, char_count, token_count, embedding_model)
                    VALUES (?, 'TENANT_A', ?, ?, 0, ?, ?, 4, 'qwen:text-embedding-v3')
                    """)) {
                scope.execute("SELECT set_config('app.tenant_code', 'TENANT_A', true)");
                insert.setInt(1, IDS.incrementAndGet());
                insert.setLong(2, docId);
                insert.setObject(3, attempt);
                insert.setString(4, content);
                insert.setInt(5, content.length());
                insert.executeUpdate();
            }
            connection.commit();
        }
    }

    @Test
    void createPersistsFailedIndexStatusWhenAiClientFailsWithoutOuterRollback() {
        when(ai.indexText(eq("TENANT_A"), anyLong(), any(UUID.class), anyString()))
                .thenThrow(new BizException(50001, "模拟向量服务超时"));

        var created = TenantContext.bind("TENANT_A", () -> {
            var ex = assertThrows(BizException.class,
                    () -> txService.create(EDITOR, "新文档", null, OLD_POLICY, null));
            assertEquals("模拟向量服务超时", ex.getMessage());
            return jdbc.queryForMap(
                    "SELECT id, index_status, index_message FROM kb_document WHERE tenant_code='TENANT_A' AND title='新文档' ORDER BY id DESC LIMIT 1");
        });
        cleanupDocId = ((Number) created.get("id")).longValue();
        assertEquals(4, ((Number) created.get("index_status")).intValue());
        assertEquals("模拟向量服务超时", created.get("index_message"));
    }

    @Test
    void updateDoesNotHoldRowLockDuringAiIndexingHttpAndPreservesPublishedDocOnFailure() throws Exception {
        long docId = IDS.incrementAndGet();
        cleanupDocId = docId;
        scoped(() -> {
            jdbc.update("""
                    INSERT INTO kb_document (id, tenant_code, doc_no, title, content, status, index_status, chunk_count)
                    VALUES (?, 'TENANT_A', ?, '退款说明', ?, 3, 3, 1)
                    """, docId, "KB_TX_" + docId, OLD_POLICY);
            jdbc.update("""
                    INSERT INTO kb_chunk (id, tenant_code, doc_id, chunk_no, content, char_count, token_count, embedding_model)
                    VALUES (?, 'TENANT_A', ?, 0, ?, ?, 4, 'qwen:text-embedding-v3')
                    """, IDS.incrementAndGet(), docId, OLD_POLICY, OLD_POLICY.length());
            return null;
        });

        var inHttp = new CountDownLatch(1);
        var releaseHttp = new CountDownLatch(1);
        when(ai.indexText(eq("TENANT_A"), eq(docId), any(UUID.class), eq(NEW_POLICY))).thenAnswer(call -> {
            inHttp.countDown();
            assertTrue(releaseHttp.await(5, TimeUnit.SECONDS));
            throw new BizException(50001, "AI 索引失败");
        });

        try (var poolExec = Executors.newFixedThreadPool(2)) {
            CompletableFuture<BizException> updateFuture = CompletableFuture.supplyAsync(
                    () -> TenantContext.bind("TENANT_A", () -> assertThrows(BizException.class,
                            () -> txService.update(EDITOR, docId, null, null, NEW_POLICY, null))),
                    poolExec);
            assertTrue(inHttp.await(5, TimeUnit.SECONDS), "HTTP call did not start");

            // While aiClient.indexText is running, another TX must NOT block on kb_document FOR NO KEY UPDATE NOWAIT
            Boolean lockedWithoutBlocking = scoped(() -> transaction.execute(status -> {
                Long found = jdbc.queryForObject(
                        "SELECT id FROM kb_document WHERE id=? FOR NO KEY UPDATE NOWAIT",
                        Long.class, docId);
                return found != null;
            }));
            assertTrue(Boolean.TRUE.equals(lockedWithoutBlocking));

            releaseHttp.countDown();
            assertEquals("AI 索引失败", updateFuture.get(5, TimeUnit.SECONDS).getMessage());
        }

        var row = scoped(() -> jdbc.queryForMap(
                "SELECT content, status, index_status FROM kb_document WHERE id=?", docId));
        assertEquals(OLD_POLICY, row.get("content"));
        assertEquals(3, ((Number) row.get("status")).intValue());
        assertEquals(3, ((Number) row.get("index_status")).intValue());
        List<String> chunks = scoped(() -> jdbc.queryForList(
                "SELECT content FROM kb_chunk WHERE doc_id=?", String.class, docId));
        assertEquals(List.of(OLD_POLICY), chunks);
    }

    @Test
    void updateCommitsNewBodyAndPreviousRollbackAtomicallyWhenIndexingSucceeds() {
        long docId = IDS.incrementAndGet();
        cleanupDocId = docId;
        scoped(() -> {
            jdbc.update("""
                    INSERT INTO kb_document (id, tenant_code, doc_no, title, content, status, index_status, chunk_count)
                    VALUES (?, 'TENANT_A', ?, '退款说明', ?, 3, 3, 1)
                    """, docId, "KB_TX_OK_" + docId, OLD_POLICY);
            jdbc.update("""
                    INSERT INTO kb_chunk (id, tenant_code, doc_id, chunk_no, content, char_count, token_count, embedding_model)
                    VALUES (?, 'TENANT_A', ?, 0, ?, ?, 4, 'qwen:text-embedding-v3')
                    """, IDS.incrementAndGet(), docId, OLD_POLICY, OLD_POLICY.length());
            return null;
        });

        when(ai.indexText(eq("TENANT_A"), eq(docId), any(UUID.class), eq(NEW_POLICY))).thenAnswer(call -> {
            UUID attempt = call.getArgument(2);
            stageChunk(docId, attempt, NEW_POLICY);
            return new IndexResult(String.valueOf(docId), "", NEW_POLICY.length(), 1, 4,
                    "qwen:text-embedding-v3", "qwen:text-embedding-v3", List.of());
        });

        var result = TenantContext.bind("TENANT_A",
                () -> txService.update(EDITOR, docId, null, null, NEW_POLICY, null));
        assertEquals(3, result.indexStatus());
        assertEquals(NEW_POLICY, scoped(() -> jdbc.queryForObject(
                "SELECT content FROM kb_document WHERE id=?", String.class, docId)));
        assertEquals(NEW_POLICY, scoped(() -> jdbc.queryForObject(
                "SELECT content FROM kb_chunk WHERE doc_id=?", String.class, docId)));
        assertNotNull(scoped(() -> txService.rollbackOption(EDITOR, docId)));
    }
}
