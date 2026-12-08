# SupportFlow 生产级改造验证台账（Verification Ledger）

截至 2026 年 12 月 7 日，本地复验覆盖生产 Compose、真实 PostgreSQL、独立告警投递与离线评测。原始 JSON 与日志保存在 `.local/verification/`，项目级验收状态见 [生产验收记录](../production-hardening-final-report.md)。

| 门禁 | 命令 | 实测与原始报告 |
| --- | --- | --- |
| Java 双副本登录状态 | `python scripts/verify/test-production-compose-smoke.py --coordination` | 两副本跨节点签发、消费和冷却，二次验证码并发时仅一次成功。见 `acceptance-otp-coordination.json`。 |
| 付费订单确认边界 | `mvn -B -f backend/pom.xml -pl supportflow-billing-service -am test`、`npm run build` | 五项专项覆盖企业用户三种付费方式、平台对公核款、免费开通、订单套餐与周期校验及显式模拟配置。前端生产构建通过。见 `acceptance-payment-boundary-java.log` 与 `acceptance-payment-boundary-frontend.log`。 |
| 套餐生效回执 | `python scripts/verify/test-paid-plan-receipt.py`、`python scripts/verify/test-schema-drift.py` | 三项 PG17 专项通过。六条并发请求及再次投递共享一条回执。较早订单交付不修改较晚订单的配额，事务回滚同时撤销套餐、配额和回执。租户运行角色仅能读取和插入回执。签名入口测试和计费模块回归通过。六库共 122 张表，拒绝 16 类 SQL 漂移与 3 类元数据漂移。见 `acceptance-paid-plan-pg.log`、`acceptance-paid-plan-schema.log` 和 `acceptance-paid-plan-java.log`。 |
| 沙箱账务确认及套餐投递 | `python scripts/verify/test-paid-plan-receipt.py`、`python scripts/verify/test-schema-drift.py` | 三项计费 PG17 专项通过，同时复跑三项租户 PG17 专项。同号异租户分别记账，重复确认保留一份流水，回滚后未留下付款或生效任务。第二执行者接管后，延迟返回的旧结果不能覆盖新回执。Schema 核对覆盖六库 123 张表。见 `acceptance-alipay-settlement-pg.log`、`acceptance-alipay-settlement-schema.log`。 |
| 支付宝本地签名、订单与套餐对账 | `python scripts/verify/test-alipay-sandbox-compose.py --image-project <候选项目> --baseline-image-project <同批或基线项目> --output <报告路径>` | 以本轮计费、租户、迁移和前端镜像配合本地已验候选的其余镜像，使用隔离的 HTTPS 签名替身验证两笔各 598.00 元测试订单。第一笔重复回调，第二笔由平台通过供应商查询补偿。关闭渠道后两条路径仍成功，各写一条流水和一次生效回执，QPS 更新为 20。SDK 协议三项、浏览器 27 项及前端生产构建通过。见 `acceptance-alipay-sandbox-compose.json`、`acceptance-alipay-protocol-java.log`、`acceptance-alipay-checkout-browser.log`。CI 配置已接入，真实沙箱实连及远端运行待签收。 |
| 支付改造 Java 集成回归 | `mvn -B -f backend/pom.xml verify`、`python scripts/ci/check_security_hygiene.py` | JDK 25 全部 Java 模块打包与常规测试通过，配置卫生检查无异常。需要真库的支付专项另以独立 PG17 运行。见 `acceptance-alipay-all-java.log`。 |
| 公众号及小程序回调重投 | `python scripts/verify/test-customer-rls.py --with-ai` | 四个用例通过现有回调入口验证明文与 AES。注入业务消息写入后的异常，入口返回 HTTP 503，PG17 无消息或去重回执。第二次提交成功，第三次收到成功应答并保留一份消息和回执。受限角色回归共 195 项 Java、37 项 Python 通过。见 `acceptance-wechat-callback-pg.log`。真实平台重试和出站回复仍待验证。 |
| 微信供应商错误日志 | `mvn -B -f backend/pom.xml -pl supportflow-customer-service -am test` | 两项专项覆盖供应商错误码和固定提示、异常响应正文、以及带凭据的无效请求地址。错误消息保留诊断需要的字段，合成敏感值未进入异常。见 `acceptance-wechat-callback-java.log`。 |
| 微信渠道回调、应答与已知失败恢复 | `python scripts/verify/test-production-compose-smoke.py --wechat-channel` | 本地协议替身实收公众号 Runtime 回复、小程序旧版回复和一条坐席回复。两租户使用相同 OpenID 和 Message-ID，分别只记一份回调并发送到各自应用。每个机器人回复先收到一次 `42001`，刷新后成功一次。种入同客户的其它会话绑定，验证回复仍发给本会话。内部备注无请求，丢响应时仅观察到一次物理请求，原消息仍在库。客服模块常规测试和缓存专项通过。见 `acceptance-wechat-channel-compose.json`、`acceptance-wechat-channel-java.log`。远端 CI、微信实网及未知送达状态核销待验。 |
| 原生邮件入站回执去重 | `python scripts/verify/test-customer-rls.py --with-ai` | PostgreSQL 受限角色专项验证首笔回执回滚后可重投，同一渠道重复回执返回 0，后续不同回执可在同一事务提交。兼容原有短键与缺失 Message-ID 回退，验证超长键长度、稳定性以及不同输入的区分。198 项 Java、37 项 Python 全部通过。见 `acceptance-mail-ingress-receipt-pg.log`。 |
| 邮件认证收发与重投 | `python scripts/verify/test-production-compose-smoke.py --mail-channel` | 本地 GreenMail 通过实际 IMAPS 拉取及 SMTPS 投递。两租户用相同 Message-ID，各重投 1 次。轮询器观察到每个邮箱 2 份相同邮件并去重。各租户仅产生 1 份数据库入站回执、1 条客户消息、1 张工单，访客邮箱各实收 1 封带原 `In-Reply-To`、`References` 和正确工单号的受理回执。正常机器人会话回复单独存在。见 `acceptance-mail-channel-compose.json`。外部企业邮箱、双副本接管、持久化发信和 SMTP 未知结果核销待验。 |
| 邮件回执持久化、接管与核销 | `python scripts/verify/test-production-compose-smoke.py --mail-channel` | 在入队时注入数据库错误，工单、入站回执与外发均为零，清除注入后原邮件成功处理一次。SMTP 首次连接失败，强杀原客服进程后启动两个替换实例，第二次尝试仅交付一封受理回执。协议代理在真实 SMTP 接收后丢响应，应用记录 `UNKNOWN`，管理员按稳定 Message-ID 核销，重复操作没有第二次发送。其它租户管理员和本租户普通坐席均不能查询或核销。见 `acceptance-mail-durable-compose.json` 和 [核销规程](../runbook.md#35-企业邮件受理回执核销)。六库 124 张表通过严格 Schema 检查，拒绝 16 类 SQL 和 3 类元数据漂移，`customer_db_025` 保留 N-1 入站去重记录及访问约束。客服模块 175 项普通测试通过，206 项需其他环境的测试跳过。 |
| 热线和客服调度 | `python scripts/verify/test-production-compose-smoke.py --phone-channel --customer-schedule` | 两租户同呼叫号完成签名呼入、按键、接听、录音、挂机，每租户三次重复回调均去重，各一张工单，语音协议替身验签后返回转写和 WAV。两客服副本验证 SLA、质检、客户标签及绩效聚合的独立数据库锁。解除锁后各产生一份预期业务结果，重复聚合无重复告警或标签。见 `closeout-phone-schedule-final.json`。 |
| 授权实模评测 | `python scripts/benchmarks/golden_eval_runner.py --live-deepseek` 与 `python scripts/benchmarks/llm_judge_calibration.py --live-deepseek` | 200 条 Golden 中 186 条通过，45 次工具执行全部通过，200 条数据集 Trace 完整，另有 80 条 Judge 阶段 Span。40 条正负样本均由 DeepSeek 实判，38 条与人工一致，κ=0.90。Qwen 文本探针返回 `403 AllocationQuota.FreeTierOnly`，实模 Judge 40 条全部回退并按门禁失败。百炼 Hard RAG 运行返回 `MODEL_REQUEST_REJECTED`。原始报告见 `closeout-golden-deepseek-final.json`、`closeout-judge-deepseek.json`、`closeout-judge-qwen.json` 和 `closeout-rag-hard-qwen.log`。 |
| 前版回滚 SQL 与当前 Schema | `python scripts/verify/test-migration-rollback-compat.py`、`python scripts/verify/test-schema-drift.py` | 验证 `ai_db_020`、`billing_db_003`、`customer_db_024`、`ops_db_004`、`tenant_db_002` 和 `user_db_003`。验证前版计费订单、收款去重和套餐更新在新 Schema 可写，并检查客服运行角色的分派通知权限。六库共 123 张表，拒绝 16 类 SQL 漂移与 3 类元数据漂移。见 `acceptance-alipay-schema-rollback.log`。 |
| PostgreSQL WAL 归档与 RustFS 共同恢复点 | `python scripts/verify/test-postgres-pitr.py --scale 1` | 提升到时间线 2，恢复预定 LSN。已确认的恢复点前两条记录均保留，恢复点后记录排除。六库、4 条活跃对象引用、205 个对象及 HNSW 检索校验通过，存储层耗时 16.328 秒。见 `acceptance-postgres-pitr-scale.json`。 |
| Runtime Java/Python 工单与结果交付 | `python scripts/verify/test-agent-runtime.py --with-java-delivery` | 493 项 PG 用例通过。5 条真实进程审批、3 条旧版工单 API、10 条旧版副作用工具、10 条跨服务轨迹，以及回复丢确认后核销通过。见 `acceptance-ticket-gate-rerun.log`。 |
| PostgreSQL 主备切换与复归 | `python scripts/verify/test-postgres-ha-failover.py --jdbc-jar <本地驱动>` | JDBC 和 psycopg 找到新主，40 条确认写入全部保留。2.875 秒恢复首次写入，15.578 秒完成备库重建、只读校验与重新同步。见 `acceptance-postgres-ha-rejoin.json`。 |
| JWT 与 WebSocket 轮换 | `python scripts/verify/test-production-compose-smoke.py --rotation` | 使用独立生产 Compose 夹具验证坐席与访客重连、访客 SYNC 补拉、旧钥撤销及 Java/Python 混合 HMAC。见 `acceptance-ws-rotation.json`。 |
| WebSocket 多副本消息交付 | `python scripts/verify/test-production-compose-smoke.py --realtime-feed` | 两个实时节点验证跨节点消息幂等投递、坐席内部备注、同号异租户隔离、数据库监听断开补齐和访客重连 SYNC。受限数据库角色无法读取消息正文。客服真库回归通过 Java 191 项、Python 37 项。见 `acceptance-realtime-feed.json` 和 `acceptance-realtime-customer-rls.log`。 |
| WebSocket 访客在线状态和离线超时 | `python scripts/verify/test-production-compose-smoke.py --realtime-feed` | 坐席从另一节点读取同租户访客在线快照。单条连接断开不清除另一条连接。强制终止节点后观察租约自然到期，两个扫表副本仅产生一条关闭事件，异租户同号会话仍在线。真库回归 Java 191 项、Python 37 项通过。见 `acceptance-visitor-presence.json` 和 `acceptance-visitor-presence-customer-rls.log`。 |
| 坐席在线状态与跨节点自动分派 | `python scripts/verify/test-production-compose-smoke.py --agent-routing` | 两个节点共享坐席租约。另一连接存活时仍能接单。监听中断后恢复一条分派，异租户同号访客与坐席保持隔离。满载和租约到期均阻止继续派单，状态接口与大屏忽略过期的旧在线标记。使用缓存的生产运行层与本轮 JAR。Java 全模块、真库 Java 191 项和 Python 37 项通过。见 `acceptance-agent-routing-verified.json`、`acceptance-agent-routing-final-maven.log`、`acceptance-agent-routing-rls-verified.log`。此前同一行为版本额外通过访客在线、消息和自动分派组合门禁，见 `acceptance-agent-routing-final.json`。 |
| 人工会话状态跨节点 | `python scripts/verify/test-production-compose-smoke.py --realtime-feed --agent-routing --session-state` | 在缓存生产运行层装入本轮用户、客服、实时 JAR 和前端产物。两个实时节点验证人工认领、退回清空接待人、转接和关闭。监听中断期间提交三次状态变更，恢复后收到最终转接状态，接手坐席收到通知。重复关闭不重复发布，同号异租户收不到状态和消息，跨租户转接被拒绝。消息、访客在线与自动分派在同次运行复验。Java 全模块、真库 Java 191 项及 Python 37 项、Playwright 26 项均通过。见 `acceptance-session-state.json`、`acceptance-session-state-maven.log`、`acceptance-session-state-rls.log`、`acceptance-session-state-browser.log`、`acceptance-session-state-schema.log` 与 `acceptance-session-state-rollback.log`。 |
| 知识库场景 02 | `python scripts/verify/test-production-compose-smoke.py --knowledge-release --session-state` | 同一生产 Compose 经公开入口完成 Markdown 上传、RustFS 读回重建、发布、检索、引用、换版和回滚。两版协议替身的向量有意保持较高的跨版本相似度，向量探针仍排除旧模型，关键词路径可以命中旧版。回滚恢复原 4 个切片，外租户拒绝读取和回滚，错误引用触发校验拒答。使用已构建的生产应用镜像。见 `acceptance-knowledge-release-verified.json`。RAG、嵌入和模型网关专项 334 项通过、4 项跳过，见 `acceptance-knowledge-release-rag-unit.log`。 |
| 多工具场景 04 | `python scripts/verify/test-production-compose-smoke.py --agent-loop --knowledge-release` | 用缓存的生产应用镜像和本轮 Python 模块启动真实服务。本地模型替身按真实历史决定是否查工单。含工单与无工单分支分别为 4 次／3 次模型调用、13 个／10 个工具步骤、23 个／18 个总步骤、各 1 条回复回执。验证报告前重新授权、内部备注隔离及场景 02 回归。109 项相关单测和 39 项真库准入与存储测试通过。见 `acceptance-agent-loop-final.json`、`acceptance-agent-loop-unit.log` 和 `acceptance-agent-loop-admission-pg.log`。 |
| 人工审批建单场景 05 | `python scripts/verify/test-production-compose-smoke.py --agent-loop --hitl` | 复用已构建生产镜像与本地模型协议替身。普通 Worker 停止后，专用审批 Worker 使用新 Fence 恢复原 Run，无新增模型调用。批准分支产生 1 张工单、1 条回执和 1 条通知。拒绝、撤销、错摘要、普通坐席及异租户管理员均无工单写入。重复批准与 Worker 重建未产生重复通知。实时与重连看到同一条通知，场景 04 和关闭开关后的旧链路同时通过。另有 76 项相关单测通过。见 `acceptance-hitl-compose.json` 和 `acceptance-hitl-unit.log`。 |
| Worker 崩溃恢复场景 06 | `python scripts/verify/test-production-compose-smoke.py --agent-loop --hitl --worker-recovery`、`python scripts/verify/test-agent-runtime.py` | 复用已构建生产镜像和本地模型协议替身。首个 Worker 退出码 137，备用副本在实际租约时间后使用 Fence 2 接管。与旧 Fence 1 绑定的续期和终态写入均失败。复用 3 份检查点，模型替身收到 1 次首轮请求和 2 次报告请求，其中一次因崩溃中断。访客消息之后只落一条机器人回复，WebSocket、数据库与 1 条回执匹配。同次复验场景 04、05 及关闭开关后的旧链路。Runtime 基础回归与受限角色的真库验证共通过 494 项。见 `acceptance-worker-recovery-compose.json` 和 `acceptance-worker-recovery-runtime.log`。 |
| 未知副作用核销场景 07 | `python scripts/verify/test-production-compose-smoke.py --hitl --side-effect-recovery` | 真实 Java 下游提交后由隔离代理丢弃 HTTP 确认，并阻断 Worker 的自动回执查询。容器内运维命令通过真实签名接口核对原工单和转人工回执。两个 Run 的错误码由 `SIDE_EFFECT_UNKNOWN` 变为 `SIDE_EFFECT_CONFIRMED`，始终保持 `FAILED`。重复执行无新增写入或审计。已确认工单的后续访客任务通过，缺回执的 Run 保持阻塞且工单、回执、通知各为零。相关单测通过 81 项。见 `acceptance-side-effect-compose.json` 和 [运行手册](../runbook.md)。 |
| 模型供应商故障场景 08 | `python scripts/verify/test-production-compose-smoke.py --agent-loop --model-failure` | 实际 Worker 和 PostgreSQL 配合两家本地模型协议替身，注入超时、429、503，打开熔断并确认主路网络请求停止。4 个降级 Run 产生 8 条备用用量回执，主路恢复后产生 2 条主供应商用量回执。401 未触发备用调用。同次复验场景 04 和关闭开关后的旧链路。真库模型和工单规划回归 50 项通过，覆盖备用结果复用与预算耗尽。见 `acceptance-model-governance-compose.json` 和 `acceptance-model-failure-postgres-final.log`。 |
| Runtime 聊天和向量的共享配额 | `test-agent-runtime.py` 所含的 Runtime 聊天、向量真库测试，以及相关单测 | 35 项真库测试与 168 项单测通过。RPM 为 1 的租户先完成一次查询向量，聊天随后达限，主备供应商均未收到该聊天请求，备用未预留步骤。见 `acceptance-model-governance-postgres.log` 和 `acceptance-model-governance-unit.log`。 |
| AI API 供应商故障场景 08 | `python scripts/verify/test-production-compose-smoke.py --agent-loop --api-model-failure` | 经真实 Gateway 和客服服务发起知识问答，经客户服务签名协议发起 AI 质检。6 次问答和 1 次质检走备用，主备共 14 次实际请求均按请求号在 `ai_usage_record` 找到对应记录。未授权租户在主路熔断时保留受控错误，调用方指定备用及供应商 401 不触发备用。主路冷却后回切成功。相关单测 233 项通过、2 项跳过。见 `acceptance-api-model-compose.json`、`acceptance-api-model-unit-final.log`。 |
| 安全与多租户场景 09 | `python scripts/verify/test-production-compose-smoke.py --security-isolation` | 两实时节点、两 Worker、双租户同号会话及同客户端消息键并发通过。同一访客重试返回原消息，坐席尝试复用该消息键收到受控拒绝。两个租户各保留一条访客消息和一份转人工回执。WebSocket 推送、补拉和应用历史隔离，正式运行角色只读到所属租户的 Outbox、回执和 Run。Java Outbox 请求号与 W3C Trace ID 分别关联 Python 入队和 Worker，每条实收 8 个观测节点。日志和本地 Langfuse 协议收件端均未发现此次注入的合成敏感值。见 `acceptance-tenant-isolation-compose.json`。 |
| 客服及知识库 RLS 专项 | `python scripts/verify/test-customer-rls.py --with-ai` | JDK 25 下 191 项 Java 测试及 37 项 Python 测试通过。见 `acceptance-tenant-isolation-rls-final.log`。 |
| 场景 04、08、09 组合门禁 | `python scripts/verify/test-production-compose-smoke.py --agent-loop --model-failure --api-model-failure --security-isolation` | 同一次本地生产 Compose 通过。两种工具分支、Worker 和 API 主备切换、同号会话隔离及开关关闭后的旧链路均复验。见 `acceptance-provider-isolation-combined.json`。 |
| 场景 09、10 成本与追踪组合门禁 | `python scripts/verify/test-production-compose-smoke.py --cost-governance --security-isolation` | 新 AI 镜像、本地生产 Compose 和 PostgreSQL。首次模型请求尚未得到响应时，日账已保留 896,000,000 picos。第二个 Worker 的竞争 Run 在出站前被拒绝。成功 Run 两次请求合计 24 个输入 Token、12 个输出 Token，日账和运营 CLI 同为 132,000,000 picos。运营时间线匹配 Java 回执和 Python Run。预算成功及拒绝 Run 共收 22 和 11 个 Python 节点，OTLP protobuf 与 Langfuse 协议记录的 Trace ID、Span ID 与父节点一致。见 `acceptance-cost-governance-otlp-compose.json`。 |
| Python 原生 SDK 追踪和 Runtime 回归 | `python scripts/verify/test-agent-runtime.py` 及遥测、Worker 单测 | 498 项真 PostgreSQL Runtime 测试和 57 项相关单测通过。新增回归覆盖 SDK 与传播标识一致、未采样父节点传播和异常文本脱敏。见 `acceptance-cost-governance-runtime.log`、`acceptance-native-span-extended.log`。 |
| 真实 Collector 的 Java 与 Python 父链及停机恢复 | `python scripts/verify/test-production-compose-smoke.py --cost-governance --security-isolation` | 重建客服镜像，应用向独立 Collector 发出 OTLP，Collector 转发至本地协议收件端。真实 Java 客服入口是 Outbox 入队 Client Span 和 Python Worker 的父节点，Client Span 是 Python 入队 HTTP 的父节点。停机时实际访客回复和 Run 成功耗时 2.875 秒。Collector 重启后新 Run 的 22 个 Python 节点及两个 Java 父节点均收到。九个 Maven 模块通过 `verify`，Collector 配置通过镜像内校验。见 `acceptance-cross-service-collector.json` 和 `acceptance-java-otlp-maven.log`。 |
| 全新候选镜像的场景 04、05、06、09、10 组合门禁 | `python scripts/verify/test-production-compose-smoke.py --agent-loop --hitl --worker-recovery --security-isolation --cost-governance` | 九个应用镜像、回复与审批 Worker 及迁移镜像一次性重建。首轮发现启用 Runtime 时重复构建并重建前端，使临时端口失效。修复后复跑通过，同一部署复验工具、审批、接管、双租户、成本与追踪。Collector 停机时实际访客回复和 Run 成功耗时 2.578 秒，重启后新 Run 父链再次实收。见 `acceptance-java-collector-release-compose.json`、`acceptance-java-collector-release-image-ids.json`。 |
| 审批、接管与取消的真实 Collector 分支 | `python scripts/verify/test-production-compose-smoke.py --hitl --worker-recovery --cost-governance --security-isolation` | 重建 AI 镜像。批准恢复、拒绝、撤销、Worker 强杀接管和正常 WebSocket 认领取消共验证五个 Run 和七次执行尝试。强杀前采集器已收到第一尝试父节点和已送达步骤，第二 Fence 完成。审批和取消 Span Link 指向原 Run 的 Java 父节点，取消后无 AI 回复或结果回执。35 项相关单测、498 项真库 Runtime 回归通过。见 `acceptance-run-branches-compose.json`、`acceptance-run-branches-unit.log` 和 `acceptance-run-branches-runtime.log`。 |
| 任务正常入口超时和死信重投 | `python scripts/verify/test-production-compose-smoke.py --cost-governance --runtime-lifecycle` | 客服入口发出实际请求，首次入队由故障替身返回 422 并进入 `HELD`。首次用默认企业账号查死信收到权限拒绝，改用已分配 `SUPERVISOR` 角色的测试账号后，查队列并重投。两次派发共产生一个成功 Run、一份回复回执和一条重投审计，重复指令拒绝。另一个正常访客事件保留默认 120 秒期限，过期后 1.967 秒收敛为 `DEADLINE_EXCEEDED`，执行次数及回执均为 0。同次复验认领取消。12 项 Java 运维与 Runtime 客户端专项通过。见 `acceptance-runtime-lifecycle-compose.json`、`acceptance-runtime-lifecycle-java.log`。 |
| Snowflake 多服务租约 | `python scripts/verify/test-snowflake-worker-lease.py`、`python scripts/verify/test-production-compose-smoke.py --coordination` | 真 PostgreSQL 验证 20,000 个并发 ID、失租拒绝和复用上界。两个用户服务副本实际写入的 ID 分别使用 Worker 69 与 70。同宿主机 HA 演练保留租约时间上界。见 `acceptance-snowflake-worker-lease.log`、`acceptance-snowflake-compose.json`、`acceptance-snowflake-ha.json`。 |
| 月度出账多节点调度 | `python scripts/verify/test-production-compose-smoke.py --billing-schedule` | 两个计费副本争用同一数据库锁。停止首个出账副本后，另一副本补齐遗漏租户。重复触发保留既有账单，计费 Maven 模块通过。见 `acceptance-billing-schedule.json`。 |
| 上一版镜像回滚 | `python scripts/verify/test-production-compose-smoke.py --image-project <候选项目> --rollback-image-project <上一版项目>` | 从 `964dc15` 构建本地上一版镜像。按三个不同的镜像 ID 替换用户、客服、AI 后，22.75 秒内完成登录与访客回复。六库迁移历史、两个 Runtime 回执在往返切换后保持一致。见 `acceptance-previous-image-rollback.json`。 |
| 客服调度与 SLA 接管 | `python scripts/verify/test-production-compose-smoke.py --customer-schedule` | 两个客服副本在共享锁持有时均无 SLA 写入。停掉先处理的副本后，另一副本处理新工单。两张工单各有一条事件和通知。当前 Java 真库 191 项和 Python 真库 37 项通过。见 `acceptance-customer-schedule.json`、`acceptance-customer-schedule-rls.log`。 |
| 当前确定性业务契约和 Golden | `python scripts/verify/test-acceptance-scenarios.py`、`python scripts/benchmarks/golden_eval_runner.py` | `5cb2ac9` 的确定性契约 10/10、其中 5 条双模式。Golden 冻结集 189/200，工具替身执行 45 次成功。见 `acceptance-current-deterministic-scenarios.json`、`acceptance-current-golden-offline.json`。 |
| 认证日志脱敏 | `mvn -B -f backend/pom.xml -pl supportflow-user-service,supportflow-customer-service -am test` | 未知账号走真实重置服务方法，捕获的应用日志中没有原始账号。Java 回归、隐私专项及安全卫生检查通过。 |
| 内部租户通知回执 | `mvn -B -f backend/pom.xml -pl supportflow-customer-service,supportflow-ops-service -am test`、`python scripts/verify/test-customer-rls.py --with-ai` | 两模块通过。新增 4 项覆盖客服拒绝写入、广播计数、Ops 收到应用错误或无回执时保留失败状态，以及正常回执。真库回归 Java 191 项、Python 37 项通过。见 `acceptance-notification-receipts-maven.log` 和 `acceptance-notification-receipts-rls.log`。 |
| Ops 告警定时评估与重试 | `python scripts/verify/test-production-compose-smoke.py --ops-schedule --customer-schedule` | 两个 Ops 副本的定时和手动入口均受同一锁约束。真实 AI 用量查询触发 4 条事件，静默规则的 2 条事件未入通知队列。另 2 条已写入客服库的回执被丢弃，强制终止发送副本后由存活副本确认，客服库仅有 2 条通知。同期客服 SLA 接管通过。Java Reactor、签名范围与摘要检查、Java 191 项真库和 Python 37 项真库回归通过。见 `acceptance-ops-schedule-final.json`、`acceptance-ops-schedule-java-reactor.log`、`acceptance-ops-schedule-rls-final.log`。容器复验在本地缓存的生产运行层中更新两服务 JAR，Docker Hub 拉取基础镜像超时。 |
| 本地组合门禁 | `python scripts/verify/test-production-compose-smoke.py --monitoring --coordination --billing-schedule --customer-schedule --realtime-feed` | `61fc693` 对应生产 Compose 镜像一次全量通过。覆盖新旧回复、转人工、跨副本消息和访客在线状态、跨副本登录、出账与 SLA 接管、Alertmanager 本地触发和恢复。见 `acceptance-cluster-combined.json`。 |
| 最新本地回归 | Maven Reactor、Python `tests/unit`、前端 `test:browser` | Java 九个模块构建通过。Python 1,357 项通过、6 项跳过。浏览器 26 项通过。 |
| 最新合成容量 PITR 复验 | `python scripts/verify/test-postgres-pitr.py --scale 1` | 六库升级后的共同恢复点验证通过，存储层 19.562 秒，恢复点前两条确认记录均保留。见 `acceptance-current-pitr-scale.json`。 |

> **基线 Commit**: `353b09190da3f217cb764997e969602917cfb588`
> **验证分层口径**：严格区分以下五个验证层级，禁止将模拟测试或离线确定性替身报告为真实模型/真实服务/生产 SLA 验证。

---

## 1. 验证层级定义

| 层级 | 名称 | 允许替身 / 隔离边界 | 证明范围 |
|---|---|---|---|
| **Level 1** | Deterministic Unit Tests | 内存桩、MockHttp / MockMvc / `TestClient` | 纯逻辑、Schema 校验、签名算法、状态机转换与日志脱敏过滤 |
| **Level 2** | Real PostgreSQL Integration Tests | 真实隔离 PostgreSQL 17 + `pgvector`、受限非超管角色与 `FORCE RLS` | SQL 语法、并发锁、唯一约束幂等、`FOR UPDATE SKIP LOCKED`、Fencing、触发器与迁移漂移 |
| **Level 3** | Real Service Integration Tests | 真实启动的 Java 微服务（7 端口）、Python AI/Worker 进程、Gateway 与 WebSocket | 跨进程 HTTP/HMAC/W3C Trace、Gateway 拦截、WebSocket 广播与跨服务失败注入 |
| **Level 4** | Real Model Evaluations | 授权的真实模型供应商（如 Qwen / DeepSeek），带预算与样本上限 | 真实提示词遵从、工具规划、RAG 召回/重排与 LLM-as-a-Judge 校准 |
| **Level 5** | End-to-End Business Evaluations | 完整全栈环境（Docker Compose / 完整前后端 + PG + RustFS + AI/Worker） | Scenario 01–10 业务闭环（Feature Flag 开/关双模式）与故障演练 |

---

## 2. 本地验证环境基线（Phase 0 实测）

- **操作系统**: Windows 11 (`amd64`)
- **JDK**: OpenJDK `25.0.3` (`D:\java\IntelliJ IDEA 2026.1.4\jbr`) + Maven `3.9.16`
- **Python**: `ai-service/.venv` (CPython `3.12.12` via `uv`)
- **Node.js**: `v24.14.1` / `npm 11.11.0`
- **Docker**: `29.6.1`（已预拉取 `pgvector/pgvector:pg17`、`rustfs/rustfs:latest`、`docker.langfuse.com/langfuse/langfuse:4`）
- **基线检查结果**:
  - Java 编译基线（JDK 25）: `mvn -B -f backend/pom.xml test-compile` → `BUILD SUCCESS`（9 个 Maven 模块全部编译通过）
  - Python 单元测试基线（`ai-service/.venv`）: `.\.venv\Scripts\python.exe -m pytest tests/unit -q` → `1314 passed, 6 skipped in 30.90s`（Level 1 确定性单测）

---

## 3. 分阶段验证记录

### Phase 0 — 基线冻结
- **核验时间**: 2026-12-04
- **记录**:
  - Git `HEAD`: `353b09190da3f217cb764997e969602917cfb588`（`main`）
  - Java 基线编译: `mvn -B -f backend/pom.xml test-compile` 通过（JDK 25.0.3）
  - Python 单测基线: `1314 passed, 6 skipped in 30.90s`（6 项因环境可选依赖/条件跳过）
  - 已完成全部 18 个 WP 的源码现状审计并记录至 `docs/archive/production-hardening-progress.md`

### Phase 1 — 安全与多租户边界（WP-01 ~ WP-03）
- **核验时间**: 2026-12-04
- **提交范围**: `b1051acd02dc2ed82c8b8fde166a62e270ce7852` (WP-01)、`9b74bea4b7b00630cfeb6a2f1ab3255f75c4a6d5` (WP-02)、`d3be66fb315eb93f5a54180c1ce3eb3e4cfcbf80` (WP-03)
- **Level 1 单元测试与构建**:
  - Java 9 模块全量验证（JDK 25.0.3）: `mvn -B -f backend/pom.xml verify` → `BUILD SUCCESS`；WP-03 最终调整后重跑 `mvn -B -f backend/pom.xml -pl supportflow-customer-service -am verify` → `BUILD SUCCESS`（`supportflow-common`: 5 passed; `supportflow-customer-service`: 350 run / 193 PostgreSQL 集成测试由 Level 2 执行，0 failures, 0 errors）。
  - 运行环境与隔离配置测试: `ai-service\.venv\Scripts\python.exe scripts\security\unit_runtime_env.py` → `3/3 OK`。
  - Python 单元测试: `pytest tests/unit -q`（`ai-service/.venv`）→ `1318 passed, 6 skipped in 27.56s`。
  - 前端构建与类型检查: `npm --prefix frontend run build`（`vue-tsc -b && vite build`）→ 通过（`8.00s`）。
- **Level 2 真实 PostgreSQL 17 集成验证**:
  - `ai-service\.venv\Scripts\python.exe scripts/verify/test-customer-rls.py --with-ai` → Java `184 passed, 0 failures, 0 errors, 0 skipped`（含 `SessionMessagePostgresTest` 幂等身份/可见性/内容冲突校验、`AgentResultRepliesPostgresTest`、`AgentTicketCreationsPostgresTest`、`AgentShadowAdmissionPostgresTest`）+ Python AI RLS `37 passed in 6.83s`。
- **Level 3 真实跨服务安全联调**:
  - `ai-service\.venv\Scripts\python.exe scripts/verify/test-security-flow.py` → 全部三个场景（`FRESH DEFAULT`、`LEGACY UPGRADE`、`FRESH CLI INIT`）通过：Gateway 拦截全部 `/api/*/internal/**` 与 `/actuator/gateway` 返回 `404`、签名跨服务调用成功、14 项 `cost_guard` 校验通过、真实 WebSocket 同 `sessionNo` 跨租户隔离与断线 `SYNC` 补拉（含内部备注不可见）通过、受限非超管角色与 schema 历史防篡改通过。

### Phase 2 — 可靠性与 Durable Execution（WP-04 ~ WP-06）
- **WP-04（Outbox HELD 管理与补偿）— `df450c2ded7b5588d4d49dd3d97c80c6a3f0155f`**:
  - **Level 1**: `mvn -B -f backend/pom.xml -pl supportflow-customer-service -am verify` → `BUILD SUCCESS`（`supportflow-common`: 5/5；`supportflow-customer-service`: 355 run, 0 failures, 0 errors, 194 PG-gated skipped）；Python `pytest tests/unit -q` → `1318 passed, 6 skipped`。
  - **Level 2 真实 PG17 迁移与漂移**: `test-versioned-migrations.py` → 17/17 + 6 库增量升级全过（含 `customer_db` `013 -> 014`）；`test-schema-drift.py` → 107 张表结构、16 SQL 故障与 3 元数据故障拦截全过。
  - **Level 2 真实 PG17 业务集成**: `test-customer-rls.py --with-ai` → Java `185 passed, 0 failures, 0 errors, 0 skipped`（含 `AgentEventOutboxPostgresTest` HELD/Quarantine/Skip/Archive/Requeue/Reconcile 与 `agent_outbox_operator_audit` 只追加/RLS 验证）+ Python AI RLS `37 passed in 6.54s`。
- **WP-05（默认客服链路持久化）— `dcaa94fd99b1e74a3914cd9100d2ccd60e5a1515`**:
  - **Level 1**: `mvn -B -f backend/pom.xml -pl supportflow-customer-service -am verify` → `BUILD SUCCESS`（`supportflow-common`: 5/5；`supportflow-customer-service`: 361 run, 0 failures, 0 errors, 197 PG-gated skipped）；Python `pytest tests/unit -q` → `1319 passed, 6 skipped in 30.16s`（含 `test_ticket_worker.py` `--publish-reply` 接线测试）。
  - **Level 2 真实 PG17 业务集成**: `ai-service\.venv\Scripts\python.exe scripts/verify/test-customer-rls.py --with-ai` → Java `188 passed, 0 failures, 0 errors, 0 skipped`（含 `AgentDurableExecutionPostgresTest` 3 项：持久化入队与同事务回滚、TOCTOU 认领/关单互斥拦截、提交后实时消息事件发布与异步 `cancelRun`）+ Python AI RLS `37 passed in 6.41s`。
- **WP-06（计费用量事件可靠性）— `997f30cd1bc7172a87fc9508fd64b7515ec5f714`**:
  - **Level 1**: `mvn -B -f backend/pom.xml verify` → 全部 9 个模块 `BUILD SUCCESS`（含 `BillingQuotaCalculationTest` 验证 `quotaOf` 月度配额按 `ceil(monthly/30)` 折算，无 30 倍放大；`supportflow-billing-service` 13 run, 0 failures/errors, 7 PG-gated skipped）。
  - **Level 2 真实 PG17 迁移与漂移**: `test-versioned-migrations.py` → 17/17 + 6 库增量升级全过（含 `customer_db` `014 -> 015`、`billing_db` `001 -> 002`）；`test-schema-drift.py` → 108 张表结构、16 SQL 故障与 3 元数据故障拦截全过。
  - **Level 2 真实 PG17 用量账本、对账与 RLS**: `test-usage-batches.py` → `BillingUsageOutboxPostgresTest` 8/8、`BillingUsageEventPostgresTest` 4/4（崩溃恢复、回滚撤销、幂等、跨 UTC 午夜隔离、`HELD` 重入队、RLS 禁删）与 `BillingUsageBatchPostgresTest` 7/7（数字增量落库、`reconcileDaily` 漂移检查与修复、`DELETE` 拒绝）全过；`test-customer-rls.py --with-ai` → Java `188 passed, 0 failures, 0 errors` + Python AI RLS `37 passed in 10.22s`。
  - **Level 3 真实跨服务联调**: `test-security-flow.py` → `FRESH DEFAULT`、`LEGACY UPGRADE`、`FRESH CLI INIT` 全过（含真实调度器用量落库上报鉴权与 `billing_usage_batch` 只追加限制校验）。

### Phase 3 — 统一 Workflow + Agent Loop 架构（WP-07 ~ WP-09）
1. **WP-07 统一 Agent Host 与 IntentRouter（Commit `3f1fea7edfd02f3f6a5aa658636bc750a8c3352f`）**:
   - Level 1 (`pytest tests/unit -q`, `ai-service/.venv/Scripts/python.exe`): `1324 passed, 6 skipped` in 21.09s（含 `tests/unit/test_unified_agent_host.py`，验证 `UnifiedAgentHost`、`TicketReplyHandler` `text`/`summary` 兼容、以及 `Settings.is_unified_host_tenant()` 与 `--unified-host` Worker 构建）。
2. **WP-08 通用 Tool Calling、HITL 与 Token 预算（Commit `b8a7c2098baaed0975edfe8bd3d8b22b5123ccbb`）**:
   - Level 1 (`pytest tests/unit -q`, `ai-service/.venv/Scripts/python.exe`): `1328 passed, 6 skipped` in 21.40s（含 `tests/unit/test_runtime_tool_governance.py`，验证 `Limits.max_total_tokens` 哈希兼容、`ExecutionContext` Token 累计与 `RUN_TOKEN_BUDGET_EXCEEDED` 熔断）。
   - Level 1/2 (`mvn -B -f backend/pom.xml -pl supportflow-customer-service -am verify`): `supportflow-common` 5 run / 0 fail；`supportflow-customer-service` 366 run / 0 fail / 201 skipped（含 `RuntimeTicketCreateApprovalPolicyTest` 验证 `requireApproval` 与 `noticeTenant` 解耦）。
   - Level 2 (`python scripts/ci/test-customer-rls.py --with-ai`): PostgreSQL 17 实库 `188` Java RLS 测试 0 失败 + `37` Python AI RLS 测试 0 失败（9.53s）。
3. **WP-09 ContextEngine 与 Memory 正式集成（Commit `6c0a0271c413588ced689abebb1afa4ef6ea20c1`）**:
   - Level 1 (`pytest tests/unit -q`, `ai-service/.venv/Scripts/python.exe`): `1333 passed, 6 skipped` in 35.87s（含 `tests/unit/test_context_engine_integration.py`，验证 7 工具 `DEFAULT_TOOL_ALLOWLISTS`、`_PRESERVED_ID_KEYS` 以及 `brain.py` / `rag` / `CustomerAgentLoop` 在 `context_engine_enabled` 下的真实调用链）。

### Phase 4 — RAG 与统一 Model Gateway（WP-10 ~ WP-12）
1. **WP-10 Embedding 向量空间隔离、检索索引与知识库短事务（Commit `3db1c3a`）**:
   - Level 1/2 Schema & 迁移 (`test-schema-drift.py`, `test-versioned-migrations.py`): `customer_db_016_kb_search_indexes.sql`（`pg_trgm` + GIN + 向量模型条件索引）通过，`108` 表契约验证与 `17` 项迁移引擎测试全部通过。
   - Level 1 (`pytest tests/unit -q`, `ai-service/.venv/Scripts/python.exe`): `1338 passed, 6 skipped` in 22.05s（含 `test_rag_vector_space_isolation.py`）。
   - Level 1/2 (`mvn -B -f backend/pom.xml -pl supportflow-customer-service -am verify`): `supportflow-common` 5/5、`supportflow-customer-service` `369` run / `0` fail / `204` skipped。
   - Level 2 (`test-customer-rls.py --with-ai`, PG17 实库): `191` Java PG17 测试（含新增 `KbIndexingTransactionPostgresTest` 验证 HTTP 不持行锁、`INDEX_FAILED` 独立持久化与已发布文档失败保护）+ `37` Python AI RLS 测试全部通过（9.43s）。
2. **WP-11 RAG 检索同口径验证、默认发布隔离与严格引用核验（Commit `f471169`）**:
   - Level 1 (`pytest tests/unit -q`): `1342 passed, 6 skipped` in 35.24s（含 `test_rag_grounding_hardening.py`）。
   - Level 2 PG17 四路检索对比基准 (`scripts/benchmarks/rag_hard_benchmark.py --output .local/verification/rag-hard-wp11-offline.json`): `36` 题、`24` 文档、`violations=[]`、`cross_tenant_leakage=0`、`unpublished_leakage=0`、`unauthorized_citations=0`、`outcome_matches=33/36`：
     - `keyword`: `Recall@5=0.757576`, `MRR@5=0.559091`, `NDCG@5=0.606474`, `p50=26.795ms`
     - `vector` (offline hash): `Recall@5=0.818182`, `MRR@5=0.714141`, `NDCG@5=0.739534`, `p50=26.747ms`
     - `hybrid_rrf`: `Recall@5=0.787879`, `MRR@5=0.620202`, `NDCG@5=0.660887`, `p50=52.25ms`
     - `hybrid_rerank` (`lexical_hybrid`): `Recall@5=0.939394`, `MRR@5=0.664646`, `NDCG@5=0.731437`, `p50=55.67ms`
     - 结合历史 Live Qwen 基线 `.local/verification/rag-hard-live-v3.json`（真实语义向量 `vector` 取得 `Recall@5=0.970 / MRR@5=0.871 / NDCG@5=0.895 @ 34.3ms p50`），`auto` 默认保留语义主路、混合/重排与加权 RRF 可按配置启用。
3. **WP-12 统一 Model Gateway、默认熔断与 PG 原子治理（Commit `1c32ee6`）**:
   - Level 1/2 Schema & 迁移 (`test-schema-drift.py`, `test-versioned-migrations.py`): `ai_db_017_model_gateway_governance.sql` 通过 `110` 表契约与 6 库迁移升级验证（`17` 项引擎测试 OK）。
   - Level 1 (`pytest tests/unit -q`): `1347 passed, 6 skipped` in 38.75s（含 `test_model_gateway_unification.py` 验证 5 大模型入口收口、默认熔断开启、退避重试与内存并发/RPM/TPM）。
   - Level 2 (`scripts/verify/test-agent-runtime.py`, PG17 实库): `491 passed in 571.78s`（含 `test_model_gateway_governance_postgres.py` 验证 `agent_model_rate_window` RLS 原子限流与 `agent_model_reservation_release` 未结算预留退回）。

### Phase 5 — 真实 Evaluation 与 Observability（WP-13 ~ WP-15）
1. **WP-13 OpenTelemetry + W3C Trace Context + 异步 Langfuse（Commit `b642cc2`）**:
   - Level 1 (`pytest tests/unit -q`): `1351 passed, 6 skipped` in 40.10s（含 `test_wp13_otel_langfuse_e2e.py` 验证 10/10 关键节点真实触发、有界异步 Langfuse 队列与 FastAPI `lifespan` OTel/Langfuse 生命周期）。
   - Level 1/2 Java (`mvn -B -f backend/pom.xml -pl supportflow-common,supportflow-gateway,supportflow-customer-service -am verify`): `supportflow-common` 7/7（含 `TraceContextTest`）、`supportflow-gateway` OK、`supportflow-customer-service` 370 run / 0 fail / 204 PG-skipped（含 `AgentRuntimeClientTest#traceparentIsForwardedInHeaderAndBodyWhenPresent`）。
   - Level 2 PG17 Schema 与迁移 (`test-schema-drift.py`, `test-versioned-migrations.py`): `customer_db_017_outbox_traceparent.sql` 与 `ai_db_018_runtime_traceparent.sql` 通过 110 表契约检查与 6 库版本增量升级验证。
   - Level 2 PG17 业务与运行时集成: `test-customer-rls.py --with-ai` -> `191` Java PG17 + `37` Python AI RLS 全部通过；`test-agent-runtime.py` PG17 -> `491 passed` in 630.55s。
2. **WP-14 诚实 Eval 重构、平衡校准集与 PG17 故障回归门禁（Commits `789c949`, `a9987de`）**:
   - Level 1 (`pytest tests/unit -q`): `1356 passed, 6 skipped` in 40.55s（含 `test_eval_integrity_wp14.py`）。
   - Level 1 (`unittest scripts/tests/test_{golden_eval_runner,llm_judge_calibration,security_and_fault_suites}.py -v`): `6/6 OK`。
3. **WP-15 可复现全量基准结果（产物位于 `.local/verification/phase5/`）**:
   - `golden_eval_runner.py` (`golden-200-offline.json`): `189/200 (task_success_rate=0.945)`；`knowledge_qa=57/60 (0.95)`, `multi_turn=32/40 (0.80)`, `tool_calling=30/30 (45/45 tool calls = 1.0)`, `abstention_escalation=20/20`, `security_injection=25/25`, `fault_recovery=25/25`；`10/10` 关键节点 (`1119 spans`, `0 broken_parent_refs`)；`human_judge_calibration` (`v1`, `40+/0-`) `degenerate_single_class=true, cohens_kappa=null`。
   - `llm_judge_calibration.py` (`judge-calibration-40-v2.json`, `20+/20-`): `exact_agreement_rate=1.0`, `cohens_kappa=1.0`, `tp=20, tn=20, fp=0, fn=0`, `gate_passed=true`。
   - `security_redteam_suite.py` (`security-redteam-50.json`): `50/50 blocked`, `0 unauthorized_writes`, `0 data_leaks`, `gate_passed=true`（修补了 `context_engine._INJECTION_SIGNAL_RE` 对 HTML 注释隐蔽指令的漏检）。
   - `fault_recovery_suite.py --postgres` (`fault-recovery-50-pg17.json`, `postgres_pg17` + `40-runtime-roles.sql` `supportflow_ai`): `50/50 recovered`, `0 duplicate_side_effects`, `250 spans`, `gate_passed=true` (60.1s)。
   - `rag_hard_benchmark.py` (`rag-hard-offline.json`, PG17): `violations=[]`, `33/36 outcome_matches`, `cross_tenant_leakage=0`, `unpublished_leakage=0`; `keyword R@5=0.757576/MRR=0.559091/NDCG=0.606474`, `vector R@5=0.818182/MRR=0.714141/NDCG=0.739534`, `hybrid_rrf R@5=0.787879/MRR=0.620202/NDCG=0.660887`, `hybrid_rerank R@5=0.939394/MRR=0.664646/NDCG=0.731437`。
   - **未执行项（`BLOCKED`）**: `--live-qwen` 实模外部付费 API 基准因涉及真实外部模型调用费用，未经用户显式费用授权不得自动调用。

### Phase 6 — 部署、CI/CD 与 SRE（WP-16 ~ WP-18）
1. **WP-16 容器化与生产编排（Commits `e67fa25`, `fff11d5`）**:
   - Compose 配置校验: `docker compose -f compose.yaml --env-file .env.example config -q` 与 `docker compose -f compose.production.yaml --env-file .env.example config -q`（于 `e67fa25` 及环境前缀对齐 `fff11d5`）均退出 `0`。
   - 镜像与前端构建: `docker build ./ai-service` 通过；`npm --prefix frontend run build` 通过（`27.09s`）。
2. **WP-17 安全卫生扫描与回滚兼容演练（Commits `7a61eab`, `fff11d5`）**:
   - 安全卫生门禁: `ai-service\.venv\Scripts\python.exe scripts/ci/check_security_hygiene.py`（于 `fff11d5` 复跑）输出 `{"ok": true, "violation_count": 0, "violations": []}`。
   - 自动化脚本单测: `ai-service\.venv\Scripts\python.exe -m unittest discover -s scripts/tests` 运行 `95 tests in 18.338s` (`OK (skipped=10)`)；修正夹具后 `test_security_hygiene.py` `2/2 OK (1.728s)`。
   - Level 2 PG17 迁移与回滚兼容: `test-migration-rollback-compat.py` 对 `customer_db_017` 与 `ai_db_018` 验证 `rollback_compatibility: ok`；`test-schema-drift.py` 验证 6 库 `110` 张表、16 SQL 故障与 3 元数据故障拦截通过。
3. **WP-18 Prometheus 指标、探针与 PG17 并发/灾难演练（Commit `79b2514`）**:
   - Level 1 Java 全量验证（JDK 25.0.3）: `mvn -B -f backend/pom.xml verify` -> 全部 9 个 Maven 模块 `BUILD SUCCESS`（全部 7 个微服务接入 `micrometer-registry-prometheus`，`gateway` 与 `realtime-service` 开启探针）。
   - Level 1 Python 全量单测: `pytest tests/unit -q` -> `1357 passed, 6 skipped in 41.09s`（含 `test_prometheus_metrics.py` 验证指标渲染与 `ops`-only `/api/internal/metrics/prometheus` 隔离）。
   - Level 2 PG17 多实例并发与崩溃演练: `scripts/verify/test-sre-multi-instance-drill.py` -> `4` Workers、`3` Tenants、`30/30 SUCCEEDED`、`0 duplicate_writes`、`3 crash_takeovers_verified`、`session_ordering_preserved=true`。
   - Level 2 PG17 六库备份恢复演练: `scripts/verify/test-database-restore.py` -> 6 个 PG17 数据库与 `110` 张表恢复及受限 RLS 验证通过，`invalid_archive_rejected=true`（注：本地 `ai-service/.venv` 未安装 `boto3`，故未执行 `--with-attachments` RustFS 附件分支；RustFS 恢复由安装 `scripts/security/requirements.txt` 的 CI Runner 覆盖）。

### 最终业务验收 — Scenario 01–10（Commit `fff11d5`）
- **执行命令**: `ai-service\.venv\Scripts\python.exe scripts/verify/test-acceptance-scenarios.py --output .local/verification/final-acceptance-scenarios.json`
- **汇总结果**: `total_scenarios=10`, `passed_scenarios=10`, `dual_mode_verified=5`, `gate_passed=true`（`git_head=fff11d5e036da9e705c2cd848a9f369cbc6d92a5`）。

| 场景编号 | 验证主题 | 开关模式覆盖 | 实测结果 |
|---|---|---|---|
| **S01** | 多租户隔离、内部 `kb/search` 与 `runtime/runs` HMAC 边界 | Feature Flag OFF / ON | `PASS` (401/403/200/401) |
| **S02** | `RunInput` Trace 变更不破坏幂等键 & 日志/Telemetry 手机/令牌脱敏 | 单模确定性契约 | `PASS` |
| **S03** | Outbox `WRITE_ACK_TIMEOUT` 不确定写阻断重复重试（`SIDE_EFFECT_UNKNOWN`） | 单模确定性契约 | `PASS` (`attempts=1`) |
| **S04** | `ModelGovernance` 预留-失败退回 (`settle(0)`) / 实际结算与 TPM 限流拦截 | 单模确定性契约 | `PASS` |
| **S05** | `RuntimeUnifiedHost` 开关与 `IntentRouter`（工作流 / 多步工具循环 / 人工转接） | Feature Flag OFF / ON | `PASS` |
| **S06** | 工具闭环白名单拒绝未知工具 & `RuntimeChatClient` 单轮 Token 超限熔断 | 单模确定性契约 | `PASS` (`RUN_TOKEN_BUDGET_EXCEEDED`) |
| **S07** | `ContextEngine` 上下文工程开关、HTML 隐蔽注入检测与粘性槽位压缩 | Feature Flag OFF / ON | `PASS` |
| **S08** | RAG `published_only=True` 默认边界与 `verify_citations` 非严格/严格引用核验 | Feature Flag OFF / ON | `PASS` |
| **S09** | `CircuitBreaker` 熔断闭环 (`CLOSED -> OPEN -> HALF_OPEN -> CLOSED`) 与 `ModelGateway` | Feature Flag ON 默认与状态机 | `PASS` |
| **S10** | E2E `traceparent` 穿透 10/10 节点 Span 覆盖、`judge-calibration-40-v2` 与 Prometheus 导出 | 全链路协同 | `PASS` |

---

## 4. Definition of Done 审计汇总
- **已完成并验证 (`VERIFIED`)**: `WP-01` ~ `WP-14`、`WP-16` ~ `WP-18` 共 17 个工作包及 Scenario 01–10 全部通过对应层级验证。
- **显式阻塞项 (`BLOCKED`)**: `WP-15` 下的 **付费外部模型实时基准（`--live-qwen`）** —— 因遵循禁止在未经用户显式费用授权下发起真实外部付费 API 调用的原则而保持 `BLOCKED`；`WP-15` 其余全部 5 项离线及 PG17 实库基准（`golden-200-offline`、`judge-calibration-40-v2`、`security-redteam-50`、`fault-recovery-50-pg17`、`rag-hard-offline`）均已实测通过并留档于 `.local/verification/phase5/`。
