"""A stand-in for `agy` in the tests: the headless `-p` call and `agy acp`, shaped like the real
protocol (agy 1.5.23). What a prompt does is chosen by its first word. Every call and message is
appended to $FAKE_AGY_LOG as JSON lines."""
import json
import os
import sys
import uuid

LOG = os.environ["FAKE_AGY_LOG"]


def log(record):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False), flush=True)


def headless(argv):
    status = os.environ.get("FAKE_AGY_CREATE_STATUS", "SUCCESS")
    result = {"conversation_id": str(uuid.uuid4()), "status": status, "response": "OK"}
    if status != "SUCCESS":
        result["error"] = "Individual quota reached. Resets in 1h2m."
    print(json.dumps({"event": "result", "result": result}), flush=True)


class Session:
    def __init__(self):
        self.sid = None
        self.waiting = None       # ("permission", prompt id, tool call) / ("open", prompt id, kind)
        self.rpc = 0

    def update(self, **update):
        send({"method": "session/update", "params": {"sessionId": self.sid, "update": update}})

    def say(self, text):
        self.update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})

    def end(self, prompt_id, reason="end_turn"):
        send({"id": prompt_id, "result": {"stopReason": reason}})

    def ask(self, prompt_id, tool):
        self.rpc += 1
        self.update(sessionUpdate="tool_call", status="pending", **tool)
        self.waiting = ("permission", prompt_id, tool)
        send({"id": str(self.rpc), "method": "session/request_permission", "params": {
            "sessionId": self.sid, "toolCall": {"sessionUpdate": "tool_call", "status": "pending", **tool},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}})

    def prompt(self, prompt_id, text):
        word, _, rest = text.partition(" ")
        if self.waiting and self.waiting[0] == "permission":
            send({"id": prompt_id, "error": {"code": -32603, "message":
                  "Can't add this prompt: the running prompt is waiting for a permission or question answer"}})
            return
        if self.waiting:          # a follow-up supersedes the open turn, which carries on in this one
            _, earlier, kind = self.waiting
            self.end(earlier)
            if kind == "later":         # the follow-up leads to a question, and the turn goes on after it
                self.ask(prompt_id, {"toolCallId": "call_later", "name": "run_command", "kind": "execute",
                                     "title": "stay", "rawInput": {"CommandLine": "cat out"}})
                return
            self.say(f"追加を受けた: {text}")
            if kind == "background":
                self.say(" 裏の処理も完了")
                self.waiting = None
                self.end(prompt_id)
            else:
                self.waiting = ("open", prompt_id, kind)
            return
        if text.startswith("ブリッジの停止・再起動で、直前の実行が中断しました"):     # the bridge's own check
            word, _, rest = os.environ.get("FAKE_AGY_CHECK", "text 確認した").partition(" ")
            if word == "ask":
                self.say(os.environ.get("FAKE_AGY_CHECK_SAYS", "ログを見ます。"))
        if text.startswith("中断した作業を調査してください"):
            word, _, rest = os.environ.get("FAKE_AGY_INVESTIGATE", "text 調べた").partition(" ")
        call = {"toolCallId": f"call_{uuid.uuid4().hex[:8]}"}
        if word == "steps":         # done, exited non-zero (completed, as agy reports it), failed, still running
            for command, status, code in (("step-a", "completed", 0), ("step-x", "completed", 3),
                                          ("step-b", "failed", None), ("step-c", None, None)):
                op = {"toolCallId": command, "name": "run_command", "kind": "execute",
                      "rawInput": {"CommandLine": command}}
                self.update(sessionUpdate="tool_call", status="in_progress", **op)
                if status:
                    output = {} if code is None else {"rawOutput": {"output": "", "exit_code": code}}
                    self.update(sessionUpdate="tool_call_update", status=status, **op, **output)
            self.say("実行中")
            self.waiting = ("open", prompt_id, "slow")
        elif word == "ask":
            self.ask(prompt_id, {**call, "name": "run_command", "kind": "execute", "title": rest,
                                 "rawInput": {"CommandLine": rest, "toolSummary": "x"}})
        elif word == "lazymcp":     # agy 1.5.26: every MCP tool goes through call_mcp_tool
            server, tool = rest.split()
            args = {"Arguments": {"title": "t"}, "ServerName": server, "ToolName": tool}
            self.ask(prompt_id, {**call, "name": "call_mcp_tool", "kind": "execute", "title": f"MCP Tool {tool}",
                                 "args": args, "rawInput": args})
        elif word == "mcp":
            self.ask(prompt_id, {**call, "name": "mcp_google-acp_docs_create", "kind": "other", "title": "Run",
                                 "rawInput": {"title": rest}})
        elif word == "write":
            self.ask(prompt_id, {**call, "name": "write_file", "kind": "edit", "title": rest,
                                 "rawInput": {"Path": rest, "Content": "hello"}})
        elif word in ("running", "failing"):      # a command that is running when the stop arrives
            if word == "failing":
                self.update(sessionUpdate="tool_call_update", status="failed", name="run_command",
                            toolCallId="call_early", kind="execute", rawInput={"CommandLine": "early"},
                            rawOutput="exit status 1")
            self.waiting = ("open", prompt_id, "command")
        elif word in ("background", "slow", "stuck", "later"):
            if word == "background":
                self.say("開始した")
            self.waiting = ("open", prompt_id, word)
        elif word == "crash":
            self.say("途中まで")
            print("boom: agy broke", file=sys.stderr, flush=True)
            sys.exit(3)
        elif word == "quota":
            send({"id": prompt_id, "error": {"code": -32603, "message": "Individual quota reached. Resets in 1h2m."}})
        elif word == "fail":
            self.update(sessionUpdate="tool_call_update", status="failed", name="run_command", kind="execute",
                        rawInput={"CommandLine": rest}, rawOutput="permission check failed: blocked by deny rule\n"
                        "Do not attempt to circumvent", **call)
            self.say("失敗した")
            self.end(prompt_id)
        elif word == "peek":                      # looking for files that may not be there
            for i, (name, why) in enumerate((("AGENTS.md", "file does not exist"), ("secret", "permission denied"))):
                self.update(sessionUpdate="tool_call_update", status="failed", name="read_file", kind="read",
                            toolCallId=f"call_peek{i}", title=f"File {name}", rawInput={"Path": name}, rawOutput=why)
            self.say("読んだ")
            self.end(prompt_id)
        elif word == "make":                      # "make a,b c,d": writes a and b, then links c and d
            written, _, linked = rest.partition(" ")
            for name in filter(None, written.split(",")):
                with open(name, "w") as f:
                    f.write(f"made {name}")
            self.say(" ".join(f"[{n}](file://{os.path.abspath(n)})" for n in linked.split(",")))
            self.end(prompt_id)
        elif word == "text":
            self.say(rest)
            self.end(prompt_id)
        elif word == "silent":
            self.end(prompt_id)
        else:
            self.say("こん")
            self.say("にちは")
            self.end(prompt_id)

    def answer(self, outcome):
        _, prompt_id, tool = self.waiting
        self.waiting = None
        if outcome.get("outcome") == "cancelled":
            self.end(prompt_id, "cancelled")
        elif outcome["optionId"] == "allow":
            self.update(sessionUpdate="tool_call_update", status="completed", **tool)
            if tool.get("title") == "stay":
                self.waiting = ("open", prompt_id, "slow")
                return
            self.say("実行した")
            self.end(prompt_id)
        else:
            self.update(sessionUpdate="tool_call_update", status="failed", rawOutput="user denied permission", **tool)
            self.end(prompt_id)

    def handle(self, message):
        method, mid, params = message.get("method"), message.get("id"), message.get("params") or {}
        if method == "initialize":
            send({"id": mid, "result": {"protocolVersion": 1, "agentInfo": {"version": "fake"}}})
        elif method == "session/load":
            self.sid = params["sessionId"]
            if self.sid.startswith("0bad"):
                send({"id": mid, "error": {"code": -32602, "message": "no such session"}})
                return
            self.update(sessionUpdate="user_message_chunk", content={"type": "text", "text": "昔の質問"})
            self.say("昔の返事")
            send({"id": mid, "result": {"models": {"currentModelId": "m-one-high", "availableModels": [
                {"modelId": "m-one-high"}, {"modelId": "m-one-low"}, {"modelId": "m-two"}]}}})
        elif method in ("session/set_mode", "session/set_model"):
            send({"id": mid, "result": {}})
        elif method == "session/prompt":
            self.prompt(mid, params["prompt"][0]["text"])
        elif method == "session/cancel":
            if self.waiting and self.waiting[0] == "open" and self.waiting[2] != "stuck":
                prompt_id = self.waiting[1]
                if self.waiting[2] == "command":
                    self.update(sessionUpdate="tool_call_update", status="failed", name="run_command",
                                toolCallId="call_cut", kind="execute", rawInput={"CommandLine": "long"},
                                rawOutput="Command was terminated by signal or canceled")
                self.waiting = None
                self.end(prompt_id, "cancelled")
        elif method is None and self.waiting and "result" in message:
            self.answer(message["result"]["outcome"])


def main():
    argv = sys.argv[1:]
    log({"argv": argv, "cwd": os.getcwd()})
    if argv[:1] == ["-p"]:
        headless(argv)
        return
    session = Session()
    for line in sys.stdin:
        message = json.loads(line)
        log({"recv": message})
        session.handle(message)


if __name__ == "__main__":
    main()
