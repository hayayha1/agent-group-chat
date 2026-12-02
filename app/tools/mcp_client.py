import asyncio
import json
import logging
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from app.tools.gateway import Tool

logger = logging.getLogger(__name__)

ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
SAFE_IDENT_PATTERN = re.compile(r"[^A-Za-z0-9_-]+")


def _expand_env_str(value: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        resolved = os.environ.get(var_name)
        if resolved is None:
            logger.warning("MCP config references unset environment variable: %s", var_name)
            return ""
        return resolved

    return ENV_VAR_PATTERN.sub(_replace, value)


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _expand_env_str(value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


def sanitize_identifier(name: str) -> str:
    cleaned = SAFE_IDENT_PATTERN.sub("_", name.strip()).strip("_")
    return cleaned or "unnamed"


def make_mcp_tool_name(server_name: str, tool_name: str) -> str:
    return f"mcp__{sanitize_identifier(server_name)}__{sanitize_identifier(tool_name)}"


def normalize_input_schema(schema: dict | None) -> dict:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    normalized = dict(schema)
    if "type" not in normalized:
        normalized["type"] = "object"
    if normalized.get("type") == "object" and "properties" not in normalized:
        normalized["properties"] = {}
    return normalized


def serialize_call_result(result: Any) -> Any:
    is_error = bool(getattr(result, "isError", False))
    content_items = getattr(result, "content", None) or []
    structured = getattr(result, "structuredContent", None)

    texts: list[str] = []
    extras: list[dict[str, Any]] = []

    for item in content_items:
        item_type = getattr(item, "type", None)
        if item_type == "text" or hasattr(item, "text"):
            text = getattr(item, "text", None)
            if text is not None:
                texts.append(str(text))
                continue
        if item_type in {"image", "audio"} or hasattr(item, "data"):
            extras.append(
                {
                    "type": item_type or "binary",
                    "mime_type": getattr(item, "mimeType", None),
                    "data": getattr(item, "data", None),
                }
            )
            continue
        if item_type == "resource" or hasattr(item, "resource"):
            res = getattr(item, "resource", None)
            if res is not None:
                res_text = getattr(res, "text", None)
                if res_text is not None:
                    texts.append(str(res_text))
                else:
                    extras.append(
                        {
                            "type": "resource",
                            "uri": str(getattr(res, "uri", "")),
                            "mime_type": getattr(res, "mimeType", None),
                        }
                    )
                continue
        if hasattr(item, "model_dump"):
            extras.append(item.model_dump(mode="json"))
        else:
            texts.append(str(item))

    combined_text = "\n".join(texts).strip()
    if is_error:
        detail = combined_text or (json.dumps(structured, ensure_ascii=False) if structured else "未知错误")
        raise RuntimeError(f"MCP 工具执行失败：{detail}")

    if structured is not None and not extras:
        if combined_text:
            return {"text": combined_text, "structured": structured}
        return structured
    if extras:
        payload: dict[str, Any] = {"content": extras}
        if combined_text:
            payload["text"] = combined_text
        if structured is not None:
            payload["structured"] = structured
        return payload
    return combined_text


class MCPServerConfig(BaseModel):
    name: str
    transport: Literal["stdio", "streamable_http", "sse"] = "stdio"
    enabled: bool = True
    policy: Literal["allow", "ask", "block"] = "ask"
    tool_policies: dict[str, Literal["allow", "ask", "block"]] = Field(default_factory=dict)
    timeout: float | None = Field(default=None, gt=0)
    # stdio options
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    # http / sse options
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)


@asynccontextmanager
async def _open_default_session(config: MCPServerConfig):
    from mcp import ClientSession

    async with AsyncExitStack() as stack:
        if config.transport == "stdio":
            if not config.command:
                raise ValueError(f"MCP server '{config.name}' 缺少 stdio command 配置")
            from mcp.client.stdio import StdioServerParameters, stdio_client

            merged_env = {**os.environ, **config.env} if config.env else None
            params = StdioServerParameters(
                command=config.command,
                args=config.args,
                env=merged_env,
                cwd=config.cwd,
            )
            streams = await stack.enter_async_context(stdio_client(params))
        elif config.transport == "streamable_http":
            if not config.url:
                raise ValueError(f"MCP server '{config.name}' 缺少 url 配置")
            from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

            http_client = None
            if config.headers:
                http_client = await stack.enter_async_context(create_mcp_http_client(headers=config.headers))
            streams = await stack.enter_async_context(
                streamable_http_client(config.url, http_client=http_client)
            )
        elif config.transport == "sse":
            if not config.url:
                raise ValueError(f"MCP server '{config.name}' 缺少 url 配置")
            from mcp.client.sse import sse_client

            streams = await stack.enter_async_context(
                sse_client(config.url, headers=config.headers or None)
            )
        else:
            raise ValueError(f"不支持的 MCP 传输类型：{config.transport}")

        read_stream, write_stream = streams[0], streams[1]
        session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
        await session.initialize()
        yield session


@dataclass
class MCPServerState:
    config: MCPServerConfig
    status: Literal["disconnected", "connected", "error", "disabled"] = "disconnected"
    error: str | None = None
    registered_tools: list[str] = field(default_factory=list)
    session: Any = None
    _stop_event: asyncio.Event | None = None
    _runner_task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class MCPClientManager:
    def __init__(self, settings, gateway, session_factory: Callable[[MCPServerConfig], Any] | None = None):
        self.settings = settings
        self.gateway = gateway
        self._session_factory = session_factory or _open_default_session
        self.servers: dict[str, MCPServerState] = {}

    def _config_path(self) -> Path:
        return Path(self.settings.mcp_config_path)

    def load_configs(self) -> dict[str, MCPServerConfig]:
        path = self._config_path()
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("Failed to read MCP config %s: %s", path, exc)
            return {}
        servers_raw = raw.get("mcpServers", raw) if isinstance(raw, dict) else {}
        if not isinstance(servers_raw, dict):
            return {}

        configs: dict[str, MCPServerConfig] = {}
        for name, entry in servers_raw.items():
            if not isinstance(entry, dict):
                continue
            expanded = _expand_env(entry)
            if "transport" not in expanded:
                expanded["transport"] = "streamable_http" if expanded.get("url") else "stdio"
            try:
                configs[name] = MCPServerConfig(name=name, **expanded)
            except Exception as exc:
                logger.error("Invalid MCP server config '%s': %s", name, exc)
        return configs

    async def start(self) -> None:
        if not getattr(self.settings, "mcp_enabled", True):
            return
        configs = self.load_configs()
        for name, config in configs.items():
            state = MCPServerState(config=config)
            self.servers[name] = state
            if not config.enabled:
                state.status = "disabled"
                continue
            await self._connect_state(state)

    async def _connect_state(self, state: MCPServerState) -> None:
        async with state.lock:
            await self._disconnect_unlocked(state)
            if not state.config.enabled:
                state.status = "disabled"
                state.error = None
                return

            stop_event = asyncio.Event()
            ready_future: asyncio.Future = asyncio.get_running_loop().create_future()

            async def _keep_session():
                try:
                    async with self._session_factory(state.config) as session:
                        if not ready_future.done():
                            ready_future.set_result(session)
                        await stop_event.wait()
                except Exception as exc:
                    if not ready_future.done():
                        ready_future.set_exception(exc)

            runner_task = asyncio.create_task(_keep_session())
            try:
                session = await ready_future
                list_result = await asyncio.wait_for(
                    session.list_tools(),
                    timeout=state.config.timeout or self.settings.mcp_call_timeout,
                )
                mcp_tools = getattr(list_result, "tools", None) or []
                registered: list[str] = []
                for mcp_tool in mcp_tools:
                    remote_name = getattr(mcp_tool, "name", "")
                    if not remote_name:
                        continue
                    gateway_name = make_mcp_tool_name(state.config.name, remote_name)
                    description = getattr(mcp_tool, "description", None) or f"MCP tool {remote_name} ({state.config.name})"
                    input_schema = normalize_input_schema(getattr(mcp_tool, "inputSchema", None))
                    policy = state.config.tool_policies.get(remote_name, state.config.policy)
                    handler = self._make_tool_handler(state, remote_name)
                    self.gateway.register(
                        Tool(
                            name=gateway_name,
                            description=description,
                            parameters=input_schema,
                            handler=handler,
                            policy=policy,
                        )
                    )
                    registered.append(gateway_name)

                state._stop_event = stop_event
                state._runner_task = runner_task
                state.session = session
                state.registered_tools = registered
                state.status = "connected"
                state.error = None
            except Exception as exc:
                stop_event.set()
                await asyncio.gather(runner_task, return_exceptions=True)
                state._stop_event = None
                state._runner_task = None
                state.session = None
                state.status = "error"
                state.error = str(exc)
                logger.warning("Failed to connect MCP server '%s': %s", state.config.name, exc)

    def _make_tool_handler(self, state: MCPServerState, remote_tool_name: str):
        async def _handler(args: dict, context: dict):
            timeout = state.config.timeout or self.settings.mcp_call_timeout
            if state.session is None:
                await self._connect_state(state)
            if state.session is None:
                raise RuntimeError(
                    f"MCP 服务 '{state.config.name}' 未连接：{state.error or '连接不可用'}"
                )
            try:
                result = await asyncio.wait_for(
                    state.session.call_tool(remote_tool_name, args),
                    timeout=timeout,
                )
                return serialize_call_result(result)
            except asyncio.TimeoutError as exc:
                raise TimeoutError(
                    f"MCP 工具 '{remote_tool_name}' ({state.config.name}) 调用超时（>{timeout}s）"
                ) from exc
            except RuntimeError:
                raise
            except Exception as first_exc:
                # Try one automatic reconnect on transport failure
                logger.warning(
                    "MCP tool '%s' on '%s' failed (%s), attempting reconnect",
                    remote_tool_name,
                    state.config.name,
                    first_exc,
                )
                await self._connect_state(state)
                if state.session is None:
                    raise RuntimeError(
                        f"MCP 工具 '{remote_tool_name}' 调用失败且重连失败：{state.error or first_exc}"
                    ) from first_exc
                result = await asyncio.wait_for(
                    state.session.call_tool(remote_tool_name, args),
                    timeout=timeout,
                )
                return serialize_call_result(result)

        return _handler

    async def _disconnect_unlocked(self, state: MCPServerState) -> None:
        for tool_name in state.registered_tools:
            self.gateway.unregister(tool_name)
        state.registered_tools = []
        state.session = None
        if state._stop_event is not None:
            state._stop_event.set()
            state._stop_event = None
        if state._runner_task is not None:
            try:
                await state._runner_task
            except Exception as exc:
                logger.warning("Error closing MCP server '%s': %s", state.config.name, exc)
            state._runner_task = None
        state.status = "disconnected"

    async def reload_server(self, name: str) -> dict[str, Any]:
        configs = self.load_configs()
        if name not in configs:
            if name in self.servers:
                state = self.servers.pop(name)
                async with state.lock:
                    await self._disconnect_unlocked(state)
            raise KeyError(f"MCP 服务不存在：{name}")

        config = configs[name]
        state = self.servers.get(name)
        if state is None:
            state = MCPServerState(config=config)
            self.servers[name] = state
        else:
            state.config = config
        await self._connect_state(state)
        return self._public_server(state)

    async def reload_all(self) -> list[dict[str, Any]]:
        await self.close_all()
        await self.start()
        return self.list_servers()

    async def close_all(self) -> None:
        for state in list(self.servers.values()):
            async with state.lock:
                await self._disconnect_unlocked(state)
        self.servers.clear()

    @staticmethod
    def _public_server(state: MCPServerState) -> dict[str, Any]:
        return {
            "name": state.config.name,
            "transport": state.config.transport,
            "enabled": state.config.enabled,
            "status": state.status,
            "error": state.error,
            "policy": state.config.policy,
            "tools": list(state.registered_tools),
        }

    def list_servers(self) -> list[dict[str, Any]]:
        return [self._public_server(state) for state in self.servers.values()]
