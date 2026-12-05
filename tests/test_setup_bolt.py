"""`/agy-setup` registered on a real slack_bolt App (nothing goes over the network): the handlers'
argument names and the shapes of the answers are what Bolt expects."""
import json
import time

from slack_bolt import App, BoltRequest
from slack_bolt.authorization import AuthorizeResult

import bridge
from test_setup_slack import ADMIN, OWNER, SELF, World


def dispatch(app, body):
    response = app.dispatch(BoltRequest(mode="socket_mode", body=body))
    assert response.status == 200, response.body
    return json.loads(response.body) if response.body else {}


def test_command_and_dialog_through_bolt(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, {"owner": OWNER, "admin_channel": ADMIN})
    app = App(authorize=lambda **kw: AuthorizeResult(enterprise_id=None, team_id="T1", bot_token="xoxb-x",
                                                      bot_user_id=SELF), request_verification_enabled=False)
    setup = bridge.register_setup(app, world.bridge)
    setup.client = world.slack
    assert dispatch(app, {"command": "/agy-setup", "text": "", "user_id": OWNER, "channel_id": ADMIN,
                          "team_id": "T1", "trigger_id": "t", "response_url": "https://example.invalid/r"}) == {}
    deadline = time.monotonic() + 5
    while not world.slack.views:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    view = {**world.slack.views[-1], "id": "V1",
            "state": {"values": {"op": {"v": {"type": "static_select", "selected_option": {"value": "status"}}}}}}
    answer = dispatch(app, {"type": "view_submission", "team": {"id": "T1"}, "user": {"id": OWNER}, "view": view})
    assert answer["response_action"] == "update" and answer["view"]["title"]["text"] == "状態"
