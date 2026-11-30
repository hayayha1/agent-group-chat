# Multi-Agent 工作台 · CircleChat UI

一个直接使用 OpenAI 兼容 API 的多 Agent 工作台。总管家负责拆解与汇总，画师、研究员和执行官在隔离的任务上下文中协作。核心功能不依赖外部 Agent CLI 或 Docker；可按需启用 Docker 执行沙箱。

## 启动

需要 Python 3.11+ 与 [uv](https://docs.astral.sh/uv/)。在项目目录执行：

```powershell
uv sync
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000>，点击左下角 **模型与团队设置**，为需要使用的成员填写 API 地址、密钥与对话模型名称。画师的 **独立生图接口** 可单独填写地址、密钥和图片模型名称，与对话接口完全分开，不要求同一家服务同时支持聊天和生图。密钥输入留空保留原值，勾选清除则使用默认值。

全局默认配置可复制 `.env.example` 为 `.env` 后填写，修改全局配置需要重启。Agent 的界面配置保存后立即生效。独立配置留空则使用全局值，空密钥输入保留原密钥，勾选清除则恢复全局密钥。本地 Ollama/vLLM 等无需真实密钥的兼容服务可以填入 `local`。

```dotenv
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_API_KEY=你的密钥
OPENAI_MODEL=你的对话模型
IMAGE_MODEL=你的图片模型
```

模型连接默认不继承系统 `HTTP_PROXY` / `HTTPS_PROXY`，避免启动环境中的无效代理导致 `Connection error`。需要代理时可在 `.env` 中设置 `LLM_PROXY=http://127.0.0.1:7890`，或用 `LLM_TRUST_ENV=true` 显式启用系统代理；修改后重启服务。API 地址需包含兼容 API 的路径（此服务使用 `https://api.api2cn.com/v1`）。

若当前环境限制 uv 默认缓存位置，可将命令写为 `uv --cache-dir .uv-cache sync` / `uv --cache-dir .uv-cache run ...`。

## 自定义成员、会话与文件

- 「模型与团队设置」→「新建 Agent」：配置名称、职责、角色指令、独立模型/API 和工具权限。自定义 Agent 可使用名称或生成的 id 进行 @；删除后退出所有会话、停止关联的未完成请求、清除密钥，保留历史消息。内置四位成员保留，可在新会话中不选择。
- 「新建项目」可选择成员、默认接话对象、会话指令及是否允许联网。`@所有人` 只通知当前会话成员；不加 @ 延续该会话的接话对象。总管家也只能向本会话成员派单。
- 输入框上方「上传文件」：每条消息最多 10 个附件，单文件最多 20MB。可直接发送或附带问题，成员通过 `read_file` 读取真实资料；附件按会话绑定并支持下载。UTF-8 文本、带文本层的 PDF 和 DOCX 可提取文字；扫描 PDF 需先 OCR，其他二进制文件支持保存与下载。
- `read_file` 支持本机绝对路径（如 `D:/资料/报告.pdf`）和工作区相对路径。`offset` / `limit` 以字符为单位分段读取，单段最多 100,000 字符。读取受 Agent 工具白名单控制；`write_file` 继续仅能写工作区。Windows 网络共享、设备及数据流路径不支持。
- 「联网搜索设置」可选择 Bing RSS、Tavily、Serper 或 SearXNG，保存密钥并测试已保存配置；立即生效且重启保留。Bing RSS 无需密钥。发送前开启「联网搜索」，本轮会要求实际搜索并附来源。发送成功后联网按钮自动复位，避免影响下一条消息；创建目录等纯本地操作不会因为按钮开启而强制联网，`/compact` 也不会进入搜索流程。会话关闭联网时，搜索和网页抓取工具都会禁用。
- 重复调用保护参考 DeerFlow 的调用/结果指纹策略：同参数、同结果重复 3 次提醒调整策略，达到 5 次后阻止继续重复执行并将任务标为未完成；最近 20 次结果为检测窗口。调用 id、JSON 键顺序不影响判定，结果改变视为有进展，审批恢复或重启也保留当前任务的预算。

UI 与交互参考基线：[CircleChat 1b54f848](https://github.com/tashfeenahmed/circlechat/commit/1b54f8484fe4d42fa21faffa6131dee9b717b6a7) 的成员和新会话选择，以及 [DeerFlow](https://github.com/bytedance/deer-flow) 的循环检测、文件处理和上传流程；在现有 API Runner 上实现，不引入参考项目运行时。

## 使用

- 默认与总管家交互，例如“请并行生成一张未来城市概念图、检索今日 AI 新闻，并运行 nvidia-smi 检查 GPU”。是否拆分及如何拆分由真实模型决定。
- 点击左侧成员快捷输入 `@artist`、`@researcher` 或 `@ops`，直接派发一个独立任务。
- 所有成员的简单问候、概念解释和普通文字问答默认走直接对话，不因点名研究员、画师或执行官而进入看板。直接对话不开放工具、规划和派单；只有明确要求检索实时资料、生成产物或执行操作时才进入工作流程。复杂任务通过 `plan_steps` 建立便签步骤，或由总管家派单预设步骤；每完成一步调用 `update_step` 实时勾选。简单执行（如创建文件夹、读取文件）走直接工具循环，不规划、不派单、不进看板；较复杂的多阶段任务保留步骤和依赖调度，未勾完的清单不会被标为成功。点击便签可查看完整记录与产物。
- 高风险工具在群聊展示具体参数，点击同意或拒绝后继续执行；拒绝也会回传给模型，供其正常收尾。
- `@所有人` / `@all` 并发点名所有成员（包括总管家），每位成员在隔离上下文中独立回答并直接显示自己的消息，不由总管家代答或再追加第五条汇总。普通 `dispatch_subtasks` 工作流仍保持子任务日志不进群聊、总管家统一汇总。支持 `@所有人你好`、大小写不敏感的 `@ALL`，也可同时 `@artist @researcher` 点名。
- 左上角创建或切换项目。不同项目隔离聊天、任务与记忆；每个项目默认最多同时处理 5 个主请求。已有任务等待审批时也能发送新需求；达到上限返回 HTTP 429。每个请求的流式消息、审批、子任务与汇总均按 task_id 绑定。
- 输入 `/compact` 或点击对话顶部的摘要按钮可手动压缩历史。
- `remember` / `recall` 只访问当前项目、当前 Agent 的显式记忆，界面可查看与删除。
- 用户消息支持复制、编辑和撤回：鼠标移到消息下方使用图标按钮，悬停显示说明，手机端直接显示。编辑保留原消息位置并重新回答；撤回会停止关联的未完成请求和审批，旧回复不再进入后续上下文，已执行的外部操作不会回滚。修改已压缩过的消息会清空旧摘要，后续按有效消息重新生成。
- 项目列表的垃圾桶图标用于删除项目对话，确认后停止未完成请求并删除消息、任务、审批、记忆和会话授权；其他项目和工作区文件保留。删除最后一个项目会创建空白项目，多标签页自动同步，重启不会恢复已删除项目。
- 接话对象按项目保存：`@所有人` 后不加 @ 仍由所有人回答，`@某成员` 后不加 @ 仍由该成员回答。输入框上方会显示当前接话对象。跟进消息只携带该成员先前被点名的相关对话和自己的回答，不携带其他成员回复；内部委派子任务继续使用隔离任务上下文。
- `/docs` 提供 API 文档；`/api/health` 用于健康检查。

## 工具调用与本机导出

- 计划用于组织步骤，不再作为业务工具执行的硬性前置权限；已有计划仍按实际完成情况验收。仅明确的问候、概念解释等使用无工具对话。未命中固定关键词的表达仍保留已授权业务工具，避免把未知意图误报成权限拒绝。导出/转换 CSV、Excel、查找 GitHub 项目均视为真实操作；补充文件名、目录名时继承上一条尚待确认的请求。
- `write_file` 继续只写工作区。用户指定本机绝对路径时使用 `write_local_file`，默认需审批，允许覆盖目标文件；父目录须存在，内容上限 1MB，支持 UTF-8 和带 BOM 的 UTF-8（Excel CSV 推荐后者）。写入采用临时文件替换并核实字节。Docker 模式仍禁止主机工作区外写入。
- 选择 Tavily 后，`web_search` 使用 Tavily Search API，`web_fetch` 使用 Tavily Extract 获取正文。代理 fake-DNS 返回 198.18/15 地址时只允许远程 Extract，不直接连接该地址；私有地址、localhost 等仍然拒绝。API 密钥仅保存在本地被忽略的数据库中，不经查询接口回显。

## 执行速度与调度

调度参考 DeerFlow lead agent 的 [默认直接执行策略](https://github.com/bytedance/deer-flow/blob/main/backend/packages/harness/deerflow/agents/lead_agent/prompt.py)：少量工具可完成的操作直接处理，只有明确的专业、上下文隔离或并行收益才委派。当前运行时仍是本项目的 API Runner，并未直接加载 DeerFlow 官方 harness。

- `create_directory` 一次接受最多 20 个路径，使用本机文件接口创建并核实，已有目录保持不变，不覆盖同名文件。仍按成员权限审批；Docker 模式只允许工作区路径。`list_directory` 可直接查看本机目录，避免 Shell 探测。
- 模型预先获得实际操作系统、Shell、工作区、用户目录和 Windows 重定向后的桌面路径。Shell 保留必要的用户路径变量，模型密钥等环境变量仍不传入子进程。
- 用户没给出文件夹名称时应直接询问，不先搜索资料或探测多个操作系统。简单操作不在发送前同步进行摘要压缩，保留已有摘要和原文；复杂任务与手动 `/compact` 仍可压缩。
- 任务日志记录 `model_timing`（每轮耗时和首次正文时间），可区分模型请求开销与实际工具执行。单一目录创建在工具返回 verified=true 后直接显示真实结果（审批恢复也适用），无需第二轮模型总结；有额外交付要求的任务保留模型汇总。其他直接工具通常需要“选择工具 + 汇报结果”两次请求，实际延迟受所用服务商影响。

## 设计与权限边界

子任务的初始模型输入始终只有自己的系统指令、本次任务与显式前置结果。只有总管家会获得当前项目主对话的摘要与保留原文。新增未压缩主对话超过 24 条或 24,000 字符时，自动将较早内容与旧摘要合并，默认保留最近 10 条原文。摘要及边界 id 存在 Room 中，重启后继续使用；原始消息不删除。摘要失败不会推进失败批次的边界或静默丢弃历史，会使用已成功保存的摘要与未压缩原文。长历史分批压缩。可用 `COMPACT_MODEL` 指定轻量模型，默认使用总管家模型。子任务不会收到摘要或群聊历史。

`dispatch_subtasks` 仅总管家可用。每批最多 20 个任务；可显式设置 `id`，`depends_on` 引用同批次 id，未设置 id 时使用 `"0"`、`"1"` 等索引。执行前校验依赖图，有依赖任务等待前置完成并接收结果；前置失败则跳过。模型请求由全局并发池限流，429、5xx 和连接超时会退避重试，已开始输出的流不会自动重放。

所有工具经过白名单、参数结构与 `allow/ask/block` 策略检查。在成员设置中可选择以下权限档位；权限降级与工具白名单修改会作用于尚在运行的任务的后续工具调用。禁止策略、白名单、直接对话禁用工具及文件路径边界始终有效。

| 权限 | 行为 |
|---|---|
| Ask for approval | 风险工具逐次由用户批准；常规低风险工具允许执行 |
| Approve for me | 自动放行明确的只读命令（如 `pwd`、`whoami`、`nvidia-smi`）；不确定或高风险命令仍询问 |
| Full access | 已授权工具自动执行，包括 Shell；不会放开未授权工具或禁止策略 |

旧配置的 `autonomy` 仍兼容；未选择新档位时保留旧 `ask_first` 的逐工具询问行为。自动审查的主机只读程序从可信位置解析为绝对路径，排除工作区内同名程序，不使用任意 Shell 拼接。

审批卡可勾选“本次对话内，该成员的同类操作不再询问”。授权严格绑定当前项目、Agent 和工具名称，持久保存在 SQLite，同项目同成员已有的同类待审批操作也会继续；不会跨项目或跨成员生效。Shell 类型授权包含后续不同命令，请按卡片说明选择。在设置中的“本次对话免审批”可查看并撤销，撤销后后续调用按当前权限重新判断。拒绝操作不会创建授权。

`read_file`、`write_file`、图片落盘与产物下载均检查解析后的路径位于 `workspace/`，包括拒绝普通路径穿越、指向外部的符号链接和 Windows 设备路径。网页读取拒绝本机、内网和保留地址，并逐跳检查重定向；自托管时仍建议结合出站网络限制防御 DNS 重绑定。搜索支持 Bing RSS、Tavily、Serper 与自托管 SearXNG，统一返回来源、标题和摘要；Bing RSS 为默认项。Tavily、Serper 需要配置独立搜索密钥，SearXNG 需在服务端启用 JSON 输出。实际可用性仍取决于网络和搜索服务。

默认 `SHELL_SANDBOX_MODE=host`：Shell 经审批后以服务用户身份执行，工作目录为 `workspace/`，可访问该用户可访问的主机资源。可切换到 `docker`，通过参数数组启动临时容器，仅挂载工作目录，关闭网络，使用只读根目录、临时 `/tmp`、cap-drop、no-new-privileges、1GB 内存、1 CPU 与 128 进程限制；命令不会由主机 Shell 拼接执行。Docker 未安装或服务未启动会明确报错。两种模式都保留人工审批、超时终止、输出上限与清理，不传递服务 API Key。使用 Docker 模式需要本机安装并启动 Docker，且能够使用所配置的镜像。

总管家的共享文件调度约定要求：修改同一批文件的子任务通过 `depends_on` 串行，不并行改同一组文件。`read_file`、`write_file` 和图片落盘还使用同一套按解析后目标路径（Windows 大小写规范化）的进程内 `asyncio.Lock`；相同路径或路径别名互斥，不同文件可并发。取消请求时会等实际 I/O 线程结束再释放锁。锁只保护一次读或写，完整读改写流程仍依赖任务先后关系。

数据库使用 SQLite WAL。待审批快照、剩余工具调用、步数与 token 用量会保存。刷新页面或服务重启后可恢复待审批任务，并继续依赖调度与最终汇总。若服务在已批准操作执行期间中断，该任务标记失败、结果未知，不会自动重放高风险操作。普通 `allow` 工具在工具执行与检查点保存之间异常退出时可能重试。

前端复用 CircleChat 的原始样式、SVG 图标和 Agent 头像，并提供浅色导航轨、会话列表、蓝色消息气泡、任务视图与移动端底部导航。原始文件与许可见 `third_party/NOTICE.md`。前端无构建步骤、无 CDN 依赖，使用本地 markdown-it 和 KaTeX 排版：支持段落、换行、标题、连续编号和嵌套列表、表格、代码、链接、图片，以及 `\(...\)`、`\[...\]`、`$...$`、`$$...$$` 公式。旧消息、流式回复及任务结果使用同一渲染器；代码中的公式示例保持原文，异常公式降级为可读文本，长公式和表格在气泡内滚动。不执行原始 HTML，公式禁用可信 HTML、外部资源与脚本能力；排版所需行内样式由 CSP 单独放行，脚本仍限定同源。产物 HTML/SVG 等以附件下载。

API Key 以明文保存在本机 SQLite / `.env`，不会经查询接口返回。请保护这些文件。远程访问必须设置 `ACCESS_TOKEN`；浏览器通过 HttpOnly cookie 登录，API 客户端可使用 `Authorization: Bearer ...`。建议在 HTTPS 反向代理后运行，设置明确的 `ALLOWED_ORIGINS`（逗号分隔，无末尾斜线）。这是单用户工作台，尚无多用户权限分层。只运行 **一个 Uvicorn worker**，避免多个调度器处理同一数据库任务。

聊天头像在消息块顶部对齐，长回复、流式回复与手机布局均保持这个位置。升级启动时会隐藏历史误建的问候和概念解释卡片，保留原始消息、结果和日志；安全的未完成误路由请求会恢复为直接回答，有高风险执行或审批记录的请求不会自动重放。

## 升级与服务配置

启动时会为旧 SQLite 的 `tasks`、`agents`、`rooms` 自动补齐新增列，保留已有消息、审批快照和模型密钥。内置成员只追加一次步骤指令和新工具，不覆盖自定义角色或已有模型设置。升级前建议备份 `data/workbench.db`（运行中的 WAL 数据库应使用 SQLite backup 方式）。

兼容部分服务商将 [DeepSeek DSML 工具协议](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/blob/main/encoding/README.md)放入正文的响应：完整调用会转为标准工具调用并经过原有权限、参数校验和审批，流式消息不显示原始协议。支持单/双竖线及 `calls`、`function_calls`、`tool_calls` 外层格式；代码块中的协议示例不会执行。不完整协议最多请求模型修正一次，仍无效则将任务标为失败。启动时可恢复此前误存为完成、且保留完整检查点的主请求，已完成的工具不会重放；缺少安全恢复条件的旧请求改为失败提示。

除界面中的各成员生图设置外，下列服务配置写入 `.env` 后重启生效：

| 配置 | 默认值 / 用途 |
|---|---|
| `IMAGE_PROVIDER` | `openai`（Images API）或 `http_json`（自定义 POST JSON） |
| `IMAGE_BASE_URL` / `IMAGE_API_KEY` | 可选全局生图配置 |
| `IMAGE_HTTP_URL` | 自定义接口完整地址；留空使用生图 base URL 后接 `/images/generations` |
| `IMAGE_HTTP_BODY` | JSON 请求模板，只替换字符串中的 `{prompt}` 和 `{model}` |
| `IMAGE_HTTP_RESULT_PATH` | 默认 `data.0`，支持 `output.0.url` 等点路径 |
| `SEARCH_PROVIDER` | `bing_rss` / `tavily` / `serper` / `searxng` |
| `SEARCH_API_KEY` | Tavily / Serper 的独立密钥 |
| `SEARXNG_URL` | 自托管实例的基础地址，可使用管理员配置的内网实例 |
| `COMPACT_TRIGGER_MESSAGES` / `COMPACT_TRIGGER_CHARS` | `24` / `24000`，任一阈值触发自动摘要 |
| `KEEP_RECENT_MESSAGES` / `COMPACT_MODEL` | 保留 `10` 条原文 / 可选摘要模型 |
| `MAX_CONCURRENT_ROOM_RUNS` | `5`，每房间同时活跃的主请求上限 |
| `SHELL_SANDBOX_MODE` / `SHELL_DOCKER_IMAGE` | `host` / `python:3.12-slim` |

生图地址和密钥分别按“Agent 独立生图设置 → 全局生图设置 → Agent 对话设置 → 全局对话设置”回退。OpenAI 模式支持 base64 落盘或返回图片 URL；自定义 JSON 接口响应选中的对象须含 `url` / `b64_json`，也可直接选中 URL 字符串。返回 URL 时不会向图片链接发送接口密钥。

自定义 JSON 示例（仅为模板，不会自动请求此地址）：

```dotenv
IMAGE_PROVIDER=http_json
IMAGE_HTTP_URL=https://image-provider.example/render
IMAGE_HTTP_BODY={"input":{"text":"{prompt}"},"engine":"{model}"}
IMAGE_HTTP_RESULT_PATH=output.0.url
```

搜索接口依据官方文档适配：[Tavily Search](https://docs.tavily.com/documentation/api-reference/endpoint/search)、[Serper](https://serper.dev/)、[SearXNG Search API](https://docs.searxng.org/dev/search_api.html)。搜索密钥及生图密钥不会经配置查询接口回显。

## 验证

`CODEX_NEXT_STAGE_PLAN.md` 的四阶段能力已实现：

- 「需要你」汇总所有项目的待审批与待澄清；在团队设置里可主动开启浏览器桌面通知。每位 Agent 可配置低/中/高思考强度，服务商不支持时自动重试一次并省略该参数。
- System Prompt 保持静态，房间成员、环境和规范作为独立背景消息提供。复杂任务默认最多 60 步（`MAX_WORKFLOW_STEPS`），普通任务仍为 24 步；没有累计 Token 上限。
- 长任务先折叠早期大输出，再按需生成进展摘要，保留目标和完整工具调用配对。默认 120000 字符触发，可用 `IN_RUN_COMPACT_TRIGGER_CHARS`、`IN_RUN_KEEP_RECENT_MESSAGES` 调整。
- `read_file` 默认显示行号，支持 `start_line` / `end_line`；旧 `offset` / `limit` 仍可用。`apply_patch` 支持 Unified Diff 和 Codex 多文件补丁，先校验全部文件，再写盘；修改和删除已有文件前必须先读取。验收支持 `tests_passed:<完整命令>`。
- 在「当前会话配置」中绑定已有本地项目目录后，原生写文件/补丁工具仅在该目录内操作；Shell 的 `cwd` 可选项目内子目录，主机 Shell 的系统权限仍遵循原有授权。Docker 模式使用默认工作区。
- 绑定 Git 仓库后，顶栏 Git 图标可查看变更、创建快照及确认回滚。快照包含已跟踪和未忽略的新文件，使用独立临时索引，不修改用户暂存区或 HEAD；回滚前自动保存保护快照。仓库有未完成任务时须先用 `@Agent 停止`。
- 技能支持应用目录 `skills/<name>/SKILL.md` 和项目目录 `.skills/<name>/SKILL.md`，文件使用 YAML frontmatter 的 `name`、`description`。平时只提供目录，`load_skill` 按需加载全文；输入区「技能」可插入 `/skill-name` 显式使用。
- 顶栏时钟图标进入自动化：支持固定间隔（至少 15 秒）或五段 Cron，以及 Webhook。Cron 默认按 `Asia/Taipei` 调度，可配置 `TRIGGER_TIMEZONE`。正常结果以 `[NO_ACTION]` 或 `[OK_QUIET]` 开头时只记录巡检日志，异常会进入群聊，审批与澄清照常显示。
- Webhook 地址为 `POST /api/hooks/<trigger-id>`，须带独立 `X-Trigger-Secret` 请求头和 JSON 数据（最多 64KB）。密钥仅在创建时显示一次，查询不回显；提示词用 `{payload}` 引用入站数据。所有触发任务遵守 Agent 工具白名单与审批，不会自动获得额外权限。

本次 `CODEX_UPGRADE_PLAN.md` 的四阶段升级已实现：

- 文件工具支持 `str_replace`、追加写入、已有文件读后写保护，以及有扫描上限的 `glob` / `grep`。
- 过长工具输出自动存入工作区 `.tool_artifacts/`，模型只接收摘要和完整结果路径。可用 `MAX_TOOL_RESULT_CHARS` 调整默认 20000 字符预算。运行期间继续统计 Token 用量，不设置累计 Token 上限。
- 步骤支持 `blocked` / `waiting` 和原因；模型提前结束时最多提醒两次。子任务默认隔离上下文，可选 `context_mode: snapshot`，并回传真实工具凭据与验收结果；自然语言验收标准标记为 `UNVERIFIED`。
- `ask_clarification` 会暂停任务，回答后继续；`view_image` 支持 PNG/JPEG/WebP/GIF（最大 10MB），需要模型支持视觉，图片 Base64 不进入持久化检查点。
- 输入框支持光标处 `@` 自动补全及键盘选择；发送 `@agent 停止` 可停止该成员在当前会话中的未完成任务，`@所有人 停止` 停止全部成员；私聊可直接发送「停止」。停止指令无需模型调用、不受并发名额限制，也不改变接话对象。停止不回滚已完成的文件操作。
- 新建 Agent 可选六套角色模板、内置或文字头像、八种气泡配色。点击输入区或消息旁的「查看执行过程」可进入任务详情，顶部显示实时终端与彩色文件 Diff；主任务可继续进入子任务详情。Shell 调用才产生终端输出，str_replace 才产生文件 Diff。

升级时自动补齐 SQLite 表字段，保留原有历史记录与配置。更新代码后重启后端并刷新页面即可使用。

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
python tests/upgrade_browser_smoke.py
python tests/core_upgrade_browser_smoke.py
python tests/next_stage_browser_smoke.py
python tests/chat_browser_smoke.py
python tests/conversation_browser_smoke.py
python tests/room_browser_smoke.py
python tests/math_browser_smoke.py
python tests/dynamic_browser_smoke.py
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

实现参考了本地 CircleChat（`D:/projects/multi-agent`）的群聊、审批和任务板交互，以及 DeerFlow（`D:/apps/deerflow`）的隔离子任务、独立步骤记录和检查点设计；本项目重新实现了轻量 API Runner；前端复用并适配 CircleChat 的样式、图标与头像，保留 AGPL-3.0-only 许可声明；未使用参考项目的运行时。Phase 1、Phase 2 已实现，Phase 3 的多项目和显式长期记忆已包含，自动摘要压缩、本次升级计划的任务清单、所有人派单、同房间并发、独立生图、多搜索源与可选 Docker 沙箱均已实现。
