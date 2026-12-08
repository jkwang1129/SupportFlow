## 变更摘要 (Summary)

- 简述本次 PR 解决的问题、核心改动与影响范围。

## 变更类型 (Type of Change)

- [ ] 功能开发 (`feat`)
- [ ] 缺陷修复 (`fix`)
- [ ] 测试或评测增强 (`test`)
- [ ] 工程化 / CI / 文档整理 (`chore` / `docs`)

## 验证记录 (Verification)

请列出合并前已实际执行的命令及结果：

- Java (`mvn -B -f backend/pom.xml verify`):
- Python (`pytest ai-service/tests/unit -q`):
- Frontend (`npm --prefix frontend run test:browser` / `build`):
- 安全基线 (`python scripts/ci/check_security_hygiene.py`):

## 安全与迁移检查清单 (Checklist)

- [ ] 未提交任何真实密钥、Token、`.env` 或 `.local/` 验证产物
- [ ] 如涉及数据库结构变更，已更新版本化迁移脚本、`manifest.json` 与 `current-schema.json`
- [ ] 多租户 RLS、受限数据库角色与内部 HMAC 鉴权边界未放宽
- [ ] 相关文档与 README 链接已同步更新
