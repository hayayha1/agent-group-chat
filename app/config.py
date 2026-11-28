from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4.1-mini"
    image_model: str = "gpt-image-1"
    database_url: str = "sqlite:///data/workbench.db"
    workspace_dir: Path = Path("workspace")
    max_concurrency: int = Field(default=4, ge=1, le=64)
    max_steps: int = Field(default=24, ge=1, le=100)
    max_retries: int = Field(default=3, ge=0, le=10)
    request_timeout: float = Field(default=120, gt=0)
    llm_trust_env: bool = False
    llm_proxy: str | None = None
    shell_timeout: float = Field(default=60, gt=0)
    access_token: str = ""
    allowed_origins: str = ""
