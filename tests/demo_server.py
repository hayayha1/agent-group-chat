"""Local browser-test fixture. No model requests or real shell execution."""

from pathlib import Path

from app.config import Settings
from app.main import create_app
from tests.test_orchestrator_isolation import TeamLLM

app = create_app(
    Settings(
        _env_file=None,
        database_url="sqlite:///data/browser-test.db",
        workspace_dir=Path("data/browser-workspace"),
    ),
    TeamLLM(),
)
app.state.orchestrator.gateway.tools["run_shell"].handler = lambda args, context: "Mock GPU: 8 GiB available"
