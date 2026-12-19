import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

# テストは、実際の HOME(~/.gemini、~/.config、~/.local など。稼働中のブリッジと同じマシンのことがある)を
# 読み書きしない。モジュールの定数は import 時に HOME から決まるので、何かを import する前に差し替える。
FAKE_HOME = tempfile.mkdtemp(prefix="agy-test-home-")
atexit.register(shutil.rmtree, FAKE_HOME, ignore_errors=True)
for _name in list(os.environ):
    if _name.startswith(("AGY_", "GOOGLE_SA_MCP_", "SLACK_", "XDG_", "GIT_")):
        del os.environ[_name]
os.environ["HOME"] = FAKE_HOME
os.environ["AGY_BIN"] = os.path.join(FAKE_HOME, "no-real-agy")        # テストは本物の agy を起動しない
Path(FAKE_HOME, ".gitconfig").write_text("[user]\n\tname = test\n\temail = test@example.com\n")
# セットアップが置くコミット検査フックは gitleaks が無いと止めるので、何も検出しない偽物を置く
_fake_bin = Path(FAKE_HOME, ".local", "bin")
_fake_bin.mkdir(parents=True)
(_fake_bin / "gitleaks").write_text("#!/bin/sh\nexit 0\n")
(_fake_bin / "gitleaks").chmod(0o755)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools" / "chef"))     # root の専用コマンド


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_agy_settings(tmp_path_factory, monkeypatch):
    """Each test gets its own agy settings.json / hooks.json (on top of the fake HOME above)."""
    import agy_settings
    home = tmp_path_factory.mktemp("agy-home")
    monkeypatch.setattr(agy_settings, "GLOBAL_SETTINGS_PATH", home / "settings.json")
    monkeypatch.setattr(agy_settings, "GLOBAL_HOOKS_PATH", home / "hooks.json")
    monkeypatch.setattr(agy_settings, "GLOBAL_RULES_DIR", home / "rules")
    monkeypatch.setenv("GOOGLE_SA_MCP_HOME", str(home / "google-sa-mcp-home"))
    monkeypatch.setenv("GOOGLE_SA_MCP_CONFIG_DIR", str(home / "google-sa-mcp-config"))


@pytest.fixture(autouse=True)
def _git_unwrapped(monkeypatch):
    """Setup tests don't build a sandbox around git (test_sandbox.py does, once, for real)."""
    import setup_core
    monkeypatch.setattr(setup_core, "sandbox_git", lambda cmd, root: cmd)


@pytest.fixture(autouse=True)
def _own_root_area(tmp_path_factory, monkeypatch):
    """The machine's root-owned recipes, wrapper and sudoers file are never read: each test has its own, empty."""
    import deps
    root = tmp_path_factory.mktemp("root-area")
    monkeypatch.setattr(deps, "CHEF_ROOT", root / "chef")
    monkeypatch.setattr(deps, "WRAPPER_PATH", root / "agy-tool-install")
    monkeypatch.setattr(deps, "SUDOERS_PATH", root / "sudoers")
    monkeypatch.setattr(deps, "tool_install_enabled", lambda *a, **k: False)
    monkeypatch.setattr(deps, "deploy", lambda *a, **k: pytest.fail("writing the root area"))


@pytest.fixture(autouse=True)
def _no_system_packages(monkeypatch):
    """No test installs anything on the machine (tests of deps pass their own commands)."""
    import deps
    monkeypatch.setattr(deps, "missing", lambda *a, **k: [])
    monkeypatch.setattr(deps, "ensure", lambda *a, **k: [])
    monkeypatch.setattr(deps, "enable_tool_install", lambda *a, **k: pytest.fail("tool installer"))


@pytest.fixture(autouse=True)
def _no_downloads(monkeypatch):
    """No test downloads anything (tests of the gitleaks installer pass their own fetch function)."""
    import commit_check
    monkeypatch.setattr(commit_check.urllib.request, "urlopen", lambda *a, **k: pytest.fail("network access"))


@pytest.fixture(autouse=True)
def _agy_command_unwrapped(monkeypatch):
    """Tests of runs don't build a sandbox (tools/sandbox.py has its own tests)."""
    import bridge
    monkeypatch.setattr(bridge, "_sandboxed", lambda cmd, root, cfg, read_only=False: cmd)
