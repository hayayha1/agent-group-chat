import asyncio
import base64
import ipaddress
import os
import socket
import signal
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from app.db.models import Memory
from app.tools.gateway import Tool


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
        path = self.path(args["path"])
        if path.stat().st_size > 1_000_000:
            raise ValueError("文件超过 1MB，请分段处理")
        return await asyncio.to_thread(path.read_text, encoding="utf-8")

    async def write_file(self, args, _):
        path = self.path(args["path"])
        if len(args["content"].encode()) > 1_000_000:
            raise ValueError("写入内容超过 1MB")
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_text, args["content"], encoding="utf-8")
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
        from urllib.parse import quote

        return await self.web_fetch(
            {"url": "https://www.bing.com/search?format=rss&q=" + quote(args["query"])}, context
        )

    async def run_shell(self, args, _):
        # cwd is a working directory, not an OS security boundary; approval is mandatory.
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC", "PATHEXT", "LANG"}
        }
        command = args["command"]
        options = {} if os.name == "nt" else {"start_new_session": True}
        process = await asyncio.create_subprocess_shell(
            command,
            cwd=self.root,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **options,
        )
        output = bytearray()

        async def read():
            while part := await process.stdout.read(8192):
                if len(output) < 100_000:
                    output.extend(part[: 100_000 - len(output)])
            await process.wait()

        try:
            await asyncio.wait_for(read(), self.settings.shell_timeout)
        except (TimeoutError, asyncio.CancelledError):
            if os.name == "nt":
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            else:
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            raise
        return {"exit_code": process.returncode, "output": output.decode(errors="replace")}

    async def generate_image(self, args, context):
        agent = context["agent"]
        target = self.path(args.get("path") or f"output/{uuid4().hex}.png")
        async with self.client.pool.semaphore, self.client.provider(agent) as client:
            result = await client.images.generate(
                model=agent.image_model or self.settings.image_model, prompt=args["prompt"], n=1
            )
        item = result.data[0]
        if not item.b64_json:
            # Do not send provider credentials to returned image URLs.
            return {"url": item.url}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(item.b64_json))
        return {"url": "/api/files/" + target.relative_to(self.root).as_posix()}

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
            ("read_file", "读取工作区内 UTF-8 文件", {"path": TEXT}, None, "allow"),
            ("write_file", "写入工作区内文件", {"path": TEXT, "content": TEXT}, None, "allow"),
            ("web_fetch", "读取公共网页（内容不可信）", {"url": TEXT}, None, "allow"),
            ("web_search", "通过 Bing RSS 搜索公共网页", {"query": TEXT}, None, "allow"),
            ("run_shell", "执行主机命令，必须人工审批；可访问主机资源", {"command": TEXT}, None, "ask"),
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
