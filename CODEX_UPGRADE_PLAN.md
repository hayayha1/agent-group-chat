# Multi-Agent 工作台升级改造方案（Codex 执行指南）

> **适用仓库**：`D:\projects\my-multi-agent`（基于现有已完成 Phase 1/2 的代码增量升级，保留现有 SQLite WAL、断点审批恢复、隔离上下文与 CircleChat 风格三栏 UI 架构）。

---

## 本次升级目标总览

1. **任务清单智能化与便签化**：简单问候/闲聊不上右侧看板；复杂多步骤任务才上看板，采用**便签式 Checklist 卡片**，先规划步骤、做完一步实时勾选一步。
2. **支持 `@所有人` / `@all`**：支持在对话框中一键 `@所有人` 并发调度所有专职 Agent（各自隔离上下文，不互相串味）。
3. **补齐日常可用性短板**：
   - 生图接口独立配置 + 多搜索源（Tavily / Serper / SearXNG / Bing RSS）适配；
   - 长对话自动摘要压缩（Compaction）；
   - 解除同房间 `RoomBusy` 硬阻塞（支持多请求并发/排队）；
   - `run_shell` 可选 Docker 容器级沙箱隔离。

---

## 一、任务清单改造：重要程度过滤 + 便签式步骤规划与勾选

### 1.1 数据模型改动（`app/db/models.py`）
在 `Task` 表新增以下字段（注意同步处理 SQLite 旧库迁移或 `ALTER TABLE` 兼容，避免已有 `data/workbench.db` 报错）：
- `show_on_board: bool = Field(default=True)`：是否展示在右侧任务看板。
- `steps: list[dict] = Field(default_factory=list, sa_column=Column(JSON))`：任务步骤清单，每项结构为：
  ```json
  {
    "id": "s1",
    "title": "步骤简述",
    "status": "pending" // "pending" | "in_progress" | "done" | "failed"
  }
  ```

### 1.2 简单对话不上看板（`app/runtime/orchestrator.py` & `app/tools/orchestrator_tools.py`）
- **规则**：
  - 用户发消息给 `manager`（未 `@` 或 `@manager`）时，`Orchestrator.submit` 创建的父 `Task` 默认 **`show_on_board=False`**。
  - 若 `manager` 判断只是简单问候/单轮问答（如“你好”“解释一下 XX”），直接输出文本结束，**右侧看板不显示该任务**。
  - 只有当满足以下任一条件时才上看板：
    1. `manager` 调用 `dispatch_subtasks` 派发子任务 $\rightarrow$ 生成的子任务 `show_on_board=True`；
    2. `manager` 自己执行复杂多步工作并调用 `plan_steps` 创建步骤清单 $\rightarrow$ 将该任务 `show_on_board=True` 并广播 `task_updated`；
    3. 用户直接 `@artist` / `@researcher` / `@ops` / `@所有人` 派活 $\rightarrow$ 生成的独立任务 `show_on_board=True`。
- `Orchestrator.public_task` 需返回 `show_on_board` 与 `steps`。

### 1.3 先规划步骤、做完一步勾选一步
- **派单时自带步骤**：修改 `dispatch_subtasks`（`app/tools/orchestrator_tools.py`）的 schema，允许每个子任务可选传入 `steps: list[str]`（若未传或为空，要求子 Agent 执行第一步工具前先调用 `plan_steps`）。
- **新增 2 个内置任务步骤工具**（`app/tools/builtin.py` 或 `orchestrator_tools.py`，策略均为 `allow`，所有 Agent 可用）：
  1. `plan_steps(steps: list[str])`：为当前 `task_id` 初始化步骤清单（全部为 `pending`，第一步自动标为 `in_progress`），并将 `show_on_board=True` 推送给前端。
  2. `update_step(step_id: str, status: Literal["in_progress", "done", "failed"])`：更新指定步骤状态并自动将下一个 `pending` 步骤推进为 `in_progress`；持久化后通过 WebSocket 广播 `task_updated`。
- **更新种子 Prompt**（`app/db/seed.py`）：
  - 在 `MANAGER_PROMPT` 中明确：简单问题直接回答（不要上看板）；复杂多步骤或跨领域任务使用 `dispatch_subtasks` 并为每个子任务预设清晰的 `steps`；
  - 在 `artist` / `researcher` / `ops` 的 Prompt 中明确：动手前确认已通过 `plan_steps` 列出步骤，每完成一步立即调用 `update_step` 勾选。

### 1.4 便签式 Checklist UI（`app/static/app.js`、`app/static/style.css`）
- `renderBoard()` 仅渲染 `task.show_on_board !== false` 的任务。
- 将右侧 `.task-card` 改造为**便签风格卡片**：
  - 顶部彩色便签条 + 负责人头像/名称 + 进度角标（如 `2/3`）。
  - 卡片正文直接展示 `task.steps` 清单：
    - `pending`：`☐` 灰显
    - `in_progress`：`⏳` 高亮呼吸动画
    - `done`：`☑` 绿色勾选 + 文字删除线/淡化
    - `failed`：`✕` 红色标记
  - 点击便签卡片依然打开详情抽屉，查看完整的 `progress_logs` 和交付产物。

---

## 二、对话支持 `@所有人` / `@all`

### 2.1 后端解析与并发派发（`app/runtime/orchestrator.py`）
- 修改 `Orchestrator.submit()` 的 `@` 解析逻辑：
  - 支持 `@all`、`@所有人`（不区分大小写，且支持后面带空格或直接跟任务内容，例如 `@所有人 各自汇报一下你们能做什么`）。
  - 可同时顺带支持点名多个 Agent（如 `@artist @researcher ...`）。
- **调度方式（保持严格上下文隔离）**：
  - 当匹配到 `@所有人` 时，创建一个协调父任务（`owner_agent="manager"`, `show_on_board=False`），并**为除 `manager` 外的所有专职 Agent（`artist`、`researcher`、`ops`）各自创建 1 个隔离的子任务（`show_on_board=True`）**，通过 `asyncio.gather` 并发执行。
  - 每个子任务仅收到自己的系统指令和用户的本次要求，互不看见彼此回复，防止抢话和上下文串味。
  - 所有人完成后，由 `manager` 自动汇总（或直接分别展示各人结果后由 `manager` 简短收口）。

### 2.2 前端快捷入口（`app/static/app.js`）
- 在左侧团队栏顶部或快捷 `@` 栏增加 `@所有人` 按钮，点击后在输入框插入 `@所有人 `。

---

## 三、补齐日常可用性短板（对应原评估 4 项）

### 3.1 生图接口独立配置 + 多搜索源适配
1. **画师独立生图配置**：
   - 在 `Agent` 模型新增可选字段 `image_base_url: str | None = None`、`image_api_key: str | None = None`（前端「模型与团队设置」弹窗同步增加对应输入框，留空则回退使用画师自身的 `base_url`/`api_key` 或全局配置）。
   - `Builtins.generate_image`（`app/tools/builtin.py`）优先使用 `image_base_url` / `image_api_key` 发起请求；增加 `IMAGE_PROVIDER` 配置（`openai` 默认走 `images.generate` | `http_json` 通用自定义生图接口模板），解耦“生图接口必须同时支持对话”的限制。
2. **可插拔联网搜索（`web_search`）**：
   - 在 `app/config.py` 与 `.env.example` 新增：
     - `search_provider: str = "bing_rss"`（支持 `bing_rss` | `tavily` | `serper` | `searxng`）
     - `search_api_key: str = ""`
     - `searxng_url: str = ""`
   - 在 `Builtins.web_search` 中按 `search_provider` 分发，优先推荐在 `.env` 配好 `tavily` 或 `serper` 以保证国内与高频检索稳定性。

### 3.2 长对话自动摘要压缩（Compaction）
- **数据模型**（`app/db/models.py`）：在 `Room` 表新增：
  - `compacted_summary: str = ""`
  - `compacted_until_msg_id: int = 0`
- **压缩逻辑**（`app/runtime/orchestrator.py`）：
  - 在 `config.py` 新增 `compact_trigger_messages: int = 24`（或按字符数阈值 `compact_trigger_chars: int = 24000`）和 `keep_recent_messages: int = 10`。
  - 每次 `manager` 构建 `initial_context` 时：
    1. 若 `compacted_until_msg_id` 之后的新增主对话消息超过 `compact_trigger_messages`，自动调用轻量模型将较早那段消息（保留最近 `keep_recent_messages` 条原文）与旧 `compacted_summary` 合并压缩成新摘要，写回 `Room`。
    2. 喂给 `manager` 的上下文始终为：`[system: 历史对话摘要] + [最近 keep_recent_messages 条原文]`，既不爆 Token 也不丢早期需求约定。
  - 同时支持用户在输入框发送 `/compact` 手动触发当前项目压缩。

### 3.3 解除同房间 `RoomBusy` 单请求限制
- **改造目标**：允许用户在同一个项目房间里连续发送多个独立需求或追问，不再直接报错阻塞。
- **实现方式**（`app/runtime/orchestrator.py`）：
  - 移除 `submit()` 开头“只要有任何 `parent_id is None` 未完成就抛 `RoomBusy`”的硬拦截。
  - 改为**同房间并发支持**（通过 `task_id` 精确绑定每个主请求的流式增量、子任务列表、审批卡与最终汇总），仅在极端保护（如单房间活跃主请求超过上限 `max_concurrent_room_runs: int = 5`）时才提示排队或限流。
  - 前端 `app.js` 的流式气泡（`agent_stream_delta`）按 `task_id` 独立渲染多个并发回复气泡，避免文字串到同一个气泡里。

### 3.4 `run_shell` 可选 Docker 容器沙箱隔离
- **配置项**（`app/config.py` & `.env.example`）：
  - `shell_sandbox_mode: str = "host"`（可选 `host` | `docker`）
  - `shell_docker_image: str = "python:3.12-slim"`
- **执行逻辑**（`app/tools/builtin.py`）：
  - 当 `shell_sandbox_mode == "docker"` 时，通过 `docker run --rm --cap-drop ALL --security-opt no-new-privileges --memory 1g --cpus 1 --pids-limit 128 -v <workspace_abs>:/workspace -w /workspace <image> sh -c <command>` 执行命令。
  - 依然保留 `Ask` 人工审批策略、命令超时强杀与输出截断；若宿主机未启动 Docker 则返回明确错误提示。

---

## 四、分阶段实施与验证要求

1. **阶段 A（数据模型与任务清单/便签后端）**：
   - 更新 `models.py`（含已有 SQLite 表的平滑补列迁移）、`orchestrator.py`、`orchestrator_tools.py`、`builtin.py`、`seed.py`。
   - 补充/更新 pytest 用例：验证“你好”不上看板、复杂任务预设 `steps` 并逐条 `update_step` 打勾、`@所有人` 并发隔离调度。
2. **阶段 B（压缩、并发、搜索/生图、Docker 沙箱）**：
   - 实现 `Room` 自动/手动摘要压缩、解除 `RoomBusy`（支持按 `task_id` 并发流式）、独立生图配置与多搜索源、`shell_sandbox_mode="docker"`。
   - 补充 Mock 单元测试覆盖上述逻辑。
3. **阶段 C（前端三栏 UI 升级）**：
   - 更新 `app.js` / `style.css` / `index.html`：便签式 Checklist 卡片、按 `task_id` 区分并发流式气泡、`@所有人` 快捷按钮、设置弹窗增加画师独立生图地址/密钥。
4. **最终验证**：
   - 运行 `uv run pytest -v` 与 `uv run ruff check app tests --config pyproject.toml`，确保全部通过且无 lint 错误。

---

## 五、可直接发给 Codex 的执行提示词

```text
请阅读并严格按照项目根目录下的《CODEX_UPGRADE_PLAN.md》对当前项目进行增量升级改造：

1. 先仔细阅读现有代码（app/db/models.py, app/runtime/orchestrator.py, app/tools/builtin.py, app/tools/orchestrator_tools.py, app/static/app.js），确保不破坏已有 21 个测试的断点审批、重启恢复与隔离特性。
2. 注意为已有 SQLite 表（tasks, agents, rooms）增加缺失列时，在 Database.init() 中做好向后兼容的 ALTER TABLE 迁移，避免本地已有 data/workbench.db 启动报错。
3. 按文档分阶段完成所有改造：
   - 简单问候不上看板 + 便签式 steps 规划与 update_step 逐条勾选；
   - 支持 @所有人 / @all 并发隔离调度；
   - 画师独立生图配置、多搜索源（bing_rss/tavily/serper/searxng）、长对话自动摘要压缩（/compact）、同房间多主请求并发（按 task_id 独立流式渲染）、run_shell 可选 Docker 沙箱。
4. 为所有新增功能补齐 Mock 单元测试，运行 `uv run pytest -v` 和 `uv run ruff check app tests --config pyproject.toml` 全部通过后向我汇报。
```
