"""`/agy-setup` (tools/setup_slack.py), with a fake Slack, a fake agy registration and temporary
directories only."""
import json
import subprocess
import threading

import pytest
import yaml

import agy_models
import agy_settings
import bridge
import claim
import google_sa_mcp_setup
import install
import setup_core
import setup_slack
import tool_catalog



OWNER, OTHER, SELF = "U0OWNER", "U0OTHER", "U0SELF"
ADMIN, WORK, PUBLIC = "C0ADMIN", "C0WORK", "C0PUBLIC"


class Slack:
    def __init__(self):
        self.posts, self.updates, self.views, self.created, self.invited = [], [], [], [], []
        self.updated_views = []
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
        return {"view": {"id": f"V{len(self.views)}"}}

    def views_update(self, view_id, view, hash=None):
        self.updated_views.append(view)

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
                                          "icon_emoji": ":robot_face:", "auto_commit": True}
    assert "C0NEW0" in world.bridge.channel_map
    assert "scratch/" in (world.root / "demo/.gitignore").read_text()
    assert f"<@{SELF}> にメンション" in world.slack.said("C0NEW0") and "新しいプロジェクト demo" in world.slack.said(ADMIN)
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
    assert "id-existing" in world.menu("status")["blocks"][1]["text"]["text"] or "existing" in world.setup.status_text()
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
    assert "existing" in confirm["blocks"][1]["text"]["text"] and not any(e.endswith(" create)") for e in allow())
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
    assert str(extra) in confirm["blocks"][1]["text"]["text"] and asked == []
    world.submit(confirm)
    assert asked == ["demo"] and world.channels()[WORK]["tools"] == ["demo"]
    assert "`demo`" in (world.folder / ".agents/rules/tools.md").read_text()
    assert tool_catalog.channel_sandbox(world.channels()[WORK], catalog) == {"ro": [str(extra)]}
    world.submit(world.channel_op(WORK, "tools"), change="remove:demo")
    assert "tools" not in world.channels()[WORK] and not (world.folder / ".agents/rules/tools.md").exists()


def test_a_failed_install_changes_nothing(mapped, monkeypatch):
    world = mapped
    bundled = tool_catalog.read(tool_catalog.deps.CHEF_SOURCE / "tool_catalog.json")
    monkeypatch.setattr(tool_catalog, "current", lambda: bundled)
    monkeypatch.setattr(tool_catalog, "supported", lambda e, target=None: True)
    monkeypatch.setattr(tool_catalog, "installed", lambda e: False)
    monkeypatch.setattr(tool_catalog, "install", lambda name: (False, "sudo: a password is required"))
    world.submit(world.submit(world.channel_op(WORK, "tools"), change="add:poppler-utils")["view"])
    assert "tools" not in world.channels()[WORK] and "導入できませんでした" in world.slack.said(ADMIN)


def test_the_bundled_tool_definitions_are_valid_and_have_their_recipes():
    path = tool_catalog.deps.CHEF_SOURCE / "tool_catalog.json"
    tools = json.loads(path.read_text())["tools"]
    assert tool_catalog.read(path).keys() == tools.keys()
    for entry in tools.values():
        book, recipe = entry["recipe"].split("::")
        assert (tool_catalog.deps.CHEF_SOURCE / "cookbooks" / book / "recipes" / f"{recipe}.rb").is_file()


def test_tools_come_only_from_the_root_area_and_newer_fields_are_ignored(mapped):
    world = mapped
    assert tool_catalog.current() == {}
    view = world.channel_op(WORK, "tools")
    assert "--enable-tool-install" in json.dumps(view, ensure_ascii=False)
    root = tool_catalog.deps.CHEF_ROOT
    root.mkdir(parents=True)
    entry = {"title": "t", "recipe": "agy_tools::t", "usage": "u", "platforms": ["ubuntu", "a-future-os"],
             "check": {"commands": ["t"]}, "a_future_field": {"x": 1}}
    (root / "tool_catalog.json").write_text(json.dumps({"a_future_key": 1, "tools": {
        "fine": entry, "needs-more-sandbox": {**entry, "sandbox": {"a_future_kind": ["/x"]}}}}))
    assert list(tool_catalog.current()) == ["fine"]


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


# --- models ------------------------------------------------------------------------------------

MODELS = [("pro-high", "Pro (High)"), ("pro-low", "Pro (Low)"), ("flash-medium", "Flash Medium"),
          ("flash-high", "Flash High"), ("orchestrator", "Orchestrator"), ("both", "Both"), ("both-high", "Both (high)")]


def _blocks(view):
    return {b["block_id"]: b for b in view["blocks"] if "block_id" in b}


def _choices(block):
    return [o["value"] for o in block["element"]["options"]]


def test_models_are_listed_without_the_effort_suffix():
    known = agy_models.families(MODELS)
    assert list(known) == ["pro", "flash", "orchestrator", "both"]
    assert known["pro"] == {"label": "Pro", "efforts": ["low", "high"], "plain": False}
    assert known["flash"]["label"] == "Flash" and known["orchestrator"]["efforts"] == [] and known["both"]["plain"]
    assert agy_models.normalize("pro-high", None, known) == ("pro", "high")
    assert agy_models.normalize("pro-high", "low", known) == ("pro", "low")
    assert agy_models.normalize("typed-high", None, known) == ("typed-high", None)
    assert [agy_models.default_effort(known[m]) for m in known] == ["low", "medium", None, None]


def test_the_effort_choices_follow_the_chosen_model(mapped):
    world = mapped
    agy_models.save_cache(world.cfg, MODELS)
    world.setup._write_entry(WORK, model="pro-high")
    world.bridge.reload_config()
    blocks = _blocks(world.channel_op(WORK, "look"))
    assert _choices(blocks["model"]) == ["-", "pro", "flash", "orchestrator", "both"] and blocks["model"]["dispatch_action"]
    assert blocks["model"]["element"]["initial_option"]["value"] == "pro"
    assert _choices(blocks["effort:pro"]) == ["low", "high"]
    assert blocks["effort:pro"]["element"]["initial_option"]["value"] == "high"
    view = world.channel_op(WORK, "look")
    for model, efforts in (("flash", ["medium", "high"]), ("both", ["-", "high"]), ("orchestrator", None), ("-", None)):
        state = {"values": {"model": {"setup_model": {"type": "static_select", "selected_option": {"value": model}}}}}
        world.setup.handle_model({"user": {"id": OWNER}, "view": {**view, "id": "V1", "hash": "h", "state": state}})
        shown = _blocks(world.slack.updated_views[-1])
        extra = [k for k in shown if k.startswith("effort")]
        assert extra == ([f"effort:{model}"] if efforts else [])
        assert not efforts or _choices(shown[extra[0]]) == efforts
    before = len(world.slack.updated_views)
    world.setup.handle_model({"user": {"id": OTHER}, "view": {**view, "id": "V1", "state": {"values": {}}}})
    assert len(world.slack.updated_views) == before

    def save(**values):
        world.submit(world.channel_op(WORK, "look"), display_name="", icon_emoji="", **values)
        entry = world.channels()[WORK]
        return entry.get("model"), entry.get("effort")
    assert save(model="flash", **{"effort:flash": "high"}) == ("flash", "high")
    assert save(model="flash", **{"effort:pro": "low"}) == ("flash", "medium")      # sent before the field changed
    assert save(model="orchestrator") == ("orchestrator", None)
    assert save(model="-", **{"effort:flash": "high"}) == (None, None)


def test_the_first_dialog_waits_for_the_model_list(mapped, monkeypatch):
    world = mapped
    monkeypatch.setattr(agy_models, "run_agy_models", lambda agy: [])
    world.setup._write_entry(WORK, model="pro", effort="high")
    world.bridge.reload_config()
    pick = world.menu("pick")
    state = {"values": {k: {"v": {"type": "plain_text_input", "value": v}} for k, v in {"target": WORK, "op": "look"}.items()}}
    response, job = world.setup.handle_view({"user": {"id": OWNER}, "view": {**pick, "id": "V2", "state": state}})
    assert "読み込んでいます" in json.dumps(response["view"], ensure_ascii=False) and job
    monkeypatch.setattr(agy_models, "run_agy_models", lambda agy: MODELS)
    job()
    assert "effort:pro" in _blocks(world.slack.updated_views[-1])
    for t in threading.enumerate():                  # a late background fetch must not refill the cache
        if t is not threading.current_thread() and t.daemon:
            t.join(3)
    monkeypatch.setattr(agy_models, "run_agy_models", lambda agy: [])
    (world.cfg / agy_models.CACHE_NAME).unlink()
    world.submit(response["view"], display_name="N", icon_emoji="")                  # sent while still loading
    entry = world.channels()[WORK]
    assert (entry["display_name"], entry["model"], entry["effort"]) == ("N", "pro", "high")
    world.command("new")
    assert "読み込んでいます" in json.dumps(world.slack.views[-1], ensure_ascii=False)


# --- mapping with a new channel, automatic commits -----------------------------------------------

def _git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, check=True).stdout


def test_mapping_can_make_the_channel_and_a_fresh_repository_commits_by_itself(world):
    folder = world.tmp / "plain"
    folder.mkdir()
    world.project("My Plain.Project", folder)
    view = world.menu("map")
    confirm = world.submit(view, project="id-My Plain.Project", how="new", name="")["view"]
    assert "#my-plain-project" in confirm["blocks"][1]["text"]["text"] and world.slack.created == []
    world.submit(confirm)
    assert world.slack.created == [("my-plain-project", True)] and world.slack.invited == [("C0NEW0", OWNER)]
    assert world.channels()["C0NEW0"] == {"project": "id-My Plain.Project", "auto_commit": True}
    assert _git(folder, "status", "--porcelain") == "" and not [p for p in world.slack.posts if p.get("blocks")]
    world.project("日本語", world.tmp / "plain")
    assert "name" in world.submit(world.menu("map"), project="id-日本語", how="new", name="")["errors"]


@pytest.fixture
def automatic(mapped):
    world = mapped
    (world.folder / ".gitignore").write_text("*.pyc\n")
    _git(world.folder, "add", "-A")
    _git(world.folder, "commit", "-qm", "start")
    world.submit(world.channel_op(WORK, "autocommit"), auto="on")
    assert world.channels()[WORK]["auto_commit"] is True and "permission_mode" not in world.channels()[WORK]
    world.slack.posts.clear()

    def job(act):
        world.setup._job("test", lambda: (act(), {"folder": world.folder})[1])()
    world.job = job
    world.buttons = lambda: [p for p in world.slack.posts if p.get("blocks")]
    return world


def test_only_the_bridges_change_is_committed(automatic):
    world, folder = automatic, automatic.folder
    lines = "".join(f"line {i}\n" for i in range(20))
    (folder / ".gitignore").write_text(lines)
    _git(folder, "commit", "-qam", "lines")
    (folder / ".gitignore").write_text("mine\n" + lines)                       # a person's change, not committed
    (folder / ".agents/rules").mkdir(parents=True, exist_ok=True)
    (folder / ".agents/rules/mine.md").write_text("by the agent\n")
    (folder / "work.txt").write_text("staged by a person\n")
    _git(folder, "add", "work.txt")

    def act():
        setup_core.put(folder, ".gitignore", "mine\n" + lines + "ours/\n")
        setup_core.put(folder, ".agents/rules/tools.md", "tools\n")
    world.job(act)
    assert _git(folder, "show", "HEAD:.gitignore") == lines + "ours/\n"
    assert _git(folder, "show", "HEAD:.agents/rules/tools.md") == "tools\n"
    assert (folder / ".gitignore").read_text() == "mine\n" + lines + "ours/\n"
    assert sorted(_git(folder, "status", "--porcelain", "-uall").splitlines()) == \
        [" M .gitignore", "?? .agents/rules/mine.md", "A  work.txt"]
    assert not world.buttons() and "[コミット]" in world.slack.said(ADMIN)
    world.job(lambda: setup_core.drop(folder, ".agents/rules/tools.md"))
    assert "tools.md" not in _git(folder, "ls-tree", "-r", "--name-only", "HEAD")


def test_what_cannot_be_separated_gets_the_button(automatic):
    world, folder = automatic, automatic.folder
    (folder / ".gitignore").write_text("changed by a person\n")                 # the same place
    (folder / ".agents/rules").mkdir(parents=True, exist_ok=True)
    (folder / ".agents/rules/other.md").write_text("not ours\n")
    head = _git(folder, "rev-parse", "HEAD")
    world.job(lambda: setup_core.put(folder, ".gitignore", "changed by the bridge\n"))
    assert _git(folder, "rev-parse", "HEAD") == head
    post, = world.buttons()
    value = post["blocks"][-1]["elements"][0]["value"]
    assert json.loads(value)["paths"] == [".gitignore"]
    world.setup.handle_commit({"channel": {"id": ADMIN}, "user": {"id": OWNER}, "actions": [{"value": value}]})()
    assert _git(folder, "status", "--porcelain", "-uall").splitlines() == ["?? .agents/rules/other.md"]


def test_a_failing_commit_hook_still_stops_the_automatic_commit(automatic):
    world, folder = automatic, automatic.folder
    hook = folder / ".git/hooks/pre-commit"
    hook.unlink(missing_ok=True)
    hook.write_text("#!/bin/sh\ngit diff --cached --name-only > .git/checked\nexit 1\n")
    hook.chmod(0o755)
    head = _git(folder, "rev-parse", "HEAD")
    world.job(lambda: setup_core.put(folder, ".agents/rules/tools.md", "tools\n"))
    assert _git(folder, "rev-parse", "HEAD") == head and len(world.buttons()) == 1
    assert (folder / ".git/checked").read_text() == ".agents/rules/tools.md\n"
    assert not list((folder / ".git").glob("agy-bridge-index.*"))


# --- finding tools that are already there --------------------------------------------------------

def test_a_tool_that_is_already_usable_counts_as_installed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    local, hidden, system = home / ".local/bin", home / "venv/bin", tmp_path / "system"
    for directory in (local, hidden, system):
        directory.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{hidden}:{system}")

    def make(directory, name, shebang="#!/bin/sh"):
        (directory / name).write_text(shebang + "\n")
        (directory / name).chmod(0o755)
    make(system, "insystem")
    make(local, "inlocal")
    make(hidden, "inhome")
    make(local, "pointing", f"#!{hidden}/python")
    (local / "linked").symlink_to(hidden / "inhome")
    found = {n: tool_catalog.usable(n) for n in ("insystem", "inlocal", "inhome", "pointing", "linked", "absent")}
    assert found == {"insystem": True, "inlocal": True, "inhome": False, "pointing": False, "linked": False,
                     "absent": False}


def test_playwright_installed_elsewhere_needs_browsers_the_sandbox_can_see(tmp_path, monkeypatch):
    entry = tool_catalog.read(tool_catalog.deps.CHEF_SOURCE / "tool_catalog.json")["playwright"]
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    entry = {**entry, "check": {"paths": [str(tmp_path / "no-recipe")]}}
    ok = lambda *a, **k: subprocess.CompletedProcess(a, 0)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    assert tool_catalog.found_usage(entry, run=ok) is None
    for directory, usable in ((tmp_path / "home/.cache/ms-playwright", False), (tmp_path / "browsers", True)):
        directory.mkdir(parents=True)
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(directory))
        usage = tool_catalog.found_usage(entry, run=ok)
        assert bool(usage) is usable
    assert "システム" in usage and "agy-tools" not in usage


def test_a_failed_install_shows_only_the_reason():
    output = "\n".join(["noise"] * 40 + ["ERROR: apt_package[x] had an error", "E: Unable to locate package x"] + ["more"] * 9)
    assert tool_catalog.failure_excerpt(output) == "ERROR: apt_package[x] had an error\nE: Unable to locate package x"
    assert tool_catalog.failure_excerpt("a\nb") == "a\nb"


# --- .gitignore, .env, wording, profile names ----------------------------------------------------

def test_a_repository_without_a_gitignore_gets_one(world):
    folder = world.tmp / "plain"
    folder.mkdir()
    (folder / "memo.txt").write_text("a person's file\n")
    world.project("plain", folder)
    world.submit(world.submit(world.menu("map"), target=WORK, project="id-plain")["view"])
    ignored = (folder / ".gitignore").read_text().splitlines()
    assert "scratch/" in ignored and "inbox/" in ignored
    assert _git(folder, "show", "HEAD:.gitignore") == (folder / ".gitignore").read_text()
    assert _git(folder, "status", "--porcelain") == "?? memo.txt\n"


def test_mapping_a_repository_says_only_that_the_button_commits(mapped):
    said = mapped.slack.said(ADMIN)
    assert "見送り" not in said and "コミットしませんでした" not in said
    assert any(b["elements"][0].get("action_id") == "setup_commit"
               for p in mapped.slack.posts for b in p.get("blocks") or [] if b["type"] == "actions")


def test_env_is_readable_by_its_owner_only(mapped):
    env = mapped.folder / ".env"
    env.write_text("A=1\n")
    env.chmod(0o664)
    mapped.submit(mapped.channel_op(WORK, "env"), name="REF", value="op://v/i/f")
    assert env.stat().st_mode & 0o777 == 0o600 and "A=1" in env.read_text()


def test_drive_profiles_are_called_by_who_uses_them(mapped, monkeypatch):
    world = mapped
    other = world.tmp / "other"
    other.mkdir()
    world.project("accountant", other)
    using = {str(other): "0f2b7c1e-shared", str(world.folder): None}
    monkeypatch.setattr(google_sa_mcp_setup, "list_profiles",
                        lambda: ["id-existing", "0f2b7c1e-shared", "9a9a9a9a-idle", "mine-by-hand"])
    monkeypatch.setattr(google_sa_mcp_setup, "current_profile", lambda folder: using.get(str(folder)))
    monkeypatch.setattr(google_sa_mcp_setup, "service_account_email",
                        lambda name: None if name == "9a9a9a9a-idle" else f"sa-{name[:4]}@x.iam.gserviceaccount.com")

    def shown():
        view = world.channel_op(WORK, "drive")
        return [o["text"]["text"] for o in _blocks(view)["profile"]["element"]["options"]]
    assert shown() == ["使わない", "このプロジェクト専用（sa-id-e）", "「accountant」と同じ（sa-0f2b）",
                       "未割当て（9a9a9a9a-idle）", "未割当て（sa-mine）"]
    using[str(world.folder)] = "mine-by-hand"
    assert shown()[-1] == "このプロジェクト専用（sa-mine）"


# --- 戻る -------------------------------------------------------------------------------------

def _back(world, view, view_id="V9", user=OWNER):
    before = len(world.slack.updated_views)
    world.setup.handle_back({"user": {"id": user}, "view": {**view, "id": view_id, "hash": "h"}})
    return world.slack.updated_views[-1] if len(world.slack.updated_views) > before else None


def _go(world, view, view_id="V9", **values):
    state = {"values": {k: {"v": {"type": "plain_text_input", "value": v}} for k, v in values.items()}}
    response, job = world.setup.handle_view({"user": {"id": OWNER}, "view": {**view, "id": view_id, "state": state}})
    if job:
        job()
    return response


def _value(view, block):
    element = next(b for b in view["blocks"] if setup_slack._base(b.get("block_id")) == block)["element"]
    return element.get("initial_value") or (element.get("initial_option") or {}).get("value")


def _has_back(view):
    return any(e.get("action_id") == setup_slack.BACK_ACTION
               for b in view["blocks"] if b["type"] == "actions" for e in b["elements"])


def test_back_goes_all_the_way_to_the_menu_with_what_was_entered(mapped):
    world = mapped
    world.command()
    menu = world.slack.views[-1]
    assert not _has_back(menu)
    pick = _go(world, menu, op="pick")["view"]
    env = _go(world, pick, target=WORK, op="env")["view"]
    confirm = _go(world, env, name="REGION", value="tokyo")["view"]
    assert all(_has_back(v) for v in (pick, env, confirm))
    assert _back(world, confirm, user=OTHER) is None
    env2 = _back(world, confirm)
    assert env2["callback_id"] == "setup_env" and (_value(env2, "name"), _value(env2, "value")) == ("REGION", "tokyo")
    assert {b["block_id"] for b in env2["blocks"] if b["type"] == "input"} != {"name", "value"}    # numbered anew
    wrong = _go(world, env2, name="lower", value="x")
    assert set(wrong["errors"]) <= {b.get("block_id") for b in env2["blocks"]}
    pick2 = _back(world, env2)
    assert (_value(pick2, "target"), _value(pick2, "op")) == (WORK, "env")
    menu2 = _back(world, pick2)
    assert menu2["callback_id"] == "setup_menu" and _value(menu2, "op") == "pick" and not _has_back(menu2)
    # and forward again from a screen that was gone back to
    assert _go(world, menu2, op="status")["view"]["callback_id"] == "setup_done"
    assert not (world.folder / ".env").exists()


def test_back_from_a_directly_opened_screen_is_the_menu(mapped):
    world = mapped
    world.command("status")
    status = world.slack.views[-1]
    assert _has_back(status)
    assert _back(world, status, view_id=f"V{len(world.slack.views)}")["callback_id"] == "setup_menu"


def test_back_keeps_the_model_and_effort(mapped):
    world = mapped
    agy_models.save_cache(world.cfg, MODELS)
    world.command("new")
    view = world.slack.views[-1]
    confirm_like = _go(world, view, name="demo2", display_name="D", icon_emoji="", model="flash",
                       **{"effort:flash": "high"})
    assert confirm_like == {"response_action": "clear"}                  # run: nothing to go back from
    world.command()
    pick = _go(world, world.slack.views[-1], op="pick")["view"]
    look = _go(world, pick, target=WORK, op="look")["view"]
    state = {"values": {"model": {"setup_model": {"type": "static_select", "selected_option": {"value": "flash"}}}}}
    world.setup.handle_model({"user": {"id": OWNER}, "view": {**look, "id": "V9", "state": state}})
    assert _has_back(world.slack.updated_views[-1])
    assert _back(world, world.slack.updated_views[-1])["callback_id"] == "setup_pick"


def test_a_model_list_arriving_late_does_not_replace_another_screen(mapped, monkeypatch):
    world = mapped
    monkeypatch.setattr(agy_models, "run_agy_models", lambda agy: [])
    world.command()
    pick = _go(world, world.slack.views[-1], op="pick")["view"]
    state = {"values": {k: {"v": {"type": "plain_text_input", "value": v}} for k, v in
                        {"target": WORK, "op": "look"}.items()}}
    response, job = world.setup.handle_view({"user": {"id": OWNER}, "view": {**pick, "id": "V9", "state": state}})
    _back(world, response["view"])
    monkeypatch.setattr(agy_models, "run_agy_models", lambda agy: MODELS)
    job()
    assert world.slack.updated_views[-1]["callback_id"] == "setup_pick"


def test_the_back_button_is_the_first_block_and_plain_names_are_whole(mapped, monkeypatch):
    world = mapped
    view = world.channel_op(WORK, "drive")
    assert view["blocks"][0]["block_id"].startswith(setup_slack.NAV_BLOCK)
    monkeypatch.setattr(google_sa_mcp_setup, "list_profiles", lambda: ["claude-local", "9a9a9a9a-0000-0000-0000-000000000000"])
    monkeypatch.setattr(google_sa_mcp_setup, "service_account_email", lambda name: None)
    shown = [o["text"]["text"] for o in _blocks(world.channel_op(WORK, "drive"))["profile"]["element"]["options"]]
    assert "未割当て（claude-local）" in shown and "未割当て（9a9a9a9a）" in shown


# --- the admin channel is gone -----------------------------------------------------------------

NEW = "C0NEWADMIN"


class _Gone(Exception):
    response = {"error": "channel_not_found"}


def _admin_gone(world, monkeypatch):
    info = world.slack.conversations_info

    def gone(channel):
        if channel == ADMIN:
            raise _Gone()
        return info(channel)
    monkeypatch.setattr(world.slack, "conversations_info", gone)
    world.slack.members[NEW] = [OWNER, SELF]


def _admin_button(world):
    (post,) = [p for p in world.slack.posts if p["channel"] == NEW and p.get("blocks")]
    return post, post["blocks"][-1]["elements"][0]


def test_a_lost_admin_channel_can_be_replaced_from_slack(world, monkeypatch):
    _admin_gone(world, monkeypatch)
    world.command(channel=NEW)
    assert "確認のボタン" in world.answers[-1]
    post, button = _admin_button(world)
    world.setup.handle_admin_replace({"channel": {"id": NEW}, "user": {"id": OWNER},
                                      "message": {"ts": "1.0"}, "actions": [button]})()
    assert world.settings()["admin_channel"] == NEW
    assert world.slack.updates[-1]["blocks"] == []


def test_the_replacement_is_asked_only_where_it_can_be_made(world, monkeypatch):
    _admin_gone(world, monkeypatch)
    world.slack.members[NEW] = [OWNER, SELF, "U0OTHER"]
    world.command(channel=NEW)
    assert "見つかりません" in world.answers[-1] and not [p for p in world.slack.posts if p.get("blocks")]
    world.command(channel=PUBLIC)
    assert "見つかりません" in world.answers[-1]


def test_only_the_owner_can_press_it_and_the_admin_channel_must_still_be_gone(world, monkeypatch):
    _admin_gone(world, monkeypatch)
    world.command(channel=NEW)
    _, button = _admin_button(world)
    body = {"channel": {"id": NEW}, "user": {"id": "U0OTHER"}, "message": {"ts": "1.0"}, "actions": [button]}
    assert world.setup.handle_admin_replace(body) is None and world.settings()["admin_channel"] == ADMIN
    monkeypatch.setattr(world.slack, "conversations_info",
                        lambda channel: {"channel": {"id": channel, "is_private": True}})       # it exists again
    assert world.setup.handle_admin_replace({**body, "user": {"id": OWNER}}) is None
    assert world.settings()["admin_channel"] == ADMIN


def test_an_admin_channel_that_exists_is_still_asked_for(world):
    world.command(channel=WORK)
    assert f"<#{ADMIN}>" in world.answers[-1] and not world.slack.posts


def test_the_owner_is_told_when_the_admin_channel_is_deleted_or_archived(world):
    world.bridge.handle_channel_gone({"type": "group_deleted", "channel": WORK})
    assert world.slack.posts == []
    world.bridge.handle_channel_gone({"type": "group_deleted", "channel": ADMIN})
    world.bridge.handle_channel_gone({"type": "channel_archive", "channel": ADMIN})
    (deleted, archived) = world.slack.posts
    assert deleted["channel"] == OWNER == archived["channel"]
    assert "削除" in deleted["text"] and "アーカイブ" in archived["text"] and "/agy-setup" in deleted["text"]


def test_a_project_has_one_channel(mapped):
    world = mapped
    view = world.menu("map")
    assert "別のチャンネル" in world.submit(view, target="C0ELSE001", project="id-existing")["errors"]["project"]
    assert "別のチャンネル" in world.submit(view, how="new", name="again", project="id-existing")["errors"]["project"]
    again = world.submit(view, target=WORK, project="id-existing")          # the same channel: a settings change
    assert "errors" not in again
    with pytest.raises(setup_core.SetupError, match="1 対 1"):
        setup_core.write_channel(world.config, "C0OTHER9", {"project": "id-existing"})


def test_the_replacement_question_has_a_cancel_button_that_changes_nothing(world, monkeypatch):
    _admin_gone(world, monkeypatch)
    world.command(channel=NEW)
    post, _ = _admin_button(world)
    cancel = post["blocks"][-1]["elements"][1]
    assert cancel["action_id"] == setup_slack.ADMIN_REPLACE_CANCEL_ACTION
    body = {"channel": {"id": NEW}, "user": {"id": OWNER}, "message": {"ts": "1.0"}, "actions": [cancel]}
    world.setup.handle_admin_replace_cancel({**body, "user": {"id": "U0OTHER"}})
    assert not world.slack.updates
    world.setup.handle_admin_replace_cancel(body)
    assert world.slack.updates[-1]["blocks"] == [] and world.settings()["admin_channel"] == ADMIN


def test_status_is_one_line_per_item_and_sandbox_paths_are_code(mapped):
    world = mapped
    world.setup.host.channel_map[WORK]["sandbox"] = {"ro": ["~/.aws", "~/.config/rclone"], "rw": ["~/work"]}
    lines = world.setup.status_text().splitlines()
    assert sum(l.startswith("　・") for l in lines) >= 5
    assert any(l.startswith("　・権限:") for l in lines) and any(l.startswith("　・モデル:") for l in lines)
    assert "　　ro: `~/.aws`, `~/.config/rclone`" in lines and "　　rw: `~/work`" in lines
    assert "{" not in world.setup.status_text()


def test_a_long_text_is_cut_between_lines_not_inside_one():
    text = "\n".join(f"line {i} " + "x" * 90 for i in range(60))
    blocks = setup_slack._section(text)
    assert len(blocks) > 1 and "\n".join(b["text"]["text"] for b in blocks) == text
    assert all(len(b["text"]["text"]) <= 2900 for b in blocks)
