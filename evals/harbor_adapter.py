from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Any

try:
    from harbor.agents.base import BaseAgent  # type: ignore[import-not-found]

    _HARBOR_INSTALLED = True
except ImportError:  # pragma: no cover - Harbor is optional
    _HARBOR_INSTALLED = False

    class BaseAgent:  # type: ignore[no-redef]
        def __init__(self, logs_dir: Path | str = "logs", model_name: str | None = None, **kwargs: Any):
            self.logs_dir = Path(logs_dir)
            self.model_name = model_name
            self.extra_kwargs = kwargs


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_REMOTE_APP_DIR = "/opt/my-multi-agent"


def _load_host_llm_env(model_override: str | None = None) -> dict[str, str]:
    """Read LLM credentials from host env or .env without logging or baking secrets."""
    file_env: dict[str, str] = {}
    env_path = _PROJECT_ROOT / ".env"
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            file_env[k.strip()] = v.strip().strip('"').strip("'")

    out: dict[str, str] = {}
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "SEARCH_PROVIDER",
        "SEARCH_API_KEY",
        "SEARXNG_URL",
        "WEB_TRUST_ENV",
    ):
        val = os.environ.get(key) or file_env.get(key)
        if val:
            out[key] = val
    if model_override:
        out["OPENAI_MODEL"] = model_override
    return out


class MyMultiAgentHarborAdapter(BaseAgent):
    """Harbor BaseAgent adapter that runs app.eval_cli inside a Harbor container."""

    skip_model_parsing: bool = True

    def __init__(
        self,
        logs_dir: Path | str = "logs",
        model_name: str | None = None,
        web_search: bool | str = False,
        **kwargs: Any,
    ):
        self.web_search = (
            web_search.strip().lower() in {"1", "true", "yes"}
            if isinstance(web_search, str)
            else bool(web_search)
        )
        super().__init__(logs_dir=Path(logs_dir), model_name=model_name, **kwargs)

    @staticmethod
    def name() -> str:
        return "my-multi-agent"

    def version(self) -> str:
        return "0.1.0"

    async def setup(self, environment: Any) -> None:
        """Upload agent source bundle and install runtime dependencies inside the container."""
        if not hasattr(environment, "upload_dir"):
            await environment.exec("uv sync --frozen || uv sync")
            return

        with tempfile.TemporaryDirectory(prefix="harbor_bundle_") as tmp:
            bundle = Path(tmp)
            shutil.copytree(
                _PROJECT_ROOT / "app",
                bundle / "app",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )
            for fname in ("pyproject.toml", "uv.lock"):
                src = _PROJECT_ROOT / fname
                if src.exists():
                    shutil.copy2(src, bundle / fname)

            await environment.exec(f"mkdir -p {_REMOTE_APP_DIR}")
            await environment.upload_dir(bundle, _REMOTE_APP_DIR)

        install_cmd = (
            "export PATH=\"$HOME/.local/bin:$HOME/.cargo/bin:$PATH\"; "
            "if ! command -v uv >/dev/null 2>&1; then "
            "  if command -v curl >/dev/null 2>&1; then "
            "    curl -LsSf https://astral.sh/uv/install.sh | sh; "
            "  elif command -v python3 >/dev/null 2>&1; then "
            "    python3 -m pip install -q uv; "
            "  else "
            "    pip install -q uv; "
            "  fi; "
            "fi; "
            "export PATH=\"$HOME/.local/bin:$HOME/.cargo/bin:$PATH\"; "
            f"cd {_REMOTE_APP_DIR} && uv sync --no-dev"
        )
        res = await environment.exec(install_cmd, timeout_sec=360)
        rc = getattr(res, "return_code", getattr(res, "returncode", 0))
        if rc != 0:
            raise RuntimeError(
                f"Harbor setup failed (rc={rc}): {getattr(res, 'stderr', '') or getattr(res, 'stdout', '')}"
            )

    def build_command(
        self,
        instruction: str,
        *,
        workspace: str = "/app",
        output_path: str = "/tmp/eval_report.json",
        max_steps: int | None = None,
        shell_timeout: int | None = None,
        python_bin: str = "uv run python",
    ) -> str:
        parts = [
            *shlex.split(python_bin),
            "-m",
            "app.eval_cli",
            "--instruction",
            shlex.quote(instruction),
            "--workspace",
            shlex.quote(workspace),
            "--output",
            shlex.quote(output_path),
        ]
        if getattr(self, "model_name", None):
            parts.extend(["--model", shlex.quote(str(self.model_name))])
        if getattr(self, "web_search", False):
            parts.append("--web-search")
        if max_steps is not None:
            parts.extend(["--max-steps", str(max_steps)])
        if shell_timeout is not None:
            parts.extend(["--shell-timeout", str(shell_timeout)])
        return " ".join(parts)

    async def run(self, instruction: str, environment: Any, context: Any = None) -> dict[str, Any]:
        output_path = "/tmp/eval_report.json"
        task_workspace = "/app"
        python_bin = "uv run python"
        exec_env: dict[str, str] | None = None

        if hasattr(environment, "upload_dir"):
            pwd_res = await environment.exec("pwd")
            pwd_out = (getattr(pwd_res, "stdout", "") or "").strip()
            if pwd_out:
                task_workspace = pwd_out.splitlines()[-1].strip()
            python_bin = f"{_REMOTE_APP_DIR}/.venv/bin/python"
            exec_env = _load_host_llm_env(getattr(self, "model_name", None))
            exec_env["PYTHONPATH"] = _REMOTE_APP_DIR

        cmd = self.build_command(
            instruction,
            workspace=task_workspace,
            output_path=output_path,
            python_bin=python_bin,
        )
        exec_kwargs: dict[str, Any] = {}
        if exec_env is not None:
            exec_kwargs["env"] = exec_env
        exec_result = await environment.exec(cmd, **exec_kwargs)

        report: dict[str, Any] = {}
        if hasattr(environment, "read_file"):
            try:
                raw = await environment.read_file(output_path)
                report = json.loads(raw)
            except Exception:
                pass
        elif hasattr(environment, "download_file"):
            local_report = self.logs_dir / "eval_report.json"
            try:
                local_report.parent.mkdir(parents=True, exist_ok=True)
                await environment.download_file(output_path, local_report)
                report = json.loads(local_report.read_text(encoding="utf-8"))
            except Exception:
                pass

        if not report:
            stdout = getattr(exec_result, "stdout", "") or ""
            if stdout.strip().startswith("{"):
                report = json.loads(stdout)

        usage = report.get("usage", {})
        if context is not None:
            if hasattr(context, "n_input_tokens"):
                context.n_input_tokens = int(usage.get("prompt_tokens", 0) or 0)
            if hasattr(context, "n_output_tokens"):
                context.n_output_tokens = int(usage.get("completion_tokens", 0) or 0)
            if hasattr(context, "n_cache_tokens"):
                context.n_cache_tokens = int(usage.get("cached_tokens", 0) or 0)
            if hasattr(context, "metadata"):
                if context.metadata is None:
                    context.metadata = {}
                if isinstance(context.metadata, dict):
                    context.metadata["my_multi_agent"] = report
        return report
