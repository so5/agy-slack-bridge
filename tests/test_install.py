import os
import stat

import json

import pytest

import agy_settings
import install


@pytest.fixture
def dirs(tmp_path):
    return tmp_path / "prefix", tmp_path / "cfg"


def run(dirs, *extra):
    prefix, cfg = dirs
    install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv", "--no-setup", *extra])


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_installs_code_readonly_and_config(dirs):
    prefix, cfg = dirs
    run(dirs)
    for rel in ("bridge.py", "requirements.txt", "tools/google_mcp_setup.py",
                "tools/setup_agy_project.py", "tools/hooks/script_integrity.py", "tools/hooks.json"):
        assert (prefix / rel).is_file(), rel
        assert mode(prefix / rel) == 0o444
    assert not list(prefix.rglob("__pycache__"))
    assert mode(cfg) == 0o700
    assert mode(cfg / "env") == 0o600
    assert "channels:" in (cfg / "config.yaml").read_text()


def test_unit_points_at_prefix_and_config(dirs):
    prefix, cfg = dirs
    run(dirs)
    unit = (prefix / "systemd/agy-slack-bridge.service").read_text()
    assert f"ExecStart={prefix}/.venv/bin/python {prefix}/bridge.py" in unit
    assert f"AGY_BRIDGE_CONFIG={cfg}/config.yaml" in unit


def test_rerun_never_overwrites_config_but_upgrades_code(dirs):
    prefix, cfg = dirs
    run(dirs)
    (cfg / "config.yaml").write_text("channels: {C1: {project: x}}\n")
    (cfg / "env").write_text("SLACK_BOT_TOKEN=real\n")
    (prefix / "bridge.py").chmod(0o644)
    (prefix / "bridge.py").write_text("tampered")
    (prefix / "tools" / "stale.py").write_text("old")
    run(dirs)
    assert (cfg / "config.yaml").read_text() == "channels: {C1: {project: x}}\n"
    assert (cfg / "env").read_text() == "SLACK_BOT_TOKEN=real\n"
    assert (prefix / "bridge.py").read_text() == (install.REPO_ROOT / "bridge.py").read_text()
    assert not (prefix / "tools" / "stale.py").exists()


def test_refuses_to_install_onto_checkout(tmp_path):
    with pytest.raises(SystemExit):
        install.main(["--prefix", str(install.REPO_ROOT), "--no-venv", "--no-config"])


def test_config_only_leaves_prefix_alone(dirs):
    prefix, cfg = dirs
    run(dirs, "--no-config")
    assert not cfg.exists()
    before = (prefix / "bridge.py").stat().st_mtime_ns
    install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--config-only"])
    assert (cfg / "config.yaml").exists()
    assert (prefix / "bridge.py").stat().st_mtime_ns == before


def test_config_only_without_install_fails(dirs):
    prefix, cfg = dirs
    with pytest.raises(SystemExit):
        install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--config-only"])


def test_settings_get_machine_wide_denies_and_no_allow(dirs):
    prefix, cfg = dirs
    mcp_home, mcp_config = agy_settings.google_mcp_dirs()
    run(dirs)
    data = json.loads(agy_settings.GLOBAL_SETTINGS_PATH.read_text())
    deny = data["permissions"]["deny"]
    for rule in (f"read_file({prefix.resolve()})", f"write_file({prefix.resolve()})",
                 f"read_file({cfg.resolve()})", f"write_file({cfg.resolve()})"):
        assert rule in deny
    for rule in (f"read_file({mcp_home})", f"write_file({mcp_home})",
                 f"read_file({mcp_config})", f"write_file({mcp_config})"):
        assert rule in deny
    assert "allow" not in data["permissions"]
    run(dirs)  # idempotent
    assert json.loads(agy_settings.GLOBAL_SETTINGS_PATH.read_text()) == data


def test_no_settings_flag_leaves_settings_alone(dirs):
    run(dirs, "--no-settings")
    assert not agy_settings.GLOBAL_SETTINGS_PATH.exists()


def test_setup_offer_yes_runs_setup_no_prints_command(dirs, capsys, monkeypatch):
    prefix, cfg = dirs
    ran = []
    for answer, expect_run in (("", True), ("y", True), ("n", False)):
        ran.clear()
        install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv"],
                     input_fn=lambda _p, a=answer: a, runner=lambda cmd: ran.append(cmd))
        assert bool(ran) == expect_run
    out = capsys.readouterr().out
    assert "後で設定する場合は" in out and f"{prefix.resolve()}/tools/setup_agy_project.py" in out
    assert ran == []
    install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv"],
                 input_fn=lambda _p: "y", runner=lambda cmd: ran.append(cmd))
    assert ran[0][1:] == [f"{prefix.resolve()}/tools/setup_agy_project.py", "--prefix", str(prefix.resolve()),
                          "--bridge-config-dir", str(cfg.resolve())]


def test_global_hook_is_registered_alongside_other_hooks_and_idempotently(dirs):
    prefix, cfg = dirs
    agy_settings.GLOBAL_HOOKS_PATH.write_text(json.dumps({"other": {"Stop": []}}))
    run(dirs)
    data = json.loads(agy_settings.GLOBAL_HOOKS_PATH.read_text())
    assert data["other"] == {"Stop": []}
    cmd = data["script-integrity"]["PreToolUse"][0]["hooks"][0]["command"]
    assert cmd == f"python3 {prefix.resolve()}/tools/hooks/script_integrity.py --config-dir {cfg.resolve()}"
    run(dirs)
    assert json.loads(agy_settings.GLOBAL_HOOKS_PATH.read_text()) == data


def test_no_settings_flag_also_skips_the_hook(dirs):
    run(dirs, "--no-settings")
    assert not agy_settings.GLOBAL_HOOKS_PATH.exists()


def test_unit_pins_agy_by_absolute_path_and_documents_the_invariants(dirs, monkeypatch, tmp_path):
    fake_agy = tmp_path / "bin" / "agy"
    fake_agy.parent.mkdir()
    fake_agy.write_text("#!/bin/sh\n")
    fake_agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_agy.parent}:{os.environ['PATH']}")
    prefix, cfg = dirs
    run(dirs)
    unit = (prefix / "systemd/agy-slack-bridge.service").read_text()
    assert f"Environment=AGY_BIN={fake_agy.resolve()}\n" in unit
    assert "journalctl --user -u agy-slack-bridge.service" in unit
    assert "must be the same directory the" in unit


def test_unit_without_agy_on_path_warns_and_omits_the_line(dirs, monkeypatch, capsys):
    monkeypatch.setenv("PATH", "/nonexistent")
    prefix, cfg = dirs
    run(dirs)
    assert "AGY_BIN" not in (prefix / "systemd/agy-slack-bridge.service").read_text()
    assert "agy が PATH に見つかりません" in capsys.readouterr().out


def test_install_saves_a_private_backup_of_the_safety_files(tmp_path):
    prefix, cfg = tmp_path / "prefix", tmp_path / "cfg"
    install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv", "--no-setup", "--no-settings"])
    for rel in ("tools/hooks/script_integrity.py", "tools/hooks.json", "tools/agent-safety-rules.md"):
        assert (cfg / "safety-backup" / rel).read_bytes() == (prefix / rel).read_bytes()


def test_offer_setup_survives_ctrl_c_and_the_child_keeps_the_default_handler(tmp_path):
    import signal
    import subprocess
    import sys

    seen = {}

    def runner(cmd):
        # the parent swallows SIGINT while the setup runs, but must not hand an ignored SIGINT to the child
        seen["parent"] = signal.getsignal(signal.SIGINT)
        seen["child"] = subprocess.run(
            [sys.executable, "-c", "import signal;print(signal.getsignal(signal.SIGINT) is signal.default_int_handler)"],
            capture_output=True, text=True).stdout.strip()

    before = signal.getsignal(signal.SIGINT)
    install.offer_setup(tmp_path / "p", tmp_path / "c", input_fn=lambda _: "", runner=runner)
    assert seen["child"] == "True" and seen["parent"] not in (signal.SIG_DFL, signal.SIG_IGN, before)
    assert signal.getsignal(signal.SIGINT) is before

    def interrupted(_):
        raise KeyboardInterrupt
    install.offer_setup(tmp_path / "p", tmp_path / "c", input_fn=interrupted, runner=runner)   # no traceback


def test_install_google_mcp_makes_a_dedicated_venv_and_upgrades(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, check=False):
        calls.append(cmd)
        if cmd[1:3] == ["-m", "venv"]:
            (tmp_path / "gm" / ".venv" / "bin").mkdir(parents=True)
            (tmp_path / "gm" / ".venv" / "bin" / "python").write_text("")

    install.install_google_mcp(tmp_path / "gm", "/src/google-mcp", fake_run)
    assert calls[0][1:3] == ["-m", "venv"] and calls[0][3] == str(tmp_path / "gm" / ".venv")
    assert calls[1] == [str(tmp_path / "gm" / ".venv" / "bin" / "pip"), "install", "-q", "--upgrade", "/src/google-mcp"]
    install.install_google_mcp(tmp_path / "gm", "/src/google-mcp", fake_run)   # venv exists: only the pip step
    assert len(calls) == 3


def test_with_google_mcp_flag_installs_into_google_mcp_home(dirs, monkeypatch):
    seen = []
    monkeypatch.setattr(install, "install_google_mcp", lambda home, src, run: seen.append((home, src)))
    run(dirs, "--with-google-mcp", "--google-mcp-src", "/x/gm")
    assert seen == [(agy_settings.google_mcp_dirs()[0], "/x/gm")]
    seen.clear()
    run(dirs)
    assert seen == []
