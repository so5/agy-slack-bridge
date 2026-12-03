"""Denied tool calls: buttons, the refusal memory, the button throttle, error results."""
import pytest

import bridge


class FakeClient:
    def __init__(self):
        self.posts = []

    def chat_postMessage(self, **kw):
        self.posts.append(kw["text"])

    def assistant_threads_setStatus(self, **kw):
        pass


class FakeStore:
    def __init__(self):
        self.temp, self.retries = [], []

    def put(self, *a): pass
    def put_retry(self, *a): self.retries.append(a)
    def clear_temp_grants(self, cid, pid): return []
    def add_temp_grant(self, cid, entry): self.temp.append((cid, entry))


class FakePermissions:
    def __init__(self):
        self.entries = []

    def add_entry(self, pid, entry):
        self.entries.append(entry)
        return True

    def list_entries(self, pid):
        return list(self.entries)

    def remove_entry(self, pid, entry):
        self.entries.remove(entry)


def _agy_result(errors, response="x"):
    return {"status": "SUCCESS", "conversation_id": "c1", "response": response, "_tool_errors": errors,
            "_tool_steps": 1, "num_turns": 2}


def _err(cmd):
    return {"tool_name": "run_command", "parameters": {"CommandLine": cmd}, "message": "user denied permission to run"}


@pytest.fixture(autouse=True)
def _clean_state():
    for d in (bridge._denial_log, bridge._USER_DENIED, bridge._REFUSAL_ASKED):
        d.clear()
    yield
    for d in (bridge._denial_log, bridge._USER_DENIED, bridge._REFUSAL_ASKED):
        d.clear()


def _drive(monkeypatch, result, **kw):
    monkeypatch.setattr(bridge, "_run_with_status", lambda *a, **k: result)
    client, store, perms = FakeClient(), FakeStore(), FakePermissions()
    bridge._run_and_reply(client, store, perms, "C1", "t1", "p", "c1", "依頼", {}, **kw)
    return client, store, perms


def test_a_denial_offers_a_button_and_grants_nothing_by_itself(monkeypatch):
    client, store, perms = _drive(monkeypatch, _agy_result([_err("python3 scratch/a.py")]))
    assert len(store.retries) == 1 and perms.entries == [] and store.temp == []
    assert "/agy-permissions" not in "\n".join(client.posts)


def test_buttons_stop_after_the_limit(monkeypatch):
    for i in range(bridge.DENIAL_BUTTON_LIMIT):
        assert len(_drive(monkeypatch, _agy_result([_err(f"ls {i}")]))[1].retries) == 1
    client, store, _ = _drive(monkeypatch, _agy_result([_err("ls x")]))
    assert store.retries == [] and any("一時停止" in p for p in client.posts)


def test_entry_the_person_refused_is_asked_about_once_then_refused_in_that_conversation(monkeypatch):
    entry = "command(ls)"
    bridge._remember_user_denial("c1", [entry])
    client, store, perms = _drive(monkeypatch, _agy_result([_err("ls")]))
    assert perms.entries == [] and len(store.retries) == 1
    assert any("以前あなたが拒否した操作ですが、許可しますか" in p for p in client.posts)
    client, store, perms = _drive(monkeypatch, _agy_result([_err("ls")]))
    assert perms.entries == [] and store.retries == []
    assert any("自動で拒否" in p for p in client.posts)


def test_refused_entry_button_is_only_allow_and_not_in_grant_all():
    blocks = bridge._build_reply_blocks("x", [_err("ls a"), _err("ls b")], "rid",
                                        refused_entries={"command(ls a)"})
    actions = [b for b in blocks if b["type"] == "actions"]
    assert len(actions) == 2
    texts = [[e["text"]["text"] for e in b["elements"]] for b in actions]
    assert texts[0] == ["やはり許可して再実行"] and "拒否" in texts[1]


def test_allowing_after_all_forgets_the_refusal():
    bridge._remember_user_denial("c1", ["command(x)", "command(y)"])
    bridge._REFUSAL_ASKED["c1"] = {"command(x)"}
    bridge._forget_user_denial("c1", ["command(x)"])
    assert bridge._USER_DENIED["c1"] == {"command(y)"} and bridge._REFUSAL_ASKED["c1"] == set()


def test_permission_throttle_is_configurable():
    try:
        bridge.apply_permission_throttle({"button_limit": 7, "window_seconds": 60, "auto_grant_limit": 2})
        assert (bridge.DENIAL_BUTTON_LIMIT, bridge.DENIAL_BUTTON_WINDOW_SEC) == (7, 60)
        bridge.apply_permission_throttle({"button_limit": 0, "window_seconds": "x", "bogus": 1})
        assert (bridge.DENIAL_BUTTON_LIMIT, bridge.DENIAL_BUTTON_WINDOW_SEC) == (3, 600)
    finally:
        bridge.apply_permission_throttle(None)


def test_old_config_keys_do_not_break_loading(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("telemetry: {permission_stats: true}\npermission_throttle: {auto_grant_limit: 3}\n"
                   "channels:\n  C1:\n    project: p\n    watched_config_files: [a.md]\n    telemetry: {x: 1}\n")
    monkeypatch.setattr(bridge, "CONFIG_PATH", cfg)
    assert bridge.load_channel_map()["C1"]["project"] == "p"


def test_error_result_with_a_denial_still_offers_the_button(monkeypatch):
    res = _agy_result([_err("git status")])
    res.update(status="ERROR", error="Individual quota reached. Resets in 1h2m.")
    client, store, _ = _drive(monkeypatch, res)
    text = "\n".join(client.posts)
    assert "利用枠" in text and "git status" in text and len(store.retries) == 1


def test_error_result_without_a_denial_just_reports_the_error(monkeypatch):
    res = _agy_result([])
    res.update(status="ERROR", error="Individual quota reached. Resets in 1h2m.")
    client, store, _ = _drive(monkeypatch, res)
    assert len(client.posts) == 1 and "利用枠" in client.posts[0] and store.retries == []


def test_credential_values_never_reach_slack(monkeypatch, tmp_path):
    import cred_profiles
    cfg = tmp_path / "cfgdir"
    monkeypatch.setattr(bridge, "CONFIG_PATH", cfg / "config.yaml")
    cred_profiles.write_profile(cred_profiles.profile_path("op", str(cfg)),
                                {"OP_SERVICE_ACCOUNT_TOKEN": "tok_ABCdef123456"})
    client, _, _ = _drive(monkeypatch, _agy_result([], response="the token is tok_ABCdef123456"))
    text = "\n".join(client.posts)
    assert "tok_ABCdef123456" not in text and "the token is ***" in text
