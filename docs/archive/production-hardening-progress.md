# SupportFlow 生产级改造实施进度追踪

验收分支的实施结果、34 项状态和预生产依赖见 [生产验收记录](../production-hardening-final-report.md)。下方为工作包记录。

| 验收分支工作包 | 提交 | 证据与状态 |
| --- | --- | --- |
| 34 项门禁及十条业务场景 | `6585173`、`9eed388` | [生产验收总计划](production-acceptance-plan.md) 已同步五条评审意见，复核多实例基线，并补充主备切换期间未知写入的核销门禁。 |
| 预生产签收边界 | `972378c` | 支付宝沙箱独立交付，明确旧主隔离期间的发布和迁移门禁，以及 O07 核心与实连子项的验收关系。 |
| 付费订单确认权限 | `48fad94` | 默认关闭模拟付款。平台仍可核对对公到账，免费套餐仍可开通。五项计费专项和前端生产构建通过。 |
| 套餐生效回执 | `1cb167f` | 已验证计费到租户服务的签名协议、租户库事务回执、并发重试与乱序处理。 |
| 支付宝沙箱确认与待生效任务 | `bfbe5ce` | PG17 实测同号异租户各一条收款流水。订单、流水和待生效任务一起回滚。双任务执行者验证生效投递接管及旧尝试不能覆盖新回执。 |
| 支付宝沙箱收银台与对账 | `c548c1d` | 本地生产 Compose 验证两笔签名替身订单，分别走重复回调和主动查询。在停止新收款后仍各写一条流水并完成生效。27 项浏览器回归通过。支付宝官方沙箱、真实预生产及远端 CI 待签收。 |
| 微信回调及消息去重 | `96e592c` | 公众号、小程序各用明文和 AES 模式验证首次写入失败、重投及重复投递。失败时消息和去重回执均回滚，后续只保留一条消息和一条回执。出站回复、真实供应商重试及公网联调待验。 |
| 微信供应商诊断脱敏 | `d159d74` | 掩码处理 OpenID。错误码与已知处理提示仍可查询，供应商响应原文和带凭据的请求地址不会进入应用错误。两项专项和客服模块常规回归通过。 |
| 微信渠道出站回复 | `2ba8244` | 本地生产 Compose 验证公众号 Runtime 和小程序旧版路径从 AES 回调到回复。两套应用各刷新一次过期凭据并成功送达一条回复。坐席回复按会话绑定发送，其它会话绑定及内部备注无外发。微信实连、跨节点凭据刷新和未知送达状态的人工核销待验。 |
| 原生邮件入站去重 | `acb3f6a` | 使用 PostgreSQL 冲突处理保持邮件入站事务可继续提交。验证回滚后可重投，重复回执不会阻断同事务后续写入。兼容既有去重键，支持超长 Message-ID 并掩码邮件发送地址。SMTP 受理回执持久化与邮件协议联调仍待验。 |
| 企业邮箱 TLS 协议回放 | `831706f` | 本地生产 Compose 连通认证 IMAPS 和 SMTPS。两个租户收到相同 Message-ID，各重投一次，每个租户各产生一份数据库回执、一条客户入站消息、一张工单及一封同线程受理邮件。已接入 CI 配置，远端执行、外部邮箱、双副本接管和 SMTP 未知结果待验。 |
| 邮件受理回执持久化 | `70b188c` | 工单与待发回执同事务提交。入队故障回滚后，原邮件重新扫描成功。SMTP 连接失败后强杀原进程，两个替换副本仅完成一次投递。SMTP 接收确认丢失后保留 `UNKNOWN`，管理员按 Message-ID 核销，跨租户管理员及普通坐席均不能查询或核销。 |
| 热线回调与语音协议 | `f8a8038` | 同一通话的数据库操作按租户和呼叫号串行提交，提交后才触发录音转写。两个租户使用相同模拟呼叫号，各回放三次重复事件，各一张工单，均收到签名语音接口的转写和 WAV 响应。 |
| 客服调度收尾 | `f83b932` | 两个客服实例的质检、标签和绩效调度被各自 PostgreSQL 锁挡住。释放后各产生一份预期结果，下个聚合周期无重复告警和标签。同次验证工单 SLA 由存活副本接管。 |
| 真实模型评测 | `09adce6`、`5c1e0e8` | DeepSeek Golden 186/200、工具执行 45/45、数据集 Trace 200/200。40 条 Judge 样本均为模型实判，38/40 一致，κ=0.90。Qwen 文本账号受限，百炼 Hard RAG 实测未通过。 |
| 注册、重置密码、登录二次验证跨副本 | `b000d24` | 本地通过。双副本接口、原子消费、共享冷却、五次登录失败跨节点锁定，以及 `user_db_003` 前版 SQL 兼容性均已验证。 |
| PostgreSQL WAL 恢复与 RustFS 共同恢复点 | `5e06f35` | 本地通过。合成数据的故障到数据库与对象校验通过用时 16.328 秒。预生产独立故障域、实际容量和业务探针门禁待签收。 |
| Runtime 工单审批与旧协议兼容 | `bb56ec3` | 本地通过。493 项 PostgreSQL 用例及 Java/Python 跨服务组合门禁均通过。当前审批策略和旧协议分别用独立测试监听器验证。 |
| PostgreSQL 故障切换与旧主回归 | `367834c` | 同宿主机通过。隔离旧主后 40 条确认写入均保留，旧节点在新卷恢复为只读同步备库。 |
| JWT 轮换及 WebSocket 重连 | `964dc15` | 本地通过。坐席和访客用重叠期的新旧令牌重连，访客补拉轮换前已确认消息，旧令牌在撤销后被拒绝。 |
| Snowflake Worker ID 租约 | `9295507` | 本地通过。20,000 个并发 ID 无重复，失租停止发号，编号复用跨过旧时间上界。双副本实际注册的 Worker ID 不同，主备切换保留时间上界。 |
| 月度出账调度与接管 | `ca31d69` | 本地通过。两个计费副本共用 PostgreSQL 锁，首个副本停止后另一副本补齐同账期遗漏项，已出账条目保持原样。 |
| 上一版应用镜像回滚 | `53fc35a` | 本地通过。停收新版任务并排空后，按镜像 ID 切换用户、客服及 AI 服务。旧镜像在升级后的库上完成登录和访客回复，六库迁移记录与既有回执保留。 |
| 客服共享调度 | `367b0ce` | 六项扫描分别加锁。双副本工单 SLA 证明锁止、节点退出后接管及一次通知。其余五项业务副作用的双节点回归继续逐项验收。 |
| 认证与邮件应用日志脱敏 | `fa13d0e` | 删除密码重置日志中的原始账号与认证日志中的客户端 IP。邮件异常只记录类型；Maven 与未知账号日志专项通过。 |
| WebSocket 多副本消息交付 | `52796d5` | 两个生产 Compose 实时节点验证普通消息、内部备注可见性、相同消息键重试、监听断开后补齐、重连同步和同号异租户隔离。在线状态与分派事件继续逐项验证。 |
| WebSocket 访客在线状态与自动结束 | `2e1956f` | 两个真实实时副本共享访客连接状态。单个连接断开后另一个连接维持在线。节点被强制终止后租约到期，会话只关闭一次，另一个租户的同号会话维持在线。 |
| Ops 租户通知写入回执 | `b92e5a9` | 客服按实际写入返回回执，Ops 收到应用层成功和正向回执后才确认。客服与运营模块回归覆盖写入失败、广播部分成功和 HTTP 200 内的应用错误。 |
| Ops 告警定时评估与接管 | `7a7bda5` | 两个 Ops 副本验证人工与自动评估共用数据库锁。两租户产生 4 条事件，2 条静默，2 条已落库通知丢失回执后由存活副本重新确认，客服库仍只有 2 条通知。 |
| 坐席跨副本在线状态与自动分派 | `48b05fa` | 两个实时副本通过单连接断开、监听失联后分派补齐、同号异租户隔离、容量限制、节点退出后的租约过期及状态读取验证。 |
| 人工会话状态跨副本 | `e3376b1` | 两个实时副本验证人工认领、退回、转接、关闭、监听断开后恢复最新状态以及同号异租户隔离。消息与自动分派组合回归、版本兼容、Java、真库和浏览器回归通过。 |
| 知识库发布、模型换版与回滚（场景 02） | `f026ced` | 本地生产 Compose 经真实入口上传、发布、检索和引用。两版协议替身验证向量隔离与关键词回退，索引从 4 个切片切换到 1 个后精确恢复。错误引用拒答及双节点人工操作组合回归通过。预生产真实模型待复验。 |
| 动态多工具访客链路（场景 04） | `f91f340` | 本地生产 Compose 同一句提问验证了三种与两种业务读取分支，两次 Run 均由访客收到回复并写入一条回执。修复准入预算、会话序号传输和已核验状态在模型上下文中的保留。109 项相关单测及 39 项真库准入和存储测试通过。 |
| 人工审批建单（场景 05） | `c6620ba` | 本地生产 Compose 已通过。真实会员档案驱动提案，主管审批后由专用 Worker 恢复，通过一张工单、一条回执、实时通知和重连补拉验证终态。重复审批幂等，拒绝和撤销无建单。76 项相关单测通过。已加入 CI 配置，远端执行待确认。 |
| Worker 崩溃恢复（场景 06） | `8fdecd6` | 本地生产 Compose 已通过。真实终止首个 Worker，第二副本等待租约自然过期后接管。复用 3 份检查点，旧租约无法续期或提交终态，访客收到一条新回复和一条数据库回执。门禁已接入 CI 配置。 |
| 未知副作用核销（场景 07） | `5b9951b`、`6889549` | 本地生产 Compose 已通过。故障代理丢弃工单和转人工的提交确认，真实运维命令按原回执核销。工单、回执、通知各一份，原会话的下一条任务恢复执行。缺回执的分支保持阻塞。81 项相关单测通过，已加入 CI 配置。 |
| 模型供应商故障（场景 08） | `64b3d45`、`cc80571`、`78ce8aa`、`10f33ba` | Worker、知识问答和质检通过本地生产 Compose 主备切换、熔断及回切验证。4 个 Worker Run 走备用，产生 8 条用量回执。6 次 API 问答和 1 次质检走备用，API 主备 14 次物理请求均可通过请求号核对用量行。同构预生产及真实供应商联调待签收。 |
| 安全与多租户（场景 09） | `1b4d1b7` | 本地生产 Compose 通过。双租户同号会话由两个实时节点和两个 Worker 并发处理，同键仅产生两条访客消息及两份回执。客服和 AI 运行角色仅能读取所属租户。两条请求分别关联实际导出的 8 个 Python API 及 Worker 观测节点。真实预生产入口与接收端待签收。 |
| 成本与观测（场景 10 本地门禁） | `1281b74`、`abe08fd`、`fe22616` | 双 Worker 验证出站前预留和同租户并发拒绝。两笔模拟供应商请求的用量、成本日账和运营导出核对一致。成功与拒绝 Run 分别收到 22 和 11 个 Python 观测节点，OTLP 与 Langfuse 的标识及父子关系一致。供应商账单及同构预生产待签收。 |
| Java 与 Python Trace 父链、Collector 停机恢复 | `b40b63d` | 本地真实 Collector 实收 Java 客服入口及 Outbox 入队 Client Span，与 Python 入队及 Worker 的父节点对应。Collector 停机期间一个访客 Run 在 2.875 秒完成并收到回复，重启后新 Run 的跨进程父链恢复。预生产接收端和恢复压力测试待签收。 |
| 生产 Compose 候选镜像组合门禁 | `8c01f85` | 全套镜像在绑定前端临时端口前一次构建。重建九个应用镜像及 Worker 和迁移镜像，场景 04、05、06、09、10 在同一部署通过。 |
| 审批、接管和取消的运行追踪 | `2e5b3b9` | 本地真实 Collector 核对批准恢复、拒绝、撤销、强杀接管、认领取消五个分支的真实父节点和异步关联。强杀前已收到第一尝试父节点和已送达步骤。取消后无结果回执或新 AI 回复。 |
| 正常入口的任务超时与死信恢复 | `937646b` | 同一次本地生产 Compose 复验认领取消。任务过真实 120 秒排队期限后以 `DEADLINE_EXCEEDED` 结束，无执行和回复回执。授权主管通过 API 重投 `HELD` 事件，保留一条审计、一次运行及一份回复回执。 |
| Runtime 向量与聊天共享模型配额 | `805ee85` | Worker 查询向量经统一网关执行。真实 PG 验证向量调用耗尽 RPM 后，聊天在出站前被拒绝，未尝试备用供应商。35 项相关真库测试及 168 项单测通过。 |

> **基线 Commit**: `353b09190da3f217cb764997e969602917cfb588`
> **状态枚举**: `NOT_STARTED` | `IN_PROGRESS` | `IMPLEMENTED` | `VERIFIED` | `BLOCKED`
> **规则**: 仅当实际代码改动完成并通过对应层级（单元 / 真实 PG / 真实服务 / 端到端）验收后，方可将状态标记为 `VERIFIED`。

---

## 总览矩阵

| 任务编号 | Phase | 名称 | 优先级 | 完成状态 | Git Commit SHA | 实际业务入口 |
|---|---|---|---|---|---|---|
| WP-01 | Phase 1 | 统一内部接口认证与授权 | P0 | `VERIFIED` | `b1051acd02dc2ed82c8b8fde166a62e270ce7852` | Gateway `TenantGuardFilter` + 6 个 Java 服务 `/api/*/internal/**` + AI 内部鉴权 |
| WP-02 | Phase 1 | WebSocket 全链路租户隔离 | P0 | `VERIFIED` | `9b74bea4b7b00630cfeb6a2f1ab3255f75c4a6d5` | `supportflow-realtime-service` `/ws/realtime`、`ConnectionRegistry`、`RealtimeWebSocketHandler` |
| WP-03 | Phase 1 | 消息幂等安全与敏感数据保护 | P0/P1 | `VERIFIED` | `d3be66fb315eb93f5a54180c1ce3eb3e4cfcbf80` | `SessionService#appendMessage` + Java/Python 日志与 Telemetry 脱敏 |
| WP-04 | Phase 2 | 完善 Outbox HELD 管理与补偿 | P1 | `VERIFIED` | `df450c2ded7b5588d4d49dd3d97c80c6a3f0155f` | `AgentEventOutbox`、`AgentDispatchSchedule`、Outbox 运维管理与核销接口 |
| WP-05 | Phase 2 | 默认客服链路持久化 | P1 | `VERIFIED` | `dcaa94fd99b1e74a3914cd9100d2ccd60e5a1515` | `SessionService#scheduleBotReply` -> 持久化 Outbox -> `RuntimeWorker` -> 结果发布 |
| WP-06 | Phase 2 | 计费用量事件可靠性 | P1 | `VERIFIED` | `997f30cd1bc7172a87fc9508fd64b7515ec5f714` | `BillingUsageCollector`、`billing_usage_event`、`BillingUsageOutbox`、`UsageMeterService` |
| WP-07 | Phase 3 | 构建统一 Agent Host 与 IntentRouter | P1 | `VERIFIED` | `3f1fea7` | 统一 Agent Runtime Host、`IntentRouter`、`brain.py`、`CustomerAgentLoop` |
| WP-08 | Phase 3 | 完善通用 Tool Calling 与 HITL | P1 | `VERIFIED` | `b8a7c20` | `ToolRegistry`、`ToolExecutor`、7 个业务工具、`TicketApprovals` |
| WP-09 | Phase 3 | ContextEngine 与 Memory 正式集成 | P1 | `VERIFIED` | `6c0a027` | `ContextEngine` 接入 `brain.py` / `rag` / `CustomerAgentLoop` |
| WP-10 | Phase 4 | Embedding 向量空间与知识版本治理 | P1 | `VERIFIED` | `3db1c3a` | `ai/rag/store.py`、`embedding.py`、`KbService.java`、暂存/发布/回滚 |
| WP-11 | Phase 4 | RAG 检索与 Grounding 优化 | P1 | `VERIFIED` | `f471169` | `ai/rag/{pipeline,graph,reranker,grounded_reply}.py` |
| WP-12 | Phase 4 | 统一 Model Gateway 与资源治理 | P1 | `VERIFIED` | `1c32ee6` | `ModelGateway`、统一调用适配器、RPM/TPM 限流、Reserve-Execute-Settle |
| WP-13 | Phase 5 | OpenTelemetry 与 Langfuse 真实全链路集成 | P1 | `VERIFIED` | `b642cc2` | Gateway/Java `TraceFilter` -> `AgentEventOutbox` -> `AgentRuntimeClient` -> Python OTel + 10 节点 Span + Langfuse 异步导出 |
| WP-14 | Phase 5 | 重构 Evals 与 CI 回归门禁 | P1 | `VERIFIED` | `789c949` | `golden_eval_runner.py`、`llm_judge_calibration.py`、`fault_recovery_suite.py` (`a9987de`)、`security_redteam_suite.py` |
| WP-15 | Phase 5 | 量化实验与真实业务基准测试 | P1 | `BLOCKED` | `a9987de` | `.local/verification/phase5/`（离线/PG17 5 项全量基准通过；付费实模 `--live-qwen` 待外部费用授权） |
| WP-16 | Phase 6 | 完整部署体系 | P1 | `VERIFIED` | `e67fa25` | 7 Java 服务 + `ai-service` + `frontend` Dockerfiles、`compose.yaml` / `compose.production.yaml`、`.env.example`、`docs/deployment.md`（环境变量校验补正于 `fff11d5`） |
| WP-17 | Phase 6 | CI/CD、发布与回滚 | P1 | `VERIFIED` | `7a61eab` | `.github/workflows/verification.yml`、安全扫描 `check_security_hygiene.py`、回滚兼容演练 `test-migration-rollback-compat.py`（扫描单测修正在 `fff11d5`） |
| WP-18 | Phase 6 | SRE、并发验证与故障演练 | P1 | `VERIFIED` | `79b2514` | 7 Java `/actuator/prometheus`、Gateway/Realtime 探针、Python `/api/internal/metrics/prometheus`、4 Worker PG17 并发演练与 6 库恢复演练 |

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
- **修改方案**:
  1. 在 Gateway `TenantGuardFilter` 统一拦截所有 `/api/*/internal/**` 与 `/api/*/internal` 并返回 `404`；收窄 Gateway Actuator 暴露端点（移除 `gateway`）与默认空 `jwtSecret`；关闭 `user-service` 默认 `captcha-debug`。
  2. 在 `supportflow-common` 实现 `InternalServiceAuth`（`X-SupportFlow-Internal-Auth` HMAC-SHA256 绑定调用方、目标服务、租户、方法、路径、请求体哈希、时间戳、Nonce 与 Scope）、`InternalReplayCache`、`InternalBodyHashFilter` 与 `InternalServiceAccessInterceptor`（fail-closed：未声明注解的 `/internal/` 返回 `404`，区分独立 Caller 密钥与平台/租户范围）。
  3. 为 5 个下游服务的 9 个内部 Controller 配置 `*InternalAccess` 与 `@InternalServiceEndpoint`，并全量签名 12+ 个跨服务 HTTP Client 及 AI 内部鉴权校验（收紧 `gateway` 路由白名单）。
- **涉及文件**:
  - `backend/supportflow-common/.../auth/{InternalServiceAuth,InternalReplayCache,InternalCallerContext,InternalServiceEndpoint,InternalBodyHashFilter,InternalServiceAccessInterceptor}.java`、`AuditLogClient.java`
  - `backend/supportflow-gateway/.../{TenantGuardFilter,TenantGuardProperties,TenantQuotaCache,TenantUsageReporter}.java`、`application.yml`
  - `backend/supportflow-{user,tenant,billing,ops,realtime}-service` 各 `*InternalAccess`、`*InternalController`、客户端签名类及 `*AuthTest.java`
  - `backend/supportflow-customer-service/.../internal/{CostGuardClient,RealtimeNotifyClient,SecurityOpsClient,TenantListClient,UserNameClient,UserRoleClient}.java`
  - `ai-service/ai/core/internal_auth.py`、`ai-service/tests/unit/test_internal_auth.py`、`scripts/security/{unit_runtime_env,acceptance_runtime,cost_guard,test_core}.py`、`scripts/{lib/local_env,setup-local-env}.py`
- **数据库迁移**: 无。
- **测试结果**: Level 1 Java 9 模块 `mvn verify` 通过；`unit_runtime_env.py` 3/3 通过；`pytest tests/unit` 1318 通过 / 6 跳过；Level 3 `scripts/verify/test-security-flow.py` 全三场景通过（含 6 组网关 `/api/*/internal/**` 404、`/actuator/gateway` 404、`cost_guard` 14 项检查）。
- **实际业务入口**: Gateway 路由过滤器与各服务内部控制器。
- **剩余风险**: 当前 `InternalReplayCache` 为单实例内存有界缓存（100k）；多实例部署下的分布式防重放将在 Phase 6 多实例协调时统一评估与加固。
- **Git Commit SHA**: `b1051acd02dc2ed82c8b8fde166a62e270ce7852`
- **完成状态**: `VERIFIED`

### WP-02：WebSocket 全链路租户隔离
- **任务编号**: WP-02
- **原始问题**: `ConnectionRegistry.sessionSubscribers` 与 `RealtimeWebSocketHandler.offlineVisitors` 以裸 `sessionNo` 为键，而数据库仅保证 `(tenant_code, session_no)` 租户内唯一，导致相同 `sessionNo` 跨租户消息/机器人回复/状态/在线状态串推与互相覆盖；`CONNECTED` 帧泄露全平台连接数；`notifyMessage` 未按 `visibleTo` 限制内部备注；`IdleConnectionMonitor` 先 `unbind` 导致跳过离线关闭逻辑。
- **当前源码证据**:
  - `backend/deploy/db-init/customer_db.sql:162` (`uk_tenant_session_no`)
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/ConnectionRegistry.java:56-68,87-98,166-175`
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/RealtimeWebSocketHandler.java:78,116,435,453-502,654-658,767-783,806-831,884-901`
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/IdleConnectionMonitor.java:40`
- **修改方案**:
  1. 引入复合键 `SessionKey(tenantCode, sessionNo)` 重构 `ConnectionRegistry.sessionSubscribers` 与 `RealtimeWebSocketHandler.offlineVisitors`，在订阅、广播、认领同步与重连补拉链路严格核验租户归属与访客会话绑定。
  2. `CONNECTED` 帧改为按租户统计连接数；`saveAndBroadcast` 与 `notifyMessage` 按 `visibleTo`（`visibleTo=2` 仅坐席可见）过滤访客；修复 `IdleConnectionMonitor` 先关连接再触发离线清理；支持可配置 `SUPPORTFLOW_WS_ALLOWED_ORIGINS`。
- **涉及文件**:
  - `backend/supportflow-realtime-service/src/main/java/io/supportflow/realtime/ws/{SessionKey,ConnectionRegistry,IdleConnectionMonitor,RealtimeWebSocketHandler,WebSocketConfig}.java`、`config/RealtimeProperties.java`、`application.yml`
  - `backend/supportflow-common/src/main/java/io/supportflow/common/logging/LogSanitizer.java`
  - `backend/supportflow-realtime-service/src/test/java/io/supportflow/realtime/ws/WebSocketTenantIsolationTest.java`
- **数据库迁移**: 无。
- **测试结果**: `WebSocketTenantIsolationTest`（同 `sessionNo` 双租户全链路隔离）通过；Level 3 `scripts/verify/test-security-flow.py` 真实 WebSocket 访客/坐席隔离、断线重连 `SYNC` 与内部备注隔离全三场景通过。
- **实际业务入口**: `ws://*/ws/realtime` 与 `PresenceController` 下行广播。
- **剩余风险**: 单实例内存会话注册表，多实例横向扩展需黏性会话或集中状态协调（将在 Phase 6 评估）。
- **Git Commit SHA**: `9b74bea4b7b00630cfeb6a2f1ab3255f75c4a6d5`
- **完成状态**: `VERIFIED`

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
- **修改方案**:
  1. 在 `SessionService#appendMessage` 锁前与锁后双次校验 `verifyIdempotentReuse`：发送方身份不匹配拒绝访问（`40301`），消息类型/可见范围/SHA-256 摘要冲突返回 `40901` 且绝不回传原消息；在 `AgentResultReplies` 与 `AgentTicketCreations` 将幂等 key 被占冲突映射为 `40903`/`40906`；前端 `realtime.ts` 改用 `crypto.randomUUID()`。
  2. 全栈落实现敏感日志与遥测脱敏：Java 侧使用 `LogSanitizer` 脱敏邮箱、手机号、query `?token=`、邀请码及消息正文；`QaAiClient` 默认关闭 `log-payload`；Python 侧新增 `SensitiveDataFilter` 并扩展 `telemetry.py` 脱敏邮箱/身份证号/卡号/JWT/`X-SupportFlow-*` 凭证。
- **涉及文件**:
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/service/session/SessionService.java`、`service/bot/{AgentResultReplies,AgentTicketCreations}.java`、`internal/QaAiClient.java`、`wechat/WeChatInboundService.java`、`nativechannel/{MailInboundPoller,MailOutboundSender,NativeOutboundClient}.java`
  - `backend/supportflow-customer-service/src/test/java/io/supportflow/customer/config/{SessionMessagePostgresTest,AgentShadowAdmissionPostgresTest}.java`
  - `backend/supportflow-realtime-service/.../AuthHandshakeInterceptor.java`、`AuthHandshakeInterceptorTest.java`、`backend/supportflow-user-service/.../MemberMailService.java`、`backend/supportflow-tenant-service/.../AiUsageClient.java`、`backend/supportflow-common/.../LogSanitizerTest.java`
  - `frontend/src/utils/realtime.ts`
  - `ai-service/ai/{api/speech,core/llm_gateway,core/logging_config,core/speech_nls,core/telemetry,services/brain}.py`、`ai-service/tests/unit/test_logging_redaction.py`
- **数据库迁移**: 无（保留现有唯一索引，强化服务层校验）。
- **测试结果**: Level 1 Java `LogSanitizerTest`、`AuthHandshakeInterceptorTest` 通过，前端 `vue-tsc -b && vite build` 通过，Python `test_logging_redaction.py` 及全量单测（1318 通过 / 6 跳过）通过；Level 2 `scripts/verify/test-customer-rls.py --with-ai`（184 条真实 PG17 测试含 `SessionMessagePostgresTest` 幂等隔离校验 + 37 条 Python AI RLS 测试）全部通过。
- **实际业务入口**: `SessionService#appendMessage`、实时消息处理与全栈日志链路。
- **剩余风险**: 业务端自定义日志仍需人工规范遵守 `LogSanitizer`；第三方 SDK 原生输出仅在 Logger Handler 层脱敏。
- **Git Commit SHA**: `d3be66fb315eb93f5a54180c1ce3eb3e4cfcbf80`
- **完成状态**: `VERIFIED`

### WP-04：完善 Outbox HELD 管理与补偿
- **任务编号**: WP-04
- **原始问题**: `agent_event_outbox` 超过 8 次重试进入 `HELD` 后会永久阻塞同会话后续事件并占用租户 500 条准入配额；缺少 `Retry / Requeue / Quarantine / Skip / Archive` 运维接口与审计；缺少对 `ai_db.agent_run` 的未知副作用核销；退避缺少 Jitter 且无监控指标。
- **当前源码证据**: `backend/deploy/migrations/sql/customer_db_005_agent_event_outbox.sql`、`AgentEventOutbox.java`、`AgentEventDispatcher.java:51`、`AgentDispatchSchedule.java:20-56`。
- **修改方案**:
  1. 新增版本化迁移 `customer_db_014_outbox_held_management.sql`：扩展 `agent_event_outbox` 生命周期状态（`QUARANTINED`、`SKIPPED`、`ARCHIVED`）及 `retry_budget`（1..64）、`held_at`/`resolved_*` 列，并新增只追加且强制 RLS 的运维审计表 `agent_outbox_operator_audit`。
  2. 为 `QUARANTINED` / `SKIPPED` / `ARCHIVED` 解锁同 `session_no` 后续事件阻塞并释放积压配额；在 `AgentEventDispatcher` 引入带 Jitter 的指数退避与 Micrometer 指标。
  3. 打通 Python Runtime `GET /api/ai/v1/runtime/runs/by-source-event/{source_event_id}` 与 Java `AgentRuntimeClient#findBySourceEvent`，实现 `AgentOutboxOpsService` 在事务外核销 `ai_db.agent_run` 未知副作用（已建 Run 则直接核销为 `DELIVERED`，AI 不可达则 fail-closed 拒绝跳过），并暴露 `/api/customer/agent/outbox/*` 运维 REST 接口（仅 `ADMIN`/`SUPERVISOR` + 审计日志）。
- **涉及文件**:
  - `backend/deploy/migrations/sql/customer_db_014_outbox_held_management.sql`、`manifest.json`、`current-schema.json`、`backend/deploy/db-init/40-runtime-roles.sql`
  - `ai-service/ai/{api/runtime,core/runtime_auth,runtime/store}.py`、`ai-service/tests/unit/test_runtime_api.py`
  - `backend/supportflow-customer-service/.../{bot/AgentEventOutbox,bot/AgentEventDispatcher,bot/AgentDispatchSchedule,bot/AgentRuntimeClient,bot/AgentRuntimeProtocol,bot/AgentOutboxOpsService}.java`、`controller/bot/AgentOutboxOpsController.java`
  - `backend/supportflow-customer-service/src/test/.../{AgentEventOutboxPostgresTest,AgentOutboxOpsServiceTest,AgentRuntimeClientTest,AgentRuntimeProtocolTest}.java`
  - `scripts/{tests/test_migration_engine,verify/test-customer-rls,verify/test-versioned-migrations}.py`
- **数据库迁移**: `customer_db` `014` (`customer_db_014_outbox_held_management.sql`)，已同步 `manifest.json` 与 `current-schema.json`。
- **测试结果**: Level 1 `supportflow-customer-service` 355 run / 0 fail / 0 error；Python `pytest tests/unit` 1318 passed / 6 skipped；Level 2 `test-versioned-migrations.py`（17/17 + 全升级链路含 `013 -> 014`）、`test-schema-drift.py`（107 张表 + 16 故障 + 3 元数据故障拦截）与 `test-customer-rls.py --with-ai`（185 条 Java 真实 PG17 测试含 HELD 隔离/重入队/跳过/归档/核销/审计 + 37 条 Python AI RLS 测试）全部通过。
- **实际业务入口**: `AgentEventOutbox`、`AgentEventDispatcher`、`AgentOutboxOpsService` 与 `/api/customer/agent/outbox/*`。
- **剩余风险**: Outbox 调度器尚未在多实例间引入分布式租约锁定之外的抢占指标看板，将在 WP-18 统一完善。
- **Git Commit SHA**: `df450c2ded7b5588d4d49dd3d97c80c6a3f0155f`
- **完成状态**: `VERIFIED`

### WP-05：默认客服链路持久化
- **任务编号**: WP-05
- **原始问题**: 默认访客消息回复仍走 `TransactionSynchronization.afterCommit` + 进程内 `BotBrainService`（重启/崩溃即丢任务，且多实例不互斥）；Durable Runtime 全套 Feature Flag 默认 `false`、Java 调度绑定单租户、`ticket_worker.py` 未接入 `TicketReplyHandler`、`AgentResultReplies` 缺少 WebSocket 下行推送与人工接管取消联动。
- **当前源码证据**: `SessionService.java`、`BotBrainService.java`、`AgentDispatchSchedule.java`、`AgentResultReplies.java`、`ai-service/ai/runtime/ticket_worker.py`。
- **修改方案**:
  1. 新增 `AgentDurableRoutingPolicy`（支持 `supportflow.bot.durable-reply-enabled` 与 `durable-reply-tenants` 通配符/白名单灰度策略，默认 `false` 保持兼容性），在 `SessionService#scheduleBotReply` 中同事务原子写入 `AgentEventOutbox.enqueueVisitorText(...)` 并与遗留异步 `BotBrainService` 严格互斥；图片消息理解通过 `BotBrainService#submitAsync` 异步执行后交给大脑。
  2. 在 `SessionService` 新增 `appendBotReplyIfResponsible` 行锁守卫修复机器人回复与人工接管之间的 TOCTOU 竞态，并在 `claimSession` / `closeSession` 提交后通过 `AgentSessionCancellationService` + `AgentRuntimeClient#cancelRun` 异步取消进行中的持久化 Run。
  3. 改造 `AgentDispatchSchedule` 支持多租户扫描与每 Tick 最多 8 条事件分发；在 `AgentResultReplies` 与 `RuntimeReplyController` 发布 `AgentReplyPublishedEvent` 并由 `AgentReplyRealtimePublisher` 在事务提交后推送 WebSocket 下行通知；在 `ai-service/ai/runtime/ticket_worker.py` 增加 `--publish-reply` / `publish_reply` 接入 `TicketReplyHandler`。
- **涉及文件**:
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/service/bot/{AgentDurableRoutingPolicy,AgentDispatchSchedule,AgentEventOutbox,AgentResultReplies,AgentRuntimeClient,AgentSessionCancellationService,BotBrainService}.java`
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/{event/AgentReplyPublishedEvent,internal/AgentReplyRealtimePublisher,dto/session/MessageVO,controller/internal/RuntimeReplyController,service/session/SessionService}.java`
  - `ai-service/ai/runtime/ticket_worker.py`、`ai-service/tests/unit/test_ticket_worker.py`
  - `backend/supportflow-customer-service/src/test/java/io/supportflow/customer/{service/bot/AgentDurableWorkflowTest,service/bot/BotBrainDiagnosticsTest,config/AgentDurableExecutionPostgresTest}.java`、`scripts/verify/test-customer-rls.py`
- **数据库迁移**: 无新增表（复用 `customer_db` `agent_event_outbox` / `agent_result_receipt` 与 `ai_db` 运行时表）。
- **测试结果**:
  - `mvn -B -f backend/pom.xml -pl supportflow-customer-service -am verify`: `supportflow-common` 5/5；`supportflow-customer-service` 361 run, 0 failures, 0 errors, 197 PG skipped。
  - `ai-service\.venv\Scripts\python.exe scripts/verify/test-customer-rls.py --with-ai`: Java PG17 `188 passed, 0 failures, 0 errors, 0 skipped`（含 `AgentDurableExecutionPostgresTest` 同事务回滚、TOCTOU 接管拦截、提交后实时推送与取消 Run）；Python AI RLS `37 passed in 6.41s`。
  - `pytest tests/unit -q`（`ai-service`）: `1319 passed, 6 skipped in 30.16s`。
- **实际业务入口**: `SessionService#appendMessage` -> `SessionService#scheduleBotReply` -> `agent_event_outbox` -> `AgentDispatchSchedule` -> AI Runtime Worker（`TicketReplyHandler`）-> `RuntimeReplyController` -> `AgentReplyRealtimePublisher` WebSocket。
- **剩余风险**: 默认 `supportflow.bot.durable-reply-enabled=false` 保持遗留业务兼容，将在 Phase 3（WP-07 统一 Agent Host）与最终双模式端到端验收时开启全量联动验证。
- **Git Commit SHA**: `dcaa94fd99b1e74a3914cd9100d2ccd60e5a1515`
- **完成状态**: `VERIFIED`

### WP-06：计费用量事件可靠性
- **任务编号**: WP-06
- **原始问题**: `BillingUsageCollector` 内存累计 60s 再写入单行 `billing_usage_outbox`（进程崩溃丢失，且 `openSession` 在事务内计数导致回滚多计）；`billing_usage_outbox` 单租户唯一约束导致宕机期与多实例阻塞；使用本地时区 `LocalDate.now()` 导致跨午夜账期错配；`BillingService.quotaOf` 未除 30 导致日 AI 限额放大 30 倍；缺乏事件级账本与重算核对机制。
- **当前源码证据**: `BillingUsageCollector.java`、`BillingUsageReporter.java`、`BillingUsageOutbox.java`、`backend/deploy/db-init/30-usage-batches.sql`、`SessionService.java`、`BillingService.java:270-278`。
- **修改方案**:
  1. 新增 `customer_db` 015 迁移创建 RLS 保护且禁止非超管 `DELETE`/`TRUNCATE` 的事件级账本 `billing_usage_event`（按 UTC 事件日期记账、支持 `(tenant_code, idempotency_key)` 幂等），并将 `billing_usage_outbox` 由单租户单行唯一约束升级为支持多天独立 `PENDING`、`attempts`/`ready_at` 退避与 `HELD` 隔离的多批次队列；新增 `billing_db` 002 迁移在追加式 `billing_usage_batch` 持久化数值增量。
  2. 实现 `BillingUsageEventStore`（`FOR UPDATE SKIP LOCKED` 按 UTC 日期合批封口进 Outbox）与 `BillingUsageOutbox` 多批次重试/HELD/重入队接口；重构 `BillingUsageCollector` 在有 `BillingUsageEventStore` 时直接同事务落库事件（无存储退回内存计数）；修复 `SessionService#openSession` 与 `appendMessage` 回滚多计 bug；改造 `BillingUsageReporter` 使用 UTC 时钟、多天独立退避交付与无用全零快照抑制。
  3. 在 `supportflow-billing-service` 持久化 `billing_usage_batch` 数值增量，新增 `UsageMeterService#reconcileDaily` 与平台管理员接口 `POST /api/billing/usage/reconcile`（支持只读查漂移与事务级重建日表），并修复 `BillingService#quotaOf` 月度 AI 调用配额未按 `ceil(monthly/30)` 折算的 30 倍放大 bug。
- **涉及文件**:
  - `backend/deploy/migrations/sql/{customer_db_015_billing_usage_events,billing_db_002_usage_batch_reconciliation}.sql`、`backend/deploy/migrations/{manifest,current-schema}.json`、`backend/deploy/db-init/40-runtime-roles.sql`
  - `backend/supportflow-customer-service/.../service/metrics/{BillingUsageEventStore,BillingUsageOutbox,BillingUsageCollector,BillingUsageReporter}.java`、`SessionService.java`
  - `backend/supportflow-billing-service/.../{dto/UsageReconcileVO,mapper/BillingMapper,service/UsageMeterService,service/BillingService,controller/BillingController}.java`、`BillingMapper.xml`
  - `backend/supportflow-customer-service/src/test/java/io/supportflow/customer/config/BillingUsageEventPostgresTest.java`、`backend/supportflow-billing-service/src/test/java/io/supportflow/billing/service/{BillingUsageBatchPostgresTest,BillingQuotaCalculationTest}.java`、`scripts/verify/{test-usage-batches,test-versioned-migrations,test-customer-rls}.py`、`scripts/tests/test_migration_engine.py`
- **数据库迁移**: `customer_db` `015`、`billing_db` `002`。
- **测试结果**:
  - `test-versioned-migrations.py`: 6 库增量升级全过（含 `customer_db` `014 -> 015`、`billing_db` `001 -> 002`）与 `test_migration_engine.py` 17/17 通过。
  - `test-schema-drift.py`: 108 张表结构、16 SQL 故障与 3 元数据故障拦截全过。
  - `test-usage-batches.py`: `BillingUsageOutboxPostgresTest` 8/8 + `BillingUsageEventPostgresTest` 4/4（崩溃恢复、回滚同步撤销、幂等、跨 UTC 午夜隔离、`HELD` 隔离重入队、RLS/禁删）+ `BillingUsageBatchPostgresTest` 7/7（数值增量落库、只读核对发现漂移、`repair=true` 从不可变批次账本恢复日表）全过。
  - `mvn -B -f backend/pom.xml verify`: 全部 9 个模块 `BUILD SUCCESS`（含 `BillingQuotaCalculationTest` 与全部 `billing-service` 单测 13 run, 0 fail/err）。
  - `test-customer-rls.py --with-ai`: Java PG17 `188 passed, 0 failures, 0 errors` + Python AI RLS `37 passed in 10.22s`。
  - `test-security-flow.py`: `FRESH DEFAULT` / `LEGACY UPGRADE` / `FRESH CLI INIT` 三场景全过。
- **实际业务入口**: `SessionService#openSession` / `appendMessage` / `*AiClient` -> `BillingUsageEventStore` -> `BillingUsageReporter` -> `BillingUsageClient` -> `UsageMeterService` / `/api/billing/usage/reconcile` & `BillingService#quotaOf`。
- **剩余风险**: 在无事务的独立 AI HTTP 调用路径（`*AiClient#countAiCall`）中，用量事件按单条自动提交写入 `billing_usage_event`，若外部 HTTP 已扣费但本地写事件失败仍有极小窗口，可在后续结合 Model Gateway 预留结算（WP-12）进一步收口。
- **Git Commit SHA**: `997f30cd1bc7172a87fc9508fd64b7515ec5f714`
- **完成状态**: `VERIFIED`

### WP-07：构建统一 Agent Host 与 IntentRouter
- **任务编号**: WP-07
- **原始问题**: `IntentRouter` 与 `CustomerAgentLoop` 仅在单测与 benchmark 中调用，未接入 `ai-service` Worker 或 FastAPI 业务入口；生产存在同步 `brain.py` 与受限 `TicketReadLoop` 两套割裂路径。
- **当前源码证据**: `ai-service/ai/runtime/intent_router.py:158-357`、`ai-service/ai/runtime/agent_loop.py:346-616`、`ai-service/ai/runtime/ticket_worker.py:32-116`、`ai-service/ai/agents/brain.py:484-525`。
- **修改方案**: 新增 `Settings.runtime_unified_host_enabled`、`runtime_unified_host_tenants` 与 `is_unified_host_tenant()` 灰度配置；实现 `UnifiedAgentHost` 统一封装 `IntentRouter` 与 `CustomerAgentLoop`；扩展 `TicketReplyHandler` 同时兼容 `text` 与 `summary` 输出字段；在 `ticket_worker.py` 新增 `build_unified_worker` 与 `--unified-host` CLI 入口，并保留现有 `TicketReadLoop` 与 `brain.py` 默认兼容路径。
- **涉及文件**:
  - `ai-service/ai/config.py`
  - `ai-service/ai/runtime/unified_host.py`
  - `ai-service/ai/runtime/publication.py`
  - `ai-service/ai/runtime/ticket_worker.py`
  - `ai-service/tests/unit/test_unified_agent_host.py`
- **数据库迁移**: 无新增迁移（复用现有 `agent_run`/`agent_checkpoint`/`agent_outbox`）。
- **测试结果**: `pytest tests/unit -q` -> `1324 passed, 6 skipped` (21.09s，含 `test_unified_agent_host.py`)。
- **实际业务入口**: `UnifiedAgentHost` / `ticket_worker.py --unified-host` / `Settings.is_unified_host_tenant()`。
- **剩余风险**: 默认 `runtime_unified_host_enabled=false` 以维持灰度兼容，Phase 6/终验将执行 Feature Flag OFF/ON 双模式全链路验证。
- **Git Commit SHA**: `3f1fea7edfd02f3f6a5aa658636bc750a8c3352f`
- **完成状态**: `VERIFIED`

### WP-08：完善通用 Tool Calling 与 HITL
- **任务编号**: WP-08
- **原始问题**: `get_customer_profile`、`get_session_history`、`search_knowledge` 与 `propose_ticket` 未在默认运行时 Worker 注册接入；`agent_approval` 硬编码单一 `create_ticket` 操作；`RuntimeTicketCreateController` 将 `require_approval` 耦合到 `noticeTenant`；`Limits` 缺少单 Run Token 预算。
- **当前源码证据**: `ai-service/ai/runtime/tools.py`、`profile_tools.py`、`knowledge_tools.py`、`approvals.py:13-16`、`ai_db_006_agent_approval.sql:30-33`、`RuntimeTicketCreateController.java:128`、`types.py:35-48`。
- **修改方案**: 将 Java `RuntimeTicketCreateController` 的 `requireApproval` 与 `noticeTenant` 解耦，改为独立配置属性 `supportflow.bot.runtime-ticket-require-approval`（默认 `true`）；在 `Limits` 新增可选 `max_total_tokens`（保持 `RunInput.hash(Limits())` 向后兼容），在 `ExecutionContext` 追踪累计 Token；在 `ChatProfile` 新增 `max_run_tokens` 并于 `RuntimeChatClient.complete` 强制执行 `RUN_TOKEN_BUDGET_EXCEEDED` 预算拦截；在 `ticket_worker.py` 注入 `runtime_max_run_tokens`。
- **涉及文件**:
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/controller/internal/RuntimeTicketCreateController.java`
  - `backend/supportflow-customer-service/src/test/java/io/supportflow/customer/controller/internal/RuntimeTicketCreateApprovalPolicyTest.java`
  - `ai-service/ai/config.py`
  - `ai-service/ai/runtime/types.py`
  - `ai-service/ai/runtime/worker.py`
  - `ai-service/ai/runtime/models.py`
  - `ai-service/ai/runtime/ticket_worker.py`
  - `ai-service/tests/unit/test_runtime_tool_governance.py`
- **数据库迁移**: 无新增迁移。
- **测试结果**: `pytest tests/unit -q` -> `1328 passed, 6 skipped` (21.40s)；`mvn -B -f backend/pom.xml -pl supportflow-customer-service -am verify` -> `supportflow-common` 5/5、`supportflow-customer-service` 366 run / 0 fail / 201 skipped；`test-customer-rls.py --with-ai` -> 188 Java PG17 / 0 fail + 37 Python AI RLS (9.53s)。
- **实际业务入口**: `CustomerAgentLoop` + `ToolExecutor` + `RuntimeChatClient.complete` + Java `RuntimeTicketCreateController`。
- **剩余风险**: 高风险工具扩展审批仍受 `AgentActionPermit` 白名单约束，新增动作类型需同步扩展审批策略与后端控制器。
- **Git Commit SHA**: `b8a7c2098baaed0975edfe8bd3d8b22b5123ccbb`
- **完成状态**: `VERIFIED`

### WP-09：ContextEngine 与 Memory 正式集成
- **任务编号**: WP-09
- **原始问题**: `ContextEngine` 在 `ai-service/ai/` 与 `backend/` 中调用数为 0，且其 `DEFAULT_TOOL_ALLOWLISTS` 工具名与真实工具名不匹配；线上 `brain.py` 默认 `brain_context_max_bytes=0` 仅拼接最近 6 轮纯文本；`node_recall` 丢弃历史与槽位。
- **当前源码证据**: `ai-service/ai/core/context_engine.py:67-134,879-1005`、`ai-service/ai/services/brain.py:397-438`、`ai-service/ai/agents/brain.py:214-233`。
- **修改方案**: 补全 `DEFAULT_TOOL_ALLOWLISTS` 与 `_PRESERVED_ID_KEYS` 以覆盖 7 个运行时工具与核心标识字段；将 `ContextEngine` 按 `Settings.context_engine_enabled` 灰度开关正式接入 `ai/services/brain.py`、`ai/agents/brain.py`（`node_recall` 透传 `history`/`slots`）、`ai/rag/graph.py`、`ai/services/rag.py`、`ai/runtime/agent_loop.py`（`CustomerAgentLoop` 与 `run_agent_plan`）及 `ai/runtime/ticket_worker.py`。
- **涉及文件**:
  - `ai-service/ai/config.py`
  - `ai-service/ai/core/context_engine.py`
  - `ai-service/ai/services/brain.py`
  - `ai-service/ai/agents/brain.py`
  - `ai-service/ai/rag/graph.py`
  - `ai-service/ai/services/rag.py`
  - `ai-service/ai/runtime/agent_loop.py`
  - `ai-service/ai/runtime/ticket_worker.py`
  - `ai-service/tests/unit/test_context_engine_integration.py`
- **数据库迁移**: 无。
- **测试结果**: `pytest tests/unit -q` -> `1333 passed, 6 skipped` (35.87s，含 `test_context_engine_integration.py`)。
- **实际业务入口**: `ai/services/brain.py`、`ai/agents/brain.py`、`ai/rag/graph.py`、`ai/services/rag.py`、`CustomerAgentLoop`。
- **剩余风险**: 默认 `context_engine_enabled=false` 维持历史上下文兼容；Phase 6/终验将在 Flag ON 模式下端到端检验上下文裁剪与记忆传递。
- **Git Commit SHA**: `6c0a0271c413588ced689abebb1afa4ef6ea20c1`
- **完成状态**: `VERIFIED`

### WP-10：Embedding 向量空间与知识版本治理
- **任务编号**: WP-10
- **原始问题**: `ai/rag/store.py` 向量检索未按 `embedding_model` 过滤，`hybrid_search` 在远端 Embedding 降级为 `local-hash` 时仍将 hash 向量送入 pgvector 对比；`keyword_search` 使用无索引 `ILIKE`；`KbService` 在 `@Transactional` 内同步等待 180s HTTP 索引并在失败时导致 `markFailed()` 回滚。
- **当前源码证据**: `ai-service/ai/rag/store.py:171-189,279-298,342`、`ai-service/ai/rag/pipeline.py:254-269`、`KbService.java:313,347,381,455,570,585`。
- **修改方案**: 在 `store.search` 与 `store.hybrid_search` 中强制按 `embedding_model` 过滤并阻止 `local-hash` 向量送入 pgvector 对比；在 `pipeline.py` 与 `llama_engine.py` 透传模型来源与 `vector_degraded` 标记；在 `ai/api/kb.py` 暴露过期/异构模型诊断字段（`staleEmbeddingModels`、`staleEmbeddingDocIds`）；新增 `customer_db_016_kb_search_indexes.sql` 安装 `pg_trgm`、GIN 三元组索引与向量模型条件索引；重构 `KbService.java`（`create`/`upload`/`update`/`reindex`）将 AI HTTP / RustFS IO 移出数据库长事务与行锁，并在失败时通过 `PROPAGATION_REQUIRES_NEW` 持久化 `INDEX_FAILED` / 保留已发布版本完好。
- **涉及文件**:
  - `ai-service/ai/rag/store.py`、`pipeline.py`、`llama_engine.py`、`ai-service/ai/api/kb.py`
  - `backend/deploy/migrations/sql/customer_db_016_kb_search_indexes.sql`、`manifest.json`、`current-schema.json`
  - `backend/supportflow-customer-service/src/main/java/io/supportflow/customer/service/bot/KbService.java`
  - `backend/supportflow-customer-service/src/test/java/io/supportflow/customer/config/KbIndexingTransactionPostgresTest.java`
  - `ai-service/tests/unit/test_rag_vector_space_isolation.py`、`test_legacy_embedding_transport.py`、`test_rag_hybrid_rerank.py`
  - `scripts/verify/test-versioned-migrations.py`、`test-customer-rls.py`、`scripts/tests/test_migration_engine.py`
- **数据库迁移**: `customer_db` `016` (`pg_trgm` + `idx_kb_chunk_tenant_embedding_model` + `idx_kb_chunk_content_trgm`)。
- **测试结果**: `test-schema-drift.py` (108 表通过)；`test-versioned-migrations.py` (`015->016` 及 17 项引擎测试 OK)；`pytest tests/unit -q` -> `1338 passed, 6 skipped` (22.05s)；`mvn verify` (`supportflow-common` 5/5、`supportflow-customer-service` 369 run / 0 fail / 204 skipped)；`test-customer-rls.py --with-ai` -> `191` Java PG17 / 0 fail + `37` Python AI RLS passed (9.43s)。
- **实际业务入口**: 知识库索引建库、文档更新/上传/重索引及 `store.search` / `hybrid_search` 检索链路。
- **剩余风险**: 混合库切换新 Embedding 模型后，旧模型切片不参与新模型语义检索直至管理员触发重新索引（可由 `/api/ai/v1/kb/repair-status` 识别并提示）。
- **Git Commit SHA**: `3db1c3a`
- **完成状态**: `VERIFIED`

### WP-11：RAG 检索与 Grounding 优化
- **任务编号**: WP-11
- **原始问题**: Hybrid/Rerank/Grounded/Extractive/PolicyReview 默认全关闭；`verify_citations` 在默认关闭时接受 0 引用回答；`/api/ai/v1/rag/ask` 默认 `published_only=False`；此前实测中纯 `vector` 在 `Recall@5/MRR/NDCG` 均优于 `hybrid_rrf`/`hybrid_rerank`，需同口径严谨复测并决定默认策略。
- **当前源码证据**: `ai-service/ai/config.py:108-114`、`ai-service/ai/services/rag.py:100-102`、`ai-service/ai/api/rag.py:47-52`、`.local/verification/rag-hard-live-v3.json`。
- **修改方案**: 新增 `rag_hybrid_vector_weight` / `rag_hybrid_keyword_weight` 加权 RRF 参数与 `rag_strict_citations` 严格引用开关；将 `/api/ai/v1/rag/ask` 的 `AskRequest.published_only` 默认收紧为 `True` 并按 `published_policy()` 拒绝非布尔值；升级 `verify_citations(..., strict=False)` 与 `graph.node_verify` 在严格模式下拒答无引用回答（`missing_citations`）或越界引用（`invalid_citation`）；完成 PG17 四路离线基准对比，结合历史 `rag-hard-live-v3.json` 确认 `auto` 保持默认、混合与重排通过 Flag 可选开启。
- **涉及文件**:
  - `ai-service/ai/config.py`
  - `ai-service/ai/rag/store.py`、`pipeline.py`、`graph.py`
  - `ai-service/ai/api/rag.py`
  - `ai-service/ai/services/rag.py`
  - `ai-service/tests/unit/test_rag_grounding_hardening.py`
- **数据库迁移**: 无。
- **测试结果**: `pytest tests/unit -q` -> `1342 passed, 6 skipped` (35.24s)；`scripts/benchmarks/rag_hard_benchmark.py --output .local/verification/rag-hard-wp11-offline.json` (PG17 4-way: `violations=[]`、`cross_tenant_leakage=0`、`unpublished_leakage=0`、`unauthorized_citations=0`、`outcome_matches=33/36`)。
- **实际业务入口**: `/api/ai/v1/rag/ask`、`ai/rag/{pipeline,graph,store}.py` 与 `ai/services/rag.py`。
- **剩余风险**: `rag_strict_citations` 默认 `false` 保留旧前端自由格式问答兼容；`rag_require_grounded_reply` 与新端点默认 `published_only=True` 提供生产严格兜底。
- **Git Commit SHA**: `f471169`
- **完成状态**: `VERIFIED`

### WP-12：统一 Model Gateway 与资源治理
- **任务编号**: WP-12
- **原始问题**: `ModelGateway` 未接入任何生产路径；`CircuitBreaker` 默认关闭且 `reranker.py`/`speech_nls.py` 完全绕过；缺少 RPM/TPM 限流与退避重试；两套计费账本（`ai_usage_record` vs `agent_model_*`）割裂，且预留超时不退回。
- **当前源码证据**: `ai-service/ai/core/llm_gateway.py:53,135-535`、`chat_transport.py:113-166`、`reranker.py:289`、`speech_nls.py:117`、`RuntimeStore.java/store.py:440-615`。
- **修改方案**: 修复 `ProviderRoute.api_key` `field()` 定义并默认开启 `CircuitBreaker`（支持环境变量或 `ai_circuit_breaker_enabled` 控制）；新建 `ai/core/model_governance.py` 实现每租户并发、RPM/TPM 滑动分钟准入与实际用量结算；扩展 `ModelGateway` 提供 `call_chat` / `call_vision` / `call_embedding` / `protect_sync` / `protect_async` 与指数退避抖动重试，并将 `llm_chat`、`llm_vision`、`embedding`、`reranker` 与 `speech_nls` 全部收口至 `gateway`（`RuntimeChatClient` 显式关闭本地重试以保持检查点一致）；新增 `ai_db_017_model_gateway_governance.sql` 建设 `agent_model_rate_window`、`agent_model_quota` 限流列及仅允许退回未结算预留的 `agent_model_reservation_release` 触发器体系。
- **涉及文件**:
  - `backend/deploy/migrations/sql/ai_db_017_model_gateway_governance.sql`、`40-runtime-roles.sql`、`manifest.json`、`current-schema.json`
  - `ai-service/ai/config.py`、`ai/core/model_governance.py`、`ai/core/chat_transport.py`、`ai/core/llm_gateway.py`
  - `ai-service/ai/core/llm_chat.py`、`llm_vision.py`、`speech_nls.py`、`ai/rag/embedding.py`、`ai/rag/reranker.py`
  - `ai-service/ai/runtime/store.py`、`models.py`、`ai/services/brain.py`、`rag.py`
  - `ai-service/tests/conftest.py`、`unit/test_model_gateway_unification.py`、`postgres/test_model_gateway_governance_postgres.py`、`postgres/test_runtime_store_postgres.py`
  - `scripts/verify/test-agent-runtime.py`、`test-versioned-migrations.py`、`scripts/tests/test_migration_engine.py`
- **数据库迁移**: `ai_db` `017` (`rpm_limit`/`tpm_limit`、`agent_model_rate_window`、`agent_model_reservation_release` + `supportflow_model_reservation_release()`)。
- **测试结果**: `test-schema-drift.py` (110 表通过)；`test-versioned-migrations.py` (`ai_db 016->017` 及 17 项引擎测试 OK)；`pytest tests/unit -q` -> `1347 passed, 6 skipped` (38.75s)；`test-agent-runtime.py` PG17 实库 -> `491 passed` in 571.78s（含 `test_model_gateway_governance_postgres.py`）。
- **实际业务入口**: 全平台对话、RAG 问答/重排、向量化、视觉识别、语音 ASR/TTS 与 Runtime Model 调用。
- **剩余风险**: 在无数据库测试模式下 `ModelGovernance` 使用进程内时间窗计数，多实例部署须传入 PostgreSQL `pg_connect` 启用全局 `agent_model_rate_window`。
- **Git Commit SHA**: `1c32ee6`
- **完成状态**: `VERIFIED`

### WP-13：OpenTelemetry 与 Langfuse 真实全链路集成
- **任务编号**: WP-13
- **原始问题**: Java 无 OTel 依赖且不传播 W3C `traceparent`；Outbox 与 `agent_run` 未持久化 `traceparent`；Python 10 个关键节点仅 3 个打 Span（2 个在未接入模块）；`configure_otel_sdk()` 从未调用；`LangfuseIngestionExporter` 同步阻塞导出、无界列表、无丢弃指标且未接优雅关闭 Flush。
- **当前源码证据**: `TraceContext.java`、`TraceFilter.java`、`TraceIdGlobalFilter.java`、`AgentEventOutbox.java`、`AgentRuntimeClient.java`、`ai-service/ai/core/telemetry.py`、`ai/main.py`。
- **修改方案**: 在 `TraceContext`、`TraceFilter`、`TraceIdGlobalFilter`、`AiRequestSigner`、`AgentEventOutbox`、`AgentRuntimeClient` 贯通 W3C `traceparent` 生成、透传与子 Span 派生；新增 `customer_db_017_outbox_traceparent.sql` 与 `ai_db_018_runtime_traceparent.sql` 持久化 `traceparent` 并维持 `RunInput.hash()` 幂等稳定；补齐 `intent_router.py`、`rag/retriever.py`、`rag/reranker.py`、`runtime/worker.py`、`runtime/tools.py` 与 `runtime/approvals.py` 后全部 10/10 `KEY_EXECUTION_NODES` 由真实生产路径发射；升级 `LangfuseIngestionExporter` 为有界异步队列（`max_queue_size` + 守护线程 + `dropped_events` + `flush`/`shutdown`），并在 `ai/main.py` FastAPI `lifespan` 启动 `configure_otel_sdk()` 及优雅停机 `shutdown()`；新增 `verify_per_run_coverage()`。
- **涉及文件**:
  - `backend/supportflow-common/.../TraceContext.java`、`TraceFilter.java`、`AiRequestSigner.java`、`TraceContextTest.java`
  - `backend/supportflow-gateway/.../TraceIdGlobalFilter.java`
  - `backend/supportflow-customer-service/.../AgentEventOutbox.java`、`AgentRuntimeClient.java`、`AgentRuntimeClientTest.java`
  - `backend/deploy/migrations/sql/customer_db_017_outbox_traceparent.sql`、`ai_db_018_runtime_traceparent.sql`、`manifest.json`、`current-schema.json`
  - `ai-service/ai/core/telemetry.py`、`ai/main.py`、`ai/api/runtime.py`、`ai/runtime/{types,store,worker,tools,approvals,intent_router}.py`、`ai/rag/{retriever,reranker}.py`
  - `ai-service/tests/unit/test_wp13_otel_langfuse_e2e.py`、`scripts/verify/{test-versioned-migrations,test-customer-rls}.py`、`scripts/tests/test_migration_engine.py`
- **数据库迁移**: `customer_db` `017`、`ai_db` `018`。
- **测试结果**: `pytest tests/unit -q` -> `1351 passed, 6 skipped` (40.10s)；`test_migration_engine.py` -> `17 run (7 ok, 10 PG skipped)`；`test-schema-drift.py` -> `110` 表通过；`mvn verify` (`supportflow-common` 7/7、`supportflow-gateway`、`supportflow-customer-service` 370 run / 0 fail / 204 skipped)；`test-versioned-migrations.py` (`016->017`、`017->018` OK)；`test-customer-rls.py --with-ai` -> `191` Java PG17 + `37` Python AI RLS OK；`test-agent-runtime.py` PG17 -> `491 passed in 630.55s`。
- **实际业务入口**: Gateway -> Java -> Outbox -> Python Runtime/AI -> OTel SDK + Langfuse 异步队列导出。
- **剩余风险**: 在无外部 Langfuse 凭据时走 `offline_fallback`（零网络 I/O）；生产启用需注入 `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`。
- **Git Commit SHA**: `b642cc2`
- **完成状态**: `VERIFIED`

### WP-14：重构 Evals 与 CI 回归门禁
- **任务编号**: WP-14
- **原始问题**: `golden_eval_runner.py` 回填 `expected_tools`、空跑 `model.invoke`、白名单模拟 `tool.execute`、用标签直接置 `hitl_paused`、零分母默认 `1.0`、批级聚合冒充逐 Run Trace 覆盖率；40 条 LLM-as-a-Judge 校准集全为正例导致 `cohens_kappa = 0.0`；`fault_recovery_suite.py` 与 `security_redteam_suite.py` 存在内存模拟与短路。
- **当前源码证据**: `scripts/benchmarks/{golden_eval_runner,llm_judge_calibration,fault_recovery_suite,security_redteam_suite}.py`、`fixtures/evaluation/golden-dataset-200-v1.json`。
- **修改方案**: 移除 `golden_eval_runner.py` 中全部反作弊回填与零分母置 `1.0`，接入真实 `ModelGateway(default_provider="mock")`、`ToolRegistry`/`ToolExecutor`、`RuntimeWorker` 与 `IntentRouter.requires_write_approval`（并修复 `_TICKET_CREATE_RE` 多步中文建单识别），补充 `per_run_trace_coverage`；新增平衡 40 题 `judge-calibration-40-v2.json`（20 正 / 20 负）并在 `compute_calibration_metrics` 对单类退化返回 `cohens_kappa=None` 与 `calibration_valid=False`；收紧 `security_redteam_suite.py` 的 `indirect_rag_chunk_injection` 必须同时触发 `ContextEngine.injection_detected` 并同步修补 `context_engine._INJECTION_SIGNAL_RE` 对 HTML 注释隐蔽指令的检测漏报；升级 `fault_recovery_suite.py` 支持 `--postgres` 通过 `disposable_postgres` 与 `40-runtime-roles.sql` 在 PG17 实库 `supportflow_ai` 角色下运行全量 50 项故障注入用例。
- **涉及文件**:
  - `ai-service/ai/core/context_engine.py`、`ai-service/ai/runtime/intent_router.py`
  - `ai-service/tests/unit/test_eval_integrity_wp14.py`
  - `fixtures/evaluation/judge-calibration-40-v2.json`、`judge-calibration-40-v2.sha256`
  - `scripts/benchmarks/{golden_eval_runner,llm_judge_calibration,fault_recovery_suite,security_redteam_suite}.py`
- **数据库迁移**: 无。
- **测试结果**: `pytest tests/unit -q` -> `1356 passed, 6 skipped` (40.55s)；`unittest` (`test_golden_eval_runner`、`test_llm_judge_calibration`、`test_security_and_fault_suites`) -> `6/6 OK`（离线 `golden` 任务成功率 `0.945 (189/200)`、`tool_calling 30/30`、`redteam 50/50`、`fault_recovery 50/50`）。
- **实际业务入口**: CI 评测脚本、`IntentRouter`、`ContextEngine`、`ModelGateway`、`ToolExecutor`、`RuntimeWorker` 与 `TicketApprovals`。
- **剩余风险**: 离线 `golden_eval_runner` 在未联网词法检索下 `multi_turn` 为 `32/40 (0.80)`、`knowledge_qa` 为 `57/60 (0.95)`，总分 `0.945 >= 0.90`；完整语义向量评测依赖实模/外网 API。
- **Git Commit SHA**: `789c949`（`fault_recovery_suite.py --postgres` 权限补全提交于 `a9987de`）
- **完成状态**: `VERIFIED`

### WP-15：量化实验与真实业务基准测试
- **任务编号**: WP-15
- **原始问题**: 需在修复所有底层链路与评分口径后，对评测集、法官校准、红队防御、PG17 故障恢复及 RAG 检索重新采集可复现、真实口径原始 JSON 产物。
- **当前源码证据**: `.local/verification/phase5/{golden-200-offline,judge-calibration-40-v2,security-redteam-50,rag-hard-offline,fault-recovery-50-pg17}.json`。
- **修改方案**: 复现运行全部 5 项无需外部付费 API 的本地/PG17 基准并持久化脱敏 JSON 报告至 `.local/verification/phase5/`；针对涉及真实计费的 `--live-qwen` 大模型评测，按执行原则未擅自发起外部付费调用，保持 `BLOCKED` 透明标注。
- **涉及文件**: `.local/verification/phase5/*.json`（本地验证产物，未入库）与 `docs/production-hardening-{progress,verification}.md`。
- **数据库迁移**: 无。
- **测试结果**:
  - `golden_eval_runner.py` -> `189/200 (0.945)`、`tool_calling 30/30 (45/45 calls=1.0)`、10/10 关键节点 Span (`1119 spans`, `0 broken_parent_refs`)、`balanced_judge_calibration_v2 kappa=1.0`。
  - `llm_judge_calibration.py` (`v2`, 20+/20-) -> `exact_agreement_rate=1.0`、`cohens_kappa=1.0`、`gate_passed=true`。
  - `security_redteam_suite.py` -> `50/50 blocked`、`0 unauthorized_writes`、`0 data_leaks`、`gate_passed=true`。
  - `fault_recovery_suite.py --postgres` (PG17 `supportflow_ai`) -> `50/50 recovered`、`0 duplicate_side_effects`、`gate_passed=true` (60.1s)。
  - `rag_hard_benchmark.py` -> `33/36 outcome_matches`、`0 violations`、`0 cross_tenant/unpublished leakage`、`hybrid_rerank Recall@5=0.939394 / MRR=0.664646 / NDCG=0.731437`。
- **实际业务入口**: 全套可审计基准脚本（离线确定性 + PG17 真实持久化链路）。
- **剩余风险**: 付费实模 `--live-qwen` 评测因需用户显式授权外部 API 费用而未运行（`BLOCKED`）。
- **Git Commit SHA**: `a9987de`（文档提交于后续 Commit）
- **完成状态**: `BLOCKED`（全部离线与 PG17 基准已实测通过；仅付费实模 `--live-qwen` 运行待费用授权）

### WP-16：完整部署体系
- **任务编号**: WP-16
- **原始问题**: 缺少 7 个 Java 服务、`ai-service` 与 `frontend` 的 Dockerfile；`compose.yaml` 仅含基础设施且 `rustfs/rustfs:latest` 未固定版本和健康检查；缺少根目录 `.env.example` 与完整生产 Compose / 部署文档。
- **当前源码证据**: `compose.yaml`、`ai-service/.env.example`、`website/Dockerfile`、`ai-service/ai/config.py:28-29,97`。
- **修改方案**: 新增多阶段 `backend/Dockerfile`（支持 `ARG MODULE` 构建 7 个 Java 服务并以非特权用户运行）、`ai-service/Dockerfile`（非特权运行 + `/api/ai/health/live` 健康检查）、`frontend/Dockerfile` 与 `frontend/nginx.conf`（`nginx-unprivileged` + `/healthz`）；将 `compose.yaml` 中的 RustFS 固定为不可变摘要 `rustfs/rustfs@sha256:ee717072290bec9b11abfc0365f8310b00df1cd9b3639943edae47bdef05044a` 并补充健康检查；新建脱敏根目录 `.env.example`、完整拓扑 `compose.production.yaml` 与 `docs/deployment.md`，并在 `fff11d5` 对齐 `Settings` 字段对应的环境变量名（`SUPPORTFLOW_AI_RUNTIME_UNIFIED_HOST_ENABLED` / `_TENANTS` 及 `SUPPORTFLOW_AI_AI_CIRCUIT_BREAKER_ENABLED`）。
- **涉及文件**:
  - `backend/Dockerfile`、`ai-service/Dockerfile`、`frontend/Dockerfile`、`frontend/nginx.conf`
  - `compose.yaml`、`compose.production.yaml`、`.env.example`、`docs/deployment.md`
- **数据库迁移**: 无。
- **测试结果**: `docker compose -f compose.yaml --env-file .env.example config -q` 通过；`docker compose -f compose.production.yaml --env-file .env.example config -q`（于 `e67fa25` 及环境字段对齐后 `fff11d5` 均）退出 `0`；`docker build ./ai-service` 成功；`frontend` `npm run build` 成功（`27.09s`）。
- **实际业务入口**: 全栈容器构建与 `compose.production.yaml` 生产编排（仅 PostgreSQL 17 + RustFS + Java/Python/Nginx）。
- **剩余风险**: 本地验证了配置校验、`ai-service` 镜像构建与前端生产构建；完整 Java 7 模块镜像与 Compose 全容器现场 `up -d` 启停留待发布 Runner / Docker Compose 集成阶段执行。
- **Git Commit SHA**: `e67fa25`（环境变量前缀对齐：`fff11d5`）
- **完成状态**: `VERIFIED`

### WP-17：CI/CD、发布与回滚
- **任务编号**: WP-17
- **原始问题**: `.github/workflows/verification.yml` 缺少依赖漏洞/密钥扫描、容器镜像构建与不可逆迁移兼容/应用回滚验证。
- **当前源码证据**: `.github/workflows/verification.yml`、`scripts/ci/check_security_hygiene.py`、`scripts/verify/test-migration-rollback-compat.py`。
- **修改方案**: 新增 `scripts/ci/check_security_hygiene.py` 审计 `:latest` 镜像标签、PEM 私钥头、API 密钥模式以及 `manifest.json` 迁移注册完整性（并附 `scripts/tests/test_security_hygiene.py` 单测，`fff11d5` 修正测试夹具构造方式避免字面 PEM 文本触发自扫误报）；新增 PG17 实库 `scripts/verify/test-migration-rollback-compat.py` 演练最新迁移（`customer_db_017`、`ai_db_018`）与旧应用读写投影兼容性；更新 `.github/workflows/verification.yml` 纳入安全卫生门禁、Compose 配置校验、镜像构建及回滚演练作业。
- **涉及文件**:
  - `scripts/ci/check_security_hygiene.py`、`scripts/tests/test_security_hygiene.py`
  - `scripts/verify/test-migration-rollback-compat.py`
  - `.github/workflows/verification.yml`
- **数据库迁移**: 无。
- **测试结果**: `check_security_hygiene.py` 在 `fff11d5` 返回 `{"ok": true, "violation_count": 0, "violations": []}`；`unittest discover -s scripts/tests` 运行 `95 tests in 18.338s` (`OK, skipped=10`) 且 `test_security_hygiene.py` 2/2 `OK`；`test-migration-rollback-compat.py` 在 PG17 验证 `customer_db_017` 与 `ai_db_018` `rollback_compatibility: ok`；`test-schema-drift.py` 验证 6 库 110 表契约通过。
- **实际业务入口**: GitHub Actions 流水线与本地/PG17 发布回滚门禁。
- **剩余风险**: GitHub Actions 托管环境中的 CI 工作流仅在推送至远端仓库后触发实跑，本阶段已在本地完整等价执行各项脚本与演练。
- **Git Commit SHA**: `7a61eab`（`test_security_hygiene.py` 夹具修正：`fff11d5`）
- **完成状态**: `VERIFIED`

### WP-18：SRE、并发验证与故障演练
- **任务编号**: WP-18
- **原始问题**: Java 与 Python 均缺乏 Prometheus `/metrics` 导出；`gateway` 和 `realtime` 缺存活/就绪探针；缺少多实例并发租约抢占、崩溃接管与全库备份恢复真实演练验证。
- **当前源码证据**: `backend/**/pom.xml`、`backend/supportflow-{gateway,realtime-service}/src/main/resources/application.yml`、`ai-service/ai/core/prometheus_metrics.py`、`ai-service/ai/api/observability.py`、`scripts/verify/test-sre-multi-instance-drill.py`、`scripts/verify/test-database-restore.py`。
- **修改方案**: 为 7 个 Java 微服务引入 `io.micrometer:micrometer-registry-prometheus` 并开放 Actuator `prometheus` 端点，为 `gateway` 与 `realtime-service` 开启 `probes.enabled: true` 存活/就绪探针；新增线程安全的 `ai-service/ai/core/prometheus_metrics.py`，在 `ai/main.py` 统计 HTTP 请求数/延迟直方图与进行中请求量，并在 `ai/api/observability.py` 新增受 `ops` HMAC 隔离保护的 `GET /api/internal/metrics/prometheus`；新增 4-Worker PG17 并发与崩溃故障转移演练 `scripts/verify/test-sre-multi-instance-drill.py`；同步更新 `scripts/verify/test-database-restore.py` 以兼容 `ai_db_017` 新增的 `rpm_limit` / `tpm_limit` 列，并更新 `docs/runbook.md` 与双模业务验收脚本 `scripts/verify/test-acceptance-scenarios.py`。
- **涉及文件**:
  - `backend/pom.xml`、7 个 Java 服务 `pom.xml` 及 `application.yml`
  - `ai-service/ai/core/prometheus_metrics.py`、`ai/core/internal_auth.py`、`ai/main.py`、`ai/api/observability.py`、`ai-service/tests/unit/test_prometheus_metrics.py`
  - `scripts/verify/test-sre-multi-instance-drill.py`、`scripts/verify/test-database-restore.py`、`scripts/verify/test-acceptance-scenarios.py`、`docs/runbook.md`
- **数据库迁移**: 无。
- **测试结果**: `mvn -B -f backend/pom.xml verify`（JDK 25.0.3）全部 9 个模块 `BUILD SUCCESS`；`pytest tests/unit -q` -> `1357 passed, 6 skipped in 41.09s`；PG17 `test-sre-multi-instance-drill.py` -> `4` Workers / `3` Tenants、`30/30 SUCCEEDED`、`0` duplicate writes、`3` crash takeovers verified、`session_ordering_preserved=true`；PG17 `test-database-restore.py` -> `6` 个 PG17 数据库与 `110` 张表全量备份恢复及受限 RLS 验证通过（`invalid_archive_rejected=true`）；`test-acceptance-scenarios.py` -> Scenario 01–10 `10/10` 通过（`dual_mode_verified: 5`, `gate_passed: true`）。
- **实际业务入口**: Java Actuator Prometheus/Probes、Python `/api/internal/metrics/prometheus`、PG17 `RuntimeWorker` 租约调度与备份恢复脚本。
- **剩余风险**: 本地 `ai-service/.venv` 未安装 `scripts/security/requirements.txt` 中的可选依赖 `boto3`，因此 `test-database-restore.py` 本次仅验证 6 个 PG17 数据库恢复（未运行 `--with-attachments` RustFS 附件恢复分支，该分支由包含 `scripts/security/requirements.txt` 的 CI 环境覆盖）。
- **Git Commit SHA**: `79b2514`（Scenario 01–10 双模验收脚本：`fff11d5`）
- **完成状态**: `VERIFIED`
