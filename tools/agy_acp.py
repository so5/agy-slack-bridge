"""`agy acp`(Agent Client Protocol、stdio の JSON-RPC)のクライアントと、agy に固有の変換。

Slack のことは知らない。ブリッジは AcpClient を1回の実行(会話1つ)ごとに起動して、終わったら閉じる。
"""
import collections
import json
import logging
import os
import re
import signal
import subprocess
import threading
from pathlib import Path

log = logging.getLogger("agy-slack-bridge")

PROTOCOL_VERSION = 1
# initialize / session/load などの、すぐ返るはずの要求を待つ上限。session/prompt には上限を置かない。
CALL_TIMEOUT_SEC = int(os.environ.get("AGY_ACP_CALL_TIMEOUT_SEC", "180"))
CLOSE_TIMEOUT_SEC = 10
# 実行中の会話に、許可の回答を待っている間は、次の prompt を送れない(エラーの文面で見分ける)。
BUSY_ERROR_TEXT = "waiting for a permission or question answer"

EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh)$")


class AcpError(RuntimeError):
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


# --- 許可の要求 ------------------------------------------------------------------

def option_id(options: list, kind: str) -> "str | None":
    return next((o.get("optionId") for o in options or [] if o.get("kind") == kind), None)


def _tool_args(tool_call: dict) -> dict:
    args = tool_call.get("rawInput") or tool_call.get("args")
    return args if isinstance(args, dict) else {}


def tool_path(tool_call: dict) -> "str | None":
    args = _tool_args(tool_call)
    for key in ("Path", "TargetFile", "AbsolutePath", "FilePath"):
        if isinstance(args.get(key), str) and args[key]:
            return args[key]
    locations = tool_call.get("locations") or []
    return locations[0].get("path") if locations else None


# agy は、ACP で渡された MCP サーバーの名前が、プロジェクトの `.agents/mcp_config.json` のキーと同じだと、
# `<名前>_<8桁>` に変えてしまい、`mcp(名前/ツール)` の許可が合わなくなる。ブリッジは、渡す名前に接尾辞を付けて、
# 重ならないようにする。人に見せるときは、接尾辞を取る。
ACP_SUFFIX = "-acp"


def acp_server_name(key: str) -> str:
    return f"{key}{ACP_SUFFIX}"


def shown_server_name(name: str) -> str:
    return name[:-len(ACP_SUFFIX)] if name.endswith(ACP_SUFFIX) and len(name) > len(ACP_SUFFIX) else name


def mcp_target(name: str, server_names) -> "tuple[str, str] | None":
    """`mcp_<server>_<tool>` を (server, tool) に分ける。server 名にも tool 名にも `_` があり得るので、
    渡した server 名と突き合わせて、一通りに決まるときだけ返す。"""
    found = [(s, name[len(f"mcp_{s}_"):]) for s in server_names
             if name.startswith(f"mcp_{s}_") and len(name) > len(f"mcp_{s}_")]
    return found[0] if len(found) == 1 else None


def describe_permission(tool_call: dict, server_names=()) -> "tuple[str | None, str, str]":
    """(会話単位の許可として覚えられる形, 人に見せる要約, 補足の中身)。
    形が決まらないものは None(今回だけの許可しか出せない)。"""
    name = str(tool_call.get("name") or "?")
    args = _tool_args(tool_call)
    rest = {k: v for k, v in args.items() if k not in ("toolSummary", "toolAction", "WaitMsBeforeAsync")}
    command = args.get("CommandLine")
    if name == "call_mcp_tool" and args.get("ServerName") and args.get("ToolName"):
        # agy 1.5.26 から、MCP のツールはこの 1 つを通して呼ぶ(呼び先は引数にある)
        server, tool = args.get("ServerName"), args.get("ToolName")
        arguments = args.get("Arguments")
        detail = json.dumps(arguments, ensure_ascii=False) if arguments else ""
        # 「mcp(server/tool)」として一通りに読めない名前は、覚えられる形にしない
        if all(isinstance(v, str) and re.fullmatch(r"[^/()\s]+", v) for v in (server, tool)):
            return f"mcp({server}/{tool})", f"MCP {shown_server_name(server)}/{tool}", detail
        return None, f"MCP {shown_server_name(str(server))}/{tool}", json.dumps(rest, ensure_ascii=False)
    if name == "run_command" and isinstance(command, str) and command:
        return f"command({command})", command, ""
    path = tool_path(tool_call)
    if tool_call.get("kind") == "edit" and path:
        content = next((args[k] for k in ("Content", "CodeContent") if isinstance(args.get(k), str)), None)
        if content is None:             # an edit of another shape: show all of what it would do
            others = {k: v for k, v in rest.items() if k not in ("Path", "TargetFile", "AbsolutePath", "FilePath")}
            content = json.dumps(others, ensure_ascii=False) if others else ""
        return f"write_file({path})", f"{name}: {path}", content
    detail = json.dumps(rest, ensure_ascii=False) if rest else ""
    if name.startswith("mcp_"):
        target = mcp_target(name, server_names)
        if target:
            return f"mcp({target[0]}/{target[1]})", f"MCP {shown_server_name(target[0])}/{target[1]}", detail
        return None, f"MCP {name}", detail
    return None, f"{name}: {tool_call.get('title') or ''}".rstrip(": "), detail


# --- MCP の設定 ------------------------------------------------------------------

def _pairs(mapping) -> list:
    return [{"name": str(k), "value": str(v)} for k, v in (mapping or {}).items()]


def load_mcp_servers(root: Path) -> "tuple[list, list[str]]":
    """プロジェクトの `.agents/mcp_config.json`(agy の形)を、ACP の mcpServers の形にする。
    ACP の agy は、このファイルを自分では読まない(渡したものだけを使う)。渡す名前は、キーに接尾辞を付ける。
    (渡す値, 使えなかったものの説明)"""
    path = root / ".agents" / "mcp_config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers") or {}
        items = list(servers.items())
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError, AttributeError) as exc:
        return [], [f"{path.name} を読めません: {exc}"]
    out, problems = [], []
    for name, cfg in items:
        if not isinstance(cfg, dict):
            problems.append(f"MCP {name}: 設定の形が違います")
            continue
        if cfg.get("disabled"):
            continue
        url = cfg.get("serverUrl") or cfg.get("url") or cfg.get("httpUrl")
        if cfg.get("command"):
            out.append({"name": acp_server_name(name), "command": cfg["command"], "args": [str(a) for a in cfg.get("args") or []],
                        "env": _pairs(cfg.get("env"))})
        elif url:
            out.append({"type": "sse" if cfg.get("type") == "sse" else "http", "name": acp_server_name(name), "url": url,
                        "headers": _pairs(cfg.get("headers"))})
        else:
            problems.append(f"MCP {name}: command も URL もありません")
            continue
        unused = sorted(set(cfg) - {"command", "args", "env", "serverUrl", "url", "httpUrl", "headers", "type",
                                    "disabled"})
        if unused:
            log.warning("mcp_config %s: keys not passed to agy acp: %s", name, ", ".join(unused))
    return out, problems


# --- モデル ----------------------------------------------------------------------

def resolve_model(session: dict, model: "str | None", effort: "str | None") -> "tuple[str | None, str | None]":
    """session/set_model に渡す modelId。(modelId または None=変えない, 使えない理由)。
    ACP には effort の引数が無く、モデル ID の末尾(`-high` など)で指定する。"""
    if not model and not effort:
        return None, None
    models = session.get("models") or {}
    known = [m.get("modelId") for m in models.get("availableModels") or []]
    base = model or EFFORT_SUFFIX_RE.sub("", models.get("currentModelId") or "")
    if effort:
        for candidate in (f"{base}-{effort}", model if model and model.endswith(f"-{effort}") else None):
            if candidate and candidate in known:
                return candidate, None
    elif model in known:
        return model, None
    wanted = " / ".join(f"{k}={v}" for k, v in (("model", model), ("effort", effort)) if v)
    return None, f"指定のモデル（{wanted}）は使えません。使えるモデル ID: {', '.join(filter(None, known)) or '(不明)'}"
