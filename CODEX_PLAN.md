# Multi-Agent 工作台项目实现方案（Codex 执行指南）

> **目标**：结合 **CircleChat** 的三栏群聊交互外壳（角色栏 + 主对话/审批流 + 实时任务看板）与 **DeerFlow** 的核心调度逻辑（单入口总控 + 上下文隔离的并发 Sub-agent + 纯 API Key 驱动），构建一个轻量、可控、可本地/服务器自托管的多 Agent 协作工作台。

---

## 1. 核心设计原则（不可妥协的约束）

1. **纯 API Key 驱动，不依赖外部 CLI / Docker 容器引擎**
   - 自建统一的 ReAct / Tool-Calling Runner，直接对接 OpenAI 兼容接口（支持按 Agent 独立配置 `base_url`、`api_key`、`model`，兼顾文本、生图、代码、本地 Ollama/vLLM 等）。
2. **总控入口 + 按任务严格隔离上下文（防止串味与 Token 爆炸）**
   - 用户默认只跟 **总管家（Lead Agent）** 在主对话框交互（也支持 `@指定Agent` 直连）。
   - 总管家拆解出多个子任务后，并发派发给专职 **Sub-agent**。
   - **硬性隔离规则**：Sub-agent **严禁**读取主群聊的无关历史消息，只接收 `自己的 System Prompt + 总管家下发的当前子任务描述 + 显式传入的上下游依赖结果`。
3. **过程进看板，关键节点进群聊（防刷屏）**
   - Sub-agent 的思考、工具调用（`tool_call` / `tool_result`）、执行日志 **不写入主群聊消息流**，而是通过 WebSocket 实时更新到**右侧任务看板卡片**（点击卡片可查看详情）。
   - 只有以下 3 类事件才出现在**中间主群聊**：
     1. 总管家拆解派单时的简短说明；
     2. 子任务触发 `Ask` 权限工具时弹出的 **人工审批卡片**；
     3. 子任务全部完成后，总管家的 **最终汇总答复**（可选附带极简完成里程碑提示）。
4. **安全沙箱与人工审批（Allow / Ask / Block）**
   - 所有工具调用统一经过 `ToolGateway`：低风险工具（读文件、联网搜索、生图）设为 `allow`；高危/对外操作（执行 Shell/Python 脚本、发送外部通知）设为 `ask`；禁止操作设为 `block`。
   - 触发 `ask` 时，保存完整的消息快照挂起任务，等待用户在聊天框点击 **同意 / 拒绝** 后从断点无缝恢复执行。

---

## 2. 推荐技术栈

- **后端**：Python 3.11+、`FastAPI`、`uvicorn`、`SQLModel`（SQLite WAL 模式）、`openai`（AsyncOpenAI）、`httpx`、`pydantic-settings`、`uv`
- **前端**：初期采用轻量单页（HTML + Tailwind CSS + Marked.js + 原生 WebSocket），零构建依赖、易调试；后续可按需平滑迁移至 React + Vite
- **测试**：`pytest` + `pytest-asyncio`（使用 Mock LLM 客户端覆盖核心逻辑，无需真实 API Key 即可跑通全部测试）

---

## 3. 核心架构与数据流

```mermaid
flowchart LR
    U["用户（主对话框）"] -->|发送复合需求| API["FastAPI + WebSocket"]
    API -->|默认路由| Lead["Lead Agent（总管家）"]
    Lead -->|拆解并调用 dispatch_subtasks| Pool["并发调度器（Semaphore 限流）"]
    
    Pool -->|隔离上下文 1| A1["Sub-agent: 画师（生图 API）"]
    Pool -->|隔离上下文 2| A2["Sub-agent: 研究员（联网搜索）"]
    Pool -->|隔离上下文 3| A3["Sub-agent: 运维（Shell/监控）"]

    A1 & A2 & A3 -->|工具调用| GW["Tool Gateway（Allow / Ask / Block）"]
    GW -->|实时进度日志| Board["右侧任务看板（WS 推送）"]
    GW -->|触发 Ask| Approval["主群聊弹出审批卡（断点挂起）"]
    Approval -->|用户点同意| GW

    A1 & A2 & A3 -->|返回结构化结果| Lead
    Lead -->|统一汇总| U
```

---

## 4. 建议目录结构

```text
project-root/
├── pyproject.toml
├── .env.example
├── workspace/                  # Agent 文件读写与脚本执行沙箱目录
├── data/                       # SQLite 数据库文件
├── app/
│   ├── main.py                 # FastAPI 入口、静态文件、REST API、WebSocket
│   ├── config.py               # Pydantic 配置（默认模型、并发数、重试、沙箱路径）
│   ├── db/
│   │   ├── database.py         # SQLite WAL 初始化与 Session 管理
│   │   ├── models.py           # Agent, Room, Message, Task, Approval, Memory 模型
│   │   └── seed.py             # 默认预置 Agent（总管家、画师、研究员、执行官/运维）
│   ├── llm/
│   │   ├── types.py            # StreamChunk, LLMResponse, ToolCall, TokenUsage
│   │   └── client.py           # 多 Provider 兼容流式客户端 + 全局并发池 + 指数退避重试
│   ├── tools/
│   │   ├── gateway.py          # ToolGateway（白名单 + Allow/Ask/Block 鉴权）
│   │   ├── builtin.py          # read_file, write_file, web_fetch, run_shell, generate_image
│   │   └── orchestrator_tools.py # dispatch_subtasks（总管家专用并发派单工具）
│   ├── runtime/
│   │   ├── runner.py           # 通用 ReAct/Tool-Calling Runner（支持流式、快照挂起与恢复）
│   │   └── orchestrator.py     # 在线调度核心（@解析、总管家调度、子任务并发、汇总）
│   ├── ws/
│   │   └── manager.py          # WebSocket 房间连接管理与广播
│   └── static/
│       └── index.html          # 三栏工作台 UI（Agent 栏 + 群聊/审批 + 实时任务看板）
└── tests/
    ├── test_runner_and_gateway.py
    ├── test_approval_resume.py
    └── test_orchestrator_isolation.py
```

---

## 5. 数据模型设计（SQLModel / SQLite）

1. **`agents`**
   - `id` (PK, str): 唯一标识，如 `manager` / `artist` / `researcher` / `ops`
   - `name` (str): 显示名称，如 `总管家` / `画师`
   - `role` (str): 职责简介
   - `system_prompt` (str): 角色提示词
   - `base_url` (str | None)、`api_key` (str | None)、`model` (str | None): 支持每个 Agent 绑定独立模型配置（为空则回退全局默认配置）
   - `allowed_tools` (JSON list[str]): 允许使用的工具列表
   - `autonomy` (enum): `ask_first` | `report_after` | `autonomous`

2. **`messages`**
   - `id` (PK, int auto)、`room_id` (str, index)
   - `sender_type` (enum): `user` | `agent` | `system`
   - `sender_id` (str)
   - `msg_type` (enum): `chat` | `approval_card` | `milestone` | `summary`
   - `content` (str)
   - `mentions` (JSON list[str])
   - `task_id` (str | None)
   - `created_at` (datetime)

3. **`tasks`**
   - `id` (PK, str)、`room_id` (str, index)
   - `title` (str)、`description` (str)
   - `owner_agent` (FK -> `agents.id`)
   - `status` (enum): `todo` | `in_progress` | `needs_you` | `done` | `failed`
   - `progress_logs` (JSON list[dict]): 记录子任务中间步骤（`tool_call` / `tool_result` / 时间戳），供看板详情抽屉展示
   - `result` (str | None): 最终输出摘要或产物路径（如图片 URL/本地路径）
   - `created_at`、`updated_at`

4. **`approvals`**
   - `id` (PK, str)
   - `task_id` (FK -> `tasks.id`)、`agent_id` (FK -> `agents.id`)
   - `tool_name` (str)、`tool_args` (JSON dict)
   - `status` (enum): `pending` | `approved` | `denied`
   - `snapshot` (JSON dict): 序列化保存 `messages` 历史、`pending_tool_call_id`、`step`、`usage` 等，用于审批后无缝恢复
   - `decided_at` (datetime | None)

---

## 6. 关键机制实现规范

### 6.1 总管家并发派单工具（`dispatch_subtasks`）
给 `manager` 专属注册一个工具 `dispatch_subtasks`，参数结构如下：
```json
{
  "subtasks": [
    {
      "agent_id": "artist",
      "title": "生成二次元角色海报",
      "instruction": "生成一张赛博朋克风格的二次元少女插画，保存到 workspace/output/anime.png",
      "depends_on": []
    },
    {
      "agent_id": "researcher",
      "title": "检索今日科技新闻",
      "instruction": "搜索并整理今天最重要的 5 条 AI 领域新闻",
      "depends_on": []
    },
    {
      "agent_id": "ops",
      "title": "检查服务器 GPU 使用率",
      "instruction": "运行 nvidia-smi 查看当前显存与 GPU 利用率",
      "depends_on": []
    }
  ]
}
```
- **执行规则**：
  - 无 `depends_on` 的任务通过 `asyncio.gather` **真正并发**执行；有依赖的任务等前置任务完成后，将前置结果注入 `instruction` 再执行。
  - 每个子任务创建一个独立的 `Task` 记录，启动独立的 `AgentRunner` 实例，**`context_messages` 为空（不传主群聊历史）**。
  - 所有子任务进入终态（`done` / `failed`）后，将每个子任务的 `{title, agent_id, status, result}` 作为 `tool_result` 返回给 `manager`，由 `manager` 生成最终面向用户的汇总回复。

### 6.2 审批断点挂起与恢复（Resume）
- 当子任务调用 `run_shell` 等 `Ask` 工具时：
  1. `AgentRunner` 立即中止当前循环，返回 `approval_required` 与 `snapshot`。
  2. 服务端将 `Task.status` 置为 `needs_you`，创建 `Approval(status=pending)` 记录，并通过 WebSocket 向前端群聊广播 `approval_created` 卡片。
  3. 用户在前端点击 **Approve** 或 **Deny**，调用 `POST /api/approvals/{id}/decide`：
     - **Approve**：使用 `ToolGateway.execute(..., bypass_ask=True)` 执行该工具，将工具输出追加到 `snapshot["messages"]`，调用 `AgentRunner.resume(snapshot=...)` 继续跑完剩余步骤；若子任务是 `dispatch_subtasks` 的一部分，完成后自动唤醒后续汇总流程。
     - **Deny**：将 `"User denied execution of tool ..."` 作为 `tool_result` 追加到 `snapshot["messages"]`，调用 `AgentRunner.resume(...)` 让 Agent 优雅收尾。

### 6.3 沙箱与并发保护
- **工作区路径沙箱**：`read_file` / `write_file` 必须解析并校验目标路径位于 `settings.workspace_dir` 之内，拒绝 `../` 逃逸。
- **全局并发池**：`LLMConcurrencyPool(max_concurrency)` 控制同时飞向模型接口的请求数，防止多子任务并发触发 429 限流；遇到 `429 / 5xx / Timeout` 自动指数退避重试。

---

## 7. 分阶段开发计划与验收标准

### Phase 1：核心底座与隔离 Runner（纯后端 + 单元测试）
- **任务**：
  1. 搭建项目骨架、SQLite WAL 数据库与 4 个默认 Agent 种子数据（`manager`、`artist`、`researcher`、`ops`）。
  2. 实现多 Provider `OpenAICompatibleClient` 与 `LLMConcurrencyPool`。
  3. 实现 `ToolGateway` 与基础工具（`read_file`、`write_file`、`web_fetch`、`run_shell`、`generate_image`）。
  4. 实现 `AgentRunner.run_stream()` 与 `AgentRunner.resume()`（支持审批断点恢复）。
- **验收**：`uv run pytest -v` 全部通过，覆盖权限拦截、沙箱防逃逸、并发限流、审批挂起与恢复。

### Phase 2：总控并发调度与三栏 Web UI
- **任务**：
  1. 实现 `dispatch_subtasks` 工具与依赖/并发执行引擎，确保子任务上下文与主群聊隔离。
  2. 实现 WebSocket 实时事件推送：`message_created`、`agent_stream_delta`、`task_updated`、`task_log_appended`、`approval_created`。
  3. 实现 `POST /api/approvals/{id}/decide` 审批接口。
  4. 实现三栏前端界面（`index.html`）：左侧快捷 `@`、中间 Markdown/图片流式群聊 + 交互式审批卡、右侧实时任务看板 + 点击查看子任务日志抽屉。
- **验收**：单句复合指令（生图 + 查新闻 + 查显卡）能拆出 3 张并行卡片，过程日志仅进看板，审批卡在群聊可点击生效，最终总管家输出汇总。

### Phase 3：体验增强（按需扩展）
- **任务**：多房间（按项目隔离主群聊）、长对话自动摘要压缩（Compaction）、长期记忆（`remember` / `recall`）。

---

## 8. 可直接发给 Codex 的启动提示词

```text
请严格按照项目根目录下的《CODEX_PLAN.md》规范，从零构建这个 Multi-Agent 工作台项目。

执行要求：
1. 先完成 Phase 1（项目配置、SQLModel 数据表、多模型并发客户端、ToolGateway 与基础工具、支持断点恢复的 AgentRunner），并编写完整的 pytest 单元测试（Mock LLM，确保不依赖真实 API Key 即可运行）。
2. 运行 `uv run pytest -v` 确认 Phase 1 全部通过后，再继续实现 Phase 2（dispatch_subtasks 并发隔离调度、审批恢复 API、WebSocket 推送、三栏式 Web UI）。
3. 严格遵守：子 Agent 绝不读取主群聊无关历史；子任务中间日志只推送到右侧看板，不刷屏主群聊；所有文件操作限制在 workspace 沙箱内。
4. 每完成一个 Phase，运行测试和基础启动检查并向我汇报结果。
```
