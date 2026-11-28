# Multi-Agent 工作台 · CircleChat UI

一个直接使用 OpenAI 兼容 API 的多 Agent 工作台。总管家负责拆解与汇总，画师、研究员和执行官在隔离的任务上下文中协作。不依赖外部 Agent CLI 或 Docker。

## 启动

需要 Python 3.11+ 与 [uv](https://docs.astral.sh/uv/)。在项目目录执行：

```powershell
uv sync
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000>，点击左下角 **模型与团队设置**，为需要使用的成员填写 API 地址、密钥与对话模型名称。画师的 **图片模型名称** 独立于对话模型，所选接口需要同时支持聊天与图片 API；也可以单独配置画师的 API 地址。

全局默认配置可复制 `.env.example` 为 `.env` 后填写，修改全局配置需要重启。Agent 的界面配置保存后立即生效。独立配置留空则使用全局值，空密钥输入保留原密钥，勾选清除则恢复全局密钥。本地 Ollama/vLLM 等无需真实密钥的兼容服务可以填入 `local`。

```dotenv
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_API_KEY=你的密钥
OPENAI_MODEL=你的对话模型
IMAGE_MODEL=你的图片模型
```

模型连接默认不继承系统 `HTTP_PROXY` / `HTTPS_PROXY`，避免启动环境中的无效代理导致 `Connection error`。需要代理时可在 `.env` 中设置 `LLM_PROXY=http://127.0.0.1:7890`，或用 `LLM_TRUST_ENV=true` 显式启用系统代理；修改后重启服务。API 地址需包含兼容 API 的路径（此服务使用 `https://api.api2cn.com/v1`）。

若当前环境限制 uv 默认缓存位置，可将命令写为 `uv --cache-dir .uv-cache sync` / `uv --cache-dir .uv-cache run ...`。

## 使用

- 默认与总管家交互，例如“请并行生成一张未来城市概念图、检索今日 AI 新闻，并运行 nvidia-smi 检查 GPU”。是否拆分及如何拆分由真实模型决定。
- 点击左侧成员快捷输入 `@artist`、`@researcher` 或 `@ops`，直接派发一个独立任务。
- 右侧显示任务状态，点击卡片查看执行记录与结果。子任务的过程输出不会进入群聊。
- 高风险工具在群聊展示具体参数，点击同意或拒绝后继续执行；拒绝也会回传给模型，供其正常收尾。
- 左上角创建或切换项目。不同项目隔离聊天、任务与记忆；每个项目同时处理一个主请求，不同项目可并行。
- `remember` / `recall` 只访问当前项目、当前 Agent 的显式记忆，界面可查看与删除。
- `/docs` 提供 API 文档；`/api/health` 用于健康检查。

## 设计与权限边界

子任务的初始模型输入始终只有自己的系统指令、本次任务与显式前置结果。只有总管家会获得当前项目最近 20 条用户消息和最终答复（每条最多 12,000 字符）。目前采用有界历史窗口，尚未实现可选 Phase 3 的模型自动摘要压缩。

`dispatch_subtasks` 仅总管家可用。每批最多 20 个任务；可显式设置 `id`，`depends_on` 引用同批次 id，未设置 id 时使用 `"0"`、`"1"` 等索引。执行前校验依赖图，有依赖任务等待前置完成并接收结果；前置失败则跳过。模型请求由全局并发池限流，429、5xx 和连接超时会退避重试，已开始输出的流不会自动重放。

所有工具经过白名单、参数结构与 `allow/ask/block` 策略检查。`ask_first` 为所有工具增加审批；其他自主级别仍不能绕过高风险工具审批。修改工具默认策略在 `app/tools/builtin.py`；`block` 即使已经批准也不能绕过。

`read_file`、`write_file`、图片落盘与产物下载均检查解析后的路径位于 `workspace/`，包括拒绝普通路径穿越、指向外部的符号链接和 Windows 设备路径。网页读取拒绝本机、内网和保留地址，并逐跳检查重定向；自托管时仍建议结合出站网络限制防御 DNS 重绑定。搜索使用公共 Bing RSS，结果可用性受网络和搜索服务影响。

**Shell 是经审批的主机命令执行，并非操作系统级沙箱。** 它以服务用户身份运行，仅将工作目录设为 `workspace/`，可访问该用户可访问的其他资源。工具只传递基本运行环境，不传递服务 API Key，设置超时并限制日志大小。不可信多人环境应使用专门低权限服务账户及主机隔离。

数据库使用 SQLite WAL。待审批快照、剩余工具调用、步数与 token 用量会保存。刷新页面或服务重启后可恢复待审批任务，并继续依赖调度与最终汇总。若服务在已批准操作执行期间中断，该任务标记失败、结果未知，不会自动重放高风险操作。普通 `allow` 工具在工具执行与检查点保存之间异常退出时可能重试。

前端复用 CircleChat 的原始样式、SVG 图标和 Agent 头像，并提供浅色导航轨、会话列表、蓝色消息气泡、任务视图与移动端底部导航。原始文件与许可见 `third_party/NOTICE.md` 和 `third_party/CircleChat-LICENSE.txt`。前端无构建步骤、无 CDN 依赖，使用原生 CSS、WebSocket 和安全的基础 Markdown 渲染（段落、标题、列表、粗体、代码、链接、图片；不执行原始 HTML）。产物 HTML/SVG 等以附件下载。

API Key 以明文保存在本机 SQLite / `.env`，不会经查询接口返回。请保护这些文件。远程访问必须设置 `ACCESS_TOKEN`；浏览器通过 HttpOnly cookie 登录，API 客户端可使用 `Authorization: Bearer ...`。建议在 HTTPS 反向代理后运行，设置明确的 `ALLOWED_ORIGINS`（逗号分隔，无末尾斜线）。这是单用户工作台，尚无多用户权限分层。只运行 **一个 Uvicorn worker**，避免多个调度器处理同一数据库任务。

## 验证

```powershell
uv run pytest -v
uv run ruff check app tests --config pyproject.toml
```

测试使用 Mock 模型，不需要真实 API Key。覆盖权限与参数校验、文件边界、并发池、SDK 流式组装与重试、审批同意/拒绝、多个工具调用恢复、并发隔离、依赖图校验、稳定子任务 id、重启恢复、API、访问口令和 WebSocket。

浏览器检查使用独立的模拟模型与模拟 Shell，不产生模型费用或实际执行 GPU 命令：

```powershell
# 终端 1
uv run uvicorn tests.demo_server:app --host 127.0.0.1 --port 8766
# 终端 2（需要另行安装 Playwright 及 Chromium）
python tests/browser_smoke.py
```

截图在 `artifacts/`。真实模型、生图和公网搜索需要用户配置服务后联调，Mock 验证不代表真实供应商已验证。

## 目录与参考

- `app/db/`：持久化、种子成员与数据模型
- `app/llm/`：兼容模型流式客户端、全局并发池与重试
- `app/tools/`：权限网关、基础工具、派单工具
- `app/runtime/`：Runner、审批检查点与依赖调度
- `app/ws/`：房间事件与慢连接保护
- `app/static/`：三栏界面、模型设置与产物展示
- `tests/`：后端测试与独立浏览器检查
- `CODEX_PLAN.md`：用户提供的原始实施计划

实现参考了本地 CircleChat（`D:/projects/multi-agent`）的群聊、审批和任务板交互，以及 DeerFlow（`D:/apps/deerflow`）的隔离子任务、独立步骤记录和检查点设计；本项目重新实现了轻量 API Runner；前端复用并适配 CircleChat 的样式、图标与头像，保留 AGPL-3.0-only 许可声明；未使用参考项目的运行时。Phase 1、Phase 2 已实现，Phase 3 的多项目和显式长期记忆已包含，自动摘要压缩可继续扩展。
