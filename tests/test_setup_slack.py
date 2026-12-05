"""`/agy-setup` (tools/setup_slack.py), with a fake Slack, a fake agy registration and temporary
directories only."""
import json
import subprocess

import pytest
import yaml

import agy_settings
import bridge
import claim
import install
import setup_core
import setup_slack
import tool_catalog

import deps as _deps

_enable_tool_install = _deps.enable_tool_install          # conftest replaces it for everyone else

OWNER, OTHER, SELF = "U0OWNER", "U0OTHER", "U0SELF"
ADMIN, WORK, PUBLIC = "C0ADMIN", "C0WORK", "C0PUBLIC"


class Slack:
    def __init__(self):
        self.posts, self.updates, self.views, self.created, self.invited = [], [], [], [], []
        self.members = {ADMIN: [OWNER, SELF], WORK: [OWNER, SELF], PUBLIC: [OWNER, SELF]}

    def conversations_info(self, channel):
        return {"channel": {"id": channel, "name": channel.lower(), "is_private": channel != PUBLIC}}

    def conversations_members(self, channel, limit, cursor=None):
        return {"members": self.members[channel]}

    def conversations_create(self, name, is_private):
        channel = "C0NEW" + str(len(self.created))
        self.created.append((name, is_private))
        self.members[channel] = [SELF]
        return {"channel": {"id": channel}}

    def conversations_invite(self, channel, users):
        self.invited.append((channel, users))
        self.members[channel].append(users)

    def chat_postMessage(self, **kw):
        self.posts.append(kw)
        return {"ts": f"{len(self.posts)}.0"}

    def chat_update(self, **kw):
        self.updates.append(kw)

    def views_open(self, trigger_id, view):
        self.views.append(view)

    def said(self, channel):
        return "\n".join(p["text"] for p in self.posts if p["channel"] == channel)


class World:
    def __init__(self, tmp_path, monkeypatch, config):
        self.tmp = tmp_path
        monkeypatch.setattr(setup_core, "AGY_PROJECTS_DIR", tmp_path / "projects")
        (tmp_path / "projects").mkdir()
        self.prefix, self.cfg = tmp_path / "prefix", tmp_path / "cfg"
        install.main(["--prefix", str(self.prefix), "--config-dir", str(self.cfg), "--no-venv", "--no-setup"])
        self.root = tmp_path / "made"
        self.config = self.cfg / "config.yaml"
        self.config.write_text(yaml.safe_dump({"projects_root": str(self.root), "channels": {}, **config}))
        monkeypatch.setattr(bridge, "CONFIG_PATH", self.config)
        self.registered = []

        def register(folder):
            assert list(folder.iterdir()) == []              # nothing in it that agy could pick up
            self.registered.append(folder)
            self.project(folder.name, folder)
        monkeypatch.setattr(setup_core, "register_agy_project", register)
        self.slack = Slack()
        self.bridge = bridge.Bridge(self.slack, bridge.ThreadStore(tmp_path / "s.sqlite3"), {}, None, [], SELF)
        self.bridge.watch_config(bridge.load_config())
        self.setup = setup_slack.SetupCommands(self.bridge, self.slack, self.prefix, self.cfg, "no-agy")
        self.answers = []

    def project(self, name, folder):
        path = self.tmp / "projects" / f"id-{name}.json"
        path.write_text(json.dumps({"id": f"id-{name}", "name": name,
                                    "projectResources": {"resources": [{"folderUri": f"file://{folder}"}]}}))
        return path

    def command(self, text="", user=OWNER, channel=ADMIN):
        job = self.setup.handle_command({"user_id": user, "channel_id": channel, "text": text, "trigger_id": "t"},
                                        self.answers.append)
        if job:
            job()

    def submit(self, view, user=OWNER, **values):
        state = {"values": {k: {"v": ({"type": "plain_text_input", "value": v})} for k, v in values.items()}}
        response, job = self.setup.handle_view(
            {"user": {"id": user}, "view": {**view, "state": state}})
        if job:
            job()
        return response

    def menu(self, op):
        self.command()
        return self.submit(self.slack.views[-1], op=op)["view"]

    def channel_op(self, channel, op):
        return self.submit(self.menu("pick"), target=channel, op=op)["view"]

    def channels(self):
        return yaml.safe_load(self.config.read_text())["channels"]

    def settings(self):
        return yaml.safe_load(self.config.read_text())


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch, {"owner": OWNER, "admin_channel": ADMIN})


@pytest.fixture
def mapped(world):
    folder = world.tmp / "existing"
    folder.mkdir()
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    world.project("existing", folder)
    confirm = world.submit(world.menu("map"), target=WORK, project="id-existing")["view"]
    world.submit(confirm)
    world.folder = folder
    return world


# --- claim -----------------------------------------------------------------------------------

def test_claim_registers_owner_and_admin_channel_once(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, {})
    world.command("")
    world.command("status")
    assert world.slack.posts == [] and world.answers == [] and world.slack.views == []    # only claim
    code = claim.create(world.cfg)
    world.command("claim WRONG", channel=ADMIN)
    world.command(f"claim {code}", channel=PUBLIC)
    assert "owner" not in world.settings()
    world.command(f"claim {code.lower()}")
    assert world.settings()["owner"] == OWNER and world.settings()["admin_channel"] == ADMIN
    assert world.bridge.owner == OWNER and "登録" in world.slack.said(ADMIN)
    world.command(f"claim {code}", user=OTHER)
    assert world.settings()["owner"] == OWNER


def test_a_claim_code_expires_and_runs_out_of_tries(tmp_path):
    code = claim.create(tmp_path, now=1000)
    assert "期限" in claim.verify(tmp_path, code, now=1000 + claim.TTL_SEC + 1)
    code = claim.create(tmp_path)
    assert (tmp_path / claim.FILE_NAME).stat().st_mode & 0o777 == 0o600
    assert code.replace("-", "") not in (tmp_path / claim.FILE_NAME).read_text()
    for _ in range(claim.MAX_TRIES):
        assert claim.verify(tmp_path, "nope") is not None
    assert "使えるコードがありません" in claim.verify(tmp_path, code)


def test_an_existing_owner_picks_the_admin_channel_without_a_code(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, {"owner": OWNER, "channels": {WORK: {"project": "p"}}})
    world.command(channel=WORK)
    world.command(channel=PUBLIC)
    world.command(user=OTHER)
    assert "admin_channel" not in world.settings()
    world.command()
    assert world.settings()["admin_channel"] == ADMIN


# --- who and where -----------------------------------------------------------------------------

def test_only_the_owner_in_the_admin_channel(world):
    world.command(user=OTHER)
    world.command(channel=WORK)
    assert world.slack.views == [] and ADMIN in world.answers[-1]
    world.slack.members[ADMIN].append(OTHER)
    world.command()
    assert world.slack.views == []
    world.slack.members[ADMIN].remove(OTHER)
    world.command()
    view = world.slack.views[-1]
    assert world.submit(view, user=OTHER, op="new") == {"response_action": "clear"}
    assert world.submit({**view, "private_metadata": json.dumps({"admin": WORK})}, op="new") == {"response_action": "clear"}


def test_a_mention_in_the_admin_channel_only_gets_a_hint(world):
    world.bridge.handle_message({"channel": ADMIN, "user": OWNER, "text": f"<@{SELF}> hi", "ts": "1.0"})
    assert "/agy-setup" in world.slack.said(ADMIN) and not world.bridge.runs.active(ADMIN, "1.0")


# --- projects --------------------------------------------------------------------------------

def test_new_makes_a_channel_a_directory_and_the_mapping(world):
    view = world.menu("new")
    assert world.submit(view, name="Bad Name", effort="-")["errors"]["name"]
    assert world.submit(view, name="demo", display_name="Demo", icon_emoji="robot_face", model="", effort="high") \
        == {"response_action": "clear"}
    assert world.slack.created == [("demo", True)] and world.slack.invited == [("C0NEW0", OWNER)]
    assert world.registered == [world.root / "demo"]
    assert world.channels()["C0NEW0"] == {"project": "id-demo", "display_name": "Demo",
                                          "icon_emoji": ":robot_face:", "effort": "high"}
    assert "C0NEW0" in world.bridge.channel_map
    assert "scratch/" in (world.root / "demo/.gitignore").read_text()
    assert "対応づけました" in world.slack.said("C0NEW0") and "新しいプロジェクト demo" in world.slack.said(ADMIN)
    assert world.submit(world.menu("new"), name="demo", effort="-")["errors"]["name"]       # exists now


def test_mapping_an_existing_project_asks_first_and_offers_the_commit(world):
    folder = world.tmp / "existing"
    folder.mkdir()
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    (folder / ".gitignore").write_text("*.pyc\n")
    world.project("existing", folder)
    view = world.menu("map")
    assert world.submit(view, target=ADMIN, project="id-existing")["errors"]["target"]
    assert world.submit(view, target=PUBLIC, project="id-existing")["errors"]["target"]
    confirm = world.submit(view, target=WORK, project="id-existing")["view"]
    assert world.channels() == {}                                       # nothing before the confirmation
    world.submit(confirm)
    assert world.channels()[WORK] == {"project": "id-existing"}
    log = lambda: subprocess.run(["git", "-C", str(folder), "log", "--oneline"], capture_output=True, text=True).stdout
    assert log() == ""
    post, = [p for p in world.slack.posts if p.get("blocks")]
    button = post["blocks"][-1]["elements"][0]
    body = {"channel": {"id": ADMIN}, "user": {"id": OWNER}, "message": {"ts": "9.0"},
            "actions": [{"value": button["value"]}]}
    assert world.setup.handle_commit({**body, "user": {"id": OTHER}}) is None
    world.setup.handle_commit(body)()
    assert "set up agent rules" in log()


def test_settings_of_a_mapped_channel(mapped):
    world = mapped
    world.submit(world.channel_op(WORK, "look"), display_name="A", icon_emoji="", model="m-1", effort="-")
    assert world.channels()[WORK] == {"project": "id-existing", "display_name": "A", "model": "m-1"}
    confirm = world.submit(world.channel_op(WORK, "mode"), mode="relaxed")["view"]
    assert "permission_mode" not in world.channels()[WORK]
    world.submit(confirm)
    assert world.channels()[WORK]["permission_mode"] == "relaxed" and "relaxed" in world.slack.said(WORK)
    world.submit(world.channel_op(WORK, "mode"), mode="ask")
    assert world.channels()[WORK]["permission_mode"] == "ask"
    assert "id-existing" in world.menu("status")["blocks"][0]["text"]["text"] or "existing" in world.setup.status_text()
    world.submit(world.channel_op(WORK, "unmap"))
    assert world.channels() == {} and world.folder.is_dir()


def test_env_takes_references_and_refuses_secrets(mapped):
    world = mapped
    view = world.channel_op(WORK, "env")
    for name, value in (("PATH", "/x"), ("API_TOKEN", "plainvalue"), ("X", "ghp_abcdef"), ("lower", "v")):
        assert "errors" in world.submit(view, name=name, value=value), name
    world.submit(view, name="API_TOKEN", value="op://vault/item/field")
    assert (world.folder / ".env").read_text() == 'API_TOKEN="op://vault/item/field"\n'
    assert ".env" in (world.folder / ".gitignore").read_text().splitlines()
    confirm = world.submit(view, name="REGION", value="ap-northeast-1")["view"]
    assert "REGION" not in (world.folder / ".env").read_text()
    world.submit(confirm)
    world.submit(view, name="API_TOKEN", value="")
    assert (world.folder / ".env").read_text() == 'REGION="ap-northeast-1"\n'


def test_env_never_writes_through_a_planted_link(mapped):
    world = mapped
    (world.folder / ".env").symlink_to(world.config)
    before = world.config.read_text()
    world.submit(world.channel_op(WORK, "env"), name="A", value="op://v/i/f")
    assert world.config.read_text() == before and ":x:" in world.slack.said(ADMIN)


def test_google_write_permission_is_confirmed_and_lists_who_is_affected(mapped):
    world = mapped
    (world.cfg / "google").mkdir()
    (world.cfg / "google/work.json").write_text(json.dumps(
        {"token": {"client_id": "a", "client_secret": "b", "refresh_token": "c"}}))
    (world.cfg / "google/work.json").chmod(0o600)
    world.submit(world.channel_op(WORK, "google"), change="add:work")
    allow = lambda: json.loads((world.tmp / "projects/id-existing.json").read_text())[
        "permissionGrants"]["permissionGrants"]["allow"]
    assert allow() and not any(e.endswith(" create)") for e in allow())
    confirm = world.submit(world.channel_op(WORK, "write"), profile="work", mode="allow")["view"]
    assert "existing" in confirm["blocks"][0]["text"]["text"] and not any(e.endswith(" create)") for e in allow())
    world.submit(confirm)
    assert any(e.endswith(" create)") for e in allow())
    world.submit(world.submit(world.channel_op(WORK, "write"), profile="work", mode="confirm")["view"])
    assert not any(e.endswith(" create)") for e in allow())


# --- tools -------------------------------------------------------------------------------------

def test_a_tool_is_installed_by_name_and_adds_only_what_its_definition_says(mapped, monkeypatch):
    world = mapped
    extra = world.tmp / "creds"
    extra.mkdir()
    catalog = {"demo": {"title": "Demo", "recipe": "agy_tools::demo", "usage": "`demo`", "platforms": ["ubuntu", "rocky"],
                        "check": {"commands": ["demo"]}, "sandbox": {"ro": [str(extra), str(world.tmp / "absent")]}}}
    assert tool_catalog.problem("demo", catalog["demo"]) is None
    have, asked = [], []
    monkeypatch.setattr(tool_catalog, "current", lambda: catalog)
    monkeypatch.setattr(tool_catalog, "supported", lambda e, target=None: True)
    monkeypatch.setattr(tool_catalog, "installed", lambda e: bool(have))
    monkeypatch.setattr(tool_catalog, "install", lambda name: (asked.append(name), have.append(1), (True, "done"))[2])
    confirm = world.submit(world.channel_op(WORK, "tools"), change="add:demo")["view"]
    assert str(extra) in confirm["blocks"][0]["text"]["text"] and asked == []
    world.submit(confirm)
    assert asked == ["demo"] and world.channels()[WORK]["tools"] == ["demo"]
    assert "`demo`" in (world.folder / ".agents/rules/tools.md").read_text()
    assert tool_catalog.channel_sandbox(world.channels()[WORK], catalog) == {"ro": [str(extra)]}
    world.submit(world.channel_op(WORK, "tools"), change="remove:demo")
    assert "tools" not in world.channels()[WORK] and not (world.folder / ".agents/rules/tools.md").exists()


def test_a_failed_install_changes_nothing(mapped, monkeypatch):
    world = mapped
    monkeypatch.setattr(tool_catalog, "supported", lambda e, target=None: True)
    monkeypatch.setattr(tool_catalog, "installed", lambda e: False)
    monkeypatch.setattr(tool_catalog, "install", lambda name: (False, "sudo: a password is required"))
    world.submit(world.submit(world.channel_op(WORK, "tools"), change="add:poppler-utils")["view"])
    assert "tools" not in world.channels()[WORK] and "導入できませんでした" in world.slack.said(ADMIN)


def test_the_bundled_tool_definitions_are_valid_and_have_their_recipes():
    tools = json.loads(tool_catalog.BUILTIN_PATH.read_text())["tools"]
    assert tool_catalog.read(tool_catalog.BUILTIN_PATH).keys() == tools.keys()
    for entry in tools.values():
        book, recipe = entry["recipe"].split("::")
        assert (tool_catalog.HERE / "chef/cookbooks" / book / "recipes" / f"{recipe}.rb").is_file()


@pytest.mark.parametrize("args", [[], ["a", "b"], ["--help"], ["../x"], ["unknown"], ["only-rocky"], ["bad-recipe"]])
def test_the_root_wrapper_takes_nothing_but_a_known_tool_name(tmp_path, args):
    import agy_tool_install as wrapper
    (tmp_path / "tool_catalog.json").write_text(json.dumps({"tools": {
        "ok": {"recipe": "agy_tools::ok", "platforms": ["ubuntu"]},
        "only-rocky": {"recipe": "agy_tools::x", "platforms": ["rocky"]},
        "bad-recipe": {"recipe": "agy_tools::x],recipe[evil", "platforms": ["ubuntu"]}}}))
    with pytest.raises(ValueError):
        wrapper.command_for(args, str(tmp_path), "ubuntu")
    assert wrapper.command_for(["ok"], str(tmp_path), "ubuntu")[-1] == "recipe[agy_tools::ok]"


def test_enabling_the_tool_installer_allows_only_the_wrapper(tmp_path, monkeypatch):
    import deps
    monkeypatch.setattr(deps, "enable_tool_install", _enable_tool_install)
    monkeypatch.setattr(deps, "cinc_installed", lambda *a, **k: True)
    local = tmp_path / "cfg/tools"
    (local / "cookbooks/agy_local").mkdir(parents=True)
    (local / "cookbooks/agy_tools").mkdir()                       # must not replace the bundled one
    (local / "catalog.json").write_text(json.dumps({"tools": {"mine": {"title": "m"}, "playwright": {"title": "x"}}}))
    ran, written = [], {}

    def run(cmd, **kw):
        ran.append(" ".join(cmd))
        if cmd[1:3] == ["visudo", "-cf"]:
            written["sudoers"] = open(cmd[3]).read()
        if cmd[-1].endswith("tool_catalog.json") and cmd[1] == "install":
            written["catalog"] = json.loads(open(cmd[-2]).read())["tools"]
        return subprocess.CompletedProcess(cmd, 0, "19.4.46", "")
    release = {"version": "19.4.46", "packages": {"ubuntu-26.04-x86_64": {}}}
    ubuntu = deps.Platform("ubuntu", "26.04", "x86_64")
    for bad in ("root", "a b", "x ALL=(ALL) ALL"):
        with pytest.raises(ValueError):
            deps.enable_tool_install(bad, tmp_path / "cfg", run=run, target=ubuntu, release=release, euid=1000)
    assert ran == []
    deps.enable_tool_install("someone", tmp_path / "cfg", run=run, target=ubuntu, release=release, euid=1000)
    assert written["sudoers"] == "someone ALL=(root) NOPASSWD: /usr/local/sbin/agy-tool-install\n"
    assert "mine" in written["catalog"] and written["catalog"]["playwright"]["title"] != "x"
    assert any("cookbooks/agy_local" in c for c in ran) and not any(c.startswith(f"sudo cp -R {local}/cookbooks/agy_tools") for c in ran)


def test_the_bridge_registers_the_command_under_its_configured_name(world):
    registered = {}

    class App:
        def __getattr__(self, kind):
            return lambda key: lambda fn: registered.setdefault((kind, str(key)), fn)
    world.bridge.setup_command = "/agy-setup-test"
    bridge.register_setup(App(), world.bridge)
    assert ("command", "/agy-setup-test") in registered and ("action", "setup_commit") in registered
    acked = []
    registered[("command", "/agy-setup-test")](lambda: acked.append(1),
                                               {"user_id": OTHER, "channel_id": ADMIN}, lambda **kw: None)
    assert acked == [1]
