# 下一阶段升级验收

实现范围：`CODEX_NEXT_STAGE_PLAN.md`，Phase 1–4。

- 全局「需要你」、可选桌面通知、静态 Prompt 前缀、思考强度透传和兼容降级、复杂任务 60 步。
- 任务内压缩、行号读取、多文件补丁事务、真实测试结果验收。
- 会话级项目目录、项目规范与地图、Git 变更、独立索引快照与保护性回滚。
- Skills 元数据发现/按需加载/显式命令、固定间隔和五段 Cron、独立密钥 Webhook、静默巡检及异常报告。
- 保留无 Token 上限，以及 `@Agent 停止` / `@所有人 停止`；停止按钮保持移除。

验证：

- `uv run pytest -v`：220 项通过（第三方 TestClient 弃用提示 1 项）。
- `uv run ruff check app tests --config pyproject.toml`：通过。
- `tests/core_upgrade_browser_smoke.py`：通过。
- `tests/upgrade_browser_smoke.py`：通过。
- `tests/next_stage_browser_smoke.py`：通过，含 390×844 移动端。
- 真实数据库隔离副本迁移演练：通过。
- 等待现有任务结束后备份、重启，并只读验证实际数据库和 API：通过；旧记录、API 密钥、搜索设置保留。

模型与 Webhook 场景测试均使用 Mock，不产生外部模型调用。

截图：`next-stage-needs.png`、`next-stage-git.png`、`next-stage-triggers.png`、`next-stage-mobile.png`。
