"""Runs over `agy acp` (against tests/fake_agy.py): permissions, streaming, follow-ups, stop,
conversations, and who the bridge reacts to."""
import io
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

import bridge
import cred_profiles
import file_snapshot

OWNER, SELF, OTHER, BOT = "U0OWNER", "U0SELF", "U0OTHER", "U0BOT"
FAKE = Path(__file__).with_name("fake_agy.py")


def wait(condition, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out")


class Slack:
    def __init__(self):
        self.posts, self.updates, self.uploads = [], [], []
        self.members = {"C1": [OWNER, SELF]}
        self.private = {"C1": True}
        self.broken = False
        self.parents, self.fetched = {}, []
        self._lock = threading.Lock()

    def chat_postMessage(self, **kw):
        with self._lock:
            ts = f"{len(self.posts) + 1}.0"
            self.posts.append({**kw, "ts": ts})
        return {"ts": ts}

    def conversations_replies(self, channel, ts, limit):
        self.fetched.append(ts)
        return {"messages": [self.parents[ts]] if ts in self.parents else []}

    def chat_update(self, **kw):
        self.updates.append(kw)

    def assistant_threads_setStatus(self, **kw):
        pass

    def files_upload_v2(self, **kw):
        self.uploads.append(kw)

    def conversations_info(self, channel):
        if self.broken:
            raise RuntimeError("missing_scope")
        return {"channel": {"id": channel, "is_private": self.private.get(channel, False)}}

    def conversations_members(self, channel, limit, cursor=None):
        members = self.members[channel]
        start = int(cursor or 0)
        more = start + 1 < len(members)
        return {"members": members[start:start + 1], "response_metadata": {"next_cursor": str(start + 1) if more else ""}}

    # --- helpers ---
    def text(self):
        return "\n".join(p["text"] for p in self.posts)

    def everything(self):
        return "\n".join([self.text(), *(u["text"] for u in self.updates)])

    def buttons(self, action_id, n=0):
        found = [(p, e) for p in self.posts for b in p.get("blocks") or [] if b["type"] == "actions"
                 for e in b["elements"] if e["action_id"] == action_id]
        return found[n] if len(found) > n else None


class World:
    def __init__(self, tmp_path, monkeypatch, **channel):
        self.root = tmp_path / "proj"
        (self.root / ".agents").mkdir(parents=True)
        self.log = tmp_path / "agy.jsonl"
        agy = tmp_path / "agy"
        agy.write_text(f"#!{sys.executable}\n" + FAKE.read_text(encoding="utf-8"), encoding="utf-8")
        agy.chmod(0o755)
        monkeypatch.setenv("FAKE_AGY_LOG", str(self.log))
        monkeypatch.setattr(bridge, "AGY_BIN", str(agy))
        monkeypatch.setattr(bridge, "_project_root", lambda pid: self.root)
        monkeypatch.setattr(bridge, "AGY_BRAIN_DIR", tmp_path / "brain")
        monkeypatch.setattr(bridge, "CONFIG_PATH", tmp_path / "cfg" / "config.yaml")
        for name, value in (("TICK_SEC", 0.02), ("POST_IDLE_SEC", 0.1), ("POST_INTERVAL_SEC", 0.1),
                            ("HELD_RETRY_SEC", 0.1), ("CANCEL_GRACE_SEC", 0.5), ("RUNNING_NOTICE_SEC", 600)):
            monkeypatch.setattr(bridge, name, value)
        self.slack = Slack()
        self.store = bridge.ThreadStore(tmp_path / "state.sqlite3")
        self.channel = {"project": "p1", **channel}
        self.bridge = bridge.Bridge(self.slack, self.store, {"C1": self.channel}, OWNER, [BOT], SELF)
        self.ts = 100

    def message(self, text, thread=None, user=OWNER, channel="C1"):
        self.ts += 1
        event = {"channel": channel, "user": user, "text": text, "ts": f"{self.ts}.0"}
        if thread:
            event["thread_ts"] = thread
        self.bridge.handle_message(event)
        return thread or event["ts"]

    def start(self, prompt):
        return self.message(f"<@{SELF}> {prompt}")

    def run(self, thread):
        return self.bridge.runs._by_thread.get(("C1", thread))

    def finished(self, thread):
        wait(lambda: not self.bridge.runs.active("C1", thread))

    def click(self, action_id, n=0, user=OWNER):
        post, button = wait(lambda: self.slack.buttons(action_id, n))
        self.bridge.handle_button({"channel": {"id": "C1"}, "user": {"id": user}, "message": {"ts": post["ts"]},
                                   "actions": [{"action_id": action_id, "value": button["value"]}]},
                                  bridge.BUTTON_ACTIONS[action_id])

    def calls(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def received(self, method=None):
        got = [c["recv"] for c in self.calls() if "recv" in c]
        return [m for m in got if m.get("method") == method] if method else got

    def answers(self):
        return [m["result"]["outcome"].get("optionId") or m["result"]["outcome"]["outcome"]
                for m in self.received() if "method" not in m]


@pytest.fixture
def world(tmp_path, monkeypatch):
    bridge._USER_DENIED.clear()
    bridge._REFUSAL_ASKED.clear()
    w = World(tmp_path, monkeypatch)
    yield w
    for run in list(w.bridge.runs._by_id.values()):
        run.stop()
        run.done.wait(10)


# --- conversations -------------------------------------------------------------------------

def test_a_new_thread_gets_a_project_conversation_and_acp_loads_it_without_replaying(world):
    thread = world.start("hi")
    world.finished(thread)
    assert [p["text"] for p in world.slack.posts] == ["こんにちは"]      # nothing of the replayed history
    calls = world.calls()
    seed, acp = calls[0]["argv"], calls[1]["argv"]
    assert seed[0] == "-p" and seed[seed.index("--project") + 1] == "p1" and calls[0]["cwd"] == str(world.root)
    assert acp == ["acp"]
    assert not world.received("session/new")                            # that would be the web UI's project
    conversation = world.store.get("C1", thread)
    assert world.received("session/load")[0]["params"]["sessionId"] == conversation
    assert world.received("session/set_mode")[0]["params"]["modeId"] == "accept-edits"
    assert world.store.active_runs() == []

    world.message("again", thread=thread)                               # no mention needed
    world.finished(thread)
    assert len([c for c in world.calls() if c.get("argv", [""])[0] == "-p"]) == 1
    assert world.received("session/load")[1]["params"]["sessionId"] == conversation


def test_relaxed_runs_without_questions_and_without_a_mode(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, permission_mode="relaxed")
    thread = world.start("hi")
    world.finished(thread)
    assert world.calls()[1]["argv"] == ["acp", "--dangerously-skip-permissions"]
    assert not world.received("session/set_mode")


def test_resume_loads_the_given_conversation(world):
    conversation = "db68d299-5a1c-475a-a1ed-09604f5537e4"
    thread = world.message(f"<@{SELF}> resume {conversation}: 続き")
    world.finished(thread)
    assert world.received("session/load")[0]["params"]["sessionId"] == conversation
    assert all(c.get("argv", [""])[0] != "-p" for c in world.calls())


def test_a_conversation_that_cannot_be_loaded_is_not_bound_to_the_thread(world):
    thread = world.message(f"<@{SELF}> resume 0bad0000-5a1c-475a-a1ed-09604f5537e4: 続き")
    world.finished(thread)
    assert "agy invocation failed" in world.slack.text() and world.store.get("C1", thread) is None
    assert "渡せていない" not in world.slack.text()


def test_failed_creation_is_reported_and_never_falls_back(world, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_CREATE_STATUS", "ERROR")
    thread = world.start("hi")
    world.finished(thread)
    assert "利用枠" in world.slack.text() and world.store.get("C1", thread) is None
    assert not world.received()


def test_model_and_effort_become_a_model_id(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, model="m-one", effort="low")
    world.finished(world.start("hi"))
    assert world.received("session/set_model")[0]["params"]["modelId"] == "m-one-low"


def test_an_unknown_model_is_reported_instead_of_using_another(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, model="nope")
    world.finished(world.start("hi"))
    assert "使えません" in world.slack.text() and "こんにちは" not in world.slack.text()
    assert not world.received("session/prompt")


def test_mcp_servers_of_the_project_are_passed_to_agy(world):
    (world.root / ".agents" / "mcp_config.json").write_text(json.dumps({"mcpServers": {
        "google": {"command": "/bin/server", "args": ["-x"], "env": {"A": "1"}},
        "web": {"serverUrl": "http://127.0.0.1:1/mcp", "headers": {"h": "v"}},
        "off": {"command": "/bin/off", "disabled": True}}}))
    world.finished(world.start("hi"))
    assert world.received("session/load")[0]["params"]["mcpServers"] == [
        {"name": "google-acp", "command": "/bin/server", "args": ["-x"], "env": [{"name": "A", "value": "1"}]},
        {"type": "http", "name": "web-acp", "url": "http://127.0.0.1:1/mcp", "headers": [{"name": "h", "value": "v"}]}]


# --- permissions ---------------------------------------------------------------------------

def test_a_question_waits_in_the_turn_and_once_allows_only_that_request(world):
    thread = world.start("ask python3 a.py")
    world.click("perm_once")
    world.finished(thread)
    assert world.answers() == ["allow"] and "実行した" in world.slack.text()
    assert "今回だけ許可" in world.slack.updates[0]["text"]
    world.message("ask python3 a.py", thread=thread)                    # asked again
    world.click("perm_once", n=1)
    world.finished(thread)
    assert world.answers() == ["allow", "allow"]


def test_a_conversation_grant_is_answered_by_the_bridge_and_only_there(world, tmp_path):
    thread = world.start("ask python3 a.py")
    world.click("perm_conversation")
    world.finished(thread)
    world.message("ask python3 a.py", thread=thread)
    world.finished(thread)
    assert world.answers() == ["allow", "allow"] and world.slack.buttons("perm_once", 1) is None
    world.message("ask python3 b.py", thread=thread)                    # another command
    world.click("perm_once", n=1)
    world.finished(thread)
    other = world.start("ask python3 a.py")                             # another conversation
    world.click("perm_once", n=2)
    world.finished(other)


@pytest.mark.parametrize("prompt,entry", [("mcp x", "mcp(google-acp/docs_create)"), ("write /tmp/o.txt", "write_file(/tmp/o.txt)")])
def test_grant_forms_of_other_tools(world, prompt, entry):
    (world.root / ".agents" / "mcp_config.json").write_text('{"mcpServers": {"google": {"command": "g"}}}')
    thread = world.start(prompt)
    world.click("perm_conversation")
    world.finished(thread)
    assert world.store.has_grant(world.store.get("C1", thread), entry)


def test_mcp_through_call_mcp_tool_is_named_and_can_be_allowed_for_the_conversation(world):
    thread = world.start("lazymcp google docs_create")
    wait(lambda: world.slack.buttons("perm_conversation"))
    assert "MCP google/docs_create" in world.slack.text() and '"title": "t"' in world.slack.text()
    assert "google-acp" not in world.slack.text()
    world.click("perm_conversation")
    world.finished(thread)
    assert world.store.has_grant(world.store.get("C1", thread), "mcp(google/docs_create)")


def test_call_mcp_tool_with_an_unreadable_target_is_allowed_once_only(world):
    thread = world.start("lazymcp goo(gle docs_create")
    wait(lambda: world.slack.buttons("perm_once"))
    assert world.slack.buttons("perm_conversation") is None
    world.click("perm_once")
    world.finished(thread)


def test_an_mcp_tool_that_cannot_be_attributed_can_only_be_allowed_once(world):
    thread = world.start("mcp x")                                       # no server list to match against
    wait(lambda: world.slack.buttons("perm_once"))
    assert world.slack.buttons("perm_conversation") is None
    world.click("perm_once")
    world.finished(thread)


def test_a_denial_ends_the_turn_and_says_so_and_is_asked_about_once_more(world):
    thread = world.start("ask rm x")
    world.click("perm_deny")
    world.finished(thread)
    assert world.answers() == ["deny"] and "ここで止まりました" in world.slack.posts[-1]["text"]
    assert "失敗しました" not in world.slack.text()
    world.message("ask rm x", thread=thread)
    wait(lambda: "以前あなたが拒否した" in world.slack.text())
    world.click("perm_deny", n=1)
    world.finished(thread)
    world.message("ask rm x", thread=thread)
    world.finished(thread)
    assert world.answers() == ["deny", "deny", "deny"] and "自動で拒否" in world.slack.text()


def test_buttons_carry_ids_only_however_long_the_command_is(world):
    thread = world.start("ask echo " + "x" * 5000)
    _, button = wait(lambda: world.slack.buttons("perm_once"))
    assert len(button["value"]) < 200
    world.click("perm_deny")
    world.finished(thread)


def test_what_is_to_be_approved_is_shown_as_it_is(world):
    thread = world.start("ask echo <http://a|b> && x")
    post, _ = wait(lambda: world.slack.buttons("perm_once"))
    assert "&lt;http://a|b&gt; &amp;&amp; x" in post["text"]
    world.click("perm_deny")
    world.finished(thread)


def test_a_question_that_cannot_be_posted_with_buttons_is_refused(world, monkeypatch):
    post = world.slack.chat_postMessage

    def no_blocks(**kw):
        if kw.get("blocks"):
            raise RuntimeError("invalid_blocks")
        return post(**kw)
    monkeypatch.setattr(world.slack, "chat_postMessage", no_blocks)
    thread = world.start("ask ls")
    world.finished(thread)
    assert world.answers() == ["deny"] and "出せなかったため、拒否しました" in world.slack.text()


def test_a_button_of_a_finished_run_grants_nothing(world):
    thread = world.start("ask ls")
    world.click("perm_once")
    world.finished(thread)
    world.click("perm_conversation")
    assert "期限切れ" in world.slack.updates[-1]["text"]
    assert not world.store.has_grant(world.store.get("C1", thread), "command(ls)")


# --- while a run is going ------------------------------------------------------------------

def test_text_is_posted_before_the_turn_ends_and_a_follow_up_joins_the_conversation(world):
    thread = world.start("background")
    wait(lambda: "開始した" in world.slack.text())
    assert world.bridge.runs.active("C1", thread)
    world.message("状況は？", thread=thread)
    world.finished(thread)
    assert "追加を受けた: 状況は？" in world.slack.text() and "裏の処理も完了" in world.slack.text()
    assert len([c for c in world.calls() if "argv" in c]) == 2          # the same process took it


def test_a_message_during_a_question_is_held_until_it_is_answered(world):
    thread = world.start("ask ls")
    wait(lambda: world.slack.buttons("perm_once"))
    world.message("text あとの指示", thread=thread)
    wait(lambda: "許可の回答を待っています" in world.slack.text())
    assert len(world.received("session/prompt")) == 1
    world.click("perm_once")
    world.finished(thread)
    assert "あとの指示" in world.slack.posts[-1]["text"]


def test_long_runs_are_announced_and_the_stop_button_cancels(world, monkeypatch):
    monkeypatch.setattr(bridge, "RUNNING_NOTICE_SEC", 0.3)
    thread = world.start("slow")
    wait(lambda: "まだ実行中" in world.slack.text())
    world.click("run_stop")
    world.finished(thread)
    assert world.received("session/cancel") and "停止しました" in world.slack.everything()
    assert "強制終了" not in world.slack.text()
    notice, _ = world.slack.buttons("run_stop")             # the notice itself became "stopped"
    assert "停止を指示しました" not in world.slack.text() and "停止しました" not in world.slack.text()
    assert [u["text"] for u in world.slack.updates if u["ts"] == notice["ts"]][-1].startswith(":octagonal_sign: 停止しました（")
    assert "この実行は終わりました" not in world.slack.everything()


def test_stop_cancels_a_waiting_question(world):
    thread = world.start("ask ls")
    world.click("run_stop")
    world.finished(thread)
    assert world.answers() == ["cancelled"] and "停止しました" in world.slack.everything()


def test_an_agent_that_ignores_cancel_is_killed(world, monkeypatch):
    monkeypatch.setattr(bridge, "RUNNING_NOTICE_SEC", 0.2)
    thread = world.start("stuck")
    world.click("run_stop")
    world.finished(thread)
    assert "強制終了" in world.slack.text()


def press_stop(world, thread):
    world.run(thread).stop()


def test_a_question_takes_over_the_notices_stop_button_and_restarts_its_clock(world, monkeypatch):
    monkeypatch.setattr(bridge, "RUNNING_NOTICE_SEC", 1.0)
    thread = world.start("later")
    notice, _ = wait(lambda: world.slack.buttons("run_stop"))
    world.message("終わった？", thread=thread)
    wait(lambda: world.slack.buttons("perm_once"))
    retired = wait(lambda: [u for u in world.slack.updates if u["ts"] == notice["ts"]])
    assert retired[-1]["blocks"] == []
    time.sleep(1.5)                                     # the notice's time passes while waiting
    count = world.slack.text().count("まだ実行中")
    clicked = time.monotonic()
    world.click("perm_once")
    wait(lambda: world.slack.text().count("まだ実行中") > count)
    assert time.monotonic() - clicked >= 0.9


def test_what_the_stop_cut_off_is_not_a_failure_and_the_stop_post_is_rewritten(world):
    thread = world.start("running")
    wait(lambda: world.received("session/prompt"))
    press_stop(world, thread)
    world.finished(thread)
    assert "失敗しました" not in world.slack.text() and "停止しました" not in world.slack.text()
    asked = [p for p in world.slack.posts if "停止を指示しました" in p["text"]]
    assert [u["text"] for u in world.slack.updates if u["ts"] == asked[0]["ts"]] == [":octagonal_sign: 停止しました（0 分）。"]


def test_an_earlier_failure_is_still_listed_and_stopped_follows_it(world):
    thread = world.start("failing")
    wait(lambda: world.received("session/prompt"))
    time.sleep(0.2)
    press_stop(world, thread)
    world.finished(thread)
    texts = [p["text"] for p in world.slack.posts]
    assert "early" in texts[-2] and "long" not in texts[-2] and "停止しました" in texts[-1]
    assert world.slack.text().count("失敗しました") == 1


def test_stopped_is_posted_when_the_stop_post_cannot_be_rewritten(world, monkeypatch):
    def broken(**kw):
        raise RuntimeError("cant_update_message")
    monkeypatch.setattr(world.slack, "chat_update", broken)
    thread = world.start("running")
    wait(lambda: world.received("session/prompt"))
    press_stop(world, thread)
    world.finished(thread)
    assert "停止しました" in world.slack.posts[-1]["text"]


# --- what ends a run -----------------------------------------------------------------------

@pytest.mark.parametrize("prompt,expected", [("crash", "agy invocation failed"), ("quota", "利用枠"),
                                             ("silent", "(empty response)")])
def test_endings_are_reported(world, prompt, expected):
    thread = world.start(prompt)
    world.finished(thread)
    assert expected in world.slack.posts[-1]["text"]
    assert world.store.active_runs() == []


def test_a_deny_rule_failure_is_listed(world):
    world.finished(world.start("fail rm -rf /"))
    assert "拒否ルール" in world.slack.text() and "rm -rf /" in world.slack.text()
    assert "circumvent" not in world.slack.text()


def test_a_read_of_a_file_that_is_not_there_is_not_reported(world):
    world.finished(world.start("peek"))
    said = world.slack.text()
    assert "AGENTS.md" not in said and "secret" in said and "permission denied" in said


def test_credential_values_never_reach_slack(world):
    cfg = bridge.CONFIG_PATH.parent
    cred_profiles.write_profile(cred_profiles.profile_path("op", str(cfg)),
                                {"OP_SERVICE_ACCOUNT_TOKEN": "tok_ABCdef123456"})
    world.finished(world.start("text the token is tok_ABCdef123456"))
    assert "tok_ABCdef123456" not in world.slack.text() and "the token is ***" in world.slack.text()


def test_a_sandbox_that_cannot_be_built_starts_nothing(world, monkeypatch):
    import sandbox

    def fail(*a):
        raise sandbox.SandboxError("bwrap を起動できません: boom")
    monkeypatch.setattr(bridge, "_sandboxed", fail)
    world.finished(world.start("hi"))
    assert bridge.SANDBOX_FAILED_PREFIX in world.slack.text() and not world.calls()


def test_both_modes_and_the_creating_turn_are_sandboxed_with_the_channel_settings(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, sandbox={"ro": ["/x"]})
    seen = []
    monkeypatch.setattr(bridge, "_sandboxed", lambda cmd, root, cfg: (seen.append((cmd[1], cfg)), cmd)[1])
    world.finished(world.start("hi"))
    assert seen == [("-p", {"ro": ["/x"]}), ("acp", {"ro": ["/x"]})]


def test_a_notice_followed_by_other_posts_keeps_its_text_when_stopped(world, monkeypatch):
    monkeypatch.setattr(bridge, "RUNNING_NOTICE_SEC", 0.3)
    thread = world.start("slow")
    notice, _ = wait(lambda: world.slack.buttons("run_stop"))
    monkeypatch.setattr(bridge, "RUNNING_NOTICE_SEC", 600)
    run = world.run(thread)
    run.next_notice = time.monotonic() + 600
    time.sleep(0.1)
    run.posted_since_notice = True                      # something came after the notice
    press_stop(world, thread)
    world.finished(thread)
    after = [u for u in world.slack.updates if u["ts"] == notice["ts"]][-1]
    assert "まだ実行中" in after["text"] and after["blocks"] == []
    asked = [p for p in world.slack.posts if "停止を指示しました" in p["text"]][0]
    assert [u["text"] for u in world.slack.updates if u["ts"] == asked["ts"]][-1].startswith(":octagonal_sign: 停止しました（")
    assert "この実行は終わりました" not in world.slack.everything()


# --- after a restart -----------------------------------------------------------------------

def cut_off(world, monkeypatch, prompt="steps", until="実行中"):
    """A run the bridge stops under."""
    thread = world.start(prompt)
    wait(lambda: until in world.slack.text() or world.slack.buttons("perm_once"))
    run = world.run(thread)
    monkeypatch.setattr(bridge, "SHUTTING_DOWN", threading.Event())
    bridge.SHUTTING_DOWN.set()
    run.session.kill()
    run.done.wait(10)
    monkeypatch.setattr(bridge, "SHUTTING_DOWN", threading.Event())
    world.before = len(world.slack.posts)
    return thread


def after_restart(world):
    return [p["text"] for p in world.slack.posts[world.before:]]


def test_a_run_cut_off_by_a_restart_is_announced_once_in_plain_words(world, monkeypatch, caplog):
    thread = cut_off(world, monkeypatch)
    assert after_restart(world) == []                    # nothing is said while stopping
    caplog.set_level("INFO")
    world.bridge.report_interrupted_runs()
    world.bridge.report_interrupted_runs()
    (notice,) = after_restart(world)
    assert "途中で止まりました" in notice and "step-" not in notice        # no commands for the reader
    assert world.slack.posts[-1]["thread_ts"] == thread
    assert all(x in caplog.text for x in ("✅ `step-a`", "⚠️ `step-x` (終了コード 3)", "❌ `step-b`", "⏳ `step-c`"))


def test_the_record_tells_an_operation_waiting_for_permission_apart(world, monkeypatch):
    cut_off(world, monkeypatch, "ask rm x")
    world.bridge.report_interrupted_runs()
    assert world.store.interruptions()[0]["ops"] == [("rm x", "waiting")]


def test_the_check_posts_only_the_report_in_one_piece(world, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_CHECK", "text 確認します。\n⏳ 集計の途中で止まっていました。\n\n"
                                         "- ✅ そこまでの処理は、すべて問題ありません。\n以上です。")
    cut_off(world, monkeypatch)
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    notice, report, question = after_restart(world)
    assert report == "⏳ 集計の途中で止まっていました。\n✅ そこまでの処理は、すべて問題ありません。"
    assert "確認できません" not in question and "どうしますか" in question


def test_the_check_runs_read_only_without_mcp_and_asks_even_in_relaxed(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, permission_mode="relaxed")
    (world.root / ".agents" / "mcp_config.json").write_text('{"mcpServers": {"google": {"command": "g"}}}')
    cut_off(world, monkeypatch)
    seen = []
    monkeypatch.setattr(bridge, "_sandboxed",
                        lambda cmd, root, cfg, read_only=False: (seen.append((cmd[1:], read_only)), cmd)[1])
    start = len(world.received())
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    sent = {m["method"]: m["params"] for m in world.received()[start:] if "method" in m}
    assert seen == [(["acp"], True)]
    assert sent["session/load"]["mcpServers"] == [] and sent["session/set_mode"]["modeId"] == "default"
    assert "step-c" in sent["session/prompt"]["prompt"][0]["text"]
    assert "確認できません" not in after_restart(world)[-1] and world.slack.buttons("resume_rerun")


def test_the_check_refuses_what_was_never_allowed(world, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_CHECK", "ask cat out")
    cut_off(world, monkeypatch)
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    said = after_restart(world)
    assert world.answers()[-1] == "deny" and world.slack.buttons("perm_once") is None
    assert len(said) == 2 and "確認できませんでした" in said[1]            # neither the command nor the preface
    assert "cat out" not in "".join(said) and "ログを見ます" not in "".join(said)


def test_a_report_written_before_the_refusal_is_still_shown(world, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_CHECK", "ask cat out")
    monkeypatch.setenv("FAKE_AGY_CHECK_SAYS", "⏳ 取り込みの途中で止まっていました。")
    cut_off(world, monkeypatch)
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    _, report, question = after_restart(world)
    assert "取り込み" in report and "確認できませんでした" in question


def test_the_check_may_use_what_the_conversation_allows(world, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_CHECK", "ask cat out")
    thread = cut_off(world, monkeypatch)
    world.store.add_grant(world.store.get("C1", thread), "command(cat out)")
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    assert world.answers()[-1] == "allow" and "確認できません" not in after_restart(world)[-1]


def test_buttons_are_offered_even_when_the_check_fails(world, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_CHECK", "quota")
    cut_off(world, monkeypatch)
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    said = after_restart(world)
    assert len(said) == 2 and "利用上限のため確認できませんでした（約1時間2分後に回復）" in said[1]
    assert "quota" not in "".join(said) and world.slack.buttons("resume_end")


def test_a_check_cut_off_by_a_restart_is_not_repeated(world, monkeypatch):
    cut_off(world, monkeypatch)
    world.bridge.report_interrupted_runs()
    (record,) = world.store.interruptions()
    world.store.advance_interruption(record["token"], "listed", "checking")
    calls = len(world.calls())
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    world.bridge.follow_up_interruptions()
    assert len(world.calls()) == calls and "確認できませんでした" in after_restart(world)[-1]
    assert len(after_restart(world)) == 2


@pytest.mark.parametrize("button,prompts", [("resume_rerun", 1), ("resume_end", 0)])
def test_a_resume_button_works_once_and_only_for_the_owner(world, monkeypatch, button, prompts):
    thread = cut_off(world, monkeypatch)
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    sent = len(world.received("session/prompt"))
    world.click(button, user=OTHER)
    time.sleep(0.2)
    assert len(world.received("session/prompt")) == sent
    world.click(button)
    world.click("resume_rerun")                          # a second press of either
    world.finished(thread)
    new = world.received("session/prompt")[sent:]
    assert len(new) == prompts and "期限切れ" in world.slack.updates[-1]["text"] + world.slack.everything()
    if prompts:
        assert "やり直してください" in new[0]["params"]["prompt"][0]["text"]
        assert "step-c" in new[0]["params"]["prompt"][0]["text"]


@pytest.mark.parametrize("when", ["before the check", "after the buttons"])
def test_a_reply_takes_over(world, monkeypatch, when):
    thread = cut_off(world, monkeypatch)
    world.bridge.report_interrupted_runs()
    if when == "after the buttons":
        world.bridge.follow_up_interruptions()
    world.message("text 自分で指示する", thread=thread)
    world.finished(thread)
    sent = len(world.received("session/prompt"))
    world.bridge.follow_up_interruptions()
    assert len(world.received("session/prompt")) == sent and world.store.interruptions() == []
    if when == "after the buttons":
        assert any("ボタンは無効" in u["text"] for u in world.slack.updates)
        world.click("resume_rerun")
        time.sleep(0.2)
        assert len(world.received("session/prompt")) == sent
    else:
        assert world.slack.buttons("resume_rerun") is None


def until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def offered(world, monkeypatch, *cut):
    thread = cut_off(world, monkeypatch, *cut)
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    return thread


def labels(world):
    blocks = [p["blocks"] for p in world.slack.posts if p.get("blocks") and
              any(b.get("block_id", "").startswith("resume_") for b in p["blocks"])][-1]
    return [e["text"]["text"] for e in blocks[-1]["elements"]]


def test_an_investigation_asks_even_in_relaxed_and_is_followed_by_two_buttons(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, permission_mode="relaxed")
    offered(world, monkeypatch)
    assert labels(world) == ["続きをやる", "やめる", "調査する"]
    seen = []
    monkeypatch.setattr(bridge, "_sandboxed",
                        lambda cmd, root, cfg, read_only=False: (seen.append((cmd[1:], read_only)), cmd)[1])
    start = len(world.received())
    world.click("resume_investigate")
    until(lambda: labels(world) == ["続きをやる", "やめる"])
    sent = {m["method"]: m["params"] for m in world.received()[start:] if "method" in m}
    assert seen == [(["acp"], False)] and sent["session/set_mode"]["modeId"] == "default"
    assert "step-c" in sent["session/prompt"]["prompt"][0]["text"] and "調べた" in world.slack.everything()
    world.click("resume_end")
    assert world.store.interruptions() == []


def test_an_investigation_that_did_not_get_through_can_be_asked_for_again(world, monkeypatch):
    offered(world, monkeypatch)
    monkeypatch.setenv("FAKE_AGY_INVESTIGATE", "quota")
    before = len(world.slack.posts)
    world.click("resume_investigate")
    until(lambda: world.store.interruptions()[0]["state"] == "offered" and len(world.slack.posts) >= before + 2)
    until(lambda: world.store.interruptions()[0]["message_ts"])
    assert labels(world) == ["続きをやる", "やめる", "調査する"]


def test_a_tool_that_fails_during_an_investigation_does_not_break_it(world, monkeypatch, caplog):
    offered(world, monkeypatch)
    monkeypatch.setenv("FAKE_AGY_INVESTIGATE", "fail step-z")
    with caplog.at_level("INFO"):
        world.click("resume_investigate")
        until(lambda: labels(world) == ["続きをやる", "やめる"])
    assert "failed during an investigation" in caplog.text and "失敗した" in world.slack.everything()


def test_a_reply_during_an_investigation_waits_and_takes_over(world, monkeypatch):
    thread = offered(world, monkeypatch)
    monkeypatch.setenv("FAKE_AGY_INVESTIGATE", "ask cat out")
    world.click("resume_investigate")
    until(lambda: world.slack.buttons("perm_once"))
    buttons = len([p for p in world.slack.posts if "どうしますか" in p["text"]])
    world.message("text 自分で指示する", thread=thread)
    assert any("調査が終わってから" in p["text"] for p in world.slack.posts)
    world.click("perm_once")
    world.finished(thread)
    until(lambda: "自分で指示する" in world.received("session/prompt")[-1]["params"]["prompt"][0]["text"])
    time.sleep(0.2)
    assert world.store.interruptions() == []
    assert len([p for p in world.slack.posts if "どうしますか" in p["text"]]) == buttons


def test_an_investigation_cut_off_by_a_restart_only_brings_the_buttons_back(world, monkeypatch):
    offered(world, monkeypatch)
    (record,) = world.store.interruptions()
    world.store.start_investigation(record["token"], "C1")
    calls = len(world.calls())
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    assert len(world.calls()) == calls and "調査が途中で止まりました" in world.slack.posts[-1]["text"]
    assert world.store.interruptions()[0]["ops"] == record["ops"]


def _forward_event(**extra):
    att = {"is_share": True, "is_msg_unfurl": True, "author_name": "Taro", "from_url": "https://x.slack.com/archives/C1/p1",
           "text": "仕様はこちら\n2行目", "message_blocks": [{}],
           "files": [{"name": "spec.pdf", "url_private": "https://files.slack.com/spec.pdf"}], **extra}
    return {"text": "読んで", "attachments": [{"title": "a link", "text": "unfurl body"}, att]}


def test_a_forwarded_message_brings_its_files_and_quoted_text(world, monkeypatch, caplog):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "x")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(b"pdf"))
    note, notice = bridge._save_slack_attachments(_forward_event(), "p1", "2.0")
    assert notice is None
    assert "転送された添付" in note and "inbox/2.0/spec.pdf" in note
    assert (world.root / "inbox/2.0/spec.pdf").read_bytes() == b"pdf"
    assert "> 仕様はこちら\n> 2行目" in note and "Taro" in note and "https://x.slack.com/archives/C1/p1" in note
    assert "unfurl body" not in note
    with caplog.at_level("INFO"):
        bridge._log_event_shape({**_forward_event(), "files": []})
    assert "attachments=2" in caplog.text and "message_blocks" in caplog.text and "仕様はこちら" not in caplog.text


def test_a_plain_link_unfurl_is_ignored_and_a_broken_forward_is_reported():
    assert bridge._save_slack_attachments({"attachments": [{"title": "t", "text": "x"}]}, "p1", "3.0") == (None, None)
    note, notice = bridge._save_slack_attachments({"attachments": ["odd", {"is_share": True, "text": "t", "files": "x"}]},
                                                  "p1", "3.0")
    assert "転送されたメッセージ" in note and "読み取れませんでした" in notice
    assert bridge._save_slack_attachments({"attachments": "odd"}, "p1", "3.0")[1]


def test_the_first_mention_under_a_bot_post_brings_that_post_and_its_files(world, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "x")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(b"png"))
    world.slack.parents["50.0"] = {
        "ts": "50.0", "subtype": "bot_message", "username": "batch", "text": "夜間バッチ",
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "取込エラー 3件"}}],
        "attachments": [{"title": "詳細", "fields": [{"title": "行", "value": "12"}]}],
        "files": [{"name": "image.png", "url_private": "https://files.slack.com/a.png"},
                  {"name": "image.png", "url_private": "https://files.slack.com/b.png"}]}
    world.message("これは読まなくていい", thread="50.0")    # a reply alone still starts nothing
    assert world.slack.fetched == [] and not world.slack.posts

    world.message(f"<@{SELF}> 調査して", thread="50.0")
    world.finished("50.0")
    (sent,) = world.received("session/prompt")
    prompt = json.dumps(sent["params"], ensure_ascii=False)
    for expected in ("調査して", "batch", "> 夜間バッチ", "> 取込エラー 3件", "> 詳細", "> 行: 12",
                     "inbox/50.0/image.png", "inbox/50.0/2_image.png"):
        assert expected in prompt
    assert (world.root / "inbox/50.0/2_image.png").exists()

    world.message("続き", thread="50.0")    # an activated thread: the post is not handed over again
    world.finished("50.0")
    assert world.slack.fetched == ["50.0"]
    assert "取込エラー" not in json.dumps(world.received("session/prompt")[-1]["params"], ensure_ascii=False)


def test_the_thread_is_told_when_its_first_message_cannot_be_read(world):
    world.message(f"<@{SELF}> 調査して", thread="60.0")
    world.finished("60.0")
    assert "元のメッセージを取得できなかった" in world.slack.text()
    assert len(world.received("session/prompt")) == 1


def test_a_persons_message_is_quoted_once_and_link_previews_are_left_out():
    files, quote = bridge._parent_message({
        "user": "U1", "text": "見て https://example.com",
        "blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
            {"type": "text", "text": "見て "}, {"type": "link", "url": "https://example.com"}]}]}],
        "attachments": [{"original_url": "https://example.com", "text": "preview body"}]})
    assert files == [] and quote.count("見て") == 1 and "<@U1>" in quote and "preview body" not in quote
    assert bridge._parent_message({"text": ""}) == ([], None)


def test_attachments_as_received_and_agent_files_are_not_sent_back(world, monkeypatch):
    class Response(io.BytesIO):
        pass

    monkeypatch.setenv("SLACK_BOT_TOKEN", "x")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", lambda req, timeout: Response(b"received"))
    note, _ = bridge._save_slack_attachments(
        {"files": [{"name": "in.txt", "url_private": "https://files.slack.com/in.txt"}]}, "p1", "1.0",
        lambda digest: world.store.add_received("p1", digest))
    assert "inbox/1.0/in.txt" in note
    root = world.root
    files = {"copy.txt": "received", "edited.txt": "received and changed", "AGENTS.md": "a", "sub/GEMINI.md": "g",
             ".agents/rules/r.md": "r", "summary.txt": "s"}
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)
    (root / "alias.md").symlink_to(root / "AGENTS.md")

    def found(*names):
        text = " ".join(f"[x](file://{root}/{n})" for n in names)
        return [p.name for p in bridge._extract_uploadable_files(
            text, "p1", "c", lambda digest: world.store.was_received("p1", digest))]

    assert found("inbox/1.0/in.txt", "copy.txt", "AGENTS.md", "sub/GEMINI.md", ".agents/rules/r.md") == []
    assert found("alias.md", "edited.txt", "summary.txt") == ["edited.txt", "summary.txt"]
    (root / "inbox/1.0/in.txt").write_text("fixed in place")
    assert found("inbox/1.0/in.txt") == ["in.txt"]


# --- files linked in a reply ---------------------------------------------------------------

def _uploaded(world):
    return sorted(u["filename"] for u in world.slack.uploads)


def _offer_elements(world):
    return [e for p in world.slack.posts if p["text"] == bridge.OFFER_TEXT for e in p["blocks"][-1]["elements"]]


def _press(world, element, user=OWNER, value=None):
    action = {"action_id": element["action_id"]}
    if element["type"] == "static_select":
        action["selected_option"] = {"value": value}
    else:
        action["value"] = element["value"]
    assert bridge.FILE_ACTIONS.match(element["action_id"])
    offer = [p for p in world.slack.posts if p["text"] == bridge.OFFER_TEXT][-1]
    world.bridge.handle_file({"channel": {"id": "C1"}, "user": {"id": user},
                              "message": {"ts": offer["ts"], "text": offer["text"], "blocks": offer["blocks"]},
                              "actions": [action]})


def test_only_what_the_run_made_or_changed_is_attached_by_itself(world):
    (world.root / "old.md").write_text("old")
    (world.root / "edited.md").write_text("before")
    thread = world.start("make new.md,edited.md old.md,new.md,edited.md")
    world.finished(thread)
    assert _uploaded(world) == ["edited.md", "new.md"]
    (button,) = _offer_elements(world)
    assert button["text"]["text"] == "old.md を添付"
    _press(world, button, user=OTHER)
    assert len(world.slack.uploads) == 2
    _press(world, button)
    sent = world.slack.uploads[-1]
    assert sent["filename"] == "old.md" and sent["file"] == b"old" and sent["thread_ts"] == thread
    assert "initial_comment" not in sent
    assert "添付しました" in world.slack.posts[-1]["text"]
    assert world.slack.updates[-1]["blocks"][-1]["type"] != "actions"      # the only button is gone
    _press(world, button)                                                   # a file is attached once
    assert len(world.slack.uploads) == 3


def test_a_file_changed_after_the_offer_is_attached_as_it_is_now(world):
    (world.root / "old.md").write_text("old")
    thread = world.start("make new.md old.md,new.md")
    world.finished(thread)
    (button,) = _offer_elements(world)
    (world.root / "old.md").write_text("newer")
    _press(world, button)
    assert world.slack.uploads[-1]["file"] == b"newer" and "変わって" in world.slack.uploads[-1]["initial_comment"]


def test_a_file_replaced_after_the_offer_is_not_attached(world):
    (world.root / "old.md").write_text("old")
    (world.root / "other.md").write_text("other")
    thread = world.start("make new.md old.md,new.md")
    world.finished(thread)
    (button,) = _offer_elements(world)
    count = len(world.slack.uploads)
    (world.root / "old.md").unlink()
    (world.root / "old.md").symlink_to(world.root / "other.md")        # something else under the name
    _press(world, button)
    assert len(world.slack.uploads) == count and "添付できません" in world.slack.posts[-1]["text"]


def test_many_files_are_offered_as_a_menu_and_a_copy_is_new(world):
    names = [f"f{i}.md" for i in range(4)]
    for name in names:
        (world.root / name).write_text(name)
    thread = world.start(f"make copy.md {','.join(names)}")
    world.finished(thread)
    assert world.slack.uploads == []
    (menu,) = _offer_elements(world)
    assert [o["text"]["text"] for o in menu["options"]] == names
    _press(world, menu, value=menu["options"][2]["value"])
    assert _uploaded(world) == ["f2.md"]
    left = world.slack.updates[-1]["blocks"][-1]["elements"][0]["options"]       # the menu stays, without it
    assert [o["text"]["text"] for o in left] == ["f0.md", "f1.md", "f3.md"]
    _press(world, menu, value=menu["options"][2]["value"])                      # again: nothing
    assert _uploaded(world) == ["f2.md"]
    snapshot = file_snapshot.Snapshot([world.root], bridge.UPLOADABLE_EXTS, bridge.UPLOAD_MAX_BYTES)
    (world.root / "renamed.md").write_text("f1.md")
    (world.root / "fresh.md").write_text("fresh")
    (world.root / "node_modules").mkdir()
    (world.root / "node_modules" / "x.md").write_text("not looked at")
    changed = lambda n: snapshot.changed((world.root / n).resolve())
    assert [changed(n) for n in ("renamed.md", "fresh.md", "node_modules/x.md", "f0.md")] == [True, True, False, False]


# --- stopped before anything was done ------------------------------------------------------

def test_a_run_stopped_before_anything_was_done_keeps_its_request(world, monkeypatch):
    thread = cut_off(world, monkeypatch, "background 集計して", until="開始した")
    calls = len(world.calls())
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    (notice,) = after_restart(world)
    assert "作業を始める前に止まりました" in notice and len(world.calls()) == calls       # no check
    assert labels(world) == ["続きをやる", "やめる"]
    sent = len(world.received("session/prompt"))
    kept = []
    begin = world.store.begin_run
    monkeypatch.setattr(world.store, "begin_run",
                        lambda channel, ts, requests=(): (kept.extend(requests), begin(channel, ts, requests))[1])
    world.click("resume_rerun")
    wait(lambda: len(world.received("session/prompt")) > sent)
    prompt = world.received("session/prompt")[-1]["params"]["prompt"][0]["text"]
    assert "background 集計して" in prompt and "始める前に止まりました" in prompt
    world.finished(thread)
    assert kept == ["background 集計して"]         # cut off again, the request itself is asked once more


def test_a_reply_in_a_thread_that_never_got_a_conversation_carries_the_request(world):
    world.store.begin_run("C1", "50.0")
    world.store.add_request("C1", "50.0", "月次の集計をして")
    world.bridge.report_interrupted_runs()
    assert "作業を始める前に止まりました" in world.slack.posts[-1]["text"]
    world.message("text お願い", thread="50.0")                          # no mention
    world.finished("50.0")
    prompt = world.received("session/prompt")[-1]["params"]["prompt"][0]["text"]
    assert "月次の集計をして" in prompt and "text お願い" in prompt and world.store.interruptions() == []


def test_the_request_goes_along_with_recorded_operations(world, monkeypatch):
    offered(world, monkeypatch)
    sent = len(world.received("session/prompt"))
    world.click("resume_rerun")
    wait(lambda: len(world.received("session/prompt")) > sent)
    prompt = world.received("session/prompt")[-1]["params"]["prompt"][0]["text"]
    assert "もとの依頼:\nsteps" in prompt and "step-c" in prompt


def test_a_state_file_of_an_earlier_version_gains_the_requests(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE interruptions (token TEXT PRIMARY KEY, channel_id TEXT NOT NULL, thread_ts TEXT "
                   "NOT NULL, ops TEXT NOT NULL, state TEXT NOT NULL, message_ts TEXT, UNIQUE (channel_id, thread_ts))")
        db.execute("INSERT INTO interruptions VALUES ('t', 'C1', '1.0', '[]', 'offered', NULL)")
    store = bridge.ThreadStore(path)
    assert store.interruptions()[0]["requests"] == [] and not store.unstarted("C1", "1.0")


def test_no_restart_notice_into_a_channel_with_others(world):
    world.store.begin_run("C1", "1.0")
    world.slack.members["C1"].append(OTHER)
    world.bridge.report_interrupted_runs()
    world.bridge.follow_up_interruptions()
    assert world.slack.posts == [] and world.store.interruptions() == []


# --- who the bridge reacts to --------------------------------------------------------------

def _nothing_happened(world):
    time.sleep(0.2)
    assert world.slack.posts == [] and world.slack.updates == [] and world.calls() == []


def test_only_the_owner_is_obeyed(world):
    world.message(f"<@{SELF}> hi", user=OTHER)
    world.message(f"<@{SELF}> hi", user=BOT)             # allowed to be there, not to instruct
    world.message(f"<@{SELF}>", user=OTHER)
    _nothing_happened(world)


@pytest.mark.parametrize("change", [
    lambda s: s.members["C1"].append(OTHER),
    lambda s: s.private.update(C1=False),
    lambda s: setattr(s, "broken", True),
    lambda s: s.members.update(C1=[SELF]),
])
def test_channels_that_are_not_the_owners_alone_are_ignored(world, change, caplog):
    change(world.slack)
    world.start("hi")
    _nothing_happened(world)
    assert "not reacting" in caplog.text


def test_listed_bots_may_be_there(world):
    world.slack.members["C1"].append(BOT)
    world.finished(world.start("hi"))
    assert "こんにちは" in world.slack.text()


def test_buttons_are_checked_every_time(world):
    thread = world.start("ask ls")
    wait(lambda: world.slack.buttons("perm_once"))
    world.click("perm_once", user=OTHER)
    world.click("run_stop", user=OTHER)
    world.slack.members["C1"].append(OTHER)
    world.click("perm_once")
    time.sleep(0.2)
    assert world.answers() == [] and world.slack.updates == [] and not world.received("session/cancel")
    world.slack.members["C1"].remove(OTHER)
    world.click("perm_once")
    world.finished(thread)
    assert world.answers() == ["allow"]


def test_unmentioned_messages_cost_no_membership_check(world, monkeypatch):
    monkeypatch.setattr(world.slack, "conversations_info", lambda **k: pytest.fail("checked"))
    world.message("just talking")
    _nothing_happened(world)


@pytest.mark.parametrize("cfg", [{"owner": ["U0A", "U0B"]}, {"owner": "someone"},
                                 {"owner": "U0OWNER", "allowed_bots": "U0BOT"},
                                 {"owner": "U0OWNER", "admin_channel": "C0001"}])
def test_without_a_valid_owner_the_bridge_does_not_start(tmp_path, monkeypatch, cfg):
    import yaml
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"channels": {"C0001": {"project": "p"}}, **cfg}))
    monkeypatch.setattr(bridge, "CONFIG_PATH", path)
    with pytest.raises(SystemExit):
        bridge.load_channel_map()


def test_without_an_owner_it_starts_with_no_channels_and_listens_to_nobody(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("channels: {}\n")
    monkeypatch.setattr(bridge, "CONFIG_PATH", path)
    assert bridge.load_channel_map() == {}
    world = World(tmp_path / "w", monkeypatch)
    world.bridge.owner = None
    world.message(f"<@{SELF}> hi")
    _nothing_happened(world)


def test_a_changed_config_is_taken_up_and_a_broken_one_ignored(world, tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("owner: U0OWNER\nchannels: {C1: {project: p1}}\n")
    monkeypatch.setattr(bridge, "CONFIG_PATH", path)
    world.bridge.watch_config(bridge.load_config())
    path.write_text("owner: U0OWNER\nadmin_channel: C0ADMIN\nchannels: {C2: {project: p2}}\n")
    world.bridge.reload_config()
    assert list(world.bridge.channel_map) == ["C2"] and world.bridge.admin_channel == "C0ADMIN"
    path.write_text("owner: [nonsense\n")
    world.bridge.reload_config()
    assert list(world.bridge.channel_map) == ["C2"] and world.bridge.owner == "U0OWNER"


# --- upgrading -----------------------------------------------------------------------------

def test_one_time_grants_left_in_project_files_are_removed_at_start(tmp_path):
    (tmp_path / "p.json").write_text(json.dumps(
        {"permissionGrants": {"permissionGrants": {"allow": ["command(keep)", "command(once)"]}}}))
    store = bridge.ThreadStore(tmp_path / "s.sqlite3")
    store.put("C1", "1.0", "c1", "p")
    store._write("INSERT INTO temp_grants (conversation_id, entry) VALUES ('c1', 'command(once)')")
    permissions = bridge.ProjectPermissionsFile(tmp_path)
    bridge.release_old_temp_grants(store, permissions)
    assert permissions.list_entries("p") == ["command(keep)"] and store.take_temp_grants() == []


def test_unclosed_fences_and_trailing_tables_wait():
    assert bridge._safe_split("a\n```\ncode") == ("a", "```\ncode")
    assert bridge._safe_split("a\n| x |\n| - |") == ("a", "| x |\n| - |")
    assert bridge._safe_split("a\n```\ncode\n```\nb") == ("a\n```\ncode\n```\nb", "")


def test_check_channels_reports_each_channel_without_posting(world):
    import check_channels
    world.slack.auth_test = lambda: {"user_id": SELF}
    lines = []
    cfg = {"channels": {"C1": {"project": "p"}}}
    assert not check_channels.check(world.slack, cfg, out=lines.append) and "owner" in lines[-1]
    assert check_channels.check(world.slack, cfg, OWNER, out=lines.append) and lines[-1].startswith("使える")
    world.slack.private["C1"] = False
    assert not check_channels.check(world.slack, cfg, OWNER, out=lines.append) and "非公開" in lines[-1]
    assert world.slack.posts == []


def test_beginning_a_run_keeps_its_requests_in_one_step(world):
    world.store.begin_run("C1", "51.0", ["月次の集計をして"])
    world.store.interrupt_active_runs()
    assert world.store.interruptions()[0]["requests"] == ["月次の集計をして"]


def test_one_project_in_two_channels_does_not_start(tmp_path, monkeypatch):
    import yaml
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"owner": "U0OWNER", "channels": {"C0001": {"project": "p"}, "C0002": {"project": "p"}}}))
    monkeypatch.setattr(bridge, "CONFIG_PATH", path)
    with pytest.raises(SystemExit, match="1 対 1"):
        bridge.load_channel_map()


def test_acp_name_of_a_server_is_hidden_from_people_and_kept_in_the_grant(world):
    thread = world.start("lazymcp google-sa-mcp-acp sheets_read")
    wait(lambda: world.slack.buttons("perm_conversation"))
    assert "MCP google-sa-mcp/sheets_read" in world.slack.text() and "-acp" not in world.slack.text()
    world.click("perm_conversation")
    world.finished(thread)
    assert world.store.has_grant(world.store.get("C1", thread), "mcp(google-sa-mcp-acp/sheets_read)")
