"""ACP（Agent Client Protocol、stdio の JSON-RPC）のクライアント。エージェントに固有でない部分。

Slack のことは知らない。ブリッジは AcpClient を、1 回の実行（会話 1 つ）ごとに起動して、終わったら閉じる。
ACP のバージョンの差（v1 の `session/load`、v2 の `session/resume` など）は、この層に閉じ込める。
"""
import collections
import json
import logging
import os
import signal
import subprocess
import threading

from agents.base import AgentError

log = logging.getLogger("agy-slack-bridge")

PROTOCOL_VERSION = 1
# initialize / session/load などの、すぐ返るはずの要求を待つ上限。session/prompt には上限を置かない。
CALL_TIMEOUT_SEC = int(os.environ.get("AGY_ACP_CALL_TIMEOUT_SEC", "180"))
CLOSE_TIMEOUT_SEC = 10


class AcpError(AgentError):
    """agy が返したエラー、応答が無い、プロセスが落ちた、のいずれか。"""


def _descendant_pids(pid: int) -> "list[int]":
    children: "dict[int, list[int]]" = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(entry))
    found, stack = [], [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            found.append(child)
            stack.append(child)
    return found


def kill_process_tree(pid: int) -> None:
    """Kills agy and everything it started. Tool children (e.g. a script that
    opens a local OAuth callback server) can call setsid and survive a plain
    kill of agy, then keep holding their ports and files."""
    targets = _descendant_pids(pid) + [pid]
    for target in targets:
        try:
            os.kill(target, signal.SIGKILL)
        except ProcessLookupError:
            pass


class AcpClient:
    """1つの `agy acp` プロセス。受信は読み取りスレッドで行い、順に次へ渡す:

    - `listener(kind, ...)`: ("update", session_id, update) / ("request", rpc_id, method, params) /
      ("closed",)。listener が None の間の update は捨てる(session/load が流す過去の発言)。
    - 要求への応答は、その要求の `callback(result, error)`。
    """

    def __init__(self, argv: list, cwd: "str | None" = None):
        self.listener = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()     # a blocked write must not stop the reader
        self._callbacks: dict = {}
        self._next_id = 0
        self._closed = False
        self._stderr: "collections.deque[str]" = collections.deque(maxlen=40)
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, encoding="utf-8", errors="replace", cwd=cwd)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._err_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()
        self._err_reader.start()

    # --- 送信 ---
    def _send(self, message: dict) -> None:
        data = json.dumps({"jsonrpc": "2.0", **message}) + "\n"
        with self._write_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise AcpError(f"agy acp に送れません（プロセスが終了しています）: {exc}")

    def request(self, method: str, params: dict, callback) -> int:
        with self._lock:
            self._next_id += 1
            rpc_id = self._next_id
            if self._closed:
                raise AcpError("agy acp は終了しています")
            self._callbacks[rpc_id] = (method, callback)
        self._send({"id": rpc_id, "method": method, "params": params})
        return rpc_id

    def call(self, method: str, params: dict, timeout: float = CALL_TIMEOUT_SEC, on_result=None) -> dict:
        """応答を待つ要求。`on_result` は、読み取りスレッドで、後続のメッセージより先に呼ぶ。"""
        done, box = threading.Event(), {}

        def callback(result, error):
            box.update(result=result, error=error)
            if error is None and on_result:
                on_result()
            done.set()

        self.request(method, params, callback)
        if not done.wait(timeout):
            raise AcpError(f"agy acp が {method} に応答しません（{int(timeout)}秒）")
        if box.get("error") is not None:
            raise AcpError(error_message(box["error"]))
        return box.get("result") or {}

    def notify(self, method: str, params: dict) -> None:
        self._send({"method": method, "params": params})

    def respond(self, rpc_id, result: "dict | None" = None, error: "dict | None" = None) -> None:
        self._send({"id": rpc_id, **({"error": error} if error is not None else {"result": result or {}})})

    # --- 受信 ---
    def _emit(self, *event) -> None:
        listener = self.listener
        if listener:
            listener(*event)

    def _read(self) -> None:
        try:
            for line in self.proc.stdout:
                try:
                    msg = json.loads(line)
                    self._dispatch(msg)
                except json.JSONDecodeError:
                    log.debug("agy acp: not JSON: %r", line[:200])
                except Exception:
                    log.exception("agy acp: could not handle a message: %r", line[:500])
        finally:
            with self._lock:
                self._closed = True
                waiting, self._callbacks = list(self._callbacks.values()), {}
            self._err_reader.join(timeout=2)
            for method, callback in waiting:
                if method != "session/prompt":        # prompt の分は "closed" でまとめて扱う
                    callback(None, {"message": f"agy acp が終了しました: {self.stderr_tail()}"})
            self._emit("closed")

    def _dispatch(self, msg: dict) -> None:
        method = msg.get("method")
        if method and "id" in msg:
            self._emit("request", msg["id"], method, msg.get("params") or {})
        elif method == "session/update":
            params = msg.get("params") or {}
            self._emit("update", params.get("sessionId"), params.get("update") or {})
        elif "id" in msg:
            with self._lock:
                entry = self._callbacks.pop(msg["id"], None)
            if entry:
                error = msg.get("error")
                entry[1](None if error else msg.get("result") or {}, error)

    def _read_stderr(self) -> None:
        for line in self.proc.stderr:
            self._stderr.append(line.rstrip("\n"))

    def stderr_tail(self, max_chars: int = 2000) -> str:
        return "\n".join(self._stderr)[-max_chars:]

    # --- 終了 ---
    def kill(self) -> None:
        kill_process_tree(self.proc.pid)

    def close(self) -> None:
        """標準入力を閉じて終了を待つ。終わらなければ、子プロセスごと止める。"""
        self.listener = None
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self.proc.wait(CLOSE_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            self.kill()
            self.proc.wait(CLOSE_TIMEOUT_SEC)
        self._reader.join(timeout=2)


def error_message(error: dict) -> str:
    text = str(error.get("message") or error)
    data = error.get("data")
    if data:
        text += f" ({data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)})"
    return text


def option_id(options: list, kind: str) -> "str | None":
    return next((o.get("optionId") for o in options or [] if o.get("kind") == kind), None)
