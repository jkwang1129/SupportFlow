# SupportFlow 生产级 Agent 工程化改造执行计划（基线冻结）

> **仓库地址**: `c:\dev\SupportFlow` (`https://github.com/jkwang1129/SupportFlow`)
> **基线冻结时间**: 2026-12-04
> **当前分支 / HEAD**: `main` @ `353b09190da3f217cb764997e969602917cfb588`（`docs: align evaluation summary and engineering plan baseline to main`）
> **关于基准 Commit 说明**: 计划文档中提及的审查基准 Commit `de61597560cf35acfa56351269255ff4f48ee3d1` 不在当前本地 Git 历史中（当前仓库已包含 A0–E27 可靠性改造与 `89b042a` / `353b091` 等提交）。经全仓库源码与实测产物逐一核验，**WP-01 至 WP-18 所列的实质性工程缺口依然存在**，以下基线按当前实际源码冻结。

---

## 1. 仓库与环境基线清点

### 1.1 模块清单

| 层级 | 模块 / 目录 | 职责与当前基线 |
|---|---|---|
| **Java 公共层** | `backend/supportflow-common` | 公共响应、HMAC 工具（`AiRequestSigner`, `CustomerInternalCredential`, `UsageBatchCredential`）、`LoginUserFilter`、`AuditLogClient`、`SchemaReadinessFilter`、`SnowflakeIdGenerator` |
| **Java API 网关** | `backend/supportflow-gateway` | Spring Cloud Gateway (WebFlux, `:9090`)、`TenantGuardFilter`、`TenantRateLimitFilter`、`TenantUsageReporter` |
| **Java 用户服务** | `backend/supportflow-user-service` | 用户认证、RBAC、邀请邮件、`UserInternalController` (`:9091`) |
| **Java 租户服务** | `backend/supportflow-tenant-service` | 企业入驻、套餐配额、隔离上报、`InternalTenantPlanController`, `InternalTenantIsolationController`, `InternalEnterpriseController` (`:9092`) |
| **Java 客服核心** | `backend/supportflow-customer-service` | 会话、消息幂等、工单 SLA、知识库生命周期、`BotBrainService`、事务 Outbox (`agent_event_outbox`, `billing_usage_outbox`)、Runtime Source/Reply/Tool/Approval 接口 (`:9093`) |
| **Java 计费服务** | `backend/supportflow-billing-service` | 试用期、套餐账单、`InternalUsageController` 幂等批次账本 (`:9094`) |
| **Java 运维服务** | `backend/supportflow-ops-service` | 平台管理、审计日志、安全策略、CostGuard 观测 (`:9095`) |
| **Java 实时网关** | `backend/supportflow-realtime-service` | WebSocket `/ws/realtime` (`:9096`)、`ConnectionRegistry`、`RealtimeWebSocketHandler`、`PresenceController`、`TicketNoticeController` |
| **Python AI 服务** | `ai-service/` | FastAPI (`:9100`)、`ai/agents/brain.py`、`ai/rag/`、`ai/runtime/`、`ai/core/`、`ai/services/`、`ai/api/` |
| **前端工作台** | `frontend/` | Vue 3 + TypeScript + Vite 管理端/坐席工作台/访客 Widget 与 Playwright 测试 |
| **数据库与脚本** | `backend/deploy/`, `scripts/` | 6 库初始化 SQL、8 个受限运行角色、`db-migrate.py` 版本化迁移体系、13 个验证脚本与 14 个基准脚本 |
| **评测数据集** | `fixtures/evaluation/` | SHA-256 校验的冻结数据集（含 `golden-dataset-200-v1.json`、`rag-hard-benchmark-v1.json` 等） |

### 1.2 数据库迁移基线

- **迁移机制**: 自定义 Python 迁移引擎（`scripts/db-migrate.py` + `scripts/lib/migration_engine.py`），非 Flyway/Liquibase。每条迁移在单事务内原子提交 DDL 与 `supportflow_schema_history` SHA-256 校验记录，并通过 `scripts/db-migrate.py verify` 与 `backend/deploy/migrations/current-schema.json` 比对防漂移。
- **Schema 规模**: 6 个数据库共 **106 张表、1 个视图、9 个函数**；`backend/deploy/migrations/manifest.json` 共 **33 条**权威迁移记录：
  - `customer_db`: `001`–`013`（51 表 / 1 视图 / 5 函数）
  - `ai_db`: `001`–`016`（20 表 / 4 函数）
  - `billing_db`: `001`（8 表）
  - `ops_db`: `001`（12 表）
  - `tenant_db`: `001`（7 表）
  - `user_db`: `001`（8 表）
- **已知文档漂移**: `backend/deploy/migrations/README.md` 仍写为 97 表，将在后续同步修正。

### 1.3 Feature Flag 默认配置基线

| 栈 | 配置项 | 当前默认值 | 实际行为影响 |
|---|---|---|---|
| Java (`customer-service`) | `supportflow.bot.enabled` / `reception-enabled` | `true` / `true` | 默认走内存异步 `BotBrainService` |
| Java (`customer-service`) | `supportflow.bot.runtime-source-enabled` / `runtime-result-enabled` / `runtime-read-tools-enabled` / `runtime-ticket-create-enabled` / `runtime-ticket-notice-push-enabled` / `runtime-approval-review-enabled` / `runtime-dispatch-enabled` / `runtime-shadow-admission-enabled` | 全部 `false` | Durable Agent Runtime 默认全关闭 |
| Java (`user-service`) | `supportflow.auth.captcha-debug` | `true` (`application.yml:30`) | 默认返回明文验证码（安全隐患，Phase 1 修复） |
| Python (`ai/config.py`) | `runtime_api_enabled` / `runtime_ticket_actions_enabled` / `runtime_approval_review_enabled` / `runtime_canonical_planner_history` / `runtime_ticket_proposal_enabled` | 全部 `False` | Runtime API 与建单提案默认关闭 |
| Python (`ai/config.py`) | `rag_search_mode` / `rag_rerank_mode` | `"auto"` / `"auto"` | 默认退化为纯向量检索，跳过 Hybrid RRF 与重排 |
| Python (`ai/config.py`) | `rag_require_extractive_support` / `rag_require_grounded_reply` / `rag_require_policy_review` | 全部 `False` | 默认不强制逐句引用与原文核查 |
| Python (`ai/config.py`) | `brain_context_max_bytes` | `0` | 默认关闭有界上下文 |
| Python (`chat_transport.py`) | `SUPPORTFLOW_AI_CIRCUIT_BREAKER_ENABLED` | 未设置（Falsy） | 熔断器默认关闭 |

### 1.4 独立组件断链与评测真实性核验结论

1. **安全与隔离（WP-01 ~ WP-03）**: Gateway 仅拦截 `/api/customer/internal/**`，放行 `user/tenant/billing/ops/realtime` 内部接口；9 个内部 Controller 无认证；`ConnectionRegistry` 与 `offlineVisitors` 以裸 `sessionNo` 为键导致跨租户串推；`SessionService.appendMessage` 幂等命中未校验发送主体/类型/可见性/内容摘要；Java/Python 日志仍存在 JWT、消息正文、邀请码与明文邮箱泄露。
2. **可靠性与计费（WP-04 ~ WP-06）**: `agent_event_outbox` 无 `HELD` 恢复/跳过/归档与未知副作用核销，单条 `HELD` 永久阻塞会话且泄露配额；默认客服仍走内存 `BotBrainService`，未接入持久化 Outbox 与统一 Worker；`BillingUsageCollector` 先内存累计 60s 再落单行 Outbox，存在崩溃丢数、回滚误计与跨日归属偏差，且 `BillingService.quotaOf` 将月度 AI 配额直接当成日限额（放大 30 倍）。
3. **Agent / Context / RAG / ModelGateway（WP-07 ~ WP-12）**: `IntentRouter`、`CustomerAgentLoop`、`ContextEngine`、`ModelGateway` 在 `ai-service/ai/` 生产路径下**调用数为 0**；`ai/rag/store.py` 未过滤 `embedding_model` 导致向量空间污染；`ModelGateway` 仅在单测使用，且无 RPM/TPM 限流与重试退避。
4. **观测与评测（WP-13 ~ WP-15）**: Java 无 W3C `traceparent` 传播；Python `start_span` 仅覆盖 3 个节点（其中 2 个在未接入模块）；Langfuse 同步阻塞导出且无有界队列与丢弃统计；`golden_eval_runner.py` 存在 `expected_tools` 回填、空 `model.invoke`、`tool.execute` 白名单假成功、HITL 标签自证、零分母默认 `1.0` 以及 40 条校准集 `cohens_kappa = 0.0` 等失真问题。
5. **部署与 SRE（WP-16 ~ WP-18）**: 缺少 Java/Python/Frontend Dockerfile 与全栈 Compose；缺乏 `/actuator/prometheus` 与 Python `/metrics`；`SchemaReadinessFilter` 与 `ai/core/db.py` 存在每请求无缓存/无连接池开销。

---

## 2. 阶段实施路线图

| 阶段 | 包含工作包 | 核心目标与门禁 |
|---|---|---|
| **Phase 0** | 基线冻结与追踪 | 冻结 HEAD、校验编译与单测环境、建立 3 份追踪文档并提交 |
| **Phase 1** | WP-01, WP-02, WP-03 | 修复全部 P0/P1 安全、WebSocket 隔离、消息幂等与日志脱敏，通过真实跨服务与 PG 门禁 |
| **Phase 2** | WP-04, WP-05, WP-06 | Outbox HELD 运维恢复、默认客服接入持久化 Outbox 与多租户调度、计费事件落库与对账 |
| **Phase 3** | WP-07, WP-08, WP-09 | 统一 Agent Host + `IntentRouter`、通用 Tool Calling + HITL、正式接入 `ContextEngine` |
| **Phase 4** | WP-10, WP-11, WP-12 | Embedding 向量空间隔离、RAG 四路复测与 Grounding、统一 `ModelGateway` 与配额账本 |
| **Phase 5** | WP-13, WP-14, WP-15 | 跨服务 OTel + Langfuse 异步导出、重构真实 Evals 门禁、运行 10 项量化基准实验 |
| **Phase 6** | WP-16, WP-17, WP-18 | 全栈容器编排、CI/CD 发布回滚验证、SRE 指标与多实例/故障演练 |
| **Final** | Scenario 01–10 | Feature Flag 开/关双模式十项端到端业务验收与总结报告交付 |
