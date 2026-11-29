import asyncio
import base64
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI

from app.db.models import Agent
from app.llm.client import OpenAICompatibleClient
from app.tools.builtin import Builtins
from app.tools.search import SearchClient
from app.tools.shell import ShellRunner


@pytest.mark.parametrize("provider", ["tavily", "serper", "searxng"])
async def test_search_provider_payload_and_results(settings, provider):
    settings.search_provider = provider
    settings.search_api_key = "fake-search-key"
    settings.searxng_url = "http://127.0.0.1:8888"

    async def handle(request):
        if provider == "tavily":
            assert request.headers["authorization"] == "Bearer fake-search-key"
            assert json.loads(request.content)["query"] == "test query"
        elif provider == "serper":
            assert request.headers["X-API-KEY"] == "fake-search-key"
            assert json.loads(request.content)["q"] == "test query"
        else:
            assert request.url.params["q"] == "test query" and request.url.params["format"] == "json"
        item = {
            "title": "Result",
            "url": "https://example.com",
            "link": "https://example.com",
            "content": "evidence",
            "snippet": "evidence",
        }
        return httpx.Response(200, json={"organic" if provider == "serper" else "results": [item]})

    client = SearchClient(settings, lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    result = await client.search("test query")
    assert result["provider"] == provider
    assert result["results"] == [{"title": "Result", "url": "https://example.com", "content": "evidence"}]


async def test_bing_rss_is_normalized_and_other_sources_need_config(settings, monkeypatch):
    tools = Builtins(settings, None)

    async def handle(request):
        assert request.url.host == "www.bing.com" and request.url.params["format"] == "rss"
        return httpx.Response(
            200,
            text="<rss><channel><item><title>News</title><link>https://example.com</link><description>Text</description></item></channel></rss>",
        )

    monkeypatch.setattr(
        "app.tools.builtin.SearchClient",
        lambda config: SearchClient(config, lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle))),
    )
    result = await tools.web_search({"query": "news"}, {})
    assert result["results"][0]["title"] == "News"
    settings.search_provider = "tavily"
    with pytest.raises(ValueError, match="SEARCH_API_KEY"):
        await tools.web_search({"query": "news"}, {})


async def test_image_provider_has_independent_credentials(settings, monkeypatch):
    agent = Agent(
        id="artist",
        name="a",
        role="r",
        system_prompt="s",
        base_url="https://chat.invalid/v1",
        api_key="chat-key",
        image_base_url="https://images.invalid/v1",
        image_api_key="image-key",
        image_model="image-model",
    )
    client = OpenAICompatibleClient(settings)

    async def handle(request):
        assert request.url.host == "images.invalid"
        assert request.headers["authorization"] == "Bearer image-key"
        assert json.loads(request.content)["model"] == "image-model"
        return httpx.Response(
            200, json={"created": 1, "data": [{"b64_json": base64.b64encode(b"image").decode()}]}
        )

    def provider(selected):
        return AsyncOpenAI(
            api_key=selected.api_key,
            base_url=selected.base_url,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        )

    monkeypatch.setattr(client, "provider", provider)
    tools = Builtins(settings, client)
    result = await tools.generate_image({"prompt": "draw", "path": "out.png"}, {"agent": agent})
    assert result["url"] == "/api/files/out.png" and tools.path("out.png").read_bytes() == b"image"
    assert agent.api_key == "chat-key"  # Image overrides do not mutate the chat provider.


async def test_generic_image_template_and_response_path(settings, monkeypatch):
    settings.image_provider = "http_json"
    settings.image_http_url = "https://images.invalid/render"
    settings.image_http_body = {"input": {"text": "{prompt}"}, "engine": "{model}"}
    settings.image_http_result_path = "output.0.url"
    agent = Agent(id="artist", name="a", role="r", system_prompt="s", image_api_key="image-key")
    original = httpx.AsyncClient

    async def handle(request):
        assert request.url.path == "/render"
        assert request.headers["authorization"] == "Bearer image-key"
        assert json.loads(request.content) == {
            "input": {"text": 'quote " and {braces}'},
            "engine": settings.image_model,
        }
        return httpx.Response(200, json={"output": [{"url": "https://cdn.example.com/result.png"}]})

    monkeypatch.setattr(
        "app.tools.builtin.httpx.AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = SimpleNamespace(pool=SimpleNamespace(semaphore=asyncio.Semaphore(1)))
    result = await Builtins(settings, client).generate_image(
        {"prompt": 'quote " and {braces}'}, {"agent": agent}
    )
    assert result == {"url": "https://cdn.example.com/result.png"}


class FakeProcess:
    def __init__(self, output=b"OK", returncode=0, slow=False):
        self.output, self.returncode, self.slow = output, returncode, slow
        self.stdout = self
        self.pid = 12345

    async def read(self, size):
        if self.slow:
            await asyncio.sleep(10)
        result, self.output = self.output, b""
        return result

    async def wait(self):
        return self.returncode


async def test_docker_shell_uses_argv_constraints_and_no_secret_env(settings, monkeypatch):
    settings.shell_sandbox_mode = "docker"
    runner = ShellRunner(settings, settings.workspace_dir.resolve())
    calls = []
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-the-shell")

    async def execute(*argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeProcess()

    monkeypatch.setattr("app.tools.shell.asyncio.create_subprocess_exec", execute)
    command = 'echo "a & b"; printf test'
    assert (await runner.run(command))["exit_code"] == 0
    argv, options = calls[0]
    assert argv[:3] == ("docker", "run", "--rm") and argv[-1] == command
    assert argv[-3:] == ("sh", "-c", command)
    assert all(
        flag in argv
        for flag in ["--cap-drop", "--security-opt", "--memory", "--cpus", "--pids-limit", "--network"]
    )
    assert "OPENAI_API_KEY" not in options["env"]
    assert calls[-1][0][:3] == ("docker", "rm", "-f")


async def test_docker_missing_and_daemon_errors_are_clear(settings, monkeypatch):
    settings.shell_sandbox_mode = "docker"
    runner = ShellRunner(settings, settings.workspace_dir.resolve())

    async def missing(*args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr("app.tools.shell.asyncio.create_subprocess_exec", missing)
    with pytest.raises(RuntimeError, match="未找到 Docker"):
        await runner.run("echo test")

    async def stopped(*args, **kwargs):
        return FakeProcess(b"Cannot connect to the Docker daemon", returncode=1)

    monkeypatch.setattr("app.tools.shell.asyncio.create_subprocess_exec", stopped)
    with pytest.raises(RuntimeError, match="Docker 服务未启动"):
        await runner.run("echo test")


async def test_docker_timeout_cleans_up_container(settings, monkeypatch):
    settings.shell_sandbox_mode, settings.shell_timeout = "docker", 0.01
    runner = ShellRunner(settings, settings.workspace_dir.resolve())
    calls = []

    async def execute(*args, **kwargs):
        calls.append(args)
        return FakeProcess(returncode=None, slow=True) if args[1] == "run" else FakeProcess()

    async def kill(process):
        process.returncode = -1

    monkeypatch.setattr("app.tools.shell.asyncio.create_subprocess_exec", execute)
    monkeypatch.setattr(runner, "kill", kill)
    with pytest.raises(RuntimeError, match="已终止"):
        await runner.run("sleep 60")
    assert calls[-1][:3] == ("docker", "rm", "-f")
