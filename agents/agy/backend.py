"""agy（`agy acp`）のバックエンド。agy に固有のことは、ここと tools/agy_acp.py にだけある:
会話を `agy -p` で先に作ること、許可の質問とツールの形、`.agents/mcp_config.json`、モデルの指定。"""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Callable, Optional

import agy_acp
from agents.acp import AcpClient, PROTOCOL_VERSION, kill_process_tree
from agents.base import (ALLOW, CANCEL, MODE_ACCEPT_EDITS, MODE_ALLOW_ALL, MODE_ASK, AgentBackend, AgentError,
                         AgentSession, Capabilities, Closed, ModelUnavailable, OpenSpec, Permission, PromptResult,
                         TextEvent, ToolEvent)

log = logging.getLogger("agy-slack-bridge")

CONVERSATION_SEED_TEXT = "これは会話を始めるための準備です。ツールは使わず、「OK」とだけ返してください。"
_MODE_IDS = {MODE_ASK: "default", MODE_ACCEPT_EDITS: "accept-edits"}


def _stdout_tail(stdout: str, lines: int = 20, max_chars: int = 6000) -> str:
    """Trailing slice of agy's stdout for crash diagnostics."""
    tail = "\n".join((stdout or "").splitlines()[-lines:])
    if not tail.strip():
        return "(empty)"
    return tail[-max_chars:]


class AgyBackend(AgentBackend):
    name = "agy"
    capabilities = Capabilities(separate_create=True)

    def __init__(self, binary: str = "agy", brain_dir: Optional[Path] = None, create_timeout: int = 300):
        self.binary = binary
        self.brain_dir = brain_dir
        self.create_timeout = create_timeout

    # --- 会話 ---
    def create_conversation(self, spec: OpenSpec) -> str:
        cmd = [self.binary, "-p", CONVERSATION_SEED_TEXT, "--project", spec.project_id,
               "--output-format", "stream-json", "--print-timeout", "0"]
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.effort:
            cmd += ["--effort", spec.effort]
        child = subprocess.Popen(spec.wrap(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, cwd=str(spec.root))
        try:
            out, err = child.communicate(timeout=self.create_timeout)
        except subprocess.TimeoutExpired:
            kill_process_tree(child.pid)
            child.communicate()
            raise AgentError(f"agy did not create a conversation within {self.create_timeout}s")
        result = None
        for line in out.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("event") == "result":
                result = event.get("result") or {}
        if child.returncode != 0 or not result or result.get("status") != "SUCCESS" or not result.get("conversation_id"):
            log.error("creating a conversation failed (exit %s); last stdout:\n%s", child.returncode, _stdout_tail(out))
            reason = (result or {}).get("error") or err.strip()[-2000:] or f"exit {child.returncode}"
            raise AgentError(f"agy could not create a conversation: {reason}")
        return result["conversation_id"]

    def open(self, spec: OpenSpec, listener: Callable) -> "AgySession":
        if not spec.conversation_id:
            raise AgentError("agy needs a conversation made before it is opened")
        # allow_all: agy asks nothing. The boundary is the sandbox, which every mode runs in.
        cmd = [self.binary, "acp"] + (["--dangerously-skip-permissions"] if spec.mode == MODE_ALLOW_ALL else [])
        session = AgySession(AcpClient(spec.wrap(cmd), cwd=str(spec.root)), spec, listener)
        try:
            session.start()
        except BaseException:
            session.close()
            raise
        return session

    def load_mcp_servers(self, root: Path) -> "tuple[list, list[str]]":
        return agy_acp.load_mcp_servers(root)

    def conversation_dir(self, conversation_id: str) -> Optional[Path]:
        return self.brain_dir / conversation_id if self.brain_dir else None


class AgySession(AgentSession):
    def __init__(self, client: AcpClient, spec: OpenSpec, listener: Callable):
        self._client = client
        self._spec = spec
        self._listener = listener
        self.conversation_id = spec.conversation_id
        self._server_names = [s["name"] for s in spec.mcp_servers]

    def start(self) -> None:
        spec, client = self._spec, self._client
        client.call("initialize", {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
        # Loading replays the conversation's history as updates, all before the response: nothing
        # listens until then, so none of it is posted again.
        listen = lambda: setattr(client, "listener", self._dispatch)  # noqa: E731
        loaded = client.call("session/load", {"sessionId": self.conversation_id, "cwd": str(spec.root),
                                              "mcpServers": spec.mcp_servers}, on_result=listen)
        if spec.mode == MODE_ACCEPT_EDITS:
            try:
                self.set_mode(MODE_ACCEPT_EDITS)
            except AgentError as exc:       # stays in the mode that asks more
                log.warning("session/set_mode accept-edits failed: %s", exc)
        elif spec.mode == MODE_ASK:
            # a conversation may carry the mode its last run set: without "default" there is no check
            self.set_mode(MODE_ASK)
        model_id, problem = agy_acp.resolve_model(loaded, spec.model, spec.effort)
        if problem:
            raise ModelUnavailable(problem)
        if model_id:
            client.call("session/set_model", {"sessionId": self.conversation_id, "modelId": model_id})

    # --- agy の言葉から、正規化したイベントへ ---
    def _dispatch(self, kind: str, *args) -> None:
        if kind == "update":
            session_id, update = args
            if session_id == self.conversation_id:
                event = self._update(update)
                if event is not None:
                    self._listener(event)
        elif kind == "request":
            rpc_id, method, params = args
            if method != "session/request_permission":
                log.warning("agy asked for %s, which the bridge does not support", method)
                self._client.respond(rpc_id, error={"code": -32601, "message": "not supported"})
                return
            self._listener(self._permission(rpc_id, params))
        elif kind == "closed":
            self._listener(Closed())

    def _update(self, update: dict):
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            text = (update.get("content") or {}).get("text") or ""
            return TextEvent(text) if text else None
        if kind not in ("tool_call", "tool_call_update"):
            return None
        status = update.get("status")
        describe = agy_acp.describe_permission(update, self._server_names)[1] if update.get("name") else ""
        event = ToolEvent(update.get("toolCallId"),
                          "completed" if status == "completed" else "failed" if status == "failed" else "started",
                          describe=describe, command=(update.get("rawInput") or {}).get("CommandLine"),
                          output=update.get("rawOutput"))
        if status == "failed":
            output = update.get("rawOutput")
            reason = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False) if output else ""
            event.benign = update.get("name") == "read_file" and reason.strip() == "file does not exist"
            event.blocked = "deny rule" in reason.lower()
            event.reason = reason.split("\nDo not attempt to circumvent")[0].strip()[:500]
        return event

    def _permission(self, rpc_id, params: dict) -> Permission:
        tool_call, options = params.get("toolCall") or {}, params.get("options") or []
        allow, reject = agy_acp.option_id(options, "allow_once"), agy_acp.option_id(options, "reject_once")
        key, describe, detail = agy_acp.describe_permission(tool_call, self._server_names)
        return Permission(token=(rpc_id, allow, reject), describe=describe, detail=detail, remember_key=key,
                          call_id=tool_call.get("toolCallId"), can_allow=bool(allow), can_reject=bool(reject),
                          session_matches=params.get("sessionId") == self.conversation_id)

    # --- AgentSession ---
    def send(self, text: str, done: Callable[[PromptResult], None]) -> None:
        def finished(result, error):
            if error is not None:
                message = agy_acp.error_message(error)
                done(PromptResult(error=message, busy=agy_acp.BUSY_ERROR_TEXT in message))
            else:
                done(PromptResult(stop_reason=(result or {}).get("stopReason")))
        self._client.request("session/prompt", {"sessionId": self.conversation_id,
                                                "prompt": [{"type": "text", "text": text}]}, finished)

    def answer(self, permission: Permission, decision: str) -> None:
        rpc_id, allow, reject = permission.token
        option = allow if decision == ALLOW else reject if decision != CANCEL else None
        outcome = {"outcome": "selected", "optionId": option} if option else {"outcome": "cancelled"}
        self._client.respond(rpc_id, {"outcome": outcome})

    def cancel(self) -> None:
        self._client.notify("session/cancel", {"sessionId": self.conversation_id})

    def set_mode(self, mode: str) -> None:
        mode_id = _MODE_IDS.get(mode)
        if mode_id:
            self._client.call("session/set_mode", {"sessionId": self.conversation_id, "modeId": mode_id})

    def kill(self) -> None:
        self._client.kill()

    def close(self) -> None:
        self._client.close()

    def stderr_tail(self) -> str:
        return self._client.stderr_tail()
