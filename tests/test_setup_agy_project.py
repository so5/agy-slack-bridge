import json
import os
import re
import stat
import subprocess
import uuid
from pathlib import Path

import pytest
import yaml

import agy_models
import agy_settings
import install
import report
import setup_agy_project as setup
import setup_core


class Scripted(setup.Prompter):
    """Answers prompts by substring of their text; anything unmatched is Enter."""

    def __init__(self, answers=None, secrets=None):
        self.answers = answers or {}
        self.secrets = secrets or {}
        self.asked = []
        super().__init__(input_fn=self._in, secret_fn=self._sec, out=lambda *_: None)

    def _in(self, prompt):
        self.asked.append(prompt)
        for needle, ans in self.answers.items():
            if needle in prompt:
                if isinstance(ans, list):  # successive answers for a re-prompted question
                    return ans.pop(0) if len(ans) > 1 else ans[0]
                return ans
        return ""

    def _sec(self, prompt):
        for needle, ans in self.secrets.items():
            if needle in prompt:
                return ans
        return ""


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fake machine: own agy dirs, an installed prefix + config dir, one target repo,
    and a fake `agy --new-project` that registers the cwd the way the real one does."""
    gemini = tmp_path / "gemini"
    monkeypatch.setattr(agy_settings, "GLOBAL_SETTINGS_PATH", gemini / "settings.json")
    monkeypatch.setattr(setup_core, "AGY_PROJECTS_DIR", gemini / "projects")
    (gemini / "projects").mkdir(parents=True)

    prefix, cfg = tmp_path / "prefix", tmp_path / "cfg"
    install.main(["--prefix", str(prefix), "--config-dir", str(cfg), "--no-venv", "--no-setup"])

    target = tmp_path / "proj"
    target.mkdir()
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    (target / ".gitignore").write_text("*.pyc\n")

    registered = []

    def fake_register(target_dir):
        pid = str(uuid.uuid4())
        registered.append(pid)
        (gemini / "projects" / f"{pid}.json").write_text(json.dumps({
            "id": pid, "name": target_dir.name,
            "projectResources": {"resources": [{"folderUri": f"file://{target_dir}"}]}}))

    monkeypatch.setattr(setup_core, "register_agy_project", fake_register)
    monkeypatch.setattr(setup, "fetch_agy_models", lambda *_: [
        ("m1-high", "Model 1 (High)"), ("m1-low", "Model 1 (Low)"),
        ("gemini-x-high", "Gemini X (High)"), ("gemini-x-low", "Gemini X (Low)")])
    return type("Env", (), dict(tmp=tmp_path, gemini=gemini, prefix=prefix, cfg=cfg,
                                target=target, registered=registered))


def pname(env, target=None):
    """The default profile name of a project: its agy project id."""
    t = (target or env.target).resolve()
    if setup_core.find_agy_project_json(t) is None:
        setup_core.register_agy_project(t)          # the id exists only once agy knows the project
    return setup_core.find_agy_project_json(t).stem


def run(env, ask=None, target=None, *extra):
    setup.main([str(target or env.target), "--prefix", str(env.prefix),
                "--bridge-config-dir", str(env.cfg), *extra], ask=ask or Scripted())


def settings(env):
    return json.loads(env.gemini.joinpath("settings.json").read_text())


def project_json(env):
    (path,) = (env.gemini / "projects").glob("*.json")
    return path


def channels(env):
    return yaml.safe_load((env.cfg / "config.yaml").read_text())["channels"]


def test_fresh_setup_registers_links_and_denies(env):
    run(env)
    assert len(env.registered) == 1
    for name in agy_settings.SHARED_RULES:
        rule = agy_settings.GLOBAL_RULES_DIR / name
        assert rule.is_symlink() and rule.resolve() == (env.prefix / "tools" / name).resolve()
        assert rule.read_text().startswith("---\ntrigger: always_on\n---\n")  # agy needs the frontmatter
        assert not (env.target / ".agents/rules" / name).exists()   # agy does not read a link out of the project
    assert not (env.target / "AGENTS.md").exists()  # AGENTS.md stays the agent's to edit
    assert "scratch/" in (env.target / ".gitignore").read_text()

    s = settings(env)
    assert s["trustedWorkspaces"] == [str(env.target.resolve())]
    deny = s["permissions"]["deny"]
    # machine-wide denies (prefix, config dir) come from install.py; setup adds only its own
    assert f"read_file({env.prefix.resolve()})" in deny and f"write_file({env.cfg.resolve()})" in deny
    # the agent extension configs (MCP servers, hooks) are write-protected (even when absent); the
    # project's rules and AGENTS.md stay editable; the shared rules are protected machine-wide
    t = env.target.resolve()
    assert [d for d in deny if str(t) in d] == [
        f"write_file({t}/.agents/mcp_config.json)", f"write_file({t}/.agents/hooks.json)"]
    assert "allow" not in s["permissions"]  # never writes machine-wide allow


def test_idempotent(env):
    answers = {"任意の項目": "y", "チャンネル ID": "C0TEST123", "表示名": "Bot", "アイコン絵文字": ":robot_face:"}
    run(env, Scripted(answers))
    snap = lambda: (settings(env), (env.target / ".gitignore").read_text(), (env.cfg / "config.yaml").read_text())
    before = snap()
    run(env, Scripted({"Slack チャンネルを対応づけ": "y"}))  # Enter on every value keeps it
    assert snap() == before
    assert len(env.registered) == 1


def test_failed_registration_still_sets_up_files_but_nothing_project_specific(env, monkeypatch):
    monkeypatch.setattr(setup_core, "register_agy_project", lambda d: None)
    ask = Scripted({"Drive CLI": "y"})
    run(env, ask)
    assert env.registered == []
    assert not any("チャンネル" in p for p in ask.asked)
    assert channels(env) == {}


def test_links_of_earlier_setups_are_removed_and_other_files_kept(env, capsys):
    rules = env.target / ".agents/rules"
    rules.mkdir(parents=True)
    (rules / "agent-safety-rules.md").symlink_to(env.prefix / "tools/agent-safety-rules.md")
    (rules / "tool-usage-rules.md").write_text("mine")
    run(env)
    assert not (rules / "agent-safety-rules.md").is_symlink()
    assert (rules / "tool-usage-rules.md").read_text() == "mine" and "手で置かれた" in capsys.readouterr().out
    assert (env.prefix / "tools/agent-safety-rules.md").is_file()


def test_rule_links_stay_while_the_shared_place_holds_something_else(env, capsys):
    other = agy_settings.GLOBAL_RULES_DIR / "agent-safety-rules.md"
    other.unlink()
    other.write_text("someone else's")
    link = env.target / ".agents/rules/agent-safety-rules.md"
    link.parent.mkdir(parents=True)
    link.symlink_to(env.prefix / "tools/agent-safety-rules.md")
    run(env)
    out = capsys.readouterr().out
    assert other.read_text() == "someone else's" and link.is_symlink()
    assert "変更しません" in out and "[保留]" in out


def test_a_rules_directory_pointing_outside_the_project_is_not_cleaned(env):
    (env.target / ".agents").mkdir()
    (env.target / ".agents/rules").symlink_to(agy_settings.GLOBAL_RULES_DIR)
    run(env)
    assert (agy_settings.GLOBAL_RULES_DIR / "agent-safety-rules.md").is_symlink()


def test_a_broken_shared_rule_link_is_replaced(env, tmp_path):
    rule = agy_settings.GLOBAL_RULES_DIR / "agent-safety-rules.md"
    rule.unlink()
    rule.symlink_to(tmp_path / "gone/tools/agent-safety-rules.md")
    run(env)
    assert rule.resolve() == (env.prefix / "tools/agent-safety-rules.md").resolve()


def test_set_tokens_are_kept_unless_confirmed(env):
    (env.cfg / "env").write_text("SLACK_BOT_TOKEN=xoxb-old\nSLACK_APP_TOKEN=xapp-old\n")
    run(env, Scripted(secrets={"SLACK_BOT_TOKEN": "xoxb-new"}))
    assert "xoxb-old" in (env.cfg / "env").read_text()


def test_set_tokens_are_replaced_on_yes_and_blank_keeps_the_old(env):
    (env.cfg / "env").write_text("SLACK_BOT_TOKEN=xoxb-old\nSLACK_APP_TOKEN=xapp-old\n")
    ask = Scripted({"入れ直しますか": "y"}, secrets={"SLACK_BOT_TOKEN": "xoxb-new"})
    run(env, ask)
    text = (env.cfg / "env").read_text()
    assert "xoxb-new" in text and "xapp-old" in text
    assert any("git の外" in q for q in ask.asked)


def test_old_project_level_hook_is_removed_so_it_does_not_fire_twice(env):
    agents = env.target / ".agents"
    agents.mkdir()
    (agents / "hooks.json").write_text(json.dumps({"script-integrity": {"PreToolUse": []}}))
    run(env)
    assert not (agents / "hooks.json").exists()

    (agents / "hooks.json").write_text(json.dumps({
        "script-integrity": {"PreToolUse": []}, "mine": {"Stop": []}}))
    run(env)
    assert json.loads((agents / "hooks.json").read_text()) == {"mine": {"Stop": []}}

    (agents / "hooks.json").write_text(json.dumps({"mine": {"Stop": []}}))
    run(env)  # someone else's hooks.json is left alone
    assert json.loads((agents / "hooks.json").read_text()) == {"mine": {"Stop": []}}


def test_refuses_targets_inside_install_or_config_dir(env):
    for bad in (env.prefix, env.prefix / "tools", env.cfg):
        with pytest.raises(SystemExit):
            run(env, target=bad)


def test_requires_installed_prefix(env, tmp_path):
    with pytest.raises(SystemExit):
        setup.main([str(env.target), "--prefix", str(tmp_path / "nothing")], ask=Scripted())


def test_git_is_mandatory_and_initialized_without_asking(env, tmp_path, capsys):
    other = tmp_path / "nogit"
    other.mkdir()
    ask = Scripted()
    run(env, ask, target=other)
    assert (other / ".git").exists()
    assert not any("git" in p for p in ask.asked)
    assert "git リポジトリとして初期化しました" in capsys.readouterr().out


def test_missing_target_is_created_when_confirmed(env, tmp_path):
    new = tmp_path / "brand-new"
    run(env, Scripted(), target=new)
    assert (new / ".git").is_dir() and str(new.resolve()) in settings(env)["trustedWorkspaces"]


def test_refuses_without_a_terminal(env):
    with pytest.raises(SystemExit):
        setup.main([str(env.target), "--prefix", str(env.prefix), "--bridge-config-dir", str(env.cfg)])


# --- Drive ------------------------------------------------------------------------

# --- Slack channel mapping ------------------------------------------------------------

def test_channel_mapping_written_with_project_id_and_all_fields(env):
    run(env, Scripted({
        "任意の項目": "y", "チャンネル ID": "C0TEST123", "表示名": "Helper", "アイコン絵文字": ":abacus:",
        "モデル": "2", "effort": "high"}))
    pid = project_json(env).stem
    assert channels(env) == {"C0TEST123": {
        "project": pid, "display_name": "Helper", "icon_emoji": ":abacus:",
        "model": "gemini-x", "effort": "high"}}
    assert (env.cfg / "config.yaml.bak").exists()
    assert "# Example entries" in (env.cfg / "config.yaml").read_text()  # comments survive


def test_channel_prompts_reject_bad_values_then_accept(env):
    ask = Scripted({"任意の項目": "y", "チャンネル ID": ["nope", "C0TEST123"], "モデル": "2", "effort": ["extreme", "low"],
                    "アイコン絵文字": ["bad name", "abacus"]})
    run(env, ask)
    e = channels(env)["C0TEST123"]
    assert (e["effort"], e["icon_emoji"]) == ("low", ":abacus:")


def test_rerun_shows_current_values_and_dash_clears(env):
    run(env, Scripted({"任意の項目": "y", "チャンネル ID": "C0TEST123", "表示名": "Helper", "モデル": "1"}))
    ask = Scripted({"任意の項目": "y", "Slack チャンネルを対応づけ": "y", "モデル": "-", "表示名": "Renamed"})
    run(env, ask)
    e = channels(env)["C0TEST123"]
    assert e["display_name"] == "Renamed" and "model" not in e
    assert any("チャンネル ID [C0TEST123]" in p for p in ask.asked)


def test_unknown_keys_of_an_existing_entry_are_preserved(env):
    run(env, Scripted({"チャンネル ID": "C0TEST123"}))
    cfg = env.cfg / "config.yaml"
    data = yaml.safe_load(cfg.read_text())
    data["channels"]["C0TEST123"]["future_key"] = {"a": 1}
    cfg.write_text(yaml.safe_dump(data))
    run(env, Scripted({"任意の項目": "y", "Slack チャンネルを対応づけ": "y", "表示名": "X"}))
    assert channels(env)["C0TEST123"]["future_key"] == {"a": 1}


def test_channel_of_another_project_is_not_taken_over_by_default(env, tmp_path):
    run(env, Scripted({"任意の項目": "y", "チャンネル ID": "C0TEST123", "表示名": "first"}))
    second = tmp_path / "proj2"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    run(env, Scripted({"任意の項目": "y", "チャンネル ID": "C0TEST123", "表示名": "second"}), target=second)
    assert channels(env)["C0TEST123"]["display_name"] == "first"
    run(env, Scripted({"任意の項目": "y", "チャンネル ID": "C0TEST123", "置き換えますか": "y", "表示名": "second"}),
        target=second)
    assert channels(env)["C0TEST123"]["display_name"] == "second"


# --- tokens -------------------------------------------------------------------------

def test_tokens_filled_only_when_unset_and_file_stays_private(env):
    run(env, Scripted(secrets={"SLACK_BOT_TOKEN": "xoxb-real", "SLACK_APP_TOKEN": "xapp-real"}))
    text = (env.cfg / "env").read_text()
    assert "SLACK_BOT_TOKEN=xoxb-real" in text and "SLACK_APP_TOKEN=xapp-real" in text
    assert stat.S_IMODE(os.stat(env.cfg / "env").st_mode) == 0o600
    run(env, Scripted(secrets={"SLACK_BOT_TOKEN": "xoxb-other"}))
    assert "SLACK_BOT_TOKEN=xoxb-real" in (env.cfg / "env").read_text()


def test_the_owner_is_asked_with_the_tokens_and_bad_ids_are_refused(env):
    run(env, Scripted({"owner の Slack ユーザー ID": ["@me", "U0OWNER1"], "チャンネル ID": "C0TEST123"}))
    data = yaml.safe_load((env.cfg / "config.yaml").read_text())
    assert data["owner"] == "U0OWNER1" and "C0TEST123" in data["channels"]
    run(env)                                                   # Enter keeps it
    assert yaml.safe_load((env.cfg / "config.yaml").read_text())["owner"] == "U0OWNER1"


# --- picking an existing agy project -----------------------------------------------

def _existing_project(env, name, folder, pid=None):
    pid = pid or str(uuid.uuid4())
    data = {"id": pid, "name": name}
    if folder is not None:
        data["projectResources"] = {"resources": [{"folderUri": f"file://{folder}"}]}
    (env.gemini / "projects" / f"{pid}.json").write_text(json.dumps(data))
    return pid


def run_menu(env, ask):
    setup.main(["--prefix", str(env.prefix), "--bridge-config-dir", str(env.cfg)], ask=ask)


def test_existing_project_can_be_picked_from_the_list(env, tmp_path):
    folder = tmp_path / "already-there"
    folder.mkdir()
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    pid = _existing_project(env, "already", folder.resolve())
    ask = Scripted({"番号": "1", "チャンネル ID": "C0TEST123"})
    run_menu(env, ask)
    assert env.registered == []  # not re-registered with agy
    assert channels(env)["C0TEST123"]["project"] == pid
    assert str(folder.resolve()) in settings(env)["trustedWorkspaces"]


def test_project_without_a_directory_only_gets_drive_and_channel_setup(env):
    pid = _existing_project(env, "chat-only", None)
    run_menu(env, Scripted({"番号": "1", "チャンネル ID": "C0TEST123"}))
    assert channels(env)["C0TEST123"]["project"] == pid
    assert "trustedWorkspaces" not in settings(env) if env.gemini.joinpath("settings.json").exists() else True
    assert not (env.tmp / "chat-only").exists()


def test_menu_rejects_unknown_numbers_and_accepts_a_path_or_zero(env, tmp_path):
    _existing_project(env, "one", None)
    new = tmp_path / "fresh"
    ask = Scripted({"番号": ["7", "0"], "ディレクトリのパス": str(new)})
    run_menu(env, ask)
    assert (new / ".git").is_dir()
    assert len(env.registered) == 1
    ask = Scripted({"番号": str(tmp_path / "other"), "上書きしますか": "y"})
    (tmp_path / "other").mkdir()
    run_menu(env, ask)
    assert (tmp_path / "other/.git").is_dir()


def test_optional_shared_files_become_rules_and_warn_without_frontmatter(env, capsys, monkeypatch):
    shared = env.cfg / "shared"
    shared.mkdir()
    (shared / "local-tools.md").write_text("---\ntrigger: always_on\n---\ntools\n")
    (shared / "other.md").write_text("no frontmatter here\n")
    monkeypatch.setattr(setup_core, "OPTIONAL_SHARED_FILES", ["local-tools.md", "other.md"])
    run(env)
    rules = env.target / ".agents/rules"
    assert not (rules / "local-tools.md").is_symlink()         # a copy: the agent cannot read into the config dir
    assert (rules / "local-tools.md").read_bytes() == (shared / "local-tools.md").read_bytes()
    assert (rules / "other.md").read_text() == "no frontmatter here\n"
    out = capsys.readouterr().out
    assert f"{shared / 'other.md'} に frontmatter" in out
    assert f"{shared / 'local-tools.md'} に frontmatter" not in out
    assert not (env.target / "AGENTS.md").exists()


def test_legacy_links_and_agents_md_lines_are_migrated_but_foreign_ones_kept(env):
    agents = env.target / ".agents"
    agents.mkdir()
    (agents / "agent-safety-rules.md").symlink_to(env.prefix / "tools/agent-safety-rules.md")
    foreign = env.tmp / "elsewhere.md"
    foreign.write_text("mine")
    (agents / "local-tools.md").symlink_to(foreign)  # not ours: leave it
    (env.target / "AGENTS.md").write_text(
        "@[エージェント安全規則](.agents/agent-safety-rules.md)\n"
        "@[このマシンで使えるツール](.agents/local-tools.md)\n# my own notes\n")
    run(env)
    assert not (agents / "agent-safety-rules.md").exists()
    assert (agents / "local-tools.md").is_symlink()
    assert (env.target / "AGENTS.md").read_text() == (
        "@[このマシンで使えるツール](.agents/local-tools.md)\n# my own notes\n")
    assert not (agents / "rules/agent-safety-rules.md").exists()


def menu_session(env, answers):
    ask = Scripted(answers)
    return setup.Session(ask, env.prefix.resolve(), env.cfg.resolve()), ask


# --- Google (google-sa-mcp) -------------------------------------------------------------------

import google_sa_mcp_setup  # noqa: E402


def sa_key(email="sa@proj.iam.gserviceaccount.com"):
    return {"type": "service_account", "client_email": email, "private_key": "-----BEGIN PRIVATE KEY-----\nSECRETKEY\n"}


def mcp_answers(env, email="sa@proj.iam.gserviceaccount.com", **extra):
    f = env.tmp / f"key-{email.split('@')[0]}.json"
    f.write_text(json.dumps(sa_key(email)))
    return {"（google-sa-mcp）を使いますか": "y", "サービスアカウントの JSON 鍵のパス": str(f), "元の鍵ファイル": "n", **extra}


def mcp_allow(env):
    return json.loads(project_json(env).read_text())["permissionGrants"]["permissionGrants"]["allow"]


# --- Google update menu (project already has a profile) --------------------------------

def _drive_project(env, target=None, email="sa@proj.iam.gserviceaccount.com"):
    """A project with a service-account profile (key imported) created through the script; returns the profile name."""
    t = target or env.target
    run(env, Scripted(mcp_answers(env, email)), target=t)
    return google_sa_mcp_setup.current_profile(t)


def _drive_menu(env, answers):
    """main menu: project 1 -> project menu 3 (Drive) -> the scripted drive-menu answers -> back -> quit"""
    session, ask = menu_session(env, answers)
    setup.main_menu(session)
    return ask


def _second_project(env, tmp_path):
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    return second


def test_channel_asks_only_the_channel_id_then_whether_to_continue_with_the_optional_items(env):
    ask = Scripted({"チャンネル ID": "C0TEST123"})            # the optional-items question: Enter = no
    run(env, ask)
    assert channels(env)["C0TEST123"] == {"project": project_json(env).stem}
    asked = [p for p in ask.asked if "表示名" in p or "モデル" in p or "effort" in p]
    assert len(asked) == 1 and "任意の項目" in asked[0]       # only the gate mentions them


def test_required_settings_come_before_the_optional_drive_cli(env):
    ask = Scripted({"チャンネル ID": "C0TEST123", **mcp_answers(env)})
    run(env, ask)
    order = [p for p in ask.asked if "チャンネル ID" in p or "Slack トークン" in p or "SLACK_" in p or "google-sa-mcp" in p]
    assert [("チャンネル" in p, "Drive" in p) for p in order][0] == (True, False)
    assert "Drive" in order[-1]


# --- project list status ------------------------------------------------------------------

def _status(env, capsys):
    session, ask = menu_session(env, {})
    setup.main_menu(session)                 # Enter = quit; the list is what we look at
    return capsys.readouterr().out


def test_list_shows_unset_for_a_registered_but_unconfigured_project(env, capsys):
    setup_core.register_agy_project(env.target.resolve())
    out = _status(env, capsys)
    assert "[未設定]" in out and "未設定（必須）: ルール, Slack チャンネル" in out
    assert "未設定（任意）" not in out


def test_list_shows_in_progress_with_what_is_missing(env, capsys):
    run(env)                                  # rules + hook, but no channel
    out = _status(env, capsys)
    assert "[利用不可]" in out and "未設定（必須）: Slack チャンネル" in out and "ルール" not in out.split("未設定（必須）:")[1].splitlines()[0]


def test_configured_project_lists_every_unset_optional_item(env, capsys):
    run(env, Scripted({"チャンネル ID": "C0TEST123"}))
    out = _status(env, capsys)
    assert "[利用可能]" in out and "Slack: C0TEST123" in out
    optional = [l for l in out.splitlines() if "未設定（任意）" in l][0]
    for item in ("Google（Drive・ドキュメント等）", "認証情報", "表示名", "アイコン", "モデル"):
        assert item in optional


GOOGLE_TOKEN = {"client_id": "cid", "client_secret": "sec", "refresh_token": "rt-SECRET",
                "scopes": ["https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/gmail.modify"]}


def _token_file(env, name="token.json"):
    f = env.target.parent / name
    f.write_text(json.dumps({**GOOGLE_TOKEN, "token": "ACCESS", "expiry": "x"}))
    return str(f)


def _google_answers(env, profile="personal", **extra):
    return {"Google カレンダー・メールを使いますか": "y", "プロファイル名": profile,
            "トークンのファイルのパス": _token_file(env), "方針を変更しますか": "n",
            "取り込み元のトークンのファイル": "n", **extra}


def test_optional_items_disappear_from_the_list_once_set(env, capsys):
    run(env, Scripted({**_google_answers(env), "任意の項目": "y", "チャンネル ID": "C0TEST123", "表示名": "Bot", "アイコン絵文字": "robot_face",
                       "モデル": "1", "effort": "high", 
                       **mcp_answers(env), "認証情報（op など）を使いますか": "y"}, {"OP_SERVICE_ACCOUNT_TOKEN": "ops_token_1234567"}))
    out = _status(env, capsys)
    assert "[利用可能]" in out and "未設定（任意）" not in out


def test_broken_safety_mechanism_makes_a_configured_project_incomplete(env, capsys):
    run(env, Scripted({"チャンネル ID": "C0TEST123"}))
    (agy_settings.GLOBAL_RULES_DIR / "agent-safety-rules.md").unlink()
    out = _status(env, capsys)
    assert "[利用不可]" in out and "未設定（必須）: ルール" in out


def test_list_warns_when_the_drive_profile_is_missing(env, capsys):
    run(env, Scripted({"チャンネル ID": "C0TEST123", **mcp_answers(env)}))
    google_sa_mcp_setup.profile_path(google_sa_mcp_setup.current_profile(env.target)).unlink()
    assert "⚠ Google のプロファイルがありません" in _status(env, capsys)


def test_main_menu_shows_whether_the_tokens_are_set(env, capsys):
    out = _status(env, capsys)
    assert "未設定（必須）: SLACK_BOT_TOKEN, SLACK_APP_TOKEN" in out
    (env.cfg / "env").write_text("SLACK_BOT_TOKEN=xoxb-real\nSLACK_APP_TOKEN=xapp-real\n")
    assert "未設定（必須）: owner" in _status(env, capsys)
    config = env.cfg / "config.yaml"
    config.write_text("owner: U0OWNER\n" + config.read_text())
    assert "未設定（必須）: projects_root" in _status(env, capsys)
    config.write_text(f"projects_root: {env.tmp / 'agy-projects'}\n" + config.read_text())
    assert "[設定済み]" in _status(env, capsys)


def test_model_menu_lists_agy_models_and_falls_back_to_typing(env, monkeypatch, capsys):
    monkeypatch.setattr(setup, "fetch_agy_models", lambda *_: [("a", "A"), ("b", "B")])
    cfg = env.cfg
    assert setup.ask_model(Scripted({"モデル": "2"}), None, cfg) == "b"
    assert setup.ask_model(Scripted(), "b", cfg) == "b"                   # Enter keeps the current model
    assert setup.ask_model(Scripted(), "zzz", cfg) == "zzz"               # unknown current value is kept
    assert setup.ask_model(Scripted({"モデル": "-"}), "b", cfg) is None
    monkeypatch.setattr(setup, "fetch_agy_models", lambda *_: [])
    assert setup.ask_model(Scripted({"モデル ID": "typed"}), None, cfg) == "typed"
    assert "取得できませんでした" in capsys.readouterr().out


def test_models_cache_is_shared_and_only_refetched_when_stale(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(agy_models, "run_agy_models", lambda agy: calls.append(agy) or [("a", "A")])
    assert agy_models.get_models(tmp_path, "agy", 60) == [("a", "A")]       # fetched, saved
    assert setup.fetch_agy_models(tmp_path) == [("a", "A")]                  # the setup script reuses it
    assert len(calls) == 1
    ts, _ = agy_models.load_cache(tmp_path)
    (tmp_path / agy_models.CACHE_NAME).write_text(json.dumps({"ts": ts - 99999, "models": [["old", "Old"]]}))
    monkeypatch.setattr(agy_models, "run_agy_models", lambda agy: [])        # agy fails: stale list is returned
    assert agy_models.get_models(tmp_path, "agy", 60) == [("old", "Old")]


def test_prefetch_warms_the_cache_in_the_background(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_models, "run_agy_models", lambda agy: [("a", "A")])
    setup.prefetch_agy_models(tmp_path)
    setup._models_prefetch.join()
    assert agy_models.load_cache(tmp_path)[1] == [("a", "A")]


def test_q_quits_from_any_menu_level_and_from_yes_no_prompts(env, capsys):
    _drive_project(env)
    session, ask = menu_session(env, {"選択": ["1", "7", "q"]})       # list -> project -> Drive menu -> q
    setup.main_menu(session)
    assert "中断しました" in capsys.readouterr().out
    with pytest.raises(setup.QuitSetup):
        Scripted({"どうしますか": "q"}).yes_no("どうしますか?")
    with pytest.raises(setup.QuitSetup):
        setup.choose(Scripted({"選択": "q"}), "t", [("1", "a")], "1")


def _interrupting_prompter(replies):
    """input() が replies を順に返す。KeyboardInterrupt / EOFError の項目は、その例外を投げる。"""
    seq = iter(replies)

    def fn(prompt):
        r = next(seq)
        if isinstance(r, type) and issubclass(r, BaseException):
            raise r
        return r
    return setup.Prompter(input_fn=fn, secret_fn=fn, out=lambda *_: None)


def test_ctrl_c_asks_whether_to_quit_and_n_returns_to_the_question():
    ask = _interrupting_prompter([KeyboardInterrupt, "n", "value"])
    assert ask.text("x") == "value"
    ask = _interrupting_prompter([EOFError, "", "yes"])               # Enter on the dialog = no
    assert ask.yes_no("go?") is True


def test_ctrl_c_then_y_quits_without_a_traceback(env, capsys):
    ask = _interrupting_prompter([KeyboardInterrupt, "y"])
    setup.main([str(env.target), "--prefix", str(env.prefix), "--bridge-config-dir", str(env.cfg)], ask=ask)
    out = capsys.readouterr()
    assert "中断しました" in out.out and "Traceback" not in out.err
    with pytest.raises(setup.QuitSetup):                              # a second Ctrl-C on the dialog quits too
        _interrupting_prompter([KeyboardInterrupt, KeyboardInterrupt]).text("x")


def test_channel_option_groups_are_separate_menu_items(env):
    run(env, Scripted({"チャンネル ID": "C0TEST123"}))
    session, ask = menu_session(env, {"選択": ["1", "5", "b", "q"], "モデル": "1", "effort": "high"})
    setup.main_menu(session)
    e = channels(env)["C0TEST123"]
    assert (e["model"], e["effort"]) == ("m1", "high") and "display_name" not in e
    assert not any("表示名" in p or "監視する" in p for p in ask.asked)


def test_interrupt_message_names_the_operation_in_progress_and_what_finished(env, capsys):
    _drive_project(env)
    before = google_sa_mcp_setup.profile_path(google_sa_mcp_setup.current_profile(env.target)).read_text()

    class Quit(Scripted):
        def _in(self, prompt):
            if "JSON 鍵のパス" in prompt:
                raise KeyboardInterrupt                 # while asking for the new key
            return super()._in(prompt)

        def _read(self, fn, prompt):                    # skip the "quit?" dialog: this is the second Ctrl-C
            return fn(prompt)
    ask = Quit({"選択": ["1", "7", "2"]})
    session, _ = menu_session(env, {})
    session.ask = ask
    setup.main_menu(session)
    out = capsys.readouterr().out
    assert "「Google の認証情報の入れ直し」は保存されていません。再実行するときは、プロジェクトのメニューの 7) → 2)を最初からやり直してください" in out
    assert google_sa_mcp_setup.profile_path(google_sa_mcp_setup.current_profile(env.target)).read_text() == before      # nothing of the interrupted operation is written
    assert setup.interrupt_message().count("保存した設定はありません") == 1   # state was cleared by the print


def test_interrupt_message_lists_finished_operations():
    setup._OPS["stack"].clear()
    setup._OPS["done"][:] = ["ルールの配置"]
    with pytest.raises(setup.QuitSetup):
        with setup.operation("Slack トークンの設定"):
            raise setup.QuitSetup
    msg = setup.interrupt_message()
    assert "「Slack トークンの設定」は保存されていません" in msg and "この実行で完了した操作: ルールの配置" in msg


def test_interrupt_message_for_a_partial_operation_says_it_can_be_completed():
    setup._OPS["stack"].clear()
    setup._OPS["done"].clear()
    with pytest.raises(setup.QuitSetup):
        with setup.operation("ルールの配置", atomic=False, redo="プロジェクトのメニューの 2)"):
            raise setup.QuitSetup
    assert "ここまでの変更は保存されています。プロジェクトのメニューの 2)をもう一度実行してください。保存済みの内容は、そのまま使われます。" in setup.interrupt_message()


def test_shared_copy_replaces_an_old_link_and_asks_before_overwriting_edits(env):
    shared = env.cfg / "shared"
    shared.mkdir()
    (shared / "local-tools.md").write_text("v1\n")
    rules = env.target / ".agents/rules"
    run(env)                                                    # copy v1
    (rules / "local-tools.md").unlink()
    (rules / "local-tools.md").symlink_to(shared / "local-tools.md")   # what older setups made
    run(env)
    assert not (rules / "local-tools.md").is_symlink() and (rules / "local-tools.md").read_text() == "v1\n"
    (rules / "local-tools.md").write_text("edited by the agent\n")
    (shared / "local-tools.md").write_text("v2\n")
    run(env)                                                    # default N: keep the edited file
    assert (rules / "local-tools.md").read_text() == "edited by the agent\n"
    run(env, Scripted({"上書きしますか": "y"}))
    assert (rules / "local-tools.md").read_text() == "v2\n"


def _git_identity(monkeypatch):
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@example.com"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@example.com")):
        monkeypatch.setenv(k, v)


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True).stdout


def test_inbox_is_ignored_like_scratch(env):
    (env.target / ".gitignore").write_text("*.pyc\n")
    run(env)
    text = (env.target / ".gitignore").read_text()
    assert "scratch/" in text and "inbox/" in text


def test_inbox_rule_already_there_is_left_alone(env):
    (env.target / ".gitignore").write_text("scratch/\ninbox/*\n")
    run(env)
    assert (env.target / ".gitignore").read_text() == "scratch/\ninbox/*\n"


def test_generated_files_are_committed_when_setup_ran_git_init(env, tmp_path, monkeypatch):
    _git_identity(monkeypatch)
    other = tmp_path / "nogit"
    other.mkdir()
    (other / ".gitignore").write_text("*.pyc\n")
    run(env, target=other)
    assert _git(other, "status", "--porcelain", "--", ".gitignore").strip() == ""
    assert "set up agent rules" in _git(other, "log", "--oneline")


def test_existing_repo_asks_before_committing_and_default_commits(env, capsys):
    run(env, Scripted({"コミットしますか": "n"}))
    out = capsys.readouterr().out
    assert _git(env.target, "log", "--oneline").strip() == ""      # declined: no commit
    assert f"git -C {env.target} add" in out and "あとでする場合" in out
    run(env, Scripted({"コミットしますか": "y"}))
    assert "set up agent rules" in _git(env.target, "log", "--oneline")
    assert _git(env.target, "status", "--porcelain", "--", ".agents").strip() == ""


def test_existing_repo_commit_question_is_not_asked_when_nothing_is_uncommitted(env):
    run(env, Scripted({"コミットしますか": "y"}))
    ask = Scripted({"コミットしますか": "y"})
    run(env, ask)
    assert not any("コミットしますか" in q for q in ask.asked)


def test_the_shared_rules_can_be_checked(env, capsys):
    import check_rules
    assert check_rules.main(["--prefix", str(env.prefix)]) == 0
    marks = "AGY-RULES-SAFETY-LOADED AGY-RULES-TOOLS-LOADED"
    said = lambda text: lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, text, "")
    assert check_rules.check_loaded(env.prefix, run=said(marks))
    assert not check_rules.check_loaded(env.prefix, run=said("AGY-RULES-TOOLS-LOADED"))
    assert "読み込み NG  agent-safety-rules.md" in capsys.readouterr().out
    (agy_settings.GLOBAL_RULES_DIR / "tool-usage-rules.md").unlink()
    assert check_rules.main(["--prefix", str(env.prefix)]) == 1


# --- credentials (tools/cred_run.py profiles) ---------------------------------------

def _cred_run(env, secrets, answers=None):
    run(env, Scripted({"チャンネル ID": "C0TEST123", "認証情報（op など）を使いますか": "y", **(answers or {})}, secrets))


def test_credentials_profile_and_rules_are_written_without_the_value_in_the_project(env):
    _cred_run(env, {"OP_SERVICE_ACCOUNT_TOKEN": "ops_token_1234567"})
    prof = env.cfg / "credentials" / "op.json"
    assert json.loads(prof.read_text()) == {"env": {"OP_SERVICE_ACCOUNT_TOKEN": "ops_token_1234567"}}
    assert prof.stat().st_mode & 0o777 == 0o600
    rules = (env.target / ".agents/rules/credentials.md").read_text()
    assert "trigger: always_on" in rules and "cred_run.py --profile op --" in rules
    assert "OP_SERVICE_ACCOUNT_TOKEN" in rules and "ops_token_1234567" not in rules
    assert setup.current_cred_profile(env.target) == "op"
    for f in env.target.rglob("*"):
        if f.is_file() and ".git/" not in str(f):
            assert "ops_token_1234567" not in f.read_text(errors="replace")


def test_credentials_are_not_set_up_when_declined(env):
    run(env, Scripted({"チャンネル ID": "C0TEST123"}))
    assert not (env.cfg / "credentials").exists() and not (env.target / ".agents/rules/credentials.md").exists()


def test_credentials_existing_profile_is_kept_unless_confirmed(env):
    _cred_run(env, {"OP_SERVICE_ACCOUNT_TOKEN": "ops_token_1234567"})
    _cred_run(env, {"OP_SERVICE_ACCOUNT_TOKEN": "other_token_7654321"}, {"選択": "1"})   # asks: re-enter? -> default No
    prof = env.cfg / "credentials" / "op.json"
    assert "ops_token_1234567" in prof.read_text()
    _cred_run(env, {"OP_SERVICE_ACCOUNT_TOKEN": "other_token_7654321"}, {"選択": "1", "値を入れ直しますか": "y"})
    assert "other_token_7654321" in prof.read_text()


def test_credentials_detach_removes_only_the_rules_file(env):
    _cred_run(env, {"OP_SERVICE_ACCOUNT_TOKEN": "ops_token_1234567"})
    run(env, Scripted({"チャンネル ID": "C0TEST123", "認証情報（op など）を使いますか": "y", "選択": "3"}))
    assert not (env.target / ".agents/rules/credentials.md").exists()
    assert (env.cfg / "credentials" / "op.json").exists()


def _google_project(env, **extra):
    run(env, Scripted(_google_answers(env, **extra)))
    return setup_core.find_agy_project_json(env.target.resolve())


def _allow(env):
    return json.loads(project_json(env).read_text())["permissionGrants"]["permissionGrants"].get("allow", [])


def test_google_setup_makes_a_0600_profile_exact_allow_entries_skills_and_a_pointer_rule(env):
    _google_project(env)
    prof = env.cfg / "google" / "personal.json"
    assert oct(prof.stat().st_mode & 0o777) == "0o600" and oct(prof.parent.stat().st_mode & 0o777) == "0o700"
    data = json.loads(prof.read_text())
    assert data["token"] == GOOGLE_TOKEN and set(data) == {"token"}      # only the needed keys, no access token
    py, pre = f"{env.prefix.resolve()}/.venv/bin/python", str(env.prefix.resolve())
    cal = f"{py} -I {pre}/tools/google_calendar.py --profile personal"
    mail = f"{py} -I {pre}/tools/google_mail.py --profile personal"
    allow = _allow(env)
    for sub in ("list", "search"):
        assert f"command({cal} {sub})" in allow
    for sub in ("search", "read", "attachment"):
        assert f"command({mail} {sub})" in allow
    assert not any(w in e for e in allow for w in ("create)", "update)", "delete)", "draft-"))   # writes: confirm each time
    skill = (env.target / ".agents/skills/google-calendar/SKILL.md").read_text()
    assert skill.startswith("---\nname: google-calendar\ndescription: Google カレンダーの予定を探す")
    assert f"`{cal} search --query" in skill and "実行のたびにユーザーの承認が要る" in skill
    assert "コマンドは 1 回に 1 つ" in skill and "--send-updates" in skill
    ms = (env.target / ".agents/skills/google-mail/SKILL.md").read_text()
    assert f"`{mail} read --msg-id" in ms and "送信と削除はできない" in ms
    rule = (env.target / ".agents/rules/skills-first.md").read_text()
    assert ".agents/skills/google-calendar/SKILL.md" in rule and ".agents/skills/google-mail/SKILL.md" in rule
    assert "全件）をユーザーに報告" not in rule              # no unattended writes
    assert "rt-SECRET" not in skill + ms + rule


def test_google_write_mode_allow_adds_write_entries_the_report_duty_and_the_filter_stays_out_of_the_files(env):
    _google_project(env)
    flt = "(to:me@example.com)"
    _drive_menu(env, {"選択": ["1", "10", "2", "2", "b", "b", "q"], "有効にするコマンド": "all",
                      "メールの検索条件": flt, "緩める変更": "y"})
    data = json.loads((env.cfg / "google" / "personal.json").read_text())
    assert data["write_mode"] == "allow" and data["mail_filter"] == flt
    allow = _allow(env)
    assert any(e.endswith("google_calendar.py --profile personal create)") for e in allow)
    assert any(e.endswith("google_mail.py --profile personal draft-new)") for e in allow)
    skill = (env.target / ".agents/skills/google-mail/SKILL.md").read_text()
    assert "承認なしで実行できる" in skill and "ユーザーに報告する" in skill and "あらかじめ決められた検索条件" in skill
    assert "me@example.com" not in skill
    assert "全件）をユーザーに報告" in (env.target / ".agents/rules/skills-first.md").read_text()
    # back to confirm: the write entries and the report duty go away
    _drive_menu(env, {"選択": ["1", "10", "2", "1", "b", "b", "q"], "有効にするコマンド": "all", "メールの検索条件": flt})
    assert not any(e.endswith(" create)") or e.endswith(" draft-new)") for e in _allow(env))
    assert "全件）をユーザーに報告" not in (env.target / ".agents/rules/skills-first.md").read_text()


def test_google_second_profile_can_share_the_token_and_detach_removes_everything(env):
    _google_project(env)
    _drive_menu(env, {"選択": ["1", "10", "1", "2", "b", "b", "q"], "プロファイル名": "kyushu", "方針を変更しますか": "y",
                      "有効にするコマンド": "mail.search, mail.read", "メールの検索条件": "(to:k@example.com)"})
    kyushu = json.loads((env.cfg / "google" / "kyushu.json").read_text())
    assert kyushu["token_from"] == "personal" and "token" not in kyushu
    assert kyushu["commands"] == ["mail.search", "mail.read"]
    ms = (env.target / ".agents/skills/google-mail/SKILL.md").read_text()
    assert "--profile kyushu search" in ms and "--profile personal search" in ms
    assert "calendar" not in "".join(e for e in _allow(env) if "--profile kyushu" in e)
    _drive_menu(env, {"選択": ["1", "10", "3", "1", "b", "b", "q"], "削除しますか": "n"})   # detach personal
    assert not any("--profile personal" in e for e in _allow(env))
    assert not (env.target / ".agents/skills/google-calendar").exists()              # nobody uses calendar now
    assert "--profile kyushu search" in (env.target / ".agents/skills/google-mail/SKILL.md").read_text()
    _drive_menu(env, {"選択": ["1", "10", "3", "b", "q"], "削除しますか": "y"})        # detach the last one, delete the file
    assert not (env.target / ".agents/skills/google-mail").exists() and not (env.target / ".agents/rules/skills-first.md").exists()
    assert not (env.cfg / "google" / "kyushu.json").exists() and (env.cfg / "google" / "personal.json").exists()


def test_google_setup_rejects_a_token_file_without_a_refresh_token_and_can_delete_the_source(env):
    bad = env.target.parent / "bad.json"
    bad.write_text(json.dumps({"client_id": "a"}))
    ask = Scripted({**_google_answers(env), "トークンのファイルのパス": [str(bad), _token_file(env)],
                    "取り込み元のトークンのファイル": "y"})
    run(env, ask)
    assert (env.cfg / "google" / "personal.json").exists()           # the bad file was refused, the good one imported
    assert not (env.target.parent / "token.json").exists()           # the source was deleted on request


def test_enabling_google_adds_what_the_mcp_needs_to_the_channels_sandbox(env, monkeypatch):
    home = Path(os.environ["HOME"])
    (home / ".aws").mkdir(exist_ok=True)
    run(env, Scripted({"チャンネル ID": "C0TEST123"}))
    mcp_home = google_sa_mcp_setup.mcp_home()
    (mcp_home / ".venv").mkdir(parents=True)
    run(env, Scripted(mcp_answers(env)))
    pid = pname(env)
    cfgdir = google_sa_mcp_setup.mcp_config_dir()
    sb = channels(env)["C0TEST123"]["sandbox"]
    assert sb["rw"] == [setup_core._tilde(cfgdir / "actions.log")] and (cfgdir / "actions.log").is_file()
    assert setup_core._tilde(mcp_home) in sb["ro"] and setup_core._tilde(cfgdir) in sb["ro"]
    assert not any(".aws" in v for v in sb["ro"])                        # the key is a file: no command, no ~/.aws
    # a profile whose key comes from `aws secretsmanager` needs ~/.aws; what is already there is not added twice
    google_sa_mcp_setup.write_profile(pid, {"command": ["aws", "secretsmanager", "get-secret-value"]})
    needs = setup_core.google_sandbox_needs(pid)
    assert "~/.aws" in needs["ro"] or str(home / ".aws") in needs["ro"]
    merged = setup_core._merge_sandbox({"ro": [str(home / ".aws"), "/opt/x"]}, needs)
    assert merged["ro"].count(str(home / ".aws")) == 1 and "/opt/x" in merged["ro"]
    again = setup_core._merge_sandbox(sb, setup_core.google_sandbox_needs(pid))
    assert again["rw"] == sb["rw"]
    assert setup_core._merge_sandbox(again, setup_core.google_sandbox_needs(pid)) == again


def test_enabling_google_without_a_channel_says_what_to_add_to_the_sandbox(env, capsys):
    google_sa_mcp_setup.mcp_home().mkdir(parents=True)
    run(env, Scripted(mcp_answers(env)))
    assert "sandbox に次を足してください" in capsys.readouterr().out


# --- google-sa-mcp registration (tests of the new Google item) -----------------------------------

def test_google_registration_writes_profile_key_server_allow_and_skill(env):
    run(env, Scripted(mcp_answers(env)))
    pid = pname(env)
    cfgdir = google_sa_mcp_setup.mcp_config_dir()
    prof = cfgdir / "profiles" / f"{pid}.json"
    key = cfgdir / "keys" / f"{pid}.sa.json"
    assert json.loads(prof.read_text()) == {"credentials": {"file": str(key)}}
    assert stat.S_IMODE(os.stat(prof).st_mode) == 0o600 and stat.S_IMODE(os.stat(key).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(cfgdir).st_mode) == 0o700
    assert json.loads(key.read_text())["client_email"] == "sa@proj.iam.gserviceaccount.com"
    # the server registration pins the profile and the workspace (agy starts MCP servers in its own cwd)
    srv = json.loads((env.target / ".agents/mcp_config.json").read_text())["mcpServers"]["google-sa-mcp"]
    assert srv["command"] == str(google_sa_mcp_setup.binary())
    assert srv["args"] == ["--profile", pid, "--workspace", str(env.target.resolve())]
    assert srv["env"] == {"GOOGLE_SA_MCP_CONFIG_DIR": str(cfgdir)}            # a non-default config dir is passed on
    # only read tools are allowed, only in this project's grants
    allow = mcp_allow(env)
    assert allow == [f"mcp({n}/{t})" for n in ("google-sa-mcp", "google-sa-mcp-acp") for t in google_sa_mcp_setup.READ_TOOLS] and len(allow) == 22
    assert not any(w in e for e in allow for w in ("update", "upload", "comment_add", "create", "write", "move", "copy"))
    assert "allow" not in settings(env)["permissions"]
    skill = (env.target / ".agents/skills/google-drive/SKILL.md").read_text()
    assert skill.startswith("---\nname: google-drive\n") and "sa@proj.iam.gserviceaccount.com" in skill
    assert "`pdftotext <ファイル> -`" in skill and "`read_file` では読めない" in skill        # how to read a saved PDF
    assert "SECRETKEY" not in skill
    assert ".agents/skills/google-drive/SKILL.md" in (env.target / ".agents/rules/skills-first.md").read_text()
    assert google_sa_mcp_setup.current_profile(env.target) == pid


def test_google_rerun_changes_nothing_and_keeps_other_servers(env):
    run(env, Scripted(mcp_answers(env)))
    cfgfile = env.target / ".agents/mcp_config.json"
    data = json.loads(cfgfile.read_text())
    data["mcpServers"]["playwright"] = {"command": "npx", "args": ["x"]}
    cfgfile.write_text(json.dumps(data))
    before = (cfgfile.read_text(), mcp_allow(env))
    ask = Scripted()
    run(env, ask)
    assert any("（google-sa-mcp）を使いますか" in p and "[Y/n]" in p for p in ask.asked)
    assert json.loads(cfgfile.read_text())["mcpServers"]["playwright"] == {"command": "npx", "args": ["x"]}
    assert (cfgfile.read_text(), mcp_allow(env)) == before


def test_google_invalid_key_is_rejected_then_accepted_and_no_input_leaves_nothing(env, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"type": "authorized_user"}))
    good = tmp_path / "good.json"
    good.write_text(json.dumps(sa_key()))
    ask = Scripted({"（google-sa-mcp）を使いますか": "y", "サービスアカウントの JSON 鍵のパス": [str(bad), str(good)], "元の鍵ファイル": "n"})
    run(env, ask)
    assert sum("JSON 鍵のパス" in p for p in ask.asked) == 2 and google_sa_mcp_setup.current_profile(env.target)
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    run(env, Scripted({"（google-sa-mcp）を使いますか": "y"}), target=other)        # no key, no command
    assert google_sa_mcp_setup.current_profile(other) is None and not (other / ".agents/mcp_config.json").exists()


def test_google_command_credentials_are_stored_as_a_command_profile(env):
    run(env, Scripted({"（google-sa-mcp）を使いますか": "y", "標準出力に出すコマンド": "op read 'op://v/i/key json'",
                       "見つかりません": "y"}))
    prof = json.loads(google_sa_mcp_setup.profile_path(pname(env)).read_text())
    assert prof == {"credentials": {"command": ["op", "read", "op://v/i/key json"]}}


def test_google_menu_reenters_credentials_replacing_the_stored_key(env, tmp_path):
    name = _drive_project(env)
    key = google_sa_mcp_setup.key_path(name)
    new = tmp_path / "new.json"
    new.write_text(json.dumps(sa_key("new@proj.iam.gserviceaccount.com")))
    _drive_menu(env, {"選択": ["1", "7", "2", "b", "b", "q"], "サービスアカウントの JSON 鍵のパス": str(new), "元の鍵ファイル": "n"})
    assert json.loads(key.read_text())["client_email"] == "new@proj.iam.gserviceaccount.com"
    assert "new@proj" in (env.target / ".agents/skills/google-drive/SKILL.md").read_text()
    _drive_menu(env, {"選択": ["1", "7", "2", "b", "b", "q"], "標準出力に出すコマンド": "cat /k", "見つかりません": "y"})
    assert json.loads(google_sa_mcp_setup.profile_path(name).read_text()) == {"credentials": {"command": ["cat", "/k"]}}
    assert not key.exists()                                  # the stored key is dropped when no longer used


def test_google_menu_detach_removes_server_allow_and_skill_and_offers_to_delete_the_profile(env):
    name = _drive_project(env)
    ask = _drive_menu(env, {"選択": ["1", "7", "4", "q"], "削除しますか": "y"})
    assert google_sa_mcp_setup.current_profile(env.target) is None
    assert "google-sa-mcp" not in json.loads((env.target / ".agents/mcp_config.json").read_text())["mcpServers"]
    assert not any(e.startswith("mcp(google-sa-mcp") for e in
                   json.loads(project_json(env).read_text()).get("permissionGrants", {}).get("permissionGrants", {}).get("allow", []))
    assert not (env.target / ".agents/skills/google-drive/SKILL.md").exists()
    assert not google_sa_mcp_setup.profile_path(name).exists() and not google_sa_mcp_setup.key_path(name).exists()
    assert any("削除しますか" in p for p in ask.asked)


def test_google_second_project_shares_a_profile_and_detach_keeps_it(env, tmp_path):
    first = _drive_project(env)
    second = _second_project(env, tmp_path)
    ask = Scripted({"（google-sa-mcp）を使いますか": "y", "選択": "1"})        # pick project 1's profile from the list
    run(env, ask, target=second)
    assert google_sa_mcp_setup.current_profile(second) == first
    assert not any("JSON 鍵のパス" in p for p in ask.asked)               # no new key was asked for
    ask = _drive_menu(env, {"選択": ["2", "7", "4", "q"]})                 # project 2 detaches
    assert google_sa_mcp_setup.current_profile(second) is None and google_sa_mcp_setup.current_profile(env.target) == first
    assert not any("削除しますか" in p for p in ask.asked) and google_sa_mcp_setup.profile_path(first).exists()


def test_google_menu_switch_to_another_profile_and_back_to_a_dedicated_one(env, tmp_path):
    first = _drive_project(env)
    second = _second_project(env, tmp_path)
    run(env, Scripted(mcp_answers(env, "two@proj.iam.gserviceaccount.com")), target=second)
    own = google_sa_mcp_setup.current_profile(second)
    assert own != first
    _drive_menu(env, {"選択": ["2", "7", "3", "1", "b", "b", "q"], "削除しますか": "n"})   # project 2 -> project 1's profile
    assert google_sa_mcp_setup.current_profile(second) == first and google_sa_mcp_setup.profile_path(own).exists()
    _drive_menu(env, {"選択": ["2", "7", "3", "n", "b", "b", "q"]})                        # back to its dedicated one
    assert google_sa_mcp_setup.current_profile(second) == own


def test_legacy_drive_cli_is_replaced_and_the_service_account_key_is_carried_over(env):
    run(env)                                          # project registered, no Google yet
    pj = project_json(env)
    old = "legacyname"
    py, script = env.prefix.resolve() / ".venv/bin/python", env.prefix.resolve() / "tools/gdrive_cli.py"
    data = json.loads(pj.read_text())
    data["permissionGrants"] = {"permissionGrants": {"allow": [
        f"command({py} -I {script} --profile {old} {s})" for s in ("list", "read")] + ["command(echo hi)"]}}
    pj.write_text(json.dumps(data))
    gd = env.cfg / "gdrive"
    gd.mkdir()
    (gd / f"{old}.json").write_text(json.dumps({"kind": "service_account", "allowed_folders": ["1AbCdEfGhIjKlMnOp"],
                                                  "credentials": {"command": ["cat", str(gd / f"{old}.sa.json")]}}))
    (gd / f"{old}.sa.json").write_text(json.dumps(sa_key("old@proj.iam.gserviceaccount.com")))
    skill = env.target / ".agents/skills/gdrive-cli/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(setup_core.SKILL_MARK + "\nold skill\n")
    ask = Scripted({"（google-sa-mcp）を使いますか": "y"})
    run(env, ask)
    name = google_sa_mcp_setup.current_profile(env.target)
    assert name == pname(env)
    assert json.loads(google_sa_mcp_setup.key_path(name).read_text())["client_email"] == "old@proj.iam.gserviceaccount.com"
    allow = mcp_allow(env)
    assert not any("gdrive_cli.py" in e for e in allow) and "command(echo hi)" in allow       # only ours are removed
    assert any(e.startswith("mcp(google-sa-mcp/") for e in allow)
    assert not skill.exists() and (env.target / ".agents/skills/google-drive/SKILL.md").exists()


def test_legacy_oauth_profile_cannot_be_carried_over(env, capsys):
    run(env)
    pj = project_json(env)
    old = "legacyoauth"
    py, script = env.prefix.resolve() / ".venv/bin/python", env.prefix.resolve() / "tools/gdrive_cli.py"
    data = json.loads(pj.read_text())
    data["permissionGrants"] = {"permissionGrants": {"allow": [f"command({py} -I {script} --profile {old} list)"]}}
    pj.write_text(json.dumps(data))
    (env.cfg / "gdrive").mkdir()
    (env.cfg / "gdrive" / f"{old}.json").write_text(json.dumps({"kind": "oauth", "credentials": {"command": ["cat", "/k"]}}))
    run(env, Scripted(mcp_answers(env)))
    assert "OAuth です" in capsys.readouterr().out
    assert google_sa_mcp_setup.current_profile(env.target)         # a new service-account key was asked for instead


def test_list_warns_about_leftover_legacy_drive_cli_allows(env, capsys):
    run(env, Scripted({"チャンネル ID": "C0TEST123"}))
    pj = project_json(env)
    data = json.loads(pj.read_text())
    py, script = env.prefix.resolve() / ".venv/bin/python", env.prefix.resolve() / "tools/gdrive_cli.py"
    data["permissionGrants"] = {"permissionGrants": {"allow": [f"command({py} -I {script} --profile x list)"]}}
    pj.write_text(json.dumps(data))
    assert "旧 Drive CLI" in _status(env, capsys)


def test_google_sa_mcp_setup_helpers(tmp_path):
    assert google_sa_mcp_setup.current_profile(tmp_path) is None
    assert google_sa_mcp_setup.validate_sa_key({"type": "authorized_user"})
    assert google_sa_mcp_setup.validate_sa_key(sa_key()) is None
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents/mcp_config.json").write_text("not json")
    assert google_sa_mcp_setup.read_mcp_config(tmp_path) == {} and google_sa_mcp_setup.current_profile(tmp_path) is None
    assert google_sa_mcp_setup.register(tmp_path, "p") is True and google_sa_mcp_setup.register(tmp_path, "p") is False
    assert google_sa_mcp_setup.current_profile(tmp_path) == "p"
    assert google_sa_mcp_setup.register(tmp_path, "q") is True and google_sa_mcp_setup.current_profile(tmp_path) == "q"
    assert google_sa_mcp_setup.unregister(tmp_path) is True and google_sa_mcp_setup.unregister(tmp_path) is False


def test_read_and_write_tool_lists_do_not_overlap_and_match_the_server_tools():
    assert not set(google_sa_mcp_setup.READ_TOOLS) & set(google_sa_mcp_setup.WRITE_TOOLS)
    assert len(google_sa_mcp_setup.READ_TOOLS) + len(google_sa_mcp_setup.WRITE_TOOLS) == 30


# --- install-time settings, and the core used without a terminal -----------------------------

def config_value(env, key):
    return (yaml.safe_load((env.cfg / "config.yaml").read_text()) or {}).get(key)


def initial(env, ask):
    setup.main(["--initial", "--prefix", str(env.prefix), "--bridge-config-dir", str(env.cfg)], ask=ask)


def test_initial_asks_only_for_missing_tokens(env):
    ask = Scripted(secrets={"SLACK_BOT_TOKEN": "xoxb-real", "SLACK_APP_TOKEN": "xapp-real"})
    initial(env, ask)
    assert not any("owner" in q or "親ディレクトリ" in q for q in ask.asked)
    assert all(setup_core.token_states(env.cfg / "env").values()) and env.registered == []
    again = Scripted()
    initial(env, again)
    assert again.asked == []


def test_a_claim_code_is_only_made_while_there_is_no_owner(env, capsys):
    args = ["--claim-code", "--prefix", str(env.prefix), "--bridge-config-dir", str(env.cfg)]
    setup.main(args)
    assert "/agy-setup claim" in capsys.readouterr().out and (env.cfg / "claim.json").exists()
    setup_core.set_owner(env.cfg / "config.yaml", "U0OWNER")
    with pytest.raises(SystemExit):
        setup.main(args)


def test_the_projects_root_has_a_default_and_refuses_places_that_would_open_too_much(env):
    run(env)
    assert config_value(env, "projects_root") == os.path.expanduser("~/agy-projects")
    home = os.path.expanduser("~")
    for bad in ("relative/dir", home, "/", f"{home}/.ssh", f"{home}/.config/x", str(env.prefix),
                str(env.prefix / "tools"), str(env.cfg), str(env.tmp)):
        assert setup_core.projects_root_problem(bad, env.prefix, env.cfg), bad
    assert setup_core.projects_root_problem(f"{home}/work/agents", env.prefix, env.cfg) is None
    ask = Scripted({"親ディレクトリ": [home, str(env.tmp / "other")]})        # asked again after a bad one
    run(env, ask)
    assert config_value(env, "projects_root") == str(env.tmp / "other")


def test_the_core_sets_a_project_up_without_asking_for_text_or_printing(env, capsys):
    class Yes(setup_core.Confirm):
        def yes_no(self, label, default=True):
            return default

    capsys.readouterr()
    with report.capture() as lines:
        project = setup_core.open_project(env.prefix, env.cfg, env.target.resolve())
        setup_core.place_files(Yes(), project, env.prefix, env.cfg)
    assert capsys.readouterr().out == "" and any("ルール" in l or "作成" in l for l in lines)
    assert any("禁止する設定" in l for l in lines)                 # what the helper modules say too
    with pytest.raises(setup_core.SetupError):
        setup_core.open_project(env.prefix, env.cfg, env.prefix)


def test_the_core_never_reads_from_the_terminal():
    source = Path(setup_core.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\binput\(|getpass|sys\.exit|(?<![\w.])print\(", source)


def test_the_shared_rule_tells_the_agent_that_a_saved_file_is_attached_and_agrees_with_the_bridge():
    import bridge
    rule = (Path(__file__).resolve().parent.parent / "tools" / "tool-usage-rules.md").read_text(encoding="utf-8")
    usage = (Path(__file__).resolve().parent.parent / "docs" / "usage.md").read_text(encoding="utf-8")
    assert "自動で Slack の返信に添付" in rule and "「できません」と答えずに" in rule
    assert "新しい名前で保存し直して" in rule and "同じ名前で中身が" in rule
    assert f"{bridge.UPLOAD_MAX_BYTES // (1024 * 1024)}MB" in rule and f"{bridge.UPLOAD_AUTO_MAX} 件" in rule
    assert f"{bridge.UPLOAD_MAX_BYTES // (1024 * 1024)}MB" in usage and f"{bridge.UPLOAD_AUTO_MAX} 件" in usage
    assert "新しく作られた・中身が変わったファイルだけ" in usage and "新しく作られたか、中身が変わった" in rule
