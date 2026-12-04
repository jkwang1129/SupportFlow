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

## 3. Feature Flag 渐进放量建议

1. 初始阶段保持所有 `SUPPORTFLOW_BOT_RUNTIME_*` 与 `SUPPORTFLOW_AI_*_ENABLED` 为默认 `false`，验证基础多租户认证、WebSocket、RAG 与计费通路。
2. 选择试点租户配置 `SUPPORTFLOW_BOT_RUNTIME_SHADOW_ADMISSION_ENABLED=true` 或租户白名单 `SUPPORTFLOW_BOT_RUNTIME_DISPATCH_TENANT` 与 `SUPPORTFLOW_AI_RUNTIME_UNIFIED_HOST_TENANTS`。
3. 观察 `agent_event_outbox` `HELD` 积压及 `/api/internal/metrics/prometheus` 指标稳定后再扩大租户范围。

## 4. 安全回滚规程

- **应用版本回滚**：直接回退 Java / AI 服务镜像版本重拉容器；数据库结构严格遵循 Expand-and-Contract（只增可空列与受控扩展），历史版本应用可直接兼容最新 Schema（见 `scripts/verify/test-migration-rollback-compat.py` 演练验证）。
- **数据库恢复**：禁止手工修改已执行迁移脚本；需要时间点恢复时，按 `docs/runbook.md` 使用 `pg_dump`/`pg_restore` 在隔离目标库恢复并执行 `python scripts/db-migrate.py verify`。
