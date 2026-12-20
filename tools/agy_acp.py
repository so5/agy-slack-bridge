"""agy に固有の変換（許可の要求の読み方、MCP の設定、モデル）。ACP のクライアントは agents/acp.py にある。

Slack のことは知らない。"""
import json
import logging
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agents.acp import (AcpClient, AcpError, CALL_TIMEOUT_SEC, CLOSE_TIMEOUT_SEC, PROTOCOL_VERSION,  # noqa: E402,F401
                        error_message, kill_process_tree, option_id)

log = logging.getLogger("agy-slack-bridge")

# 実行中の会話に、許可の回答を待っている間は、次の prompt を送れない(エラーの文面で見分ける)。
BUSY_ERROR_TEXT = "waiting for a permission or question answer"

EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh)$")


# --- 許可の要求 ------------------------------------------------------------------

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
