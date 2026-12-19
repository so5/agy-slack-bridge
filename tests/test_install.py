import json
import os
import stat
import subprocess
import sys

import pytest

import agy_settings
import bridge_config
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
    for rel in ("bridge.py", "requirements.txt", "tools/google_sa_mcp_setup.py",
                "tools/setup_agy_project.py", "tools/agent-safety-rules.md"):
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
    mcp_home, mcp_config = agy_settings.google_sa_mcp_dirs()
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


def test_the_retired_hook_is_unregistered_and_other_hooks_stay(dirs):
    agy_settings.GLOBAL_HOOKS_PATH.write_text(json.dumps({"other": {"Stop": []}, "script-integrity": {"PreToolUse": []}}))
    run(dirs)
    assert json.loads(agy_settings.GLOBAL_HOOKS_PATH.read_text()) == {"other": {"Stop": []}}


def test_no_settings_flag_also_leaves_hooks_alone(dirs):
    agy_settings.GLOBAL_HOOKS_PATH.write_text(json.dumps({"script-integrity": {}}))
    run(dirs, "--no-settings")
    assert "script-integrity" in agy_settings.GLOBAL_HOOKS_PATH.read_text()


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


def test_unit_without_agy_on_path_warns_and_omits_the_line(dirs, monkeypatch, capsys):
    monkeypatch.setenv("PATH", "/nonexistent")
    prefix, cfg = dirs
    run(dirs)
    assert "AGY_BIN" not in (prefix / "systemd/agy-slack-bridge.service").read_text()
    assert "agy が PATH に見つかりません" in capsys.readouterr().out


def test_on_a_terminal_it_asks_for_the_tokens_and_shows_the_claim_command(dirs, capsys, monkeypatch):
    prefix, cfg = dirs
    monkeypatch.setattr(install.deps, "WRAPPER_PATH", prefix / "no-wrapper")
    ran = []
    install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv"],
                 input_fn=lambda _p: "", runner=lambda cmd: ran.append(cmd))    # Enter: no tool installer
    assert len(ran) == 1 and ran[0][-1] == "--initial"
    out = capsys.readouterr().out
    assert "/agy-setup claim " in out and "systemctl --user" in out
    code = out.split("/agy-setup claim ")[1].split()[0]
    import claim
    assert claim.verify(cfg.resolve(), code) is None


def test_after_the_owner_is_set_no_code_is_made(dirs, capsys):
    prefix, cfg = dirs
    run(dirs)
    assert "--claim-code" in capsys.readouterr().out and not (cfg / "claim.json").exists()
    (cfg / "config.yaml").write_text("owner: U0OWNER\nchannels: {}\n")
    run(dirs)
    out = capsys.readouterr().out
    assert "claim" not in out and "管理チャンネルにする" in out


def test_the_tool_installer_is_set_up_only_on_request(dirs, monkeypatch):
    prefix, cfg = dirs
    asked = []
    monkeypatch.setattr(install.deps, "enable_tool_install", lambda user, replace=False: asked.append(replace))
    run(dirs)
    assert asked == []
    run(dirs, "--enable-tool-install")
    install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv"],
                 input_fn=lambda p: "y" if "agy-setup" in p else "", runner=lambda cmd: None)
    assert asked == [False] * 2


def test_once_set_up_the_tool_installer_needs_no_root_again(dirs, monkeypatch, capsys):
    install.deps.WRAPPER_PATH.write_text((install.deps.CHEF_SOURCE / "agy_tool_install.py").read_text())
    monkeypatch.setattr(install.deps, "tool_install_enabled", lambda: True)
    monkeypatch.setattr(install.deps, "root_state", lambda *a, **k: install.deps.RootState("current"))
    run(dirs, "--enable-tool-install")                      # conftest fails the test if anything uses root
    assert "準備してあります" in capsys.readouterr().out


def test_recipes_stay_out_of_the_prefix_and_old_copies_are_removed(dirs):
    prefix, cfg = dirs
    (prefix / "tools/chef/cookbooks").mkdir(parents=True)
    (prefix / "tools/chef/cookbooks/old.rb").write_text("x")
    (prefix / "tools/tool_catalog.json").write_text("{}")
    run(dirs)
    assert not (prefix / "tools/chef").exists() and not (prefix / "tools/tool_catalog.json").exists()
    assert install.version.read_release(prefix / "release.json") == install.version.current()


@pytest.mark.parametrize("state,answer,flags,updated,said", [
    ("stale", None, [], False, "--update-recipes"),                 # not on a terminal, or --no-setup
    ("stale", "n", [], False, "--update-recipes"),
    ("stale", "", [], True, "更新しました"),
    ("stale", None, ["--update-recipes"], True, "更新しました"),
    ("newer", "", [], False, "--replace-recipes"),
    ("newer", None, ["--replace-recipes"], True, "更新しました"),
    ("current", "", [], False, None),
    ("absent", None, [], False, None)])
def test_the_root_area_is_updated_only_when_changed_and_agreed(dirs, monkeypatch, capsys, state, answer, flags,
                                                               updated, said):
    prefix, cfg = dirs
    done = []
    monkeypatch.setattr(install.deps, "root_state",
                        lambda *a, **k: install.deps.RootState(state, ("レシピ",), "3.5.1", "3.5.2"))
    monkeypatch.setattr(install.deps, "deploy", lambda *a, **k: done.append(1))
    if state != "absent":
        install.deps.WRAPPER_PATH.write_text("x")                  # prepared before: no question about that
    args = ["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv", *flags]
    if answer is None:
        install.main([*args, "--no-setup"])
    else:
        install.main(args, input_fn=lambda p: answer if "更新しますか" in p else "n", runner=lambda cmd: None)
    out = capsys.readouterr().out
    assert bool(done) is updated
    if said:
        assert said in out and (updated or f"--prefix {prefix.resolve()}" in out)
    else:
        assert "root の場所" not in out


def test_the_command_to_run_again_is_the_one_the_installer_gave(monkeypatch):
    monkeypatch.setenv(install.INSTALL_COMMAND_ENV, "curl -fsSL URL | sh -s --")
    assert install.install_command(["--update-recipes"]) == "curl -fsSL URL | sh -s -- --update-recipes"


def test_the_initial_setup_survives_ctrl_c_and_the_child_keeps_the_default_handler(tmp_path):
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
    install.run_initial_setup(tmp_path / "p", tmp_path / "c", runner=runner)
    assert seen["child"] == "True" and seen["parent"] not in (signal.SIG_DFL, signal.SIG_IGN, before)
    assert signal.getsignal(signal.SIGINT) is before


def test_the_manifest_takes_names_and_the_command(capsys):
    import manifest
    import yaml
    data = yaml.safe_load(manifest.build("second", "agy2", "/agy-setup-test"))
    assert data["features"]["slash_commands"][0]["command"] == "/agy-setup-test"
    assert data["display_information"]["name"] == "second" and data["features"]["bot_user"]["display_name"] == "agy2"
    assert {"commands", "groups:write"} <= set(data["oauth_config"]["scopes"]["bot"])
    assert manifest.main(["--command", "bad"]) == 2


def test_install_google_sa_mcp_makes_a_dedicated_venv_and_upgrades(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, check=False):
        calls.append(cmd)
        if cmd[1:3] == ["-m", "venv"]:
            (tmp_path / "gm" / ".venv" / "bin").mkdir(parents=True)
            (tmp_path / "gm" / ".venv" / "bin" / "python").write_text("")

    install.install_google_sa_mcp(tmp_path / "gm", "/src/google-sa-mcp", fake_run)
    assert calls[0][1:3] == ["-m", "venv"] and calls[0][3] == str(tmp_path / "gm" / ".venv")
    assert calls[1] == [str(tmp_path / "gm" / ".venv" / "bin" / "pip"), "install", "-q", "--upgrade", "/src/google-sa-mcp"]
    install.install_google_sa_mcp(tmp_path / "gm", "/src/google-sa-mcp", fake_run)   # venv exists: only the pip step
    assert len(calls) == 3


def test_with_google_sa_mcp_flag_installs_into_google_sa_mcp_home(dirs, monkeypatch):
    seen = []
    monkeypatch.setattr(install, "install_google_sa_mcp", lambda home, src, run: seen.append((home, src)))
    run(dirs, "--with-google-sa-mcp", "--google-sa-mcp-src", "/x/gm")
    assert seen == [(agy_settings.google_sa_mcp_dirs()[0], "/x/gm")]
    seen.clear()
    run(dirs)
    assert seen == []


def test_the_install_records_its_config_dir_and_its_tools_use_it(tmp_path, capsys):
    prefix, cfg = tmp_path / "trial", tmp_path / "trial-cfg"
    install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv", "--no-setup"])
    assert bridge_config.default_config_dir(prefix) == cfg.resolve()
    install.main(["--prefix", str(prefix), "--no-venv", "--no-setup"])              # again, without --config-dir
    assert bridge_config.default_config_dir(prefix) == cfg.resolve()
    assert str(cfg.resolve() / "config.yaml") in capsys.readouterr().out
    run = subprocess.run([sys.executable, str(prefix / "tools" / "setup_agy_project.py"), "--claim-code"],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert f"設定ディレクトリ: {cfg.resolve()}" in run.stdout and (cfg / "claim.json").exists()
    assert bridge_config.default_config_dir(tmp_path / "elsewhere") == bridge_config.DEFAULT_CONFIG_DIR
