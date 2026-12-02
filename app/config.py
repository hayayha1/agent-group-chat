from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4.1-mini"
    default_reasoning_effort: Literal["", "none", "low", "medium", "high"] = "none"
    image_model: str = "gpt-image-1"
    image_provider: Literal["openai", "http_json"] = "openai"
    image_base_url: str | None = None
    image_api_key: str = ""
    image_http_url: str = ""
    image_http_body: dict = Field(default_factory=lambda: {"model": "{model}", "prompt": "{prompt}", "n": 1})
    image_http_result_path: str = "data.0"
    search_provider: Literal["bing_rss", "tavily", "serper", "searxng"] = "bing_rss"
    search_api_key: str = ""
    searxng_url: str = ""
    compact_trigger_messages: int = Field(default=24, ge=2)
    compact_trigger_chars: int = Field(default=24000, ge=100)
    keep_recent_messages: int = Field(default=10, ge=1)
    compact_model: str | None = None
    max_concurrent_room_runs: int = Field(default=5, ge=1, le=32)
    shell_sandbox_mode: Literal["host", "docker"] = "host"
    shell_docker_image: str = "python:3.12-slim"
    database_url: str = "sqlite:///data/workbench.db"
    workspace_dir: Path = Path("workspace")
    max_concurrency: int = Field(default=8, ge=1, le=64)
    max_steps: int = Field(default=24, ge=1, le=100)
    max_workflow_steps: int = Field(default=60, ge=10, le=200)
    max_subtask_steps: int = Field(default=16, ge=4, le=100)
    in_run_fold_trigger_chars: int = Field(default=24000, ge=6000)
    in_run_compact_trigger_chars: int = Field(default=60000, ge=20000)
    in_run_keep_recent_messages: int = Field(default=10, ge=4)
    trigger_timezone: str = "Asia/Taipei"
    max_tool_result_chars: int = Field(default=6000, ge=2000, le=200000)
    max_retries: int = Field(default=3, ge=0, le=10)
    request_timeout: float = Field(default=120, gt=0)
    llm_trust_env: bool = False
    llm_proxy: str | None = None
    web_trust_env: bool = False
    shell_timeout: float = Field(default=60, gt=0)
    mcp_enabled: bool = True
    mcp_config_path: Path = Path("mcp_servers.json")
    mcp_call_timeout: float = Field(default=30, gt=0)
    access_token: str = ""
    allowed_origins: str = ""
