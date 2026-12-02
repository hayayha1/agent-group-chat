import asyncio
import base64
import ipaddress
import os
import re
import socket
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from app.db.models import Memory
from app.tools.gateway import Tool
from app.tools.search import SearchClient
from app.tools.shell import ShellRunner
from app.tools.documents import read_document
from app.tools.file_operations import FileOperations, normalized
from app.tools.images import image_payload
from app.tools.scope import workspace_scope, bound_scope


def object_schema(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": required or list(properties),
        "additionalProperties": False,
    }


TEXT = {"type": "string"}


class Builtins(FileOperations):
    def __init__(self, settings, client, db=None):
        self.settings, self.client, self.db = settings, client, db
        self.default_root = settings.workspace_dir.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.file_locks = {}

    @property
    def root(self):
        path = Path(workspace_scope.get() or self.default_root).resolve()
        if bound_scope.get() and not path.is_dir():
            raise PermissionError("绑定项目目录已不存在，请重新配置会话目录")
        return path

    def file_url(self, path, context):
        prefix = (
            f"/api/rooms/{context['room_id']}/files/"
            if bound_scope.get() and context.get("room_id")
            else "/api/files/"
        )
        return prefix + path.relative_to(self.root).as_posix()

    def file_lock(self, path):
        return self.file_locks.setdefault(os.path.normcase(str(path)), asyncio.Lock())

    async def view_image(self, args, _):
        path = self.local_path(args["path"])
        return await self.file_io(path, lambda: image_payload(path))

    async def ask_clarification(self, args, _):
        if not args.get("allow_custom", True) and not args.get("options"):
            raise ValueError("关闭自定义回答时至少提供一个选项")
        return {"_clarification": True, **args}

    async def file_io(self, path, operation):
        async with self.file_lock(path):
            worker = asyncio.create_task(asyncio.to_thread(operation))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # A thread cannot be cancelled; keep the lock until its I/O really stops.
                await worker
                raise

    def path(self, value):
        path = (self.root / value).resolve()
        if not path.is_relative_to(self.root):
            raise PermissionError("文件路径超出工作区")
        # Reject Windows device names and alternate data streams.
        reserved = getattr(
            os.path,
            "isreserved",
            lambda value: any(
                part.split(".")[0].upper()
                in {
                    "CON",
                    "PRN",
                    "AUX",
                    "NUL",
                    *[f"COM{i}" for i in range(1, 10)],
                    *[f"LPT{i}" for i in range(1, 10)],
                }
                for part in path.parts
            ),
        )
        if os.name == "nt" and (":" in str(path.relative_to(self.root)) or reserved(str(path))):
            raise PermissionError("不支持设备路径或数据流")
        return path

    async def _read_single_file(self, raw_path, args, context):
        path = self.local_path(raw_path)
        offset, limit = args.get("offset", 0), args.get("limit", 100000)
        try:
            result = await self.file_io(
                path,
                lambda: read_document(
                    path,
                    offset,
                    limit,
                    start_line=args.get("start_line"),
                    end_line=args.get("end_line"),
                    line_numbers=args.get("line_numbers", "offset" not in args),
                ),
            )
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"文件 `{path.name}` 为非纯文本或二进制格式（{exc}）。请改用 `run_shell` 调用 Python（如 openpyxl/pandas/pypdf）读取，或用 `view_image` 查看图片。"
            ) from exc
        reads = context.setdefault("read_paths", [])
        if normalized(path) not in reads:
            reads.append(normalized(path))
        return result

    async def read_file(self, args, context):
        paths = args.get("paths")
        if paths:
            if not isinstance(paths, list) or not 1 <= len(paths) <= 10:
                raise ValueError("paths 必须为 1–10 个文件路径的数组")
            results = await asyncio.gather(
                *(self._read_single_file(p, args, context) for p in paths),
                return_exceptions=True,
            )
            items = []
            for raw_p, res in zip(paths, results):
                if isinstance(res, Exception):
                    items.append({"path": raw_p, "error": str(res)})
                elif isinstance(res, dict):
                    items.append({"path": raw_p, **res})
                else:
                    items.append({"path": raw_p, "content": res})
            return {"files": items}
        if not args.get("path"):
            raise ValueError("请提供 path 或 paths")
        return await self._read_single_file(args["path"], args, context)

    def local_path(self, value):
        target = Path(value).expanduser()
        # Relative paths retain workspace meaning; absolute local paths can be read directly.
        path = target.resolve() if target.is_absolute() else self.path(value)
        if os.name == "nt" and (
            str(path).startswith("\\\\")
            or ":" in str(path)[2:]
            or getattr(os.path, "isreserved", lambda _: False)(str(path))
        ):
            raise PermissionError("不支持网络共享、设备路径或数据流")
        return path

    async def list_directory(self, args, _):
        path = self.local_path(args["path"])

        def listing():
            from itertools import islice

            entries = list(islice(path.iterdir(), 201))
            return {
                "path": str(path),
                "entries": [{"name": p.name, "is_directory": p.is_dir()} for p in entries[:200]],
                "truncated": len(entries) > 200,
            }

        return await self.file_io(path, listing)

    async def create_directory(self, args, _):
        paths = list(dict.fromkeys(self.local_path(value) for value in args["paths"]))
        for path in paths:
            if bound_scope.get():
                self.path(str(path))
            if self.settings.shell_sandbox_mode == "docker" and not path.is_relative_to(self.root):
                raise PermissionError("Docker 模式下只能在工作区创建目录")
            if path.exists() and not path.is_dir():
                raise FileExistsError(f"目标路径已有同名文件：{path}")
        results = []
        for path in paths:

            def create(target=path):
                existed = target.is_dir()
                target.mkdir(parents=True, exist_ok=True)
                if not target.is_dir():
                    raise OSError("创建后目录校验失败")
                return {
                    "path": str(target),
                    "status": "already_exists" if existed else "created",
                    "verified": True,
                }

            try:
                results.append(await self.file_io(path, create))
            except OSError as exc:
                results.append({"path": str(path), "status": "failed", "error": str(exc)})
        ok = all(row["status"] != "failed" for row in results)
        return {"ok": ok, "verified": ok, "directories": results}

    @staticmethod
    def directory_summary(result):
        if not isinstance(result, dict) or "directories" not in result:
            return None
        rows = result["directories"]
        created = sum(row.get("status") == "created" for row in rows)
        existed = sum(row.get("status") == "already_exists" for row in rows)
        failed = [row for row in rows if row.get("status") == "failed"]
        if not result.get("verified") and not failed:
            return None
        lines = [f"已创建 {created} 个文件夹" + (f"，{existed} 个文件夹已存在" if existed else "") + "。"]
        for row in rows:
            lines.append(
                "- `"
                + row["path"]
                + "`"
                + ("：失败，" + row["error"] if row.get("status") == "failed" else "")
            )
        if failed:
            lines.insert(0, "部分文件夹创建失败，请检查以下结果：")
        return ("failed" if failed else "done", "\n".join(lines))

    async def write_file(self, args, context):
        path = self.path(args["path"])
        if len(args["content"].encode()) > 1_000_000:
            raise ValueError("写入内容超过 1MB")

        def write():
            if args.get("append", False):
                if path.exists() and path.stat().st_size > 1_000_000:
                    raise ValueError("文件超过 1MB")
                content = (path.read_text(encoding="utf-8") if path.exists() else "") + args["content"]
            else:
                self.require_read(path, context)
                if path.exists() and not args.get("allow_large_overwrite", False):
                    existing_lines = len(path.read_text(encoding="utf-8", errors="replace").splitlines())
                    if existing_lines >= 100:
                        raise ValueError(
                            f"目标文件已存在且共 {existing_lines} 行（>=100 行），禁止使用 write_file 整文件重写。"
                            "请改用 str_replace 或 apply_patch 做局部修改；如确需全量重写，请显式传入 allow_large_overwrite=true。"
                        )
                content = args["content"]
            self.atomic_text(path, content)

        await self.file_io(path, write)
        return {
            "path": str(path.relative_to(self.root)),
            "url": self.file_url(path, context),
        }

    async def write_local_file(self, args, _):
        if not Path(args["path"]).expanduser().is_absolute():
            raise ValueError("write_local_file 需要明确的本机绝对路径；工作区相对路径请使用 write_file")
        path = self.local_path(args["path"])
        if bound_scope.get():
            self.path(str(path))
        if self.settings.shell_sandbox_mode == "docker" and not path.is_relative_to(self.root):
            raise PermissionError("Docker 模式不允许写入主机工作区以外路径")
        if len(args["content"].encode("utf-8")) > 1_000_000:
            raise ValueError("写入内容超过 1MB")
        encoding = args.get("encoding", "utf-8")

        def write():
            if not path.parent.is_dir():
                raise ValueError("目标父目录不存在，请先创建目录")
            import tempfile

            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding=encoding, newline="", dir=path.parent, delete=False
                ) as output:
                    temporary = Path(output.name)
                    output.write(args["content"])
                os.replace(temporary, path)
            finally:
                if temporary and temporary.exists():
                    temporary.unlink()
            return {
                "path": str(path),
                "bytes": path.stat().st_size,
                "encoding": encoding,
                "verified": path.read_bytes() == args["content"].encode(encoding),
            }

        return await self.file_io(path, write)

    async def public_url(self, url, allow_proxy_dns=False):
        parsed = urlparse(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("仅支持公共 HTTP(S) 地址")
        addresses = await asyncio.to_thread(
            socket.getaddrinfo, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
        )
        hostname = parsed.hostname.rstrip(".").lower()
        proxy_domain = (
            allow_proxy_dns
            and "." in hostname
            and not hostname.endswith((".localhost", ".local", ".internal", ".lan"))
        )
        try:
            ipaddress.ip_address(hostname)
            proxy_domain = False  # Never relax checks for literal private/reserved addresses.
        except ValueError:
            pass
        if not addresses or any(
            not (
                ipaddress.ip_address(x[4][0]).is_global
                or (proxy_domain and ipaddress.ip_address(x[4][0]) in ipaddress.ip_network("198.18.0.0/15"))
            )
            for x in addresses
        ):
            raise PermissionError("禁止访问本机、内网或保留地址")

    @staticmethod
    def clean_html(text, content_type=""):
        ct = (content_type or "").lower()
        sample = text[:512].lstrip().lower()
        if "xml" in ct or "rss" in ct or sample.startswith("<?xml") or sample.startswith("<rss"):
            return text
        if "html" not in ct and not (
            sample.startswith("<!doctype html") or "<html" in sample or "<body" in sample
        ):
            return text
        cleaned = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
        cleaned = re.sub(r"<(script|style|noscript|svg)\b[^>]*>.*?</\1>", " ", cleaned, flags=re.I | re.S)
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        cleaned = re.sub(r"[ \t\r\f\v]+", " ", cleaned)
        cleaned = re.sub(r"\n\s*\n+", "\n", cleaned)
        return cleaned.strip()

    async def _fetch_single_url(self, url):
        if self.settings.search_provider == "tavily" and self.settings.search_api_key:
            # Under proxy fake-DNS, use remote extraction rather than connecting to a reserved IP.
            await self.public_url(url, allow_proxy_dns=True)
            return await SearchClient(self.settings).extract(url)
        timeout = httpx.Timeout(12.0, connect=5.0)
        trust_env = getattr(self.settings, "web_trust_env", False)
        await self.public_url(url, allow_proxy_dns=trust_env)
        direct_err = None
        async with httpx.AsyncClient(timeout=timeout, trust_env=trust_env) as client:
            current_url = url
            try:
                for _ in range(5):
                    await self.public_url(current_url, allow_proxy_dns=trust_env)
                    async with client.stream(
                        "GET",
                        current_url,
                        headers={"User-Agent": "Mozilla/5.0 (compatible; AgentWorkbench/0.1)"},
                    ) as response:
                        if response.is_redirect:
                            current_url = str(response.url.join(response.headers["location"]))
                            continue
                        response.raise_for_status()
                        data = bytearray()
                        async for part in response.aiter_bytes():
                            data.extend(part)
                            if len(data) >= 200_000:
                                break
                        raw = data.decode("utf-8", errors="replace")
                        cleaned = self.clean_html(raw, response.headers.get("content-type", ""))
                        if len(cleaned.strip()) >= 120:
                            return {
                                "url": str(response.url),
                                "content": cleaned[:8_000],
                            }
                        break
                else:
                    raise ValueError("网页重定向次数过多")
            except (httpx.HTTPError, ValueError) as exc:
                direct_err = exc

            # Tier 3 fallback: Jina Reader handles JS-rendered pages and anti-bot blocks.
            try:
                jina_resp = await client.get(
                    f"https://r.jina.ai/{url}",
                    headers={"Accept": "text/plain", "User-Agent": "AgentWorkbench/0.1"},
                    timeout=httpx.Timeout(15.0, connect=5.0),
                )
                jina_resp.raise_for_status()
                text = (jina_resp.text or "").strip()
                if text:
                    return {
                        "url": url,
                        "content": text[:8_000],
                        "provider": "jina_reader",
                    }
            except httpx.HTTPError:
                pass
        if direct_err is not None:
            raise direct_err
        return {"url": url, "content": ""}

    async def web_fetch(self, args, _):
        urls = args.get("urls")
        if urls:
            if not isinstance(urls, list) or not 1 <= len(urls) <= 8:
                raise ValueError("urls 必须为 1–8 个 URL 的数组")
            results = await asyncio.gather(
                *(self._fetch_single_url(u) for u in urls),
                return_exceptions=True,
            )
            pages = []
            for raw_u, res in zip(urls, results):
                if isinstance(res, Exception):
                    pages.append({"url": raw_u, "error": str(res)})
                else:
                    pages.append(res)
            return {"pages": pages}
        if not args.get("url"):
            raise ValueError("请提供 url 或 urls")
        return await self._fetch_single_url(args["url"])

    async def web_search(self, args, context):
        return await SearchClient(self.settings).search(args["query"], time_range=args.get("time_range"))

    async def run_shell(self, args, context):
        return await ShellRunner(self.settings, self.root).run(
            args["command"],
            reviewed_readonly=context.get("reviewed_readonly", False),
            on_output=context.get("on_output"),
            cwd=self.path(args.get("cwd", ".")),
        )

    async def generate_image(self, args, context):
        agent = context["agent"]
        target = self.path(args.get("path") or f"output/{uuid4().hex}.png")
        image_agent = agent.model_copy(
            update={
                "base_url": agent.image_base_url or self.settings.image_base_url or agent.base_url,
                "api_key": agent.image_api_key or self.settings.image_api_key or agent.api_key,
            }
        )
        model = agent.image_model or self.settings.image_model
        async with self.client.pool.semaphore:
            if self.settings.image_provider == "http_json":
                item = await self.http_image(image_agent, model, args["prompt"])
            else:
                async with self.client.provider(image_agent) as client:
                    result = await client.images.generate(model=model, prompt=args["prompt"], n=1)
                if not result.data:
                    raise ValueError("生图接口未返回图片")
                item = result.data[0].model_dump()
        if not item.get("b64_json"):
            # Do not send provider credentials to returned image URLs.
            url = item.get("url", "")
            parsed = urlparse(url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise ValueError("生图接口未返回有效图片地址或 base64 图片")
            return {"url": url}
        data = base64.b64decode(item["b64_json"], validate=True)
        if len(data) > 20_000_000:
            raise ValueError("生成图片超过 20MB")

        def save_image():
            target.parent.mkdir(parents=True, exist_ok=True)
            return target.write_bytes(data)

        await self.file_io(target, save_image)
        return {"url": self.file_url(target, context)}

    async def http_image(self, agent, model, prompt):
        def expand(value):
            if isinstance(value, str):
                return value.replace("{model}", model).replace("{prompt}", prompt)
            if isinstance(value, dict):
                return {key: expand(item) for key, item in value.items()}
            if isinstance(value, list):
                return [expand(item) for item in value]
            return value

        base = agent.base_url or self.settings.openai_base_url
        url = self.settings.image_http_url or base.rstrip("/") + "/images/generations"
        parsed = urlparse(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("请配置有效的图片接口地址")
        key = agent.api_key or self.settings.openai_api_key
        headers = {"Authorization": "Bearer " + key} if key else {}
        async with httpx.AsyncClient(
            timeout=self.settings.request_timeout,
            trust_env=self.settings.llm_trust_env,
            proxy=self.settings.llm_proxy,
        ) as client:
            response = await client.post(url, headers=headers, json=expand(self.settings.image_http_body))
        if response.is_error:
            raise ValueError(f"生图接口返回 HTTP {response.status_code}")
        data = response.json()
        try:
            for part in self.settings.image_http_result_path.split("."):
                if part:
                    data = data[int(part)] if isinstance(data, list) else data[part]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError("图片响应路径不存在，请检查 IMAGE_HTTP_RESULT_PATH") from exc
        if isinstance(data, str):
            return {"url": data}
        if not isinstance(data, dict):
            raise ValueError("图片响应必须包含 url 或 b64_json")
        return data

    async def remember(self, args, context):
        item = self.db.save(
            Memory(room_id=context["room_id"], agent_id=context["agent"].id, content=args["content"][:4000])
        )
        return {"id": item.id}

    async def recall(self, args, context):
        return [
            m.content
            for m in self.db.list(
                Memory, Memory.room_id == context["room_id"], Memory.agent_id == context["agent"].id
            )
            if args["query"].lower() in m.content.lower()
        ][:20]

    def register(self, gateway):
        from app.runtime.skills import load_skill

        gateway.register(
            Tool(
                "load_skill",
                "按需加载已安装技能全文及参考文件目录",
                object_schema({"name": TEXT}),
                lambda args, context: load_skill(args["name"], self.root),
            )
        )
        gateway.register(
            Tool(
                "apply_patch",
                "事务性应用多文件 Unified Diff 或 Codex 补丁；修改已有文件前必须先读取",
                object_schema({"patch": {"type": "string", "maxLength": 1000000}}),
                self.apply_patch,
            )
        )
        for name, description, properties, required, policy in [
            (
                "view_image",
                "读取本地图片供视觉模型查看；不支持视觉的模型会明确提示",
                {"path": TEXT},
                None,
                "allow",
            ),
            (
                "ask_clarification",
                "需要用户选择或补充信息时暂停本次任务并展示问题卡片；同轮不执行其他工具",
                {
                    "question": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "options": {
                        "type": "array",
                        "maxItems": 8,
                        "items": {"type": "string", "minLength": 1, "maxLength": 300},
                    },
                    "allow_custom": {"type": "boolean"},
                    "context": {"type": "string", "maxLength": 5000},
                },
                ["question"],
                "allow",
            ),
            (
                "write_local_file",
                "写入明确的本机绝对路径，默认需审批，可覆盖已有文件。导出 Excel 可用 CSV 时指定 encoding=utf-8-sig。父目录须存在；工作区相对路径用 write_file。",
                {
                    "path": TEXT,
                    "content": TEXT,
                    "encoding": {"type": "string", "enum": ["utf-8", "utf-8-sig"]},
                },
                ["path", "content"],
                "ask",
            ),
            (
                "list_directory",
                "直接列出本机或工作区目录，无需 Shell。path 为绝对路径或工作区相对路径。",
                {"path": TEXT},
                None,
                "allow",
            ),
            (
                "create_directory",
                "一次创建一个或多个文件夹并核实结果；paths 为路径数组。桌面位置见运行环境，优先用此工具而不是 Shell。已有目录不重复创建，不覆盖文件。",
                {
                    "paths": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 20,
                        "items": {"type": "string", "minLength": 1, "maxLength": 4096},
                    }
                },
                None,
                "ask",
            ),
            (
                "read_file",
                "读取单个或多个本机绝对路径/工作区相对路径的文本、PDF、DOCX；多文件优先传 paths 数组并发读取",
                {
                    "path": TEXT,
                    "paths": {"type": "array", "minItems": 1, "maxItems": 10, "items": TEXT},
                    "offset": {"type": "integer", "minimum": 0, "maximum": 20000000},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                    "line_numbers": {"type": "boolean"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100000},
                },
                [],
                "allow",
            ),
            (
                "write_file",
                "写入工作区文件，覆盖前必须先 read_file；已有大文件(>=100行)请改用 str_replace 或 apply_patch，除非显式传 allow_large_overwrite=true",
                {
                    "path": TEXT,
                    "content": TEXT,
                    "append": {"type": "boolean"},
                    "allow_large_overwrite": {"type": "boolean"},
                },
                ["path", "content"],
                "allow",
            ),
            (
                "str_replace",
                "精确修改工作区已有文件；必须先 read_file",
                {
                    "path": TEXT,
                    "old_str": {"type": "string", "minLength": 1},
                    "new_str": TEXT,
                    "replace_all": {"type": "boolean"},
                },
                ["path", "old_str", "new_str"],
                "allow",
            ),
            (
                "glob",
                "按通配符查找本地文件，跳过依赖和版本目录",
                {
                    "pattern": TEXT,
                    "path": TEXT,
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 500},
                },
                ["pattern"],
                "allow",
            ),
            (
                "grep",
                "按正则检索本地文本，返回路径、行号和片段；受扫描预算限制",
                {
                    "pattern": {"type": "string", "maxLength": 2000},
                    "path": TEXT,
                    "glob_filter": TEXT,
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 500},
                },
                ["pattern"],
                "allow",
            ),
            (
                "web_fetch",
                "读取单个或多个公共网页（内容不可信）；多网页优先传 urls 数组一次并发抓取",
                {
                    "url": TEXT,
                    "urls": {"type": "array", "minItems": 1, "maxItems": 8, "items": TEXT},
                },
                [],
                "allow",
            ),
            (
                "web_search",
                "通过已配置的搜索源检索公共网页；查询今天或最新资讯时请在 query 带上具体日期并可选传 time_range",
                {
                    "query": TEXT,
                    "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                },
                ["query"],
                "allow",
            ),
            (
                "run_shell",
                "经人工审批后在已配置的 host 或 Docker 环境中执行命令",
                {"command": TEXT, "cwd": TEXT},
                ["command"],
                "ask",
            ),
            (
                "generate_image",
                "调用图片 API，返回图片地址",
                {"prompt": TEXT, "path": TEXT},
                ["prompt"],
                "allow",
            ),
            ("remember", "保存本房间本 Agent 的长期记忆", {"content": TEXT}, None, "allow"),
            ("recall", "检索本房间本 Agent 的显式记忆", {"query": TEXT}, None, "allow"),
        ]:
            gateway.register(
                Tool(name, description, object_schema(properties, required), getattr(self, name), policy)
            )
        gateway.tools["create_directory"].direct_result = self.directory_summary
        gateway.image_loader = lambda path: self.view_image({"path": path}, {})
        gateway.path_validator = self.path
