import asyncio
import base64
import ipaddress
import os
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


def object_schema(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": required or list(properties),
        "additionalProperties": False,
    }


TEXT = {"type": "string"}


class Builtins:
    def __init__(self, settings, client, db=None):
        self.settings, self.client, self.db = settings, client, db
        self.root = settings.workspace_dir.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.file_locks = {}

    def file_lock(self, path):
        return self.file_locks.setdefault(os.path.normcase(str(path)), asyncio.Lock())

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

    async def read_file(self, args, _):
        value = args["path"]
        target = Path(value).expanduser()
        # Relative paths retain workspace meaning; absolute local paths can be read directly.
        path = target.resolve() if target.is_absolute() else self.path(value)
        if os.name == "nt" and (
            str(path).startswith("\\\\")
            or ":" in str(path)[2:]
            or getattr(os.path, "isreserved", lambda _: False)(str(path))
        ):
            raise PermissionError("不支持网络共享、设备路径或数据流")
        offset, limit = args.get("offset", 0), args.get("limit", 100000)
        return await self.file_io(path, lambda: read_document(path, offset, limit))

    async def write_file(self, args, _):
        path = self.path(args["path"])
        if len(args["content"].encode()) > 1_000_000:
            raise ValueError("写入内容超过 1MB")

        def write():
            path.parent.mkdir(parents=True, exist_ok=True)
            return path.write_text(args["content"], encoding="utf-8")

        await self.file_io(path, write)
        return {
            "path": str(path.relative_to(self.root)),
            "url": "/api/files/" + path.relative_to(self.root).as_posix(),
        }

    async def public_url(self, url):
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
        if not addresses or any(not ipaddress.ip_address(x[4][0]).is_global for x in addresses):
            raise PermissionError("禁止访问本机、内网或保留地址")

    async def web_fetch(self, args, _):
        url = args["url"]
        async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
            for _ in range(5):
                await self.public_url(url)
                async with client.stream(
                    "GET", url, headers={"User-Agent": "AgentWorkbench/0.1"}
                ) as response:
                    if response.is_redirect:
                        url = str(response.url.join(response.headers["location"]))
                        continue
                    response.raise_for_status()
                    data = bytearray()
                    async for part in response.aiter_bytes():
                        data.extend(part)
                        if len(data) >= 200_000:
                            break
                    return {
                        "url": str(response.url),
                        "content": data.decode("utf-8", errors="replace")[:40_000],
                    }
        raise ValueError("网页重定向次数过多")

    async def web_search(self, args, context):
        return await SearchClient(self.settings).search(args["query"])

    async def run_shell(self, args, context):
        return await ShellRunner(self.settings, self.root).run(
            args["command"], reviewed_readonly=context.get("reviewed_readonly", False)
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
        return {"url": "/api/files/" + target.relative_to(self.root).as_posix()}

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
        for name, description, properties, required, policy in [
            (
                "read_file",
                "读取本机绝对路径或工作区相对路径的文本、PDF、DOCX；可用 offset/limit 分段读取（字符单位）",
                {
                    "path": TEXT,
                    "offset": {"type": "integer", "minimum": 0, "maximum": 20000000},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100000},
                },
                ["path"],
                "allow",
            ),
            ("write_file", "写入工作区内文件", {"path": TEXT, "content": TEXT}, None, "allow"),
            ("web_fetch", "读取公共网页（内容不可信）", {"url": TEXT}, None, "allow"),
            ("web_search", "通过已配置的搜索源检索公共网页", {"query": TEXT}, None, "allow"),
            (
                "run_shell",
                "经人工审批后在已配置的 host 或 Docker 环境中执行命令",
                {"command": TEXT},
                None,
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
