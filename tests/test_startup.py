import sys

import pytest

import bridge
from agents.agy.backend import _stdout_tail


def test_startup_fails_fast_with_a_clear_message_when_agy_is_not_runnable(monkeypatch):
    monkeypatch.setattr(bridge, "AGY_BIN", "definitely-not-a-real-agy-binary")
    with pytest.raises(SystemExit) as ei:
        bridge.check_agy_available()
    assert "AGY_BIN" in str(ei.value) and "absolute path" in str(ei.value)
    monkeypatch.setattr(bridge, "AGY_BIN", sys.executable)
    bridge.check_agy_available()  # an existing executable passes


def test_stdout_tail_empty_and_truncated():
    assert _stdout_tail("") == "(empty)"
    assert len(_stdout_tail("x" * 10000)) == 6000


_ERR = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 17h2m45s."


def test_quota_text_names_the_model_and_flags_a_repeated_error():
    bridge._LAST_QUOTA_ERROR.clear()
    first = bridge._agy_failure_text(_ERR, "gemini-3.8-flash-high", "c1")
    assert "gemini-3.8-flash-high" in first and "17h2m45s" in first and "前回と同じ" not in first
    assert "agy のデフォルト" in bridge._agy_failure_text(_ERR.replace("17h2m45s", "1h"), None, "c2")
    assert "前回と同じ" in bridge._agy_failure_text(_ERR, "gemini-3.8-flash-high", "c1")
    assert "前回と同じ" not in bridge._agy_failure_text(_ERR.replace("17h2m45s", "17h0m1s"), None, "c1")


def test_old_config_keys_do_not_break_loading(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("owner: U0OWNER\ntelemetry: {permission_stats: true}\npermission_throttle: {button_limit: 3}\n"
                   "channels:\n  C1:\n    project: p\n    watched_config_files: [a.md]\n    telemetry: {x: 1}\n")
    monkeypatch.setattr(bridge, "CONFIG_PATH", cfg)
    assert bridge.load_channel_map()["C1"]["project"] == "p"
