"""tools/sandbox.py: what agy sees inside bwrap, and that the bridge never runs it without."""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import agy_acp
import bridge
import sandbox
import setup_core


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    cli = home / ".gemini" / "antigravity-cli"
    (cli / "builtin").mkdir(parents=True)
    (cli / "bin").mkdir()
    (cli / "settings.json").write_text("{}")
    (home / ".gemini" / "config").mkdir()
    prefix, config = home / "prefix", home / ".config" / "bridge"
    prefix.mkdir()
    (config / "credentials").mkdir(parents=True)
    (config / "env").write_text("SLACK_BOT_TOKEN=x")
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id").write_text("key")
    (home / ".config" / "git").mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = u\n\temail = u@example.com\n")
    (home / ".config" / "git" / "ignore").write_text("*.tmp\n")
    (home / ".config" / "git" / "credentials").write_text("https://u:pw@example.com")
    proj = home / "proj"
    for d in ("scripts", ".venv", "scratch", "docs", ".agents/rules", ".agents/skills/s/scripts", ".git/hooks"):
        (proj / d).mkdir(parents=True)
    for f in ("scripts/a.py", ".agents/skills/s/run.py", ".agents/skills/s/SKILL.md", ".git/config", "tool.py"):
        (proj / f).write_text("x")
    return type("W", (), dict(home=home, prefix=prefix, config=config, proj=proj, cli=cli))


def build(w, cfg=None, root="proj"):
    return sandbox.build(w.proj if root == "proj" else root, cfg, home=w.home, uid=os.getuid(), prefix=w.prefix,
                         config_dir=w.config, state_db=w.config / "state.sqlite3", agy_bin=None,
                         bwrap=shutil.which("bwrap") or "bwrap")


def mounts(argv):
    return {argv[i + 1]: argv[i].removeprefix("--").removesuffix("-try")
            for i in range(len(argv)) if argv[i] in ("--ro-bind", "--bind", "--ro-bind-try", "--bind-try", "--tmpfs")}


def test_default_profile(world):
    argv = build(world)
    m = mounts(argv)
    w, p = world, world.proj
    assert m[str(w.home)] == "tmpfs" and m[str(p)] == "bind"
    assert m[str(w.cli)] == "bind" and m[str(w.cli / "settings.json")] == "ro-bind"
    assert m[str(w.cli / "bin")] == "tmpfs" and m[str(w.home / ".gemini")] == "ro-bind"
    for d in ("scripts", ".venv", ".git/hooks", ".git/config", ".agents", ".agents/skills/s/run.py",
              ".agents/skills/s/scripts"):
        assert m[str(p / d)] == "ro-bind", d
    for d in (".git", ".agents/rules", ".agents/skills", ".agents/skills/s"):
        assert m[str(p / d)] == "bind", d
    assert str(w.config) not in m
    for f in (".gitconfig", ".config/git/config", ".config/git/ignore"):
        assert m[str(w.home / f)] == "ro-bind", f
    assert str(w.home / ".config" / "git") not in m
    assert ["--unsetenv", "SLACK_BOT_TOKEN"] == argv[argv.index("SLACK_BOT_TOKEN") - 1:argv.index("SLACK_BOT_TOKEN") + 1]
    assert "--die-with-parent" in argv and "--unshare-pid" in argv
    dests = [argv[i + 1] for i in range(len(argv)) if argv[i].startswith(("--ro-bind", "--bind"))]
    assert dests.index(str(p)) < dests.index(str(p / ".agents")) < dests.index(str(p / ".agents/skills"))


def test_missing_protected_places_are_prepared(tmp_path, world):
    bare = world.home / "bare"
    (bare / ".git").mkdir(parents=True)
    m = mounts(build(world, root=bare))
    assert (bare / ".agents").is_dir() and m[str(bare / ".agents")] == "ro-bind"
    assert m[str(bare / ".git/hooks")] == "ro-bind"


def test_configured_paths_and_globs(world):
    m = mounts(build(world, {"ro": [str(world.config / "credentials")], "project_ro": ["*.py"]}))
    assert m[str(world.config / "credentials")] == "ro-bind" and m[str(world.proj / "tool.py")] == "ro-bind"


def test_no_workspace_project_gets_the_default_profile_only(world):
    argv = build(world, root=None)
    assert str(world.proj) not in mounts(argv) and argv[argv.index("--chdir") + 1] == "/tmp"


@pytest.mark.parametrize("cfg", [
    lambda w: {"ro": [str(w.config)]}, lambda w: {"ro": [str(w.config / "env")]}, lambda w: {"ro": [str(w.home)]},
    lambda w: {"rw": [str(w.cli / "settings.json")]}, lambda w: {"rw": [str(w.home / ".gemini/config")]},
    lambda w: {"rw": [str(w.prefix)]}, lambda w: {"ro": ["relative"]}, lambda w: {"project_ro": ["../x"]},
    lambda w: {"disable": True},
])
def test_settings_that_would_open_the_bridge_are_refused(world, cfg):
    with pytest.raises(sandbox.SandboxError):
        build(world, cfg(world))


def test_a_project_overlapping_the_bridge_or_without_settings_is_refused(world):
    with pytest.raises(sandbox.SandboxError):
        build(world, root=world.home)
    (world.cli / "settings.json").unlink()
    with pytest.raises(sandbox.SandboxError, match="settings.json"):
        build(world)


def test_without_bwrap_nothing_runs(world, monkeypatch):
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    with pytest.raises(sandbox.SandboxError, match="bwrap"):
        sandbox.wrap(["agy"], world.proj, None, prefix=world.prefix, config_dir=world.config,
                     state_db=world.config / "s", home=world.home)


@pytest.mark.parametrize("entry", [{"permission_mode": "open"}, {"sandbox": {"off": True}},
                                   {"project": "default-cli-project"}])
def test_bad_channel_settings_stop_the_start(tmp_path, monkeypatch, entry):
    import yaml
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"owner": "U0OWNER", "channels": {"C1": {"project": "p", **entry}}}))
    monkeypatch.setattr(bridge, "CONFIG_PATH", cfg)
    with pytest.raises(SystemExit):
        bridge.load_channel_map()


def test_attachments_do_not_follow_a_symlinked_inbox(tmp_path, monkeypatch):
    root, outside = tmp_path / "proj", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "inbox").symlink_to(outside)
    monkeypatch.setattr(bridge, "_project_root", lambda pid: root)
    note, notice = bridge._save_slack_attachments({"files": [{"name": "env"}]}, "p", "1.0")
    assert note is None and "外" in notice and list(outside.iterdir()) == []


# --- with the real bwrap -----------------------------------------------------------------

def _bwrap_works():
    exe = shutil.which("bwrap")
    return bool(exe) and subprocess.run([exe, "--ro-bind", "/", "/", "--unshare-pid", "--proc", "/proc", "true"],
                                        capture_output=True).returncode == 0


real = pytest.mark.skipif(not _bwrap_works(), reason="bwrap cannot run here")


def sh(w, script, cfg=None):
    argv = sandbox.wrap(["bash", "-c", script], w.proj, cfg, prefix=w.prefix, config_dir=w.config,
                        state_db=w.config / "state.sqlite3", home=w.home)
    return subprocess.run(argv, capture_output=True, text=True, timeout=30,
                          env={**os.environ, "SLACK_BOT_TOKEN": "xoxb-secret"})


@real
def test_real_protection(world):
    w, p = world, world.proj
    for bad in ("echo y > scripts/a.py", "rm scripts/a.py", "mv scripts s2", "touch .agents/mcp_config.json",
                "echo y > .agents/skills/s/run.py", "mv .agents/skills/s .agents/skills/old",
                "mv .agents/skills .agents/old", "mv .agents old", "mv .git old", "echo y >> .git/config",
                "touch .git/hooks/pre-commit", f"echo y > {w.cli}/settings.json"):
        assert sh(w, bad).returncode != 0, bad
    assert (p / "scripts/a.py").read_text() == "x" and (p / ".agents/skills/s/run.py").read_text() == "x"
    ok = sh(w, "touch scratch/new docs/new .agents/rules/new .agents/skills/s/SKILL.md AGENTS.md "
               f"{w.cli}/new {w.cli}/bin/agentapi")
    assert ok.returncode == 0, ok.stderr
    assert (p / "scratch/new").exists() and not (w.cli / "bin/agentapi").exists()
    hidden = sh(w, f"cat {w.config}/env {w.home}/.ssh/id; echo \"token=[$SLACK_BOT_TOKEN]\"")
    assert "SLACK_BOT_TOKEN=x" not in hidden.stdout and "key" not in hidden.stdout and "token=[]" in hidden.stdout


@real
def test_real_read_only_project(world):
    w = world
    (w.home / "extra").mkdir()
    argv = sandbox.wrap(["bash", "-c", "cat tool.py && ! touch scratch/n && ! touch .agents/rules/n && "
                         f"! touch docs/n && ! touch {w.home}/extra/n && touch {w.cli}/n /tmp/n"], w.proj,
                        {"rw": [str(w.proj / "scratch"), str(w.home / "extra")]}, prefix=w.prefix,
                        config_dir=w.config, state_db=w.config / "state.sqlite3", home=w.home, read_only=True)
    done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr


@real
def test_real_git_commit_uses_the_users_git_settings(world):
    w = world
    shutil.rmtree(w.proj / ".git")
    subprocess.run(["git", "init", "-q", str(w.proj)], check=True)
    done = sh(w, f"export HOME={w.home}; touch note x.tmp && git add -A && git commit -qm m && git log -1 --format=%ae "
                 "&& git status --porcelain --ignored x.tmp")
    assert done.returncode == 0, done.stderr
    assert "u@example.com" in done.stdout and "!! x.tmp" in done.stdout
    assert sh(w, f"echo y >> {w.home}/.gitconfig").returncode != 0
    assert "pw@" not in sh(w, f"cat {w.home}/.config/git/credentials").stdout


_sandbox_git = setup_core.sandbox_git          # conftest unwraps it for everyone else


@real
def test_real_setup_git_runs_inside_the_sandbox(world, monkeypatch):
    """A repository the agent could configure: what git starts there stays inside the sandbox."""
    w = world
    shutil.rmtree(w.proj / ".git")
    subprocess.run(["git", "init", "-q", str(w.proj)], check=True)
    marker = w.home / "escaped"
    hook = w.proj / "scratch" / "monitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    subprocess.run(["git", "-C", str(w.proj), "config", "core.fsmonitor", str(hook)], check=True)
    monkeypatch.setenv("HOME", str(w.home))
    monkeypatch.setattr(setup_core, "sandbox_git", _sandbox_git)
    setup_core.use_install(w.prefix, w.config)
    done = setup_core.project_git(w.proj, "status", "--porcelain")
    assert done.returncode == 0, done.stderr
    assert not marker.exists()


@real
def test_real_timeout_kill_reaches_inside_the_sandbox(world):
    marker = world.proj / "scratch" / "alive"
    argv = sandbox.wrap(["bash", "-c", f"setsid bash -c 'sleep 1.5; touch {marker}' & sleep 30"], world.proj, None,
                        prefix=world.prefix, config_dir=world.config, state_db=world.config / "s", home=world.home)
    child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(0.5)
    agy_acp.kill_process_tree(child.pid)
    child.communicate(timeout=10)
    time.sleep(2)
    assert not marker.exists()


@real
def test_real_acp_turn_and_kill_through_the_sandbox(world):
    """agy acp (the fake one) inside bwrap: the protocol goes through its stdin/stdout, a question is
    answered, and killing it takes everything inside along."""
    import queue
    import agy_acp
    fake = world.proj / "scratch" / "fake_agy"
    fake.write_text("#!/usr/bin/env python3\n" + (Path(__file__).with_name("fake_agy.py")).read_text())
    fake.chmod(0o755)
    log = world.proj / "scratch" / "log"
    argv = sandbox.wrap(["env", f"FAKE_AGY_LOG={log}", str(fake), "acp"], world.proj, None, prefix=world.prefix,
                        config_dir=world.config, state_db=world.config / "s", home=world.home)
    events = queue.Queue()
    client = agy_acp.AcpClient(argv, cwd=str(world.proj))
    try:
        client.call("initialize", {}, timeout=30)
        client.call("session/load", {"sessionId": "s1"}, timeout=30,
                    on_result=lambda: setattr(client, "listener", lambda *e: events.put(e)))
        client.request("session/prompt", {"sessionId": "s1", "prompt": [{"type": "text", "text": "ask ls"}]},
                       lambda result, error: events.put(("done", result, error)))
        kind, *args = events.get(timeout=10)
        while kind != "request":
            kind, *args = events.get(timeout=10)
        client.respond(args[0], {"outcome": {"outcome": "selected", "optionId": "allow"}})
        while kind != "done":
            kind, *args = events.get(timeout=10)
        assert args[0] == {"stopReason": "end_turn"}
        client.kill()
        while kind != "closed":
            kind, *args = events.get(timeout=10)
    finally:
        client.close()


def test_local_bin_cannot_be_made_writable(world):
    w = world
    (w.home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
    for cfg in ({"rw": [str(w.home / ".local" / "bin")]}, {"rw": [str(w.home / ".local")]}):
        with pytest.raises(sandbox.SandboxError):
            build(w, cfg)
    elsewhere = w.home / "tools" / "gitleaks"
    elsewhere.parent.mkdir()
    elsewhere.write_text("x")
    (w.home / ".local" / "bin" / "gitleaks").symlink_to(elsewhere)
    m = mounts(build(w))
    assert m[str(elsewhere)] == "ro-bind" and m[str(w.home / "tools")] == "tmpfs"
    with pytest.raises(sandbox.SandboxError):
        build(w, {"rw": [str(w.home / "tools")]})


@real
def test_real_gitleaks_cannot_be_replaced(world):
    w = world
    local = w.home / ".local"
    assert sh(w, f"echo y > {local}/bin/gitleaks").returncode != 0       # also when ~/.local/bin did not exist
    (local / "bin" / "gitleaks").write_text("real")
    for bad in (f"echo y > {local}/bin/gitleaks", f"mv {local}/bin {local}/old", f"mv {local} {w.home}/old"):
        assert sh(w, bad).returncode != 0, bad
    assert (local / "bin" / "gitleaks").read_text() == "real"


def test_an_mcp_server_the_sandbox_hides_is_reported_and_a_sandbox_with_its_places_is_not(tmp_path, monkeypatch):
    import google_sa_mcp_setup as gsm
    home = Path.home()
    monkeypatch.setenv("GOOGLE_SA_MCP_HOME", str(home / ".local" / "share" / "google-sa-mcp"))
    monkeypatch.setenv("GOOGLE_SA_MCP_CONFIG_DIR", str(home / ".config" / "google-sa-mcp"))
    project = home / "work" / "proj"                                  # under the home: hidden unless bound
    (project / "sub").mkdir(parents=True, exist_ok=True)
    binary = gsm.binary()
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n")
    (home / ".aws").mkdir(exist_ok=True)
    gsm.write_profile("p1", {"command": ["aws", "secretsmanager", "get-secret-value"]})
    (gsm.mcp_config_dir() / "actions.log").write_text("")
    servers = [{"name": agy_acp.acp_server_name("google-sa-mcp"), "command": str(binary),
                "args": ["--profile", "p1", "--workspace", str(project)], "env": []}]
    problems = bridge._hidden_mcp_problems(servers, None, project)
    assert len(problems) == 1 and "google-sa-mcp" in problems[0]
    for place in (str(binary), str(home / ".aws"), str(gsm.mcp_config_dir() / "actions.log")):
        assert place in problems[0]
    assert str(project) not in problems[0]                            # --workspace: the run's own directory
    needs = {k: [str(p) for p in v] for k, v in gsm.sandbox_needs("p1").items()}
    assert bridge._hidden_mcp_problems(servers, needs, project) == []
    only_read = {"ro": needs["ro"] + needs["rw"]}                     # the log must be writable, not just visible
    assert "actions.log" in bridge._hidden_mcp_problems(servers, only_read, project)[0]
    assert bridge._hidden_mcp_problems([{"name": "x-acp", "command": "/usr/bin/true", "args": [], "env": []}], None, project) == []
    inside = [{"name": "x-acp", "command": "/usr/bin/true", "args": [str(project / "sub")], "env": []}]
    assert bridge._hidden_mcp_problems(inside, None, project) == []
