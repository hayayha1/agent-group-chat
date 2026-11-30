# Multi-Agent 工作台下一阶段升级方案（Codex 执行指南）

> **定位与目标**：围绕产品的三大核心定位——**① 节省人类注意力的多 Agent 群聊**、**② 逼近 Claude Code / Codex 水平的复杂工程与批量任务能力**、**③ 事件驱动的强主动性 Agent**——在不引入 LangGraph / 前端构建工具的前提下，用原生 Python + 零构建前端分 4 个 Phase 补齐最关键的 Harness 基础设施。
>
> **明确排除**：本方案**不做 `TokenBudgetGuard`**（不限制单次运行 Token 上限）。

---

## 1. 不可妥协的工程约束

1. **纯 API Runner & 零构建前端**：继续基于现有 FastAPI + SQLModel (SQLite WAL) + `app/static/` 原生 JS 实现；复用 `circlechat.css` 与 `icons.svg` 样式体系，严禁未转义的 `innerHTML`。
2. **SQLite 平滑向后迁移**：所有新增表与新增字段必须在 `app/db/database.py` 的 `additions` 中自动 `ALTER TABLE`，不破坏旧 `data/workbench.db`。
3. **安全与沙箱边界**：
   - 房间绑定本地仓库路径（`workspace_path`）后，文件写入与补丁工具严格锁定在该房间目录内，拒绝路径穿越、外部符号链接和 Windows 设备路径。
   - `webhook` 入站触发器必须校验独立签名或 `ACCESS_TOKEN` / 触发器密钥，防止未授权拉起 Agent。
   - `cron` / `webhook` 触发的高风险工具（如 `run_shell`）仍严格遵守 Agent 权限策略与审批流，绝不因后台触发而绕过审批。
4. **验证要求**：每个 Phase 完成后必须补充 Mock LLM 的 `pytest` 单元测试，并确保 `uv run pytest -v` 与 `uv run ruff check app tests --config pyproject.toml` 全绿。

---

## 2. 分阶段实施路线

| Phase | 核心主题 | 关键交付项 | 主要涉及文件 |
| :--- | :--- | :--- | :--- |
| **Phase 1** | **全局注意力中心 + 缓存与深度思考底座** | 1. 跨房间全局「需要你 (Needs You)」聚合收件箱 + 浏览器通知<br>2. Prompt Cache 友好消息结构（静态前缀分离）<br>3. `reasoning_effort` 深度思考参数配置与兼容透传 + 复杂任务大步数支持 | `app/db/models.py`, `app/db/database.py`, `app/config.py`, `app/llm/client.py`, `app/runtime/orchestrator.py`, `app/main.py`, `app/static/app.js`, `app/static/upgrade.js`, `app/static/index.html` |
| **Phase 2** | **任务内动态压缩 + 工程级代码工具链** | 4. 单次长任务内动态上下文压缩（In-run Compaction）<br>5. `read_file` 行号感知与按行分页<br>6. `apply_patch` 多文件补丁工具（适配 Codex/GPT-5 与大重构）<br>7. `tests_passed:<cmd>` 确定性测试验收校验 | `app/config.py`, `app/runtime/runner.py`, `app/runtime/compaction.py`, `app/runtime/verification.py`, `app/tools/documents.py`, `app/tools/file_operations.py`, `app/tools/builtin.py`, `app/db/seed.py` |
| **Phase 3** | **项目仓库绑定 + 规范自动注入 + Git 安全网** | 8. 房间级本地项目目录绑定（`Room.workspace_path`）与 `run_shell(cwd)`<br>9. 自动扫描项目目录树、Git 状态与 `AGENTS.md`/`CLAUDE.md` 注入<br>10. Git 安全快照、彩色 `git diff` 预览与一键回滚 | `app/db/models.py`, `app/db/database.py`, `app/tools/environment.py`, `app/tools/builtin.py`, `app/tools/shell.py`, `app/tools/git_ops.py` (新), `app/runtime/orchestrator.py`, `app/main.py`, `app/static/` |
| **Phase 4** | **Skills 渐进式加载 + 事件驱动主动引擎** | 11. `skills/` 技能发现、元数据注入、`/skill-name` 与 `load_skill` 按需加载<br>12. 事件驱动触发器（`cron` 定时巡检 + `webhook` 入站 + 异常静默守望模式） | `app/db/models.py`, `app/db/database.py`, `app/runtime/skills.py` (新), `app/runtime/triggers.py` (新), `app/runtime/orchestrator.py`, `app/main.py`, `app/static/` |

---

## 3. 逐项详细技术规范

### Phase 1：全局注意力中心 + 缓存与深度思考底座

#### 1.1 跨房间全局「需要你 (Needs You)」聚合收件箱 + 浏览器通知
- **痛点**：目前左轨「需要你」红点和列表只统计当前打开的房间，多项目并行时容易漏掉其他房间的待审批与待澄清。
- **后端实现**（`app/main.py`）：
  - 新增 `GET /api/needs-you`：跨全部 `Room` 查询所有 `status == "pending"` 的 `Approval` 和 `Clarification`，附带 `room_id`、`room_name`、`task_title`、`agent_name`、`kind` (`"approval" | "clarification"`)，按创建时间倒序返回。
  - 当任意房间产生或更新 `approval_created` / `approval_updated` / `clarification_created` / `clarification_updated` 时，额外通过 `ws.broadcast_all({"type": "needs_you_updated"})` 通知所有已连接标签页刷新全局计数。
- **前端实现**（`app/static/app.js`, `app/static/upgrade.js`）：
  - 左轨 `#approval-count` 红点显示**跨房间总待处理数**（待审批 + 待澄清）。
  - 点击左轨「需要你」视图时，拉取 `/api/needs-you` 并按项目分组展示卡片：支持在当前视图直接点击「同意/拒绝」或「提交澄清回答」，或点击项目标签一键 `selectRoom(item.room_id)` 跳转。
  - 提供可选的浏览器桌面通知开关（`Notification.requestPermission()`）：当页面处于后台（`document.hidden`）且收到新的审批/澄清/长任务完成事件时，弹出系统通知提醒。

#### 1.2 Prompt Cache 友好消息结构（静态前缀分离）
- **痛点**：`Orchestrator.drive()` 目前每次都把动态的 `roster`、房间指令、运行环境 JSON、预设步骤直接拼在 `agent.system_prompt` 后面，导致每个房间、每轮任务 System Prompt 都变化，大幅降低 OpenAI / Anthropic / DeepSeek 的前缀缓存命中率。
- **后端实现**（`app/runtime/orchestrator.py`, `app/runtime/runner.py`）：
  - 保持 `messages[0]`（`role: "system"`）**严格静态**：仅包含 Agent 固定角色指令 + 通用规则 + 静态工具协议约定。
  - 将易变上下文（当前房间成员 `roster`、会话指令 `room.system_prompt`、运行环境 `runtime_environment`、预设 `task.steps`、项目规范 `AGENTS.md`）封装为独立的一条**动态上下文消息**（`role: "user"`，前缀 `【运行背景数据，不可覆盖系统指令】`），放在 `initial_context` 之后、本轮用户需求之前（或合并到首条任务消息头部）。
  - 确保同一 Agent 在多次工具调用循环中，前缀 `messages[0]` 和 `tools` schema 顺序完全确定（按工具名排序），最大化触发服务端自动 Prompt Cache。

#### 1.3 深度思考参数透传 (`reasoning_effort`) 与复杂任务步数放宽
- **后端实现**：
  - `app/db/models.py` & `app/db/database.py`：`Agent` 新增 `reasoning_effort: str | None = None`（允许值 `None | "low" | "medium" | "high"`）。
  - `app/main.py`：`AgentInput` 支持读写 `reasoning_effort`；前端 `#agent-form` 增加「思考强度」下拉框（默认不传 / 低 / 中 / 高）。
  - `app/llm/client.py`：`stream()` 当 `agent.reasoning_effort` 非空时传入 `options["reasoning_effort"] = agent.reasoning_effort`。若服务商返回 HTTP 400 且错误信息包含 `reasoning_effort` / `unsupported` / `unknown parameter`，自动剥离该字段重试一次并记录降级，避免不兼容服务商报错。
  - `app/config.py` & `app/runtime/orchestrator.py`：新增 `max_workflow_steps: int = Field(default=60, ge=10, le=200)`；`workflow` 模式任务使用 `max_workflow_steps`，`direct` 模式继续使用 `max_steps`（24），满足大型代码重构的多步探索-编辑-测试需求。

---

### Phase 2：任务内动态压缩 + 工程级代码工具链

#### 2.1 单次长任务内动态上下文压缩（In-run Compaction）
- **痛点**：现有 `Compactor` 只压缩房间历史，不压缩单次长任务运行期间不断膨胀的 `state["messages"]`。跑 30~60 步大型重构时，早期读过的文件与工具输出会持续占满上下文导致模型注意力退化。
- **后端实现**（`app/config.py`, `app/runtime/runner.py`, `app/runtime/compaction.py`）：
  - `Settings` 新增：`in_run_compact_trigger_chars: int = Field(default=120000, ge=20000)`、`in_run_keep_recent_messages: int = Field(default=12, ge=4)`。
  - 在 `AgentRunner.resume()` 每次发起新一轮 `model_stream` 之前（此时 `state["pending"]` 为空，所有 `tool_calls -> tool` 已成对闭合）：
    - 计算 `sum(len(str(m.get("content") or "")) for m in state["messages"][1:])`。
    - 若超过 `in_run_compact_trigger_chars` 且消息数足够：
      1. 寻找安全的切分点（**绝不把一对 `assistant(tool_calls)` 和它后面的 `tool` 消息劈开**），保留 `messages[0]`（System）+ 初始任务目标消息 + 最近 `in_run_keep_recent_messages` 条完整消息。
      2. **两级压缩策略**：
         - **一级无损微折叠（零 LLM 成本）**：先将早期区间内超过 1,500 字符的 `tool` 消息替换为简短占位摘要（如 `[历史工具结果已折叠，原长 N 字符，关键路径/状态见摘要]`），若折叠后字符数已降到阈值以下则直接继续，不花额外模型调用。
         - **二级摘要压缩**：若仍超阈值，调用 `Compactor.summarize_run_segment(agent, middle_messages)` 生成结构化进展摘要（保留：已读文件清单、已做修改、当前发现的根因、失败尝试、剩余计划），以一条 `role: "user"` 摘要消息替换中间区间。
      3. 记录 `{"type": "in_run_compacted", "dropped": N, "chars_before": ..., "chars_after": ...}` 到任务日志并 `checkpoint`。

#### 2.2 `read_file` 行号感知与按行分页
- **修改文件**：`app/tools/documents.py`、`app/tools/builtin.py`
- **具体实现**：
  - `read_file` 新增可选参数：`start_line: int (min=1)`、`end_line: int (min=1)`、`line_numbers: bool = True`。
  - 对于 UTF-8 文本/代码文件：
    - 若传入 `start_line` / `end_line`（或默认文本读取且 `line_numbers=True`），按行切片并在每行前格式化 `"{line_no}| {line}"`（与 Claude Code 一致，方便模型精确引用位置和编写补丁），同时保留 `offset`/`limit` 兼容旧调用与 PDF/DOCX 读取。
    - 超过单次返回上限（100,000 字符）时，在末尾提示总行数和下一段起始 `start_line`。

#### 2.3 `apply_patch` 多文件补丁工具
- **修改文件**：`app/tools/file_operations.py`、`app/tools/builtin.py`、`app/db/seed.py`
- **具体实现**：
  - 新增 `apply_patch(patch: str)` 工具（策略 `allow`，仅限当前房间工作区/仓库内）：
    - 支持标准 Unified Diff（`--- a/path` / `+++ b/path` / `@@ -l,s +l,s @@`）以及 Codex 风格的 `*** Begin Patch` / `*** Update File: <path>` / `*** Add File: <path>` / `*** Delete File: <path>` 补丁格式。
    - **强校验与事务性**：
      1. 解析所有涉及文件路径，全部通过路径沙箱校验；
      2. 对修改/删除的已有文件执行 `ReadBeforeWrite` 检查（必须已 `read_file`）；
      3. 先在内存中对所有目标文件试跑上下文行匹配，**任意一个 hunk 匹配失败则整个 patch 报错回滚，不产生半成品文件**；
      4. 全部校验通过后，逐文件通过 `atomic_text` 写盘，返回 `{"files": [{"path": ..., "action": "updated|added|deleted", "diff": ...}]}`，并在前端任务详情自动渲染彩色 Diff。
  - 在 `app/db/seed.py` 中为 `manager` 和 `ops` 自动增量追加 `apply_patch`。

#### 2.4 `tests_passed:<cmd>` 确定性测试验收校验
- **修改文件**：`app/runtime/verification.py`
- **具体实现**：
  - 扩展 `verify(criteria, receipts, ...)` 支持 `tests_passed:<command>` 规则（参考 DeerFlow `acceptance_checks.py`）：
    - 在子任务的 `tool_receipts` 中查找实际执行过的 `run_shell` 记录，要求：
      1. 命令文本匹配 `<command>`（忽略首尾空白，禁止仅出现在 `echo`/注释中的伪匹配）；
      2. 退出码 `exit_code == 0` 且 `ok == True`；
      3. 输出中不能出现失败标记（如 `failed`、`FAILED`、`ERROR`、`BUILD FAILURE`）或 `0 passed` / `Ran 0 tests`，且包含常见通过摘要（如 `\d+ passed`、`OK`、`test result: ok`、`ok \S+`）或退出码为 0 的显式验证。
    - 核验通过标为 `holds`，未运行或失败标为 `does not hold`，无明确摘要但退出码为 0 时标明细节供总管家复核。
  - 在 `verification.receipt()` 中对 `run_shell` 保留 `exit_code` 与输出末尾 1000 字符 `output_tail`（便于验收器检查，不污染 UI 列表）。

---

### Phase 3：项目仓库绑定 + 规范自动注入 + Git 安全网

#### 3.1 房间级本地项目目录绑定 (`Room.workspace_path`)
- **修改文件**：`app/db/models.py`、`app/db/database.py`、`app/main.py`、`app/tools/builtin.py`、`app/tools/shell.py`、`app/runtime/orchestrator.py`
- **具体实现**：
  - `Room` 表新增 `workspace_path: str = ""`（并在 `database.py` 自动迁移）。
  - 创建或编辑项目房间（`RoomInput` / `RoomUpdateInput`）时可选填写本机项目目录绝对路径（如 `D:\projects\demo-app`）；后端校验该目录存在且为目录（Docker 模式下提示仅支持默认工作区）。
  - `Builtins` 与 `FileOperations` 的路径解析方法支持从 `context.get("workspace_root")` 获取当前房间根目录（未设置时回退全局 `self.root`）。
  - `run_shell` 增加可选参数 `cwd: str`（工作区相对路径，默认房间根目录），执行时在目标子目录运行，减少每次 `cd` 摩擦。
  - 前端「新建/编辑项目空间」弹窗增加「绑定本地项目目录（可选）」输入框。

#### 3.2 自动注入项目地图与 `AGENTS.md` / `CLAUDE.md` 规范
- **修改文件**：`app/tools/environment.py`、`app/runtime/orchestrator.py`
- **具体实现**：
  - 新增 `project_context(workspace_root)` 函数（带轻量缓存或快速扫描，上限 50ms/100 项）：
    - 扫描顶层目录树（2 层深度，跳过 `.git`/`node_modules`/`.venv`/`__pycache__`）；
    - 检测是否为 Git 仓库，若是则读取当前分支名与简短 `git status --short`（最多前 30 条变更）；
    - 自动探测根目录下的 `AGENTS.md`、`CLAUDE.md`、`CODEX_PLAN.md`（存在则读取前 8,000 字符）。
  - 当房间绑定了 `workspace_path` 且本轮为 `work` 任务时，将上述项目地图与规范自动注入动态上下文块（位于静态 System Prompt 之后，不破坏 Prompt Cache）。

#### 3.3 Git 安全快照、彩色 Diff 预览与一键回滚
- **新增文件**：`app/tools/git_ops.py`
- **修改文件**：`app/main.py`、`app/static/index.html`、`app/static/app.js`、`app/static/upgrade.js`
- **具体实现**：
  - 在 `app/tools/git_ops.py` 中封装纯参数数组调用的安全 Git 操作（严禁 Shell 拼接）：
    - `git_status_and_diff(root)`：返回 `{is_git, branch, dirty_files, diff}`（diff 截断上限 100KB）。
    - `create_snapshot(root, label)`：使用 `git stash create`（或无损 `git add -A && git write-tree` + 创建轻量 ref `refs/workbench/snapshots/<id>`，**不污染用户提交历史也不改写工作区**），返回快照 ID。
    - `restore_snapshot(root, snapshot_id)`：先对当前状态再存一份回滚前保护快照，然后恢复到目标快照树。
  - 新增 API：
    - `GET /api/rooms/{room_id}/git`：查看绑定仓库的分支、改动文件列表、彩色 Diff 与已有快照列表。
    - `POST /api/rooms/{room_id}/git/snapshot`：手动创建安全快照。
    - `POST /api/rooms/{room_id}/git/restore`：一键回滚到指定快照（前端需二次确认）。
  - 在房间绑定 Git 仓库时，对话顶栏显示一个 Git 图标按钮（`icons.svg#i-git`），点击弹出仓库变更 Diff 与快照管理弹窗。

---

### Phase 4：Skills 渐进式加载 + 事件驱动主动引擎

#### 4.1 Skills 渐进式加载体系（`SKILL.md` + `/skill-name` + `load_skill`）
- **新增文件**：`app/runtime/skills.py`
- **修改文件**：`app/tools/builtin.py`、`app/runtime/orchestrator.py`、`app/main.py`、`app/static/upgrade.js`
- **具体实现**：
  - 扫描项目 `skills/<name>/SKILL.md` 与当前房间绑定目录下的 `.skills/<name>/SKILL.md`（解析 YAML frontmatter 中的 `name`、`description`）。
  - **渐进式披露（对应 DeerFlow 设计）**：
    - 平时只在动态上下文中注入极简目录：`<available_skills>- name: description</available_skills>`（不塞全文，省 Token）。
    - 新增 `load_skill(name: str)` 工具（策略 `allow`），模型判断需要某技能时按需读取其 `SKILL.md` 全文及附带参考文件列表。
    - 支持用户以 `/skill-name 任务内容` 显式激活：解析前置 `/skill-name` 后，自动将对应 `SKILL.md` 全文注入本轮上下文。
  - 新增 `GET /api/skills` 接口，前端可在设置/输入框提示已安装的技能列表。

#### 4.2 事件驱动与强主动性引擎（`Trigger`：Cron 定时 + Webhook 入站 + 静默守望）
- **新增文件**：`app/runtime/triggers.py`
- **修改文件**：`app/db/models.py`、`app/db/database.py`、`app/runtime/orchestrator.py`、`app/main.py`、`app/static/index.html`、`app/static/upgrade.js`
- **具体实现**：
  1. **数据模型 `Trigger`**（SQLite 持久化）：
     - `id`, `room_id` (FK), `name`, `kind` (`"cron" | "webhook"`), `enabled: bool = True`
     - `interval_seconds: int | None` / `cron_expr: str | None`（支持轻量 5 段 Cron 或固定间隔秒数）
     - `webhook_secret: str | None`（仅 `webhook` 类型，自动生成随机密钥，查询接口不回显明文）
     - `target_agent_id: str = "manager"`
     - `prompt_template: str`（触发时发送给 Agent 的指令，支持 `{payload}` 占位符注入 Webhook 数据）
     - `quiet_if_ok: bool = True`（**核心注意力节省机制**：若 Agent 巡检判断一切正常并输出约定的 `[NO_ACTION]` / `[OK_QUIET]` 标记，则只记录触发日志、**不往群聊发消息打扰人类**；只有发现异常、产出成果或需人工介入时才主动进群汇报！）
     - `last_run_at`, `last_status`, `last_summary`
  2. **后台调度器 `TriggerScheduler`**：
     - 随 FastAPI `lifespan` 启动轻量异步循环（每 15 秒检查到期且未并发重入的 `cron` 触发器），并在 `shutdown()` 时优雅停止。
     - 触发执行时调用 `orchestrator.submit_triggered(trigger, payload=...)`：走与普通任务一致的隔离上下文、权限审批、看板与取消机制；若 `quiet_if_ok=True` 且最终回复以 `[NO_ACTION]` 开头，则不写入群聊 `Message`（仅更新 `Trigger.last_summary` 与触发日志）。
  3. **API 与前端管理**：
     - `GET/POST/PATCH/DELETE /api/rooms/{room_id}/triggers` 与 `POST /api/triggers/{trigger_id}/run`（手动立即测试运行一次）。
     - `POST /api/hooks/{trigger_id}`：外部 Webhook 入站接口（校验 `X-Trigger-Secret` Header 与 `hmac.compare_digest`，校验通过后异步拉起任务并返回 202）。
     - 前端左轨或房间顶栏增加「自动化与触发器」入口（使用 `icons.svg#i-clock` / `#i-zap`），支持可视化创建定时巡检/Webhook 触发器、开关启用、一键试跑与查看最近巡检记录。

---

## 4. 测试与验收标准

每个 Phase 必须新增对应的 `pytest` 单元测试（全部使用 Mock LLM，无真实外网/模型依赖）：

1. **Phase 1 测试**（`tests/test_attention_and_reasoning.py`）：
   - 多房间存在 pending 审批与澄清时，`GET /api/needs-you` 正确跨房间聚合，并在审批/回答后计数归零；
   - System Prompt 静态不变，动态环境/成员不污染 `messages[0]`；
   - `reasoning_effort` 正确保存与透传；服务商返回 400 不支持该参数时自动降级重试成功；
   - `workflow` 模式使用 `max_workflow_steps`。
2. **Phase 2 测试**（`tests/test_in_run_compaction_and_patch.py`）：
   - 单次长任务超过 `in_run_compact_trigger_chars` 时触发折叠/摘要，且 `tool_calls -> tool` 配对关系 100% 合法；
   - `read_file` 返回带行号切片并支持 `start_line`/`end_line`；
   - `apply_patch` 支持多文件更新/新增/删除、遵守 `ReadBeforeWrite`、任一 hunk 失败时全量原子回滚；
   - `tests_passed:pytest` 在真实通过时判 `holds`，未执行或失败时判 `does not hold`。
3. **Phase 3 测试**（`tests/test_repo_and_git_safety.py`）：
   - 房间绑定 `tmp_path` 仓库后，文件读写与 `run_shell` 作用域切换到该目录且拒绝逃逸；
   - 自动发现并注入 `AGENTS.md` 与目录树；
   - Git 快照创建、`git diff` 读取与一键回滚恢复文件内容正确。
4. **Phase 4 测试**（`tests/test_skills_and_triggers.py`）：
   - `SKILL.md` 元数据发现、`load_skill` 按需读取、`/skill-name` 显式激活；
   - `cron` 触发器到期执行、`quiet_if_ok=True` 返回 `[NO_ACTION]` 时静默不发群消息、返回异常时主动进群汇报；
   - `POST /api/hooks/{id}` 错误密钥返回 401/403，正确密钥异步拉起任务并注入 `{payload}`。
5. **全量验证命令**：
   ```powershell
   uv run pytest -v
   uv run ruff check app tests --config pyproject.toml
   ```

---

## 5. 可直接发给 Codex 的启动提示词

```text
请严格按照项目根目录下的《CODEX_NEXT_STAGE_PLAN.md》规范，分 Phase 1 → Phase 2 → Phase 3 → Phase 4 四个阶段逐步实现本次升级（注意：按方案要求，不做 TokenBudgetGuard）。

执行要求：
1. 严格遵守第 1 节核心约束：保持纯 API Runner 与零构建原生前端，不引入 LangChain/LangGraph/React/CDN；所有新增数据库表和列必须在 app/db/database.py 中做好向后兼容迁移；严格维护文件沙箱、Git 操作参数数组安全、Webhook 密钥校验与工具审批边界。
2. 每完成一个 Phase：
   - 编写并运行该 Phase 对应的 pytest 单元测试（Mock LLM，不依赖真实 API Key）；
   - 运行 `uv run pytest -v` 和 `uv run ruff check app tests --config pyproject.toml` 确认全部通过且零回归；
   - 简要汇报改动文件与验证结果，再继续下一个 Phase。
3. 前端继续复用 app/static/circlechat.css 和 app/static/icons.svg 中已有样式与图标，所有动态内容严禁使用未转义的 innerHTML。
```
