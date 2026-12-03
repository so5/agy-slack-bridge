import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_agy_settings(tmp_path_factory, monkeypatch):
    """No test may read or write the real agy settings.json."""
    import agy_settings
    home = tmp_path_factory.mktemp("agy-home")
    monkeypatch.setattr(agy_settings, "GLOBAL_SETTINGS_PATH", home / "settings.json")
    monkeypatch.setenv("GOOGLE_MCP_HOME", str(home / "google-mcp-home"))          # nor the real google-mcp dirs
    monkeypatch.setenv("GOOGLE_MCP_CONFIG_DIR", str(home / "google-mcp-config"))


@pytest.fixture(autouse=True)
def _agy_command_unwrapped(monkeypatch):
    """Tests of run_agy itself don't build a sandbox (tools/sandbox.py has its own tests)."""
    import bridge
    monkeypatch.setattr(bridge, "_sandboxed", lambda cmd, root, cfg: cmd)
