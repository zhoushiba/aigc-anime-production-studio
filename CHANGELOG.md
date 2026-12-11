# 更新日志

本项目遵循语义化版本（`MAJOR.MINOR.PATCH`），版本号由仓库根目录 `VERSION` 文件维护，`/health` 与 `/api/info` 会读取它。

## V1.1.0 · 2026-12-11

本版本是增量升级：只改生成链路后端，不重写、不新增依赖、不改前端。

### 新增

- **生成请求幂等**：`POST /api/v1/generation/tasks` 支持请求头 `Idempotency-Key` 或 body 字段 `idempotency_key`；缺省用 `sha256(kind|prompt|negative_prompt|seed|model|size)` 做内容哈希。命中已有哈希时直接返回原任务（`reused_existing: true` + `task_id`），不新建任务；并发靠 `generation_requests.request_hash` 唯一索引 + `IntegrityError` 回滚后回查兜底。
- **生成前素材复用检查**（默认关闭）：配置 `MATERIAL_HUB_URL` 后先调用 `POST {MATERIAL_HUB_URL}/api/v1/reuse/check`（body `{prompt, kind, min_score: 0.35}`）；命中则跳过 provider，任务直接 `succeeded`，写入 `material_asset_url`、`reuse_score`、`cost_saved`；未命中/超时/不可达全部 fail-open 继续原流程。
- **失败分类**：任务新增 `error_class`（`timeout` / `rate_limit` / `server` / `invalid` / `unknown`）；`timeout`、`rate_limit`、`server` 可重试，`invalid`、`unknown` 直接判失败，重试接口返回 409。
- **新表** `generation_requests`（id、task_id、request_hash 唯一、kind、created_at）。
- **SQLite 兼容迁移**：`init_db` 对老库执行 `ALTER TABLE generation_tasks ADD COLUMN ...` 补齐 `material_asset_url`、`reuse_score`、`cost_saved`、`error_class`。

### 变更

- `POST /api/generation/tasks` 响应 `data` 新增 `reused_existing`、`task_id`；任务对象新增 `material_asset_url`、`reuse_score`、`cost_saved`、`error_class`。
- 新增 `/api/v1/generation/tasks` 别名（设计文档约定的 v1 前缀，旧的 `/api/generation/tasks` 保持兼容，前端无需改动）。
- 二次优化、批量重绘、任务重试属于「明确要新任务」的操作，不参与幂等去重与素材复用检查。
- 版本号改为从 `VERSION` 文件读取，默认 `1.1.0`。

### 环境变量

- `MATERIAL_HUB_URL`：素材复用服务地址，默认空表示关闭。
- `MATERIAL_HUB_TIMEOUT_MS`：复用检查超时（毫秒），默认 `800`。

### 测试

- 42 → 49 个 pytest 用例，新增覆盖：同一幂等键重复提交只产生 1 个任务、body 键与默认哈希去重、复用命中跳过 provider 且写 3 个字段、复用服务不可达 fail-open、timeout / invalid 错误分类与不可重试拦截。
