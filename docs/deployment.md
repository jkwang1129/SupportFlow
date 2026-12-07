# SupportFlow 生产部署指南

## 1. 服务拓扑与镜像清单

`compose.production.yaml` 编排完整的生产服务拓扑（无 Kafka / RabbitMQ / Redis / Kubernetes 外部依赖）：

| 组件 | 构建/镜像来源 | 内部端口 | 外部暴露 |
| --- | --- | --- | --- |
| `postgres` | `pgvector/pgvector:pg17` | `5432` | 仅内部网络 |
| `rustfs` | `rustfs/rustfs@sha256:ee717072290bec9b11abfc0365f8310b00df1cd9b3639943edae47bdef05044a` | `9000` | 仅内部网络 |
| `db-migrate` | `./ai-service/Dockerfile` (`scripts/db-migrate.py`) | - | 启动一次性任务 |
| `user/tenant/customer/billing/ops/realtime` | `./backend/Dockerfile` (`ARG MODULE=...`) | `9091..9096` | 仅内部网络 |
| `ai-service` & `ai-worker` | `./ai-service/Dockerfile` | `9100` | 仅内部网络 |
| `gateway` | `./backend/Dockerfile` (`supportflow-gateway`) | `9090` | `127.0.0.1:9090` |
| `frontend` | `./frontend/Dockerfile` (`nginx-unprivileged`) | `8080` | `127.0.0.1:8080` |

## 2. 凭据初始化与启动步骤

1. 从根目录 [`.env.example`](../.env.example) 复制生成 `.env`：
   - 所有 HMAC 内部凭据（`GATEWAY`、`CUSTOMER`、`OPS`、`TENANT`、`BILLING`、`REALTIME`、`AI_*`）与 `SUPPORTFLOW_JWT_SECRET` 必须各自独立随机生成，长度 `>= 32` 字节，严禁复用。
   - 迁移管理员口令 `SUPPORTFLOW_DB_PASSWORD` 仅用于 `db-migrate` 与离线运维，严禁配置给业务服务运行容器。
2. 先行验证配置并执行镜像构建与迁移：
   ```bash
   docker compose -f compose.production.yaml config -q
   docker compose -f compose.production.yaml up -d --build
   ```
3. 就绪核验（所有关键服务 `HEALTHCHECK` 通过后放行流量）：
   - `docker compose -f compose.production.yaml ps` 确认全部核心容器 `healthy`，`db-migrate` 为 `Exited (0)`。
   - 确认 `/actuator/health/readiness`、`http://127.0.0.1:8080/healthz` 均返回 `200`。

生产 Compose 通过 `.env.example` 中列出的目标服务和调用方专用变量配对内部凭据。升级现有部署时，为 `SUPPORTFLOW_INTERNAL_REPLAY_DB_PASSWORD` 创建独立凭据，并在迁移后向已有数据库应用受限角色配置。运行服务只用各自的登录角色。数据库初始化脚本在新卷上执行角色初始化。

AI API 和回复 Worker 共享 `SUPPORTFLOW_AI_EMBEDDING_BASE_URL` 与 `SUPPORTFLOW_AI_EMBEDDING_MODEL`。切换模型时使用可区分的模型标识并更新两个服务。检索按向量模型标识匹配，仍可对旧索引执行关键词检索。回滚时先用文档的上一版索引恢复旧切片，再恢复旧模型配置，并通过公开检索和知识问答核对引用。

生产 Compose 默认启用 PostgreSQL 登录状态。所有 `user-service` 副本使用同一份 `SUPPORTFLOW_AUTH_LOGIN_STATE_SECRET`。图形验证码、注册、密码重置和二次登录验证码以及账号索引以带密钥的摘要保存。升级前执行 `user_db_003`，完成全副本更新后验证跨节点签发和消费。更换此独立密钥会影响当前验证码和锁定记录的匹配，应按登录状态的最长窗口安排切换。

发号服务使用 `ops_db_003` 分配 Worker ID。上线前配置独立的 `SUPPORTFLOW_ID_LEASE_DB_PASSWORD`，向现有库重新执行运行角色授权，并确认滚动发布期间的旧镜像静态 Worker ID 位于 0–63。PostgreSQL 保留 64–1023 给租约，并记录每个编号已分配的时间上界。应用失租后会拒绝生成 ID，就绪检查也会失败。回滚到静态编号的旧镜像时，为每个仍在运行的旧副本分配唯一的 0–63 编号。

实时服务升级前执行 `customer_db_019`，配置独立的 `SUPPORTFLOW_REALTIME_FEED_DB_PASSWORD`，并向现有客服库重新执行运行角色授权。就绪探针确认实时节点可以读取会话消息序号。PostgreSQL 在消息事务提交后唤醒节点，通知不含正文或身份信息。监听中断期间，节点会按持久化序号补齐消息，正文经客服服务的签名接口按会话权限读取。所有实时副本完成升级后，运行 `test-production-compose-smoke.py --realtime-feed` 验证跨节点普通消息、内部备注和断线补拉。

访客在线状态使用 `customer_db_020`。客服和实时服务使用相同的 `SUPPORTFLOW_WS_CLUSTER_PRESENCE` 和 `SUPPORTFLOW_WS_VISITOR_OFFLINE_CLOSE_MINUTES`。多副本滚动升级前将离线自动结束阈值设为 `0`，先部署新版客服，再更新全部实时副本并验证跨节点在线快照，最后恢复约定的阈值。实时节点每十秒续约，数据库租约 45 秒到期。节点在无法续约时先停止接收已失去本地许可的访客连接帧。访客自动结束由客服事务锁定会话并复核所有租约后执行。关闭共享状态开关的应用回滚使用单实时副本。

跨副本坐席在线状态和自动分派使用 `customer_db_022` 与 `customer_db_023`。迁移后以 `SUPPORTFLOW_WS_CLUSTER_AGENT_ROUTING=false` 部署新版客服及实时服务，两个服务都升级后再统一启用，重连工作台登记坐席租约。坐席连接每十秒续约，租约 45 秒到期，路由与在线状态接口使用有效租约。自动分派随会话事务提交，实时服务按租户序号读取，监听恢复后补齐遗漏记录。分派通知保留七天。旧版应用回退时先关闭集群路由并缩至单个实时副本，工作台重连后恢复接单，数据库保留追加迁移。

人工认领、退回、转接和关闭使用 `customer_db_024`。先升级用户服务，再以 `SUPPORTFLOW_WS_CLUSTER_SESSION_EVENTS=false` 部署新版客服和实时服务。启用时先更新所有客服副本，再更新实时副本，让通知写入先于实时节点切换。回退时先关闭实时侧读取并缩到单实时副本，再关闭客服侧写入。回退用户服务前先回退依赖成员校验接口的客服镜像。会话状态随业务事务提交，监听恢复时以当前会话状态为准。转接允许同租户的有效成员离线接单。发布后运行 `test-production-compose-smoke.py --session-state`。

Ops 告警通知使用 `customer_db_021` 和 `ops_db_004`。迁移后先部署客服服务，再滚动更新 Ops。混合版本期间暂停从旧版 Ops 手动触发评估。定时评估默认启动后等待 60 秒，两轮间隔 5 分钟，手动评估与定时任务使用同一数据库锁。客服按租户和事件 ID 识别重复投递，Ops 将失败投递留到到期后的下一轮。升级时按当前规则的通知开关迁移旧版待确认事件和预算告警。历史通知没有事件 ID，切换前需要对曾发生回执丢失且仍未确认的事件人工核对。回滚时保留两库的追加式迁移和新通知的事件标识。

## 3. Feature Flag 渐进放量建议

1. 初始阶段保持所有 `SUPPORTFLOW_BOT_RUNTIME_*` 与 `SUPPORTFLOW_AI_*_ENABLED` 为默认 `false`，验证基础多租户认证、WebSocket、RAG 与计费通路。
2. 用 `runtime` Profile 启动指定租户的 Worker。为同一试点租户填写 `SUPPORTFLOW_RUNTIME_WORKER_TENANT`、`SUPPORTFLOW_BOT_DURABLE_REPLY_TENANTS`、`SUPPORTFLOW_BOT_RUNTIME_DISPATCH_TENANT` 与 `SUPPORTFLOW_AI_RUNTIME_UNIFIED_HOST_TENANTS`。开启 AI Runtime API 和统一 Host，以及客服侧 Durable Reply、Source、Result 和 Dispatch。多工具链路同时要求客服侧 `SUPPORTFLOW_BOT_RUNTIME_READ_TOOLS_ENABLED=true`，读取接口仍使用原有的服务签名与 Run 绑定。
3. 观察 `agent_event_outbox` `HELD` 积压及 `/api/internal/metrics/prometheus` 指标稳定后再扩大租户范围。
4. 在启用工单审批的租户上同时运行 `approval` Profile。Worker 探针检查最近一次轮询心跳。业务验收另查已提交结果回执和 Run 终态。

新版 Host 试点新增 Run 的准入上限为 48 个总步骤、11 次模型尝试和 28 个工具步骤。工具步骤涵盖结果读取、报告前的重新授权及写回，模型尝试包括向量调用。Run 保留首次准入的预算和截止时间，灰度切换和旧版准入端收到重复投递时复用原 Run。发布前用 `test-production-compose-smoke.py --agent-loop` 验证真实业务读取、模型决策和访客回复。

规划器的备用供应商可通过 `SUPPORTFLOW_RUNTIME_WORKER_FALLBACK_PROVIDER` 为指定租户的 Worker 单独启用，默认为空。启用前确认该租户允许两家供应商处理对应数据，并分别配置模型、凭据和适用的价格条目。只有暂时性上游失败或主路熔断才触发备用调用。两路共用原 Run 的模型步数、Token 和成本预算。改变供应商或模型前停止该租户的新任务入队并排空在途规划任务，或保留原配置继续处理已绑定 Run。

AI API 的文本备用路由按租户和业务场景配置。将 `SUPPORTFLOW_AI_LLM_FALLBACK_PROVIDERS` 设为 JSON，例如 `{"TENANT_A":{"rag":"deepseek","qa":"deepseek"}}`。只有明确登记的场景才可发送到该备用供应商，可选场景为 `rag`、`qa` 和 `brain`。主路仍由租户模型配置决定。启用备用时，在同一调用时限内最多发送两次，且每次实际发送都记录独立用量。鉴权错误和租户限流不会触发备用。配置缺省为 `null`。

审批试点在同一租户启用 AI 的提案、工单执行和审批查询，以及客服侧的审批、建单和通知配置。生产 Compose 的 `runtime` Profile 负责提交提案，`approval` Profile 只消费已批准的任务。使用 `test-production-compose-smoke.py --agent-loop --hitl` 复验主管权限、普通 Worker 停止后的恢复、单次建单和访客通知。

## 4. 安全回滚规程

- **应用版本回滚**：直接回退 Java / AI 服务镜像版本重拉容器；数据库结构严格遵循 Expand-and-Contract（只增可空列与受控扩展），历史版本应用可直接兼容最新 Schema（见 `scripts/verify/test-migration-rollback-compat.py` 演练验证）。
- **回滚验收**：先暂停新版入队，等待在途 Run 和 Outbox 终结或登记接管，然后按上一版发布清单的镜像摘要替换服务。在已升级的库上验证登录、访客读写、旧回执和迁移历史。可用 `test-production-compose-smoke.py --image-project <候选项目> --rollback-image-project <上一版项目>` 在隔离环境演练。
- **数据库恢复**：在隔离目标库恢复停写快照并执行 `python scripts/db-migrate.py verify`。任意时间点恢复需要已验证的基础备份和 WAL 归档策略。

## 5. 密钥轮换

1. 为签发方生成新的密钥。先以对应的 `*_SECONDARY_SECRET` 部署到该密钥所有已支持双验签的验证方，并确认新旧签名均能通过。每个调用方继续使用独立密钥。
2. 切换签发方主密钥，把旧主密钥放入对应验证方的备用槽。逐项检查健康、登录、访客 WebSocket 与相关服务间调用。
3. 等待旧 JWT 的最大有效期或签名请求窗口结束。确认旧签名已退出流量后移除备用密钥，再检查新请求成功和旧签名被拒绝。发生异常时保留旧密钥的接收窗口，回退签发方到旧密钥。

双验签覆盖 Java JWT、通用 Java 服务拦截器、客服内部协议、计费批次、Python AI 入口以及 Runtime Source 和 Action Permit。生产轮换记录应包含签发方、验证方、密钥托管位置和执行时间。

## 6. PostgreSQL 主从切换

应用写入连接接受 `SUPPORTFLOW_PG_WRITE_HOSTS` 中逗号分隔的候选 `host:port`。JDBC 使用 `targetServerType=primary`，psycopg 使用 `target_session_attrs=read-write`。迁移连接由 `SUPPORTFLOW_MIGRATION_DB_HOST` 和 `SUPPORTFLOW_MIGRATION_DB_PORT` 指向当前批准的写节点。生产部署为两个 PostgreSQL 节点分别安排故障域和独立卷。

提升备用节点前，先隔离旧主库的写路径，确认旧主无法接收写入。记录最近确认的业务事务和复制位置。提升后重新检查 Java 和 Python 的读写、队列与计费状态。重建旧节点为备用库并验证新时间线的复制；若要在无同步备库时恢复写入，先确认当时采用的可用性和数据恢复目标。[PostgreSQL 17 流复制](https://www.postgresql.org/docs/17/warm-standby.html) · [pgJDBC 多主机连接](https://jdbc.postgresql.org/documentation/use/)

## 7. 支付宝沙箱联调

基础生产编排默认关闭支付宝沙箱。沙箱使用测试应用、测试卖家账号和买家测试客户端。应用私钥采用 RSA2 PKCS#8 格式，使用支付宝沙箱公钥验签。网关从沙箱应用控制台获取。 [支付宝沙箱接入指南](https://open.alipay.com/paymentServicer/paymentProvider.htm)

1. 在预生产配置中设置 `SUPPORTFLOW_ALIPAY_SANDBOX_APP_ID`、`SUPPORTFLOW_ALIPAY_SANDBOX_SELLER_ID`、`SUPPORTFLOW_ALIPAY_SANDBOX_GATEWAY` 和 `SUPPORTFLOW_ALIPAY_SANDBOX_NOTIFY_URL`。回调 URL 使用公网 HTTPS，路径为 `/api/billing/public/alipay-sandbox/notify`。只将该公开回调通过代理交给 Gateway，并确认供应商请求可以直接抵达该地址。
2. 将私钥和支付宝公钥分别配置为 `SUPPORTFLOW_ALIPAY_SANDBOX_APP_PRIVATE_KEY_PATH` 和 `SUPPORTFLOW_ALIPAY_SANDBOX_PLATFORM_PUBLIC_KEY_PATH` 指向的文件。部署环境限制宿主机文件权限，并检查容器内 UID `10001` 能读取挂载文件。
3. 在执行常规迁移并完成服务就绪检查后，叠加沙箱编排，在平台支付设置中启用支付宝。企业管理员创建付费订单并通过沙箱买家客户端扫码。保存沙箱订单号、支付宝交易号、订单金额、到账流水及套餐生效回执。

```bash
docker compose --env-file .env.preproduction -f compose.production.yaml -f compose.alipay-sandbox.yaml up -d billing-service
```

回调未到时，平台管理员可向 `POST /api/billing/orders/{orderNo}/alipay-sandbox/reconcile?tenantCode=<租户>` 发起一次主动查询。查证到账后仍按同一结算流程处理。通过平台支付开关停止新沙箱收款期间，保留适配器和原密钥以接收已有订单的回调和核销。回滚到首个支持沙箱的镜像之前，先关闭新收款，核对已有沙箱订单与待生效任务均已收敛，并保留新旧版本共用的迁移记录。 [支付宝异步通知说明](https://aipay.alipay.com/article/2814)

## 8. 本地验证入口

客服服务、AI API、回复 Worker 和审批 Worker 使用 `SUPPORTFLOW_OTEL_TRACES_ENDPOINT` 指定完整的 OTLP/HTTP 接收地址。变量缺省为空。采用随仓库提供的 Collector 时，将该地址设为 `http://otel-collector:4318/v1/traces`，并为 Collector 配置 `SUPPORTFLOW_OTEL_EXPORTER_TRACES_ENDPOINT`，填写追踪后端的完整 OTLP/HTTP 地址。叠加 `compose.telemetry.yaml` 后启用 `telemetry` Profile。Collector 仅在 Compose 网络监听，Java 与 Python 服务分别使用有界批处理队列。启用 Langfuse 时，Python 同一 Span 在两条导出链路上使用相同的 W3C Trace ID、Span ID 与父节点 ID。

```powershell
python scripts/verify/test-production-compose-smoke.py --monitoring --coordination --output .local/verification/production-compose-smoke.json
python scripts/verify/test-production-compose-smoke.py --rotation --output .local/verification/secret-rotation.json
python scripts/verify/test-production-compose-smoke.py --realtime-feed --agent-routing --session-state --output .local/verification/session-state.json
python scripts/verify/test-production-compose-smoke.py --knowledge-release --output .local/verification/knowledge-release.json
python scripts/verify/test-production-compose-smoke.py --cost-governance --security-isolation --output .local/verification/cost-and-isolation.json
python scripts/verify/test-postgres-ha-failover.py --output .local/verification/postgres-ha.json
python scripts/verify/test-postgres-pitr.py --scale 1 --output .local/verification/synthetic-pitr.json
python scripts/verify/test-database-restore.py --with-attachments --with-services --scale 1 --output .local/verification/synthetic-scale-restore.json
```

这些入口创建独立的临时容器或数据库。监控验证用独立 Webhook 接收器记录一次告警触发和恢复。
