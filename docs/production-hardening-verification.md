# SupportFlow 生产级改造验证台账（Verification Ledger）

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
  - 已完成全部 18 个 WP 的源码现状审计并记录至 `docs/production-hardening-progress.md`

### Phase 1 — 安全与多租户边界（WP-01 ~ WP-03）
- *待实施后写入真实命令、输出摘要、通过/失败/跳过数与限制。*

### Phase 2 — 可靠性与 Durable Execution（WP-04 ~ WP-06）
- *待实施后写入。*

### Phase 3 — 统一 Workflow + Agent Loop 架构（WP-07 ~ WP-09）
- *待实施后写入。*

### Phase 4 — RAG 与统一 Model Gateway（WP-10 ~ WP-12）
- *待实施后写入。*

### Phase 5 — 真实 Evaluation 与 Observability（WP-13 ~ WP-15）
- *待实施后写入。*

### Phase 6 — 部署、CI/CD 与 SRE（WP-16 ~ WP-18）
- *待实施后写入。*

### 最终业务验收 — Scenario 01–10
- *待实施后写入。*
