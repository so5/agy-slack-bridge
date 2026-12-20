"""The agent layer (docs/m4-design.md): the contract of a backend, and that the bridge depends on nothing
of agy's: a second, different backend (a made-up one) is run through a whole thread."""
import threading

import pytest

import bridge
import test_runs
from agents import registry
from agents.agy.backend import AgyBackend
from agents.base import (ALLOW, MODE_ACCEPT_EDITS, AgentBackend, AgentSession, Capabilities, OpenSpec,
                         Permission, PromptResult, TextEvent, ToolEvent, Closed)
from test_runs import SELF, wait, world  # noqa: F401  (the fixture)


def test_only_agy_is_enabled_in_m4():
    backend = registry.get_backend("agy", binary="x")
    assert isinstance(backend, AgyBackend) and backend.capabilities.separate_create
    assert backend.auth.kinds == ("login",)
    with pytest.raises(ValueError):
        registry.get_backend("codex")


# --- the agy backend, against fake_agy ---------------------------------------------------------

def agy_backend_for(world):
    return AgyBackend(bridge.AGY_BIN, bridge.AGY_BRAIN_DIR, 30)


def _spec(world, conversation_id=None, mode=MODE_ACCEPT_EDITS):
    return OpenSpec("p1", world.root, conversation_id, mode)


def test_agy_creates_a_conversation_first_and_opens_it_by_id(world):
    backend = agy_backend_for(world)
    with pytest.raises(Exception):
        backend.open(_spec(world), lambda event: None)      # agy cannot open what does not exist yet
    conversation = backend.create_conversation(_spec(world))
    assert conversation
    events, done = [], threading.Event()
    session = backend.open(_spec(world, conversation), events.append)
    try:
        assert session.conversation_id == conversation
        session.send("hi", lambda result: (events.append(result), done.set()))
        assert done.wait(15)
    finally:
        session.close()
    assert "".join(e.text for e in events if isinstance(e, TextEvent)) == "こんにちは"
    assert any(isinstance(e, PromptResult) and e.stop_reason == "end_turn" for e in events)


def test_agy_permissions_and_tools_come_out_in_the_common_form(world):
    backend = agy_backend_for(world)
    conversation = backend.create_conversation(_spec(world))
    events, done = [], threading.Event()
    session = backend.open(_spec(world, conversation), events.append)
    try:
        session.send("ask python3 a.py", lambda result: done.set())
        permission = wait(lambda: next((e for e in events if isinstance(e, Permission)), None))
        assert permission.remember_key == "command(python3 a.py)" and permission.describe == "python3 a.py"
        assert permission.can_allow and permission.can_reject and permission.session_matches
        session.answer(permission, ALLOW)
        assert done.wait(15)
    finally:
        session.close()
    assert any(isinstance(e, ToolEvent) for e in events)


# --- a backend that is not agy ------------------------------------------------------------------

class OtherSession(AgentSession):
    """Makes its own conversation when opened, asks in its own form, and has no agy strings."""

    def __init__(self, spec, listener):
        self.conversation_id = spec.conversation_id or "other-conv-1"
        self.listener, self.decisions = listener, []
        self.answered = threading.Event()

    def send(self, text, done):
        def work():
            self.listener(TextEvent("調べます。"))
            self.listener(ToolEvent("t1", "started", describe="Fetch https://example.com"))
            self.listener(Permission(token="p1", describe="Fetch https://example.com", detail="GET /",
                                     remember_key="fetch(example.com)", call_id="t1"))
            self.answered.wait(15)
            self.listener(TextEvent(f"結果: {self.decisions[-1]}"))
            self.listener(ToolEvent("t1", "completed", describe="Fetch https://example.com"))
            done(PromptResult(stop_reason="end_turn"))
        threading.Thread(target=work, daemon=True).start()

    def answer(self, permission, decision):
        self.decisions.append(decision)
        self.answered.set()
        self.answered = threading.Event()

    def cancel(self): pass
    def set_mode(self, mode): pass
    def kill(self): pass
    def close(self): self.listener(Closed())
    def stderr_tail(self): return ""


class OtherBackend(AgentBackend):
    name = "other"
    capabilities = Capabilities(separate_create=False)
    opened = []

    def create_conversation(self, spec):
        raise AssertionError("open() makes the conversation")

    def open(self, spec, listener):
        session = OtherSession(spec, listener)
        OtherBackend.opened.append((spec, session))
        return session

    def load_mcp_servers(self, root):
        return [], []

    def conversation_dir(self, conversation_id):
        return None


def test_the_bridge_runs_a_thread_on_a_backend_that_is_not_agy(world, monkeypatch):
    OtherBackend.opened.clear()
    monkeypatch.setattr(bridge.agent_registry, "get_backend", lambda *a, **k: OtherBackend())
    thread = world.start("fetch it")
    world.click("perm_conversation")
    world.finished(thread)
    assert "結果: allow" in world.slack.text()
    assert world.store.get("C1", thread) == "other-conv-1"          # the ID came from open()
    assert world.store.has_grant("other-conv-1", "fetch(example.com)")
    assert world.calls() == []                                      # no agy was started
    spec = OtherBackend.opened[0][0]
    assert spec.mode == MODE_ACCEPT_EDITS and spec.conversation_id is None

    world.message("again", thread=thread)                           # the grant answers; no second question
    world.finished(thread)
    assert world.slack.buttons("perm_once", 1) is None and world.slack.buttons("perm_conversation", 1) is None
    assert OtherBackend.opened[1][0].conversation_id == "other-conv-1"
    assert OtherBackend.opened[1][1].decisions == [ALLOW]


# --- ChannelPolicy, and the agent a thread keeps ----------------------------------------------------

def test_channel_settings_beyond_m4_are_refused_with_a_reason():
    ok = {"project": "p1"}
    assert bridge._channel_problem(ok) is None and bridge._channel_problem({**ok, "agent": "agy", "auth": "login",
                                                                          "kind": "home"}) is None
    for setting, text in (({"agent": "codex"}, "agent"), ({"auth": "api_key"}, "auth"), ({"kind": "shared"}, "kind"),
                          ({"instructors": ["U1"]}, "instructors"), ({"approvers": ["U1"]}, "approvers")):
        assert text in bridge._channel_problem({**ok, **setting})


def test_only_the_owner_instructs_and_approves():
    channel = bridge.policy.ChannelPolicy.from_entry({"project": "p1"})
    assert channel.may(bridge.policy.APPROVE, "U0OWNER", "U0OWNER") and channel.may(bridge.policy.INSTRUCT, "U0OWNER", "U0OWNER")
    assert not channel.may(bridge.policy.APPROVE, "U0OTHER", "U0OWNER")


def test_a_thread_records_its_agent_and_old_databases_get_the_column(tmp_path):
    import sqlite3
    old = tmp_path / "old.sqlite3"
    db = sqlite3.connect(old)
    db.execute("CREATE TABLE threads (channel_id TEXT NOT NULL, thread_ts TEXT NOT NULL, conversation_id TEXT NOT NULL, "
               "project_id TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT (datetime('now')), "
               "PRIMARY KEY (channel_id, thread_ts))")
    db.execute("INSERT INTO threads (channel_id, thread_ts, conversation_id, project_id) VALUES ('C1', '1.0', 'c', 'p')")
    db.commit()
    db.close()
    store = bridge.ThreadStore(old)
    assert store.get_agent("C1", "1.0") == "agy" and store.get_agent("C1", "9.0") is None
    store.put("C1", "2.0", "c2", "p", "other")
    assert store.get_agent("C1", "2.0") == "other"


def test_a_thread_goes_on_with_the_agent_that_started_it(world, monkeypatch):
    seen = []
    real = bridge.agent_registry.get_backend
    monkeypatch.setattr(bridge.agent_registry, "get_backend", lambda name="agy", **k: (seen.append(name), real("agy", **k))[1])
    thread = world.start("hi")
    world.finished(thread)
    assert world.store.get_agent("C1", thread) == "agy" and seen == ["agy"]


def test_agy_projects_add_and_remove_grants_in_the_project_json(tmp_path):
    from agents.agy.projects import AgyProjects
    projects = tmp_path / "projects"
    projects.mkdir()
    folder = tmp_path / "work"
    folder.mkdir()
    (projects / "p1.json").write_text('{"id": "p1", "name": "P", "projectResources": {"resources": '
                                      f'[{{"folderUri": "file://{folder}"}}]}}}}')
    window = AgyProjects(projects)
    assert [p["id"] for p in window.list_projects()] == ["p1"] and window.find_project(folder) == projects / "p1.json"
    assert window.folder_of({"projectResources": {"resources": [{"folderUri": f"file://{folder}"}]}}) == folder
    assert window.add_allow(projects / "p1.json", ["command(a)", "mcp(x-acp/t)"]) == (["command(a)", "mcp(x-acp/t)"], [])
    assert window.add_allow(projects / "p1.json", ["command(a)"], remove=["mcp(x-acp/t)", "nope"]) == ([], ["mcp(x-acp/t)"])
    assert window.allowed(projects / "p1.json") == ["command(a)"]
