# SupportFlow 生产级改造实施进度追踪

> **基线 Commit**: `353b09190da3f217cb764997e969602917cfb588`
> **状态枚举**: `NOT_STARTED` | `IN_PROGRESS` | `IMPLEMENTED` | `VERIFIED` | `BLOCKED`
> **规则**: 仅当实际代码改动完成并通过对应层级（单元 / 真实 PG / 真实服务 / 端到端）验收后，方可将状态标记为 `VERIFIED`。

---

## 总览矩阵

| 任务编号 | Phase | 名称 | 优先级 | 完成状态 | Git Commit SHA | 实际业务入口 |
|---|---|---|---|---|---|---|
| WP-01 | Phase 1 | 统一内部接口认证与授权 | P0 | `NOT_STARTED` | - | Gateway `TenantGuardFilter` + 6 个 Java 服务 `/api/*/internal/**` + AI 内部鉴权 |
| WP-02 | Phase 1 | WebSocket 全链路租户隔离 | P0 | `NOT_STARTED` | - | `supportflow-realtime-service` `/ws/realtime`、`ConnectionRegistry`、`RealtimeWebSocketHandler` |
| WP-03 | Phase 1 | 消息幂等安全与敏感数据保护 | P0/P1 | `NOT_STARTED` | - | `SessionService#appendMessage` + Java/Python 日志与 Telemetry 脱敏 |
| WP-04 | Phase 2 | 完善 Outbox HELD 管理与补偿 | P1 | `NOT_STARTED` | - | `AgentEventOutbox`、`AgentDispatchSchedule`、Outbox 运维管理与核销接口 |
| WP-05 | Phase 2 | 默认客服链路持久化 | P1 | `NOT_STARTED` | - | `SessionService#scheduleBotReply` -> 持久化 Outbox -> `RuntimeWorker` -> 结果发布 |
| WP-06 | Phase 2 | 计费用量事件可靠性 | P1 | `NOT_STARTED` | - | `BillingUsageCollector`、`usage_events`、`BillingUsageOutbox`、`UsageMeterService` |
| WP-07 | Phase 3 | 构建统一 Agent Host 与 IntentRouter | P1 | `NOT_STARTED` | - | 统一 Agent Runtime Host、`IntentRouter`、`brain.py`、`CustomerAgentLoop` |
| WP-08 | Phase 3 | 完善通用 Tool Calling 与 HITL | P1 | `NOT_STARTED` | - | `ToolRegistry`、`ToolExecutor`、7 个业务工具、`TicketApprovals` |
| WP-09 | Phase 3 | ContextEngine 与 Memory 正式集成 | P1 | `NOT_STARTED` | - | `ContextEngine` 接入 `brain.py` / `rag` / `CustomerAgentLoop` |
| WP-10 | Phase 4 | Embedding 向量空间与知识版本治理 | P1 | `NOT_STARTED` | - | `ai/rag/store.py`、`embedding.py`、`KbService.java`、暂存/发布/回滚 |
| WP-11 | Phase 4 | RAG 检索与 Grounding 优化 | P1 | `NOT_STARTED` | - | `ai/rag/{pipeline,graph,reranker,grounded_reply}.py` |
| WP-12 | Phase 4 | 统一 Model Gateway 与资源治理 | P1 | `NOT_STARTED` | - | `ModelGateway`、统一调用适配器、RPM/TPM 限流、Reserve-Execute-Settle |
| WP-13 | Phase 5 | OpenTelemetry 与 Langfuse 真实全链路集成 | P1 | `NOT_STARTED` | - | Java W3C `traceparent` + Outbox 持久化 + Python OTel SDK + Langfuse 异步导出 |
| WP-14 | Phase 5 | 重构 Evals 与 CI 回归门禁 | P1 | `NOT_STARTED` | - | `scripts/benchmarks/golden_eval_runner.py` 等评测引擎与 CI 门禁 |
| WP-15 | Phase 5 | 量化实验与真实业务基准测试 | P1 | `NOT_STARTED` | - | 10 项基准实验脚本与脱敏原始报告 |
| WP-16 | Phase 6 | 完整部署体系 | P1 | `NOT_STARTED` | - | 服务 Dockerfiles、`compose.yaml` / `compose.production.yaml`、`.env.example`、部署文档 |
| WP-17 | Phase 6 | CI/CD、发布与回滚 | P1 | `NOT_STARTED` | - | `.github/workflows/verification.yml`、安全扫描、镜像与回滚验证 |
| WP-18 | Phase 6 | SRE、并发验证与故障演练 | P1 | `NOT_STARTED` | - | Prometheus `/metrics`、探针、压测、多实例协调与灾难恢复演练 |

---

## 分项任务详情

### WP-01：统一内部接口认证与授权
- **任务编号**: WP-01
- **原始问题**: Gateway 仅拦截 `/api/customer/internal/**`，导致 `user/tenant/billing/ops/realtime` 内部接口直接暴露；9 个内部 Controller 无调用方认证与范围校验；`/actuator/gateway` 公开暴露；`captcha-debug` 默认 `true`；现有 HMAC 未绑定请求体哈希与重放 nonce。
- **当前源码证据**:
  - `backend/supportflow-gateway/src/main/java/io/supportflow/gateway/filter/TenantGuardFilter.java:46-47,69-71,96-99`
  - `backend/supportflow-gateway/src/main/resources/application.yml:17-58,76-80`
  - `backend/supportflow-gateway/src/main/java/io/supportflow/gateway/config/TenantGuardProperties.java:31-47`
  - `backend/supportflow-user-service/src/main/java/io/supportflow/user/controller/UserInternalController.java:22-66`
  - `backend/supportflow-tenant-service/src/main/java/io/supportflow/tenant/controller/InternalTenantPlanController.java:25-65`
  - `backend/supportflow-tenant-service/src/main/java/io/supportflow/tenant/controller/InternalTenantIsolationController.java:24-55`
  - `backend/supportflow-tenant-service/src/main/java/io/supportflow/tenant/controller/InternalEnterpriseController.java:20-46`
  - `backend/supportflow-billing-service/src/main/java/io/supportflow/billing/controller/BillingController.java:265-270`
  - `backend/supportflow-ops-service/src/main/java/io/supportflow/ops/controller/InternalAuditLogController.java:22-36`
  - `backend/supportflow-ops-service/src/main/java/io/supportflow/ops/controller/InternalObservabilityController.java:20-44`
  - `backend/supportflow-ops-service/src/main/java/io/supportflow/ops/controller/InternalSecurityController.java:40-126`
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/controller/PresenceController.java:79-157`
  - `backend/supportflow-user-service/src/main/resources/application.yml:30`
- **修改方案**: 待 Phase 1 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无。
- **测试结果**: 待运行。
- **实际业务入口**: Gateway 路由过滤器与各服务内部控制器。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-02：WebSocket 全链路租户隔离
- **任务编号**: WP-02
- **原始问题**: `ConnectionRegistry.sessionSubscribers` 与 `RealtimeWebSocketHandler.offlineVisitors` 以裸 `sessionNo` 为键，而数据库仅保证 `(tenant_code, session_no)` 租户内唯一，导致相同 `sessionNo` 跨租户消息/机器人回复/状态/在线状态串推与互相覆盖；`CONNECTED` 帧泄露全平台连接数；`notifyMessage` 未按 `visibleTo` 限制内部备注；`IdleConnectionMonitor` 先 `unbind` 导致跳过离线关闭逻辑。
- **当前源码证据**:
  - `backend/deploy/db-init/customer_db.sql:162` (`uk_tenant_session_no`)
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/ConnectionRegistry.java:56-68,87-98,166-175`
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/RealtimeWebSocketHandler.java:78,116,435,453-502,654-658,767-783,806-831,884-901`
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/IdleConnectionMonitor.java:40`
- **修改方案**: 待 Phase 1 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无。
- **测试结果**: 待运行。
- **实际业务入口**: `ws://*/ws/realtime` 与 `PresenceController` 下行广播。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-03：消息幂等安全与敏感数据保护
- **任务编号**: WP-03
- **原始问题**: `SessionService.appendMessage` 命中 `clientMsgNo` 后直接返回原行，未校验发送者身份、消息类型、可见范围与内容摘要，且客户端 `clientMsgNo` 可预测，存在访客复用坐席内部备注 `clientMsgNo` 导致内部备注泄露的风险；Java `AuthHandshakeInterceptor` 将带 `?token=` 的完整 URI 打入 WARN/DEBUG 日志；Java 与 Python 多处 INFO/WARN 日志直接输出用户消息、ASR 文本、明文邮箱与邀请码；Python 缺少全局日志脱敏过滤器。
- **当前源码证据**:
  - `backend/deploy/db-init/customer_db.sql:220-222`
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/service/session/SessionService.java:486-546`
  - `frontend/src/utils/realtime.ts:413-416`
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/AuthHandshakeInterceptor.java:61,73,81-84`
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/RealtimeWebSocketHandler.java:180-181,233-236`
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/wechat/WeChatInboundService.java:141-142,259`
  - `backend/supportflow-user-service/src/main/java/io/supportflow/user/service/MemberMailService.java:78,117,120,130`
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/nativechannel/{NativeOutboundClient.java,MailInboundPoller.java,MailOutboundSender.java}`
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/internal/QaAiClient.java:51,93-95,109-117`
  - `ai-service/ai/services/brain.py:659-660`, `ai-service/ai/core/speech_nls.py:120,128,184,194-195,239`, `ai-service/ai/core/telemetry.py:55-66,139-196`, `ai-service/ai/core/logging_config.py:20-42`
- **修改方案**: 待 Phase 1 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无（保留现有唯一索引，强化服务层校验；如有必要再评估迁移）。
- **测试结果**: 待运行。
- **实际业务入口**: `SessionService#appendMessage`、实时消息处理与全栈日志链路。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-04：完善 Outbox HELD 管理与补偿
- **任务编号**: WP-04
- **原始问题**: `agent_event_outbox` 超过 8 次重试进入 `HELD` 后会永久阻塞同会话后续事件并占用租户 500 条准入配额；缺少 `Retry / Requeue / Quarantine / Skip / Archive` 运维接口与审计；缺少对 `ai_db.agent_run` 的未知副作用核销；退避缺少 Jitter 且无监控指标。
- **当前源码证据**: `backend/deploy/migrations/sql/customer_db_005_agent_event_outbox.sql`、`AgentEventOutbox.java`、`AgentEventDispatcher.java:51`、`AgentDispatchSchedule.java:20-56`。
- **修改方案**: 待 Phase 2 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定（预计新增 `customer_db` 迁移）。
- **测试结果**: 待运行。
- **实际业务入口**: `AgentEventOutbox` 与 `AgentDispatchSchedule`。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-05：默认客服链路持久化
- **任务编号**: WP-05
- **原始问题**: 默认访客消息回复仍走 `TransactionSynchronization.afterCommit` + 进程内 `BotBrainService`（重启/崩溃即丢任务，且多实例不互斥）；Durable Runtime 全套 Feature Flag 默认 `false`、Java 调度绑定单租户、`ticket_worker.py` 未接入 `TicketReplyHandler`、`AgentResultReplies` 缺少 WebSocket 下行推送与人工接管取消联动。
- **当前源码证据**: `SessionService.java:558,578-703`、`BotBrainService.java:89-137,302-318`、`AgentShadowAdmission.java:25-58`、`ai-service/ai/runtime/ticket_worker.py:32-74`、`AgentResultReplies.java`。
- **修改方案**: 待 Phase 2 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定。
- **测试结果**: 待运行。
- **实际业务入口**: `SessionService#appendMessage` -> Outbox -> Runtime Worker -> WebSocket/渠道回复。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-06：计费用量事件可靠性
- **任务编号**: WP-06
- **原始问题**: `BillingUsageCollector` 内存累计 60s 再写入单行 `billing_usage_outbox`（进程崩溃丢失，且 `openSession` 在事务内计数导致回滚多计）；`billing_usage_outbox` 单租户唯一约束导致宕机期与多实例阻塞；使用本地时区 `LocalDate.now()` 导致跨午夜账期错配；`BillingService.quotaOf` 未除 30 导致日 AI 限额放大 30 倍；缺乏事件级账本与重算核对机制。
- **当前源码证据**: `BillingUsageCollector.java`、`BillingUsageReporter.java:53,72,82-98`、`BillingUsageOutbox.java`、`backend/deploy/db-init/30-usage-batches.sql`、`SessionService.java:287`、`BillingService.java:270-278`。
- **修改方案**: 待 Phase 2 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定。
- **测试结果**: 待运行。
- **实际业务入口**: 会话/消息/AI 调用计量至 `billing_db` 账单聚合。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-07：构建统一 Agent Host 与 IntentRouter
- **任务编号**: WP-07
- **原始问题**: `IntentRouter` 与 `CustomerAgentLoop` 仅在单测与 benchmark 中调用，未接入 `ai-service` Worker 或 FastAPI 业务入口；生产存在同步 `brain.py` 与受限 `TicketReadLoop` 两套割裂路径。
- **当前源码证据**: `ai-service/ai/runtime/intent_router.py:158-357`、`ai-service/ai/runtime/agent_loop.py:346-616`、`ai-service/ai/runtime/ticket_worker.py:32-116`、`ai-service/ai/agents/brain.py:484-525`。
- **修改方案**: 待 Phase 3 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定。
- **测试结果**: 待运行。
- **实际业务入口**: 统一 Agent Runtime Host。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-08：完善通用 Tool Calling 与 HITL
- **任务编号**: WP-08
- **原始问题**: `get_customer_profile`、`get_session_history`、`search_knowledge` 与 `propose_ticket` 未在默认运行时 Worker 注册接入；`agent_approval` 硬编码单一 `create_ticket` 操作；`RuntimeTicketCreateController` 将 `require_approval` 耦合到 `noticeTenant`；`Limits` 缺少单 Run Token 预算。
- **当前源码证据**: `ai-service/ai/runtime/tools.py`、`profile_tools.py`、`knowledge_tools.py`、`approvals.py:13-16`、`ai_db_006_agent_approval.sql:30-33`、`RuntimeTicketCreateController.java:128`、`types.py:35-48`。
- **修改方案**: 待 Phase 3 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定。
- **测试结果**: 待运行。
- **实际业务入口**: `CustomerAgentLoop` + `ToolExecutor` + Java `Runtime*Controller`。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-09：ContextEngine 与 Memory 正式集成
- **任务编号**: WP-09
- **原始问题**: `ContextEngine` 在 `ai-service/ai/` 与 `backend/` 中调用数为 0，且其 `DEFAULT_TOOL_ALLOWLISTS` 工具名与真实工具名不匹配；线上 `brain.py` 默认 `brain_context_max_bytes=0` 仅拼接最近 6 轮纯文本；`node_recall` 丢弃历史与槽位。
- **当前源码证据**: `ai-service/ai/core/context_engine.py:67-134,879-1005`、`ai-service/ai/services/brain.py:397-438`、`ai-service/ai/agents/brain.py:214-233`。
- **修改方案**: 待 Phase 3 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无或待定。
- **测试结果**: 待运行。
- **实际业务入口**: Workflow / Agent Loop 模型请求构建器。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-10：Embedding 向量空间与知识版本治理
- **任务编号**: WP-10
- **原始问题**: `ai/rag/store.py` 向量检索未按 `embedding_model` 过滤，`hybrid_search` 在远端 Embedding 降级为 `local-hash` 时仍将 hash 向量送入 pgvector 对比；`keyword_search` 使用无索引 `ILIKE`；`KbService` 在 `@Transactional` 内同步等待 180s HTTP 索引并在失败时导致 `markFailed()` 回滚。
- **当前源码证据**: `ai-service/ai/rag/store.py:171-189,279-298,342`、`ai-service/ai/rag/pipeline.py:254-269`、`KbService.java:313,347,381,455,570,585`。
- **修改方案**: 待 Phase 4 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定。
- **测试结果**: 待运行。
- **实际业务入口**: 知识库建索引、检索与版本发布/回滚链路。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-11：RAG 检索与 Grounding 优化
- **任务编号**: WP-11
- **原始问题**: Hybrid/Rerank/Grounded/Extractive/PolicyReview 默认全关闭；`verify_citations` 在默认关闭时接受 0 引用回答；`/api/ai/v1/rag/ask` 默认 `published_only=False`；此前实测中纯 `vector` 在 `Recall@5/MRR/NDCG` 均优于 `hybrid_rrf`/`hybrid_rerank`，需同口径严谨复测并决定默认策略。
- **当前源码证据**: `ai-service/ai/config.py:108-114`、`ai-service/ai/services/rag.py:100-102`、`ai-service/ai/api/rag.py:47-52`、`.local/verification/rag-hard-live-v3.json`。
- **修改方案**: 待 Phase 4 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无或待定。
- **测试结果**: 待运行。
- **实际业务入口**: `ai/rag/{pipeline,graph,reranker,grounded_reply}.py` 与 `/api/ai/v1/rag/ask`。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-12：统一 Model Gateway 与资源治理
- **任务编号**: WP-12
- **原始问题**: `ModelGateway` 未接入任何生产路径；`CircuitBreaker` 默认关闭且 `reranker.py`/`speech_nls.py` 完全绕过；缺少 RPM/TPM 限流与退避重试；两套计费账本（`ai_usage_record` vs `agent_model_*`）割裂，且预留超时不退回。
- **当前源码证据**: `ai-service/ai/core/llm_gateway.py:53,135-535`、`chat_transport.py:113-166`、`reranker.py:289`、`speech_nls.py:117`、`RuntimeStore.java/store.py:440-615`。
- **修改方案**: 待 Phase 4 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定。
- **测试结果**: 待运行。
- **实际业务入口**: 所有文本/向量/重排/视觉/语音模型调用。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-13：OpenTelemetry 与 Langfuse 真实全链路集成
- **任务编号**: WP-13
- **原始问题**: Java 无 OTel 依赖且不传播 W3C `traceparent`；Outbox 与 `agent_run` 未持久化 `traceparent`；Python 10 个关键节点仅 3 个打 Span（2 个在未接入模块）；`configure_otel_sdk()` 从未调用；`LangfuseIngestionExporter` 同步阻塞导出、无界列表、无丢弃指标且未接优雅关闭 Flush。
- **当前源码证据**: `backend/**/pom.xml`、`AgentRuntimeClient.java:78-80`、`customer_db_005`、`ai_db_002`、`ai-service/ai/core/telemetry.py:368-558,765`、`ai-service/ai/main.py:83-115`。
- **修改方案**: 待 Phase 5 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定（Outbox/Runtime 持久化 `traceparent`）。
- **测试结果**: 待运行。
- **实际业务入口**: Gateway -> Java -> Outbox -> Python Runtime/AI -> Langfuse/OTLP。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-14：重构 Evals 与 CI 回归门禁
- **任务编号**: WP-14
- **原始问题**: `golden_eval_runner.py` 回填 `expected_tools`、空跑 `model.invoke`、白名单模拟 `tool.execute`、用标签直接置 `hitl_paused`、零分母默认 `1.0`、批级聚合冒充逐 Run Trace 覆盖率；40 条 LLM-as-a-Judge 校准集全为正例导致 `cohens_kappa = 0.0`；`fault_recovery_suite.py` 与 `security_redteam_suite.py` 存在内存模拟与短路。
- **当前源码证据**: `scripts/benchmarks/golden_eval_runner.py:242-301,634,655-656`、`ai/core/telemetry.py:784-825`、`fixtures/evaluation/golden-dataset-200-v1.json`、`fault_recovery_suite.py:61-203`、`security_redteam_suite.py:167-248`。
- **修改方案**: 待 Phase 5 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无。
- **测试结果**: 待运行。
- **实际业务入口**: CI 评测门禁与离线/受控模型评测脚本。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-15：量化实验与真实业务基准测试
- **任务编号**: WP-15
- **原始问题**: 需在修复所有底层链路与评分口径后，对 10 项实验在真实执行路径下重新采集分项延迟、真实成本与全量原始 JSON 产物。
- **当前源码证据**: `.local/verification/*.json` 存在历史口径失真或未涵盖端到端全链路。
- **修改方案**: 待 Phase 5 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无。
- **测试结果**: 待运行。
- **实际业务入口**: 10 项可审计基准报告。
- **剩余风险**: 待评估（真实模型评测受外部 API Key 与配额约束）。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-16：完整部署体系
- **任务编号**: WP-16
- **原始问题**: 缺少 7 个 Java 服务、`ai-service` 与 `frontend` 的 Dockerfile；`compose.yaml` 仅含基础设施且 `rustfs/rustfs:latest` 未固定版本和健康检查；缺少根目录 `.env.example` 与完整生产 Compose / 部署文档。
- **当前源码证据**: `compose.yaml`、`ai-service/.env.example`、`website/Dockerfile`。
- **修改方案**: 待 Phase 6 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无。
- **测试结果**: 待运行。
- **实际业务入口**: 容器镜像与 Compose 全栈部署。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-17：CI/CD、发布与回滚
- **任务编号**: WP-17
- **原始问题**: `.github/workflows/verification.yml` 缺少依赖漏洞/密钥扫描、容器镜像构建与不可逆迁移兼容/应用回滚验证。
- **当前源码证据**: `.github/workflows/verification.yml`。
- **修改方案**: 待 Phase 6 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 无。
- **测试结果**: 待运行。
- **实际业务入口**: GitHub Actions 与本地发布回滚演练。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`

### WP-18：SRE、并发验证与故障演练
- **任务编号**: WP-18
- **原始问题**: Java 与 Python 均缺乏 Prometheus `/metrics` 导出；`gateway` 和 `realtime` 缺存活/就绪探针；`SchemaReadinessFilter` 与 `ai/core/db.py` 每请求无缓存/无连接池直连 PG；`SnowflakeIdGenerator`、登录限流/验证码、WS 注册表、定时任务与调度器依赖单机内存状态；缺少多实例与故障演练实测。
- **当前源码证据**: `backend/**/pom.xml`、`SchemaReadinessFilter.java`、`ai-service/ai/core/db.py:11-13`、`ai/main.py:158-163`、`SnowflakeIdGenerator.java:29`、`ConnectionRegistry.java`、`AgentDispatchSchedule.java`。
- **修改方案**: 待 Phase 6 实施。
- **涉及文件**: 待记录。
- **数据库迁移**: 待定。
- **测试结果**: 待运行。
- **实际业务入口**: 全栈运行指标、多实例协调与灾难恢复演练。
- **剩余风险**: 待评估。
- **Git Commit SHA**: -
- **完成状态**: `NOT_STARTED`
