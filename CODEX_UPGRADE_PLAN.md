# Multi-Agent 工作台升级实现方案（Codex 执行指南）

> **目标**：在现有 `D:\projects\my-multi-agent`（纯 API 驱动、轻量 Runner + 零构建前端）架构基础上，系统性补齐 **DeerFlow 2.0 的 7 项核心 Agent 内核能力** 与 **CircleChat (`1b54f8484`) 的 5 项交互与 UI 特性**，进一步提升多 Agent 协作的可靠性、可控性与交互完整度。

---

## 1. 核心约束（不可破坏）

1. **保持纯 API Runner 与轻量栈**：不引入 LangChain / LangGraph / React / Vite / CDN 依赖；前端继续使用原生 HTML/CSS/JS（`app/static/`），充分复用 `app/static/circlechat.css` 与 `app/static/icons.svg` 中已有的样式与图标。
2. **向后兼容的 SQLite 迁移**：所有新增表字段必须在 `app/db/database.py` 的 `additions` 字典中登记自动 `ALTER TABLE`，保证旧 `data/workbench.db` 平滑升级，不丢失历史消息、审批与密钥。
3. **严格安全边界**：
   - `write_file` / `str_replace` / `.tool_artifacts` 落盘严格限制在 `workspace/` 内（复用 `Builtins.path` 校验，禁止路径穿越、符号链接逃逸与 Windows 设备路径）。
   - `glob` / `grep` / `view_image` 遵循 `local_path` 或 `path` 策略并受 Agent `allowed_tools` 白名单控制。
   - 任何新工具均须经过 `ToolGateway` 参数校验与权限策略；不得绕过 `ask` / `block` 策略。
   - 前端渲染所有模型输出、Diff、终端日志时严禁直接 `innerHTML` 拼接未转义内容，保持当前 CSP 策略不变。
4. **测试驱动验收**：每个 Phase 完成后必须运行 `uv run pytest -v` 与 `uv run ruff check app tests --config pyproject.toml` 全绿（全部使用 Mock LLM，无需真实 API Key）。

---

## 2. 分阶段实施路线

| 阶段 | 优先级 | 包含模块 | 对应文件范围 |
| :--- | :---: | :--- | :--- |
| **Phase A** | P0 | ① `str_replace` / `append` / `ReadBeforeWrite` / `glob` / `grep`<br>② 工具大输出预算与自动落盘 (`ToolResultBudget`)<br>④ Todo 状态扩展 (`blocked`/`waiting`) 与防提前退出提醒<br>⑥ 单次运行 Token 预算软警告与硬熔断 (`TokenBudgetGuard`) | `app/config.py`, `app/tools/builtin.py`, `app/tools/orchestrator_tools.py`, `app/runtime/runner.py`, `app/runtime/orchestrator.py`, `app/db/seed.py` |
| **Phase B** | P1 | ③ 子任务 `context_mode: "isolated" \| "snapshot"`<br>⑤ 子任务 `acceptance_criteria` + `tool_receipts` 验收校验<br>⑦ 结构化澄清询问 (`ask_clarification`) 与多模态读图 (`view_image`) | `app/db/models.py`, `app/db/database.py`, `app/tools/builtin.py`, `app/tools/orchestrator_tools.py`, `app/runtime/runner.py`, `app/runtime/orchestrator.py`, `app/runtime/verification.py` (新), `app/main.py`, `app/static/app.js`, `app/static/style.css` |
| **Phase C** | P1 | ⑧ 输入框 `@` 浮动自动补全弹窗 (`.mention-pop`)<br>⑪ 会话内主动暂停/停止正在运行的任务按钮 (`#i-pause` / `#i-x`) | `app/main.py`, `app/static/index.html`, `app/static/app.js`, `app/static/style.css` |
| **Phase D** | P2 | ⑨ 自定义 Agent 头像与气泡配色选择器 (`.stylepick` / `.swatch`)<br>⑩ 实时终端输出流与彩色 Diff 视图 (`.term` / `.joblog`)<br>⑫ 一键添加预设角色包 (`.packs` / `.pack`) | `app/db/models.py`, `app/db/database.py`, `app/main.py`, `app/tools/shell.py`, `app/runtime/orchestrator.py`, `app/static/index.html`, `app/static/app.js`, `app/static/style.css` |

---

## 3. 详细技术实现规范

### Part A：DeerFlow Agent 内核逻辑补齐（7 项）

#### ① 增量文件修改 (`str_replace`) + 读后写保护 (`ReadBeforeWrite`) + 检索工具 (`glob` / `grep`)
- **修改文件**：`app/tools/builtin.py`、`app/runtime/runner.py`、`app/db/seed.py`
- **具体实现**：
  1. **`str_replace` 工具**（策略 `allow`，仅限 `workspace/`）：
     - 参数：`{"path": str, "old_str": str, "new_str": str, "replace_all": bool (可选默认 False)}`。
     - 逻辑：读取 `self.path(path)` 的 UTF-8 内容；若 `old_str` 不存在则抛 `ValueError("未找到要替换的精确文本")`; 若 `replace_all=False` 且出现次数 `> 1` 则抛 `ValueError("目标文本出现多次，请提供更多上下文或设置 replace_all=true")`；替换后通过 `self.file_io` 原子写回，返回 `{"path": rel, "replacements": count, "diff": unified_diff_snippet}`（附简短 unified diff，便于后续终端/日志展示）。
  2. **`write_file` 增加 `append: bool = False`**：
     - 参数新增 `"append": {"type": "boolean"}`（非必填，默认 `False`）。当 `append=True` 时在原文件末尾追加内容（总大小上限仍为 1MB），便于长文档分段写入。
  3. **读后写保护 (`ReadBeforeWrite`)**：
     - 在 `AgentRunner` 的 `state` 中维护 `"read_paths": []`（可序列化持久化到 checkpoint，重启/审批恢复不丢）。
     - 每次 `read_file` 成功返回时，将规范化后的目标路径（`os.path.normcase(str(resolved_path))`）加入 `state["read_paths"]`。
     - 当 `write_file(append=False)` 或 `str_replace` 的目标文件**已存在**，且该路径不在 `context["read_paths"]` 中时，抛出 `PermissionError("覆盖或修改已有文件前，请先调用 read_file 读取该文件当前内容")`。新建不存在的文件不受限制。
  4. **`glob` 与 `grep` 工具**（策略 `allow`，支持工作区相对路径与本机绝对路径，复用 `self.local_path`）：
     - `glob(pattern: str, path: str = ".", max_results: int = 200)`：遍历匹配路径（上限 500），跳过 `.git`、`node_modules`、`.venv`、`__pycache__`，返回 `{"root": str, "matches": [...], "truncated": bool}`。
     - `grep(pattern: str, path: str = ".", glob_filter: str = "*", max_results: int = 100)`：使用 Python `re`（带超时/单文件大小上限如 2MB、跳过二进制文件），返回 `{"root": str, "matches": [{"path": ..., "line": int, "text": str[:300]}], "truncated": bool}`。
  5. **默认工具与 Prompt 升级**：在 `app/db/seed.py` 中为现有及新内置成员自动增量追加 `str_replace`、`glob`、`grep` 到 `allowed_tools`（不覆盖用户自定义配置），并在 `NATIVE_GUIDANCE` 注明“修改已有文件优先 `str_replace`，查找文件/代码优先 `glob`/`grep`”。

#### ② 工具结果预算与大输出自动落盘 (`ToolResultBudget`)
- **修改文件**：`app/config.py`、`app/runtime/runner.py`、`app/runtime/orchestrator.py`
- **具体实现**：
  1. 在 `app/config.py` 新增配置：
     - `max_tool_result_chars: int = Field(default=20000, ge=2000, le=200000)`
  2. 在 `AgentRunner.accept_result(state, result, *, workspace_dir=None, max_chars=20000)` 中：
     - 将 `result` 序列化为 JSON 字符串 `serialized`。
     - 若 `len(serialized) > max_chars`：
       - 将完整内容写入 `workspace_dir / ".tool_artifacts" / f"{safe_call_id}.txt"`（若 `workspace_dir` 可用）。
       - 对进入 `state["messages"]` 的 `content` 进行头尾截断（保留前 `max_chars * 0.6` 字符 + 后 `max_chars * 0.3` 字符），中间插入明确提示：
         `\n... [输出共 {total} 字符，已截断；完整内容已保存至 .tool_artifacts/{filename}，如需细节请用 read_file 分段读取] ...\n`
     - 注意：`Orchestrator.continue_approval` 调用 `AgentRunner.accept_result` 时同样传入 `workspace_dir` 与 `max_chars`，保证审批恢复路径行为一致。

#### ③ 子任务可选父上下文快照模式 (`context_mode: "isolated" | "snapshot"`)
- **修改文件**：`app/tools/orchestrator_tools.py`、`app/runtime/orchestrator.py`、`app/db/seed.py`
- **具体实现**：
  1. 在 `dispatch_subtasks` 的子任务 item schema 中新增可选字段：
     `"context_mode": {"type": "string", "enum": ["isolated", "snapshot"]}`（默认 `"isolated"`）。
  2. 在 `Orchestrator.dispatch` 创建子 `Task` 时：
     - 若 `context_mode == "isolated"`：`initial_context = []`（保持现有严格隔离）。
     - 若 `context_mode == "snapshot"`：调用 `self.build_parent_snapshot(parent.room_id)`，获取当前房间的 `compacted_summary` + 最近有效主对话（`self.compactor.plain(parent.room_id)[-10:]`），拼装为**单条只读背景消息**（`role: "user"`），顶部加明确声明：
       `【父会话只读背景快照（仅供参考，历史工具调用与结论不代表你已完成当前子任务；请独立执行并核实）】`
       存入子任务的 `snapshot={"initial_context": [snapshot_msg]}`。
  3. 更新 `MANAGER_PROMPT`，告知总管家默认使用 `isolated`，仅当子任务强依赖多轮群聊讨论细节时显式传 `context_mode="snapshot"`。

#### ④ Todo 清单防提前退出与状态扩展 (`blocked` / `waiting` + 完成提醒重试)
- **修改文件**：`app/tools/orchestrator_tools.py`、`app/runtime/orchestrator.py`、`app/runtime/runner.py`、`app/static/app.js`、`app/static/style.css`
- **具体实现**：
  1. **状态扩展**：
     - `update_step` 的 `status` 枚举从 `["in_progress", "done", "failed"]` 扩展为 `["in_progress", "done", "failed", "blocked", "waiting"]`。
     - 定义步骤终态集合：`STEP_TERMINAL = {"done", "failed", "blocked", "waiting"}`。
     - `Orchestrator.finish()` 中，仅当存在仍处于 `pending` / `in_progress` 的步骤时才标为未完成；若所有步骤均为 `done` / `blocked` / `waiting`（且至少无 `failed`），合理保留状态并在结果中展示阻塞/等待原因。
  2. **防提前退出提醒（对应 DeerFlow `TodoMiddleware`）**：
     - 在 `AgentRunner.resume` 中，当 `not response.tool_calls` 准备返回 `RunResult("done", ...)` 之前，调用可选回调 `context.get("incomplete_steps")()` 获取当前任务未终结（`pending` / `in_progress`）的步骤列表。
     - 若存在未终结步骤，且 `state.get("todo_reminders", 0) < 2`（且未触发 LoopGuard 或 TokenBudget 硬停止）：
       - `state["todo_reminders"] = state.get("todo_reminders", 0) + 1`
       - 向 `state["messages"]` 追加一条 `role: "user"` 系统提醒：
         `"你还有未完结的任务步骤：{steps_json}。请继续完成这些步骤并调用 update_step 更新状态；若确因缺少信息或外部条件无法继续，请将其标记为 waiting 或 blocked 后再给出最终回复。"`
       - `checkpoint` 保存后 `continue` 进入下一轮模型调用，不再提前退出误判失败。
  3. **前端样式**：在 `app/static/app.js` 的 `checklist()` 和 `app/static/style.css` 中为 `blocked`（红色 `⊘`）与 `waiting`（琥珀色 `◷`）增加清晰图标和配色。

#### ⑤ 子任务验收标准与执行凭据校验 (`acceptance_criteria` + `tool_receipts`)
- **新增文件**：`app/runtime/verification.py`
- **修改文件**：`app/tools/orchestrator_tools.py`、`app/runtime/orchestrator.py`、`app/db/seed.py`
- **具体实现**：
  1. **Schema 扩展**：在 `dispatch_subtasks` 子任务 item schema 中新增可选字段：
     `"acceptance_criteria": {"type": "array", "maxItems": 20, "items": {"type": "string", "minLength": 1, "maxLength": 300}}`。
  2. **自动收集执行凭据 (`tool_receipts`)**：
     - 子任务结束返回给 `Orchestrator.dispatch` 时，从 `task.progress_logs` 中提取实际执行过的工具调用与成败摘要（`[{"tool": name, "args_summary": ..., "ok": bool}]`，最多保留 30 条，避免子 Agent 凭空捏造执行过某工具）。
  3. **代码层确定性验收 (`app/runtime/verification.py`)**：
     - 支持校验以下声明式规则（路径限定在 `workspace/` 内，复用 `Builtins.path`）：
       - `file:<path> exists`：文件存在且为普通文件。
       - `file:<path> non-empty`：文件存在且字节数 `> 0`。
       - `file:<path> json-valid`：文件存在、≤ 1MB 且为合法 UTF-8 JSON。
       - `file_written:<path>`：文件存在且在 `tool_receipts` 中存在针对该路径的成功 `write_file`/`str_replace`/`generate_image` 记录。
       - 其他自然语言条目：标记 `checked=False, verdict="UNVERIFIED"`（绝不静默通过）。
  4. **回传总管家**：
     - `Orchestrator.dispatch` 返回列表中每个子任务对象扩展为：
       `{"title": ..., "agent_id": ..., "status": ..., "result": ..., "executed_tools": [...], "acceptance": {"all_hold": bool, "checks": [...]}}`。
     - 更新 `MANAGER_PROMPT`：汇总前须核对 `executed_tools` 与 `acceptance`，若存在 `does not hold` 项须明确修复或如实告知用户。

#### ⑥ 单次运行的 Token 预算软警告与硬熔断 (`TokenBudgetGuard`)
- **修改文件**：`app/config.py`、`app/runtime/runner.py`、`app/runtime/orchestrator.py`
- **具体实现**：
  1. 在 `app/config.py` 新增配置：
     - `max_run_tokens: int = Field(default=120000, ge=0)`（`0` 表示不限制）
     - `token_budget_warn_ratio: float = Field(default=0.8, gt=0.1, lt=1.0)`
  2. 在 `AgentRunner.resume` 中，每轮模型响应累加完 `state["usage"]` 后计算 `total = prompt_tokens + completion_tokens`：
     - **硬熔断 (`total >= max_run_tokens`)**：若模型本轮发出了 `tool_calls`，**剥离 `tool_calls`**（不再执行新工具），发送 `{"type": "token_budget_exceeded", "used": total, "limit": max_run_tokens}` 事件到日志，并让当前回复文本（或附加一条要求基于已有结果收尾的提示）结束运行；若模型文本为空，追加一句说明已达 Token 预算上限并总结已有进展。
     - **软警告 (`total >= max_run_tokens * warn_ratio` 且 `not state.get("token_warned")`)**：标记 `state["token_warned"] = True`，在所有本轮 `tool_result` 入列之后（下一轮模型请求前）追加一条 `role: "user"` 警告消息，提醒模型尽快收尾、避免发起新的高开销工具调用，同时记录 `token_budget_warning` 日志事件。

#### ⑦ 结构化澄清询问 (`ask_clarification`) 与多模态读图 (`view_image`)
- **修改文件**：`app/db/models.py`、`app/db/database.py`、`app/tools/builtin.py`、`app/tools/orchestrator_tools.py`、`app/runtime/runner.py`、`app/runtime/orchestrator.py`、`app/main.py`、`app/static/app.js`、`app/static/style.css`
- **具体实现**：
  1. **`ask_clarification` 工具**（类似审批断点，但用于收集用户选择/补充信息）：
     - Schema：`{"question": str, "options": list[str] (可选, 最多 8 项), "allow_custom": bool (默认 True), "context": str (可选)}`。
     - **运行机制**：
       - 在 `Runner` 遇到 `ask_clarification` 时，**丢弃同一轮中并发输出的其他工具调用**（防止在用户回答前误执行后续操作），立即以 `RunResult("clarification_required", ...)` 挂起并返回 `snapshot`。
       - 复用或新增轻量表 `Clarification`（`id`, `task_id`, `agent_id`, `question`, `options: JSON`, `allow_custom`, `status: pending|answered|cancelled`, `answer: str|None`, `snapshot: JSON`），将任务置为 `needs_you`，广播 `clarification_created` 并在群聊插入 `msg_type="clarification_card"` 消息。
       - 新增 API：`POST /api/clarifications/{id}/answer`（body `{"answer": str}`），将用户所选选项或自定义输入作为 `ask_clarification` 的 `tool_result` 写入 `snapshot`，原子更新状态后调用 `drive(task.id)` 恢复执行。
       - 前端在群聊中渲染可点击选项按钮 + 自定义输入框（提交后展示已选结果，禁用按钮）。
  2. **`view_image` 工具**（多模态看图）：
     - Schema：`{"path": str}`（支持 `workspace/` 相对路径及本机绝对路径，校验扩展名仅限 `.png/.jpg/.jpeg/.webp/.gif`，单文件 ≤ 10MB）。
     - 逻辑：读取图片文件并编码为 `data:{mime};base64,{b64}`，返回特殊标记结构 `{"_multimodal_image": True, "path": ..., "mime": ..., "data_url": ..., "summary": "已加载图片 ..."}`。
     - 在 `AgentRunner.accept_result` 中：
       - `tool` 消息正文仅写入轻量文本 `"已加载图片 {path}（{size} bytes），图像内容已随下一条消息提供。"`（避免在历史中重复塞入巨大 base64 导致持久化膨胀，或在构建发往 LLM 的临时消息列表时将最新加载的 image 注入为 OpenAI 标准 `{"role": "user", "content": [{"type": "text", "text": "以下是工具读取的图片：..."}, {"type": "image_url", "image_url": {"url": data_url}}]}`）。
       - **兼容降级**：若当前模型不支持视觉（OpenAI 接口返回 400 image/multimodal error），捕获后自动移除图片 block 并返回明确错误提示，不崩溃。

---

### Part B：CircleChat (`1b54f8484`) UI 与交互体验补齐（5 项）

#### ⑧ 输入框 `@` 浮动自动补全弹窗 (`.mention-pop`)
- **修改文件**：`app/static/index.html`、`app/static/app.js`、`app/static/style.css`
- **具体实现**：
  1. 在 `#composer` 上方（`.composer-wrap` 内设为 `position: relative`）添加弹窗容器 `<div id="mention-pop" class="card mention-pop" role="listbox" hidden></div>`（直接复用 `circlechat.css` 中已定义的 `.mention-pop` 样式）。
  2. **触发逻辑**：
     - 监听 `#prompt` 的 `input` 与光标位置（`selectionStart`）：当光标前出现 `@` 后跟 0~20 个非空白字符（位于开头或空白之后）时，按当前房间 `members()` + `@所有人` 进行模糊过滤（匹配 `id`、`name`、`role`）。
     - 点击 `#composer-mention` 按钮时，在当前光标处插入 `@` 并立即展开 `.mention-pop`，**不再清空或覆盖已输入的文本**。
  3. **键盘导航与插入**：
     - 弹窗展开时支持 `ArrowUp` / `ArrowDown` 切换高亮项，`Enter` / `Tab` 选中插入 `@<id> ` 并替换光标前的 `@query`，`Escape` 关闭弹窗。
     - 鼠标点击任意项同样在光标处精准替换，焦点保留在 `#prompt`。

#### ⑨ 自定义 Agent 的头像与气泡配色选择器 (`.stylepick` / `.swatch`)
- **修改文件**：`app/db/models.py`、`app/db/database.py`、`app/main.py`、`app/static/index.html`、`app/static/app.js`、`app/static/style.css`
- **具体实现**：
  1. **数据模型扩展**：在 `Agent` 表增加两列（并在 `database.py` 自动迁移）：
     - `avatar_key: str | None = None`（可选内置头像 `classic-lilac` / `curly-pink` / `leafy-mint` / `bulb-sky` 或 emoji/单字标识）
     - `bubble_color: str | None = None`（限定白名单安全色值，如 `#ece4ff`、`#ffe2ef`、`#d9f8ec`、`#e0ecff`、`#fff3d9`、`#f0f1f5`、`#fde8e9`、`#e6f4ea`，后端 Pydantic 正则校验 `^#[0-9a-fA-F]{6}$` 防 CSS 注入）。
  2. **前端 UI（复用 `circlechat.css` 的 `.stylepick` / `.swatch`）**：
     - 在 `#agent-form` 中新增「头像样式」与「气泡配色」选择行，点击即时切换 `.on` 选中态。
     - `avatar(id)` 优先读取 `agent.avatar_key`（若是内置 4 套 PNG 之一则渲染图片，否则渲染自定义字符+柔和背景）；`messageNode()` 与 `.sticky-note` 优先读取 `agent.bubble_color` 设置消息气泡背景色（通过 `element.style.setProperty('--tint', color)`，符合 CSP `style-src-attr 'unsafe-inline'`）。

#### ⑩ 实时终端输出流与彩色 Diff 视图 (`.term` / `.joblog`)
- **修改文件**：`app/tools/shell.py`、`app/tools/builtin.py`、`app/runtime/orchestrator.py`、`app/static/app.js`、`app/static/style.css`
- **具体实现**：
  1. **Shell 实时输出流**：
     - `ShellRunner.run(command, reviewed_readonly=False, on_output=None)` 在 `read()` 循环中每读到一块 `stdout/stderr`（限流如每 150ms 或满 1KB 批量刷一次），异步调用 `on_output(chunk_text)`。
     - `Orchestrator` 将回调绑定到 WebSocket 广播：`{"type": "task_terminal_chunk", "task_id": task_id, "chunk": text}`。
  2. **前端 `.term` 终端与彩色 Diff 渲染（复用 `circlechat.css` 的 `.term` / `.tadd` / `.tdel` / `.cursor`）**：
     - 在任务详情弹窗 `#task-detail` 中，对 `run_shell` 日志以及正在执行中的 Shell 任务渲染深色终端面板 `<div class="term">`（运行中尾部带闪烁 `.cursor`），收到 `task_terminal_chunk` 事件时直接增量追加文本节点（无需每次重拉整个 `/api/tasks/{id}`）。
     - 对 `str_replace` 返回的 `diff` 字段，逐行渲染为 `.term` 块：`+` 开头行套 `.tadd`（绿色），`-` 开头行套 `.tdel`（红色），`@@` 开头行套 `.tp`（蓝紫色），全部使用 `textContent` 安全构造 DOM。

#### ⑪ 会话内主动暂停 / 停止正在运行的任务按钮 (`#i-pause` / `#i-x`)
- **修改文件**：`app/main.py`、`app/static/index.html`、`app/static/app.js`、`app/static/style.css`
- **具体实现**：
  1. **后端新增 API**：
     - `POST /api/tasks/{task_id}/cancel`：校验任务存在后，向上追溯到根任务（或直接取消目标任务及其子任务），调用 `await orchestrator.cancel_request(task_id)`，向群聊补充一条简短系统提示或更新消息状态，返回 `{"ok": True, "cancelled_ids": list(ids)}`。
  2. **前端交互**：
     - **输入框区域**：当当前房间有活跃运行中的主任务时，在 `#activity` 条或发送按钮旁显示「停止当前生成」按钮（使用 `icons.svg#i-pause` 或 `#i-x`），点击可停止当前活跃任务（多并发时停止最近一个或在任务卡片上逐个停止）。
     - **看板卡片 & 任务详情**：处于 `in_progress` / `needs_you` 的任务卡片右上角及详情弹窗顶部提供「停止任务」图标按钮，点击调用 `/api/tasks/{id}/cancel` 并提示“任务已停止”。

#### ⑫ 一键添加预设角色包 (`.packs` / `.pack`)
- **修改文件**：`app/static/index.html`、`app/static/app.js`、`app/static/style.css`
- **具体实现**：
  1. 在前端维护内置角色模板列表 `AGENT_PACKS`（至少包含 6 个高频角色）：
     - **代码审查员**：侧重安全、边界条件与代码质量，默认工具 `read_file`, `glob`, `grep`, `list_directory`, `plan_steps`, `update_step`。
     - **全栈工程师**：侧重需求实现与增量改码，默认工具 `read_file`, `write_file`, `str_replace`, `glob`, `grep`, `list_directory`, `create_directory`, `run_shell`, `plan_steps`, `update_step`。
     - **技术文档专家**：侧重文档梳理与 Markdown 排版，默认工具 `read_file`, `write_file`, `str_replace`, `glob`, `grep`, `web_search`, `web_fetch`。
     - **数据分析师**：侧重脚本分析与结论验证，默认工具 `read_file`, `write_file`, `run_shell`, `glob`, `grep`, `plan_steps`, `update_step`。
     - **产品经理**：侧重需求澄清、PRD 与验收拆解，默认工具 `ask_clarification`, `read_file`, `write_file`, `web_search`, `remember`, `recall`。
     - **视觉评审与提示词师**：侧重看图审稿与生图提示词优化，默认工具 `view_image`, `generate_image`, `read_file`, `remember`, `recall`。
  2. 在「模型与团队设置」弹窗点击「＋ 新建 Agent」后，表单顶部展开 `.packs` 网格卡片（直接复用 `circlechat.css` 的 `.packs` / `.pack`）；点击任意角色包即可一键填充名称、职责、System Prompt、推荐头像/配色及推荐工具勾选状态，用户可直接微调后保存。

---

## 4. 测试与验收标准

每个 Phase 必须补充对应的 `pytest` 单元测试（Mock LLM，无真实外网/模型依赖）并全部通过：

1. **Phase A 验收测试**（新增 `tests/test_deerflow_core.py`）：
   - `str_replace` 单处替换、重复匹配报错、`replace_all=True`、工作区越界拒绝；
   - `ReadBeforeWrite`：未读直接覆盖已存在文件被拒绝；先 `read_file` 后再 `write_file`/`str_replace` 成功；新建文件直接成功；
   - `glob` / `grep` 正确过滤 `.git`、遵守上限、返回行号；
   - `ToolResultBudget`：超大工具输出落盘到 `workspace/.tool_artifacts/` 且进入模型历史的消息被截断并附带路径提示；
   - Todo 防提前退出：模型忘调 `update_step` 时自动注入提醒重试，最多 2 次；`blocked`/`waiting` 状态不再误判为 `failed`；
   - `TokenBudgetGuard`：达到 80% 注入软警告、达到 100% 剥离后续 `tool_calls` 强制收尾。
2. **Phase B 验收测试**（新增 `tests/test_subagent_and_interaction.py`）：
   - `context_mode="snapshot"` 注入父会话只读摘要/历史，而 `"isolated"` 仍为空上下文；
   - `acceptance_criteria` 对 `exists` / `non-empty` / `json-valid` / `file_written` 返回正确 `holds` / `does not hold`，自然语言返回 `UNVERIFIED`，且 `executed_tools` 准确记录；
   - `ask_clarification` 丢弃同轮其他工具调用、挂起任务、提交回答后从断点恢复并继续完成；
   - `view_image` 读取测试 PNG 并正确封装多模态 block，越界/非图片/超大文件被拒绝。
3. **Phase C & D 验收测试**（新增后端 API 测试 + 扩展 Playwright 浏览器冒烟脚本）：
   - `POST /api/tasks/{id}/cancel` 正确停止运行中任务及子任务；
   - 自定义 Agent 的 `avatar_key` 与 `bubble_color` 持久化、校验非法色值返回 422；
   - 浏览器冒烟测试覆盖：`@` 浮动补全键盘选择不覆盖原草稿、点击预设角色包一键填充、停止按钮终止任务、终端流与 Diff 渲染无 JS 报错、移动端（390x844）无横向滚动条。
4. **代码检查**：
   ```powershell
   uv run pytest -v
   uv run ruff check app tests --config pyproject.toml
   ```

---

## 5. 可直接发给 Codex 的启动提示词

```text
请严格按照项目根目录下的《CODEX_UPGRADE_PLAN.md》规范，分 Phase A → Phase B → Phase C → Phase D 四个阶段逐步实现本次升级。

执行要求：
1. 严格遵守第 1 节核心约束：保持纯 API Runner 与零构建原生前端，不引入 LangChain/LangGraph/React/CDN；所有新增数据库列必须在 app/db/database.py 中做好自动迁移；严格维护文件沙箱与工具权限边界。
2. 每完成一个 Phase：
   - 编写并运行该 Phase 对应的 pytest 单元测试（Mock LLM，不依赖真实 API Key）；
   - 运行 `uv run pytest -v` 和 `uv run ruff check app tests --config pyproject.toml` 确认全部通过且无回归；
   - 简要汇报该 Phase 的改动文件、测试结果，再继续下一个 Phase。
3. 前端复用 app/static/circlechat.css 和 app/static/icons.svg 中已有的样式（.mention-pop, .stylepick, .swatch, .term, .tadd, .tdel, .packs, .pack 等）与图标，严禁未转义的 innerHTML 拼接。
```
