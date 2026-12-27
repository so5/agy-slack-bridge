#!/usr/bin/env python3
"""agy-slack-bridge

Bridges one or more Slack channels to Antigravity CLI (`agy`) projects.

Design:
- Each configured Slack channel maps 1:1 to one agy project.
- A new top-level message in the channel starts a fresh agy conversation.
  The bot's reply is posted as a thread reply on that message, so the Slack
  thread and the agy conversation come into existence together.
- A reply inside an existing Slack thread continues the agy conversation
  already associated with that thread (looked up by thread_ts).
- agy is driven over the Agent Client Protocol (`agy acp`, tools/agy_acp.py):
  one process per run of a thread, which asks for permissions inside the turn,
  streams its reply, and takes follow-up messages while it works.
- Only the configured owner is obeyed, and only in private channels with nobody
  else in them (tools/access.py).

See README.md (quick start), docs/slack-app.md (Slack app: Socket Mode, scopes,
event subscriptions) and docs/install.md (install, systemd unit) for setup.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Callable, Optional

import yaml
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
import access  # noqa: E402
import agy_acp  # noqa: E402
import google_sa_mcp_setup  # noqa: E402
import agy_settings  # noqa: E402
import cred_profiles  # noqa: E402
import file_snapshot  # noqa: E402
import sandbox  # noqa: E402
import run_log  # noqa: E402
import setup_slack  # noqa: E402
import tool_catalog  # noqa: E402
import policy  # noqa: E402
from agents import registry as agent_registry  # noqa: E402
from agents.base import (ALLOW, CANCEL, MODE_ACCEPT_EDITS, MODE_ALLOW_ALL, MODE_ASK, REJECT,  # noqa: E402
                         AgentError, Closed, ModelUnavailable, OpenSpec, Permission, PromptResult, TextEvent,
                         ToolEvent)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("agy-slack-bridge")

CONFIG_PATH = Path(os.environ.get("AGY_BRIDGE_CONFIG", "config.yaml"))
STATE_PATH = Path(os.environ.get("AGY_BRIDGE_STATE_DB", "state.sqlite3"))
AGY_BIN = os.environ.get("AGY_BIN", "agy")
# No limit on how long a run may take: past this, the thread is told it is still running, with a
# stop button, and again every time this passes.
RUNNING_NOTICE_SEC = int(os.environ.get("AGY_RUNNING_NOTICE_SEC", "600"))
# How long agy has to answer session/cancel before its processes are killed.
CANCEL_GRACE_SEC = int(os.environ.get("AGY_CANCEL_GRACE_SEC", "30"))
# The reply is posted while the turn goes on: once the agent has paused for POST_IDLE_SEC, and not
# more often than every POST_INTERVAL_SEC (questions and the end of the turn post at once).
POST_IDLE_SEC = float(os.environ.get("AGY_POST_IDLE_SEC", "5"))
POST_INTERVAL_SEC = float(os.environ.get("AGY_POST_INTERVAL_SEC", "15"))
# The headless turn that creates a new conversation (see create_conversation).
AGY_CREATE_TIMEOUT_SEC = int(os.environ.get("AGY_CREATE_TIMEOUT_SEC", "300"))
POST_MAX_BUFFER_CHARS = 6000
TICK_SEC = 0.5
HELD_RETRY_SEC = 5.0
SHUTDOWN_SETTLE_SEC = 2.0
# Each agy project's own ~/.gemini/config/projects/<id>.json: its directory, and the permanent
# grants (permissionGrants.allow) a person put there. The bridge only ever removes from it the
# one-time grants an earlier version had added.
AGY_PROJECTS_DIR = Path("~/.gemini/config/projects").expanduser()
AGY_BRAIN_DIR = Path("~/.gemini/antigravity-cli/brain").expanduser()
# Extensions worth auto-uploading a local file agy mentions by file:// link
# (a generated chart, report, etc.) - deliberately narrow so this can't turn
# into a generic "fetch me any file on the box" primitive.
UPLOADABLE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf", ".csv", ".xlsx", ".md", ".txt"}
UPLOAD_MAX_BYTES = 20 * 1024 * 1024
UPLOAD_AUTO_MAX = 5         # one reply attaches at most this many by itself
UPLOAD_OFFER_MAX = 100      # and offers at most this many more (Slack caps a menu at 100)
UPLOAD_BUTTONS_MAX = 3      # more than this are offered as a menu
OFFER_TEXT = ":paperclip: 次のファイルは、自動では添付していません（もとからあって、この作業で変わっていないものなど）。必要なら選んでください。"



# --- Mermaid diagram rendering --------------------------------------------
# agy is fond of putting diagrams in a ```mermaid fenced block, which Slack
# can only ever show as literal text - nobody reading Slack has a Mermaid
# renderer. Render each one to a PNG with a headless Chromium (already on
# this box for the accountant project's browser automation) and upload the
# image instead; requires the optional `playwright` package (see docs/usage.md).
_MERMAID_FENCE_RE = re.compile(r"```mermaid[ \t]*\r?\n(.*?)```", re.IGNORECASE | re.DOTALL)
MERMAID_JS_URL = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"
MERMAID_JS_CACHE = Path(
    os.environ.get("AGY_BRIDGE_CACHE_DIR", str(Path.home() / ".cache" / "agy-slack-bridge"))
) / "mermaid.min.js"
MERMAID_RENDER_TIMEOUT_SEC = 20


def _get_mermaid_js() -> str:
    """Fetched once and cached on disk - every later render reuses the
    cached copy instead of hitting the CDN again."""
    if MERMAID_JS_CACHE.exists():
        return MERMAID_JS_CACHE.read_text(encoding="utf-8")
    import urllib.request
    data = urllib.request.urlopen(MERMAID_JS_URL, timeout=30).read().decode("utf-8")
    MERMAID_JS_CACHE.parent.mkdir(parents=True, exist_ok=True)
    MERMAID_JS_CACHE.write_text(data, encoding="utf-8")
    return data


def _render_mermaid_png(diagram: str, out_path: Path) -> None:
    """Renders one Mermaid diagram to a PNG via `mermaid.render()` (returns
    an SVG string - never parses `diagram` as HTML, so labels containing
    `<`/`>`/`&` or an intentional `<br/>` all come through correctly) run
    inside a headless Chromium, then screenshots just that SVG element."""
    from playwright.sync_api import sync_playwright  # optional dependency
    js = _get_mermaid_js()
    html = (
        '<!doctype html><html><head><meta charset="utf-8">'
        "<style>body{margin:0;background:#fff;}</style>"
        f"<script>{js}</script></head><body><div id=\"d\"></div></body></html>"
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1600, "height": 1200}, device_scale_factor=2)
            page.set_content(html)
            page.evaluate(
                "async (src) => { mermaid.initialize({startOnLoad:false}); "
                "const {svg} = await mermaid.render('g1', src); "
                "document.getElementById('d').innerHTML = svg; }",
                diagram,
            )
            svg = page.query_selector("#d svg")
            if svg is None:
                raise RuntimeError("mermaid.render() produced no <svg>")
            svg.screenshot(path=str(out_path))
        finally:
            browser.close()


def _extract_and_render_mermaid(response_text: str, out_dir: Path) -> tuple[str, list[Path]]:
    """Pulls every ```mermaid block out of agy's response, renders each to a
    PNG under `out_dir`, and returns (text with those blocks replaced by a
    short marker, the list of rendered PNGs) - a block that fails to render
    (bad syntax, no playwright installed, ...) is left as plain text instead
    of silently vanishing."""
    images: list[Path] = []

    def repl(m: "re.Match") -> str:
        diagram = m.group(1)
        idx = len(images) + 1
        out_path = out_dir / f"mermaid_{idx}.png"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            _render_mermaid_png(diagram, out_path)
        except Exception:
            log.warning("mermaid render failed, leaving as text", exc_info=True)
            return m.group(0)
        images.append(out_path)
        return f"_(図を画像として添付しました: {out_path.name})_"

    new_text = _MERMAID_FENCE_RE.sub(repl, response_text or "")
    return new_text, images


_CODE_SPAN_RE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_TABLE_ROW_RE = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_TABLE_SEP_RE = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([a-zA-Z][a-zA-Z0-9+.\-]*://[^\s)]+)\)")
_HEADER_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_FILE_LINK_RE = re.compile(r"file://(/[^\s)>\]]+)")
# A code span (kept as it is) or a markdown link to a local file, whose label may itself be code.
_CODE_OR_FILE_LINK_RE = re.compile(r"(```.*?```|`[^`\n]*`)|!?\[((?:`[^`\n]*`|[^\]`\n])+)\]\(file://[^\s)]+\)", re.DOTALL)
_CODE_PLACEHOLDER_RE = re.compile(r"\x00CODE(\d+)\x00")

# Lets a *new* top-level Slack message graft onto an agy conversation that
# already exists elsewhere (e.g. started in the Antigravity web UI), instead
# of always starting a fresh one. Only checked on new messages, not thread
# replies - once grafted, the resulting Slack thread continues normally.
# Example: "resume db68d299-5a1c-475a-a1ed-09604f5537e4: what's next?"
# The ID (optionally wrapped in a single backtick, e.g. "resume `<id>: ...`"
# - a natural thing to type in Slack, and easy to do without noticing, since
# a whole message ending in "?`" doesn't look obviously different from one
# ending in "?") is captured separately so a stray trailing backtick can be
# stripped back off the message text below.
_RESUME_RE = re.compile(
    r"^\s*resume\s+(`)?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})`?"
    r"\s*[:,\-]?\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)


def _convert_markdown_tables(text: str) -> str:
    """Slack mrkdwn has no table syntax; render markdown tables as a
    monospace code block instead of leaving the raw `| a | b |` pipes."""
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if (
            _TABLE_ROW_RE.match(lines[i])
            and i + 1 < len(lines)
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            def plain_cell(cell: str) -> str:
                # Table cells end up inside a ``` code block (Slack mrkdwn
                # has no table syntax), where Slack won't render any nested
                # formatting anyway - so flatten common markdown down to
                # plain text instead of leaving literal ** and [text](url).
                cell = _LINK_RE.sub(lambda m: m.group(1), cell)
                cell = _BOLD_RE.sub(lambda m: m.group(1), cell)
                cell = _STRIKE_RE.sub(lambda m: m.group(1), cell)
                cell = cell.replace("`", "")
                return cell.strip()

            def split_row(line: str) -> list[str]:
                return [plain_cell(c) for c in line.strip().strip("|").split("|")]

            rows = [split_row(lines[i])]
            i += 2  # header + separator consumed
            while i < len(lines) and _TABLE_ROW_RE.match(lines[i]):
                rows.append(split_row(lines[i]))
                i += 1
            ncols = max(len(r) for r in rows)
            rows = [r + [""] * (ncols - len(r)) for r in rows]
            widths = [max(len(r[c]) for r in rows) for c in range(ncols)]
            rendered = []
            for ridx, row in enumerate(rows):
                rendered.append("  ".join(cell.ljust(widths[c]) for c, cell in enumerate(row)))
                if ridx == 0:
                    rendered.append("  ".join("-" * widths[c] for c in range(ncols)))
            out.append("```\n" + "\n".join(rendered) + "\n```")
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


_FENCE_RE = re.compile(r"```[ \t]*([\w.+-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)
# A fence tagged with one of these isn't really code - it's agy using a
# fenced block just to set off a block of prose (often the whole answer).
# GitHub hides the tag; Slack's mrkdwn code blocks don't support a language
# tag at all, so it used to show up as a literal first line inside the
# block (the exact "markdown"/"text" residue this fixes). Unwrap these
# entirely instead, so headers/bold/tables inside render normally rather
# than sitting frozen in monospace.
_PROSE_FENCE_LANGS = {"", "markdown", "md", "text", "txt", "plain", "plaintext"}


def _normalize_fences(text: str) -> str:
    def repl(m: "re.Match") -> str:
        lang, body = m.group(1).strip().lower(), m.group(2)
        if lang in _PROSE_FENCE_LANGS:
            return body
        return f"```\n{body}```"  # real code - keep the block, drop the tag
    return _FENCE_RE.sub(repl, text)


def _drop_file_links(text: str) -> str:
    """Slack cannot open file:// links and shows their markup as it is: keep the label only."""
    return _CODE_OR_FILE_LINK_RE.sub(lambda m: m.group(1) or m.group(2), text)


def _restore_code(text: str, code_spans: "list[str]") -> str:
    """Puts the code back. Slack leaves the backticks visible when inline code touches Japanese text,
    so a space goes between them."""
    def japanese(ch: str) -> bool:
        return bool(ch) and not ch.isascii() and not ch.isspace()

    def repl(m: "re.Match") -> str:
        code = code_spans[int(m.group(1))]
        if code.startswith("```"):
            return code
        before, after = text[max(m.start() - 1, 0):m.start()], text[m.end():m.end() + 1]
        return (" " if japanese(before) else "") + code + (" " if japanese(after) else "")

    return _CODE_PLACEHOLDER_RE.sub(repl, text)


def markdown_to_mrkdwn(text: str) -> str:
    """Best-effort conversion of the GitHub-flavored Markdown agy returns
    into Slack's "mrkdwn" dialect, so bold/links/tables actually render
    instead of showing up as literal '**' and '[text](url)' in Slack."""
    if not text:
        return text

    text = _drop_file_links(_normalize_fences(text))
    text = _convert_markdown_tables(text)

    # Protect code spans/blocks so the substitutions below don't mangle
    # markdown-looking characters that appear inside code.
    code_spans: list[str] = []

    def stash_code(m: re.Match) -> str:
        code_spans.append(m.group(0))
        return f"\x00CODE{len(code_spans) - 1}\x00"

    text = _CODE_SPAN_RE.sub(stash_code, text)

    text = _HEADER_RE.sub(lambda m: f"*{m.group(1)}*", text)
    text = _LINK_RE.sub(lambda m: f"<{m.group(2)}|{m.group(1)}>", text)
    text = _STRIKE_RE.sub(lambda m: f"~{m.group(1)}~", text)

    # Bold uses the same character Slack uses for italics (*), so pull **
    # out first (as a placeholder) before touching single-* italics -
    # otherwise the italic pass would immediately re-match the new *bold*.
    bolds: list[str] = []

    def stash_bold(m: re.Match) -> str:
        bolds.append(m.group(1))
        return f"\x00BOLD{len(bolds) - 1}\x00"

    text = _BOLD_RE.sub(stash_bold, text)
    text = _ITALIC_STAR_RE.sub(lambda m: f"_{m.group(1)}_", text)
    for idx, content in enumerate(bolds):
        text = text.replace(f"\x00BOLD{idx}\x00", f"*{content}*")

    return _restore_code(text, code_spans)


# Slack "markdown" blocks render GFM as it is (tables, links, bold, lists) and are copy-pasteable;
# the total of all markdown blocks in one post is capped at 12,000 chars.
MARKDOWN_BLOCK_POST_MAX_CHARS = 11500


def _gfm_units(text: str) -> list[tuple[str, list[str]]]:
    """Cut GFM into ("fence"|"table"|"line", lines) units that must not be split apart."""
    lines = text.split("\n")
    units: list[tuple[str, list[str]]] = []
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("```"):
            j = i + 1
            while j < len(lines) and not lines[j].lstrip().startswith("```"):
                j += 1
            units.append(("fence", lines[i:j + 1]))
            i = j + 1
        elif (_TABLE_ROW_RE.match(lines[i]) and i + 1 < len(lines) and _TABLE_SEP_RE.match(lines[i + 1])):
            j = i + 2
            while j < len(lines) and _TABLE_ROW_RE.match(lines[j]):
                j += 1
            units.append(("table", lines[i:j]))
            i = j
        else:
            units.append(("line", [lines[i]]))
            i += 1
    return units


def _has_gfm_table(text: str) -> bool:
    return any(kind == "table" for kind, _ in _gfm_units(text or ""))


def _split_gfm(text: str, limit: int = MARKDOWN_BLOCK_POST_MAX_CHARS) -> list[str]:
    """Split GFM into pieces of at most `limit` chars (one Slack post each), never inside a table
    or a code fence unless that one alone is too long (then at row/line boundaries, the table's
    header repeated and the fence re-opened)."""
    pieces: list[str] = []
    for kind, ulines in _gfm_units(text):
        body = "\n".join(ulines)
        if len(body) <= limit:
            pieces.append(body)
        elif kind == "table":
            head, rows = ulines[:2], ulines[2:]
            cur = list(head)
            for r in rows:
                if len("\n".join(cur + [r])) > limit and len(cur) > 2:
                    pieces.append("\n".join(cur))
                    cur = list(head)
                cur.append(r)
            pieces.append("\n".join(cur))
        elif kind == "fence":
            cur = [ulines[0]]
            for r in ulines[1:-1] if ulines[-1].lstrip().startswith("```") else ulines[1:]:
                if len("\n".join(cur + [r, "```"])) > limit and len(cur) > 1:
                    pieces.append("\n".join(cur + ["```"]))
                    cur = [ulines[0]]
                cur.append(r)
            pieces.append("\n".join(cur + ["```"]))
        else:
            pieces.extend(body[k:k + limit] for k in range(0, len(body), limit))
    groups: list[str] = []
    cur_s = ""
    for pc in pieces:
        if cur_s and len(cur_s) + 1 + len(pc) > limit:
            groups.append(cur_s)
            cur_s = pc
        else:
            cur_s = cur_s + "\n" + pc if cur_s else pc
    groups.append(cur_s)
    return [g for g in groups if g.strip()]


def _markdown_last_blocks(group: str, extra: str) -> list[dict]:
    """The last post of a markdown-block reply: the text, then the bridge's own notices (mrkdwn sections)."""
    return [{"type": "markdown", "text": group}] + (_text_to_section_blocks(extra) if extra else [])


def _reply_posts(outgoing_text: str, blocks: "list[dict] | None", md_groups: "list[str] | None",
                 md_extra: str) -> list[tuple[str, "list[dict] | None"]]:
    """(fallback text, blocks) per Slack post. Without md_groups: one post as before. With them:
    one post per group (markdown blocks), the notices and any buttons on the last one. The `text`
    of each post is the mrkdwn version, for notifications and for clients that ignore blocks."""
    if not md_groups:
        return [(outgoing_text, blocks)]
    posts: list[tuple[str, "list[dict] | None"]] = []
    for gi, g in enumerate(md_groups):
        if gi < len(md_groups) - 1:
            posts.append((markdown_to_mrkdwn(g), [{"type": "markdown", "text": g}]))
        else:
            text = outgoing_text if len(md_groups) == 1 else \
                markdown_to_mrkdwn(g) + (f"\n\n{md_extra}" if md_extra else "")
            posts.append((text, blocks or _markdown_last_blocks(g, md_extra)))
    return posts


def _persona_kwargs(channel_cfg: dict) -> dict:
    """Per-channel display name/icon override for chat.postMessage, so the
    same bot token can look like a different persona in each channel (e.g.
    "secretary" vs "accountant"). Requires the chat:write.customize scope;
    silently has no effect without it if channel_cfg sets nothing."""
    kwargs = {}
    if channel_cfg.get("display_name"):
        kwargs["username"] = channel_cfg["display_name"]
    if channel_cfg.get("icon_emoji"):
        kwargs["icon_emoji"] = channel_cfg["icon_emoji"]
    elif channel_cfg.get("icon_url"):
        kwargs["icon_url"] = channel_cfg["icon_url"]
    return kwargs


# Settings of features that no longer exist: accepted and ignored, so an old config.yaml still starts.
REMOVED_TOP_KEYS = ("telemetry", "permission_throttle")
REMOVED_CHANNEL_KEYS = ("watched_config_files", "telemetry")


def _warn_removed_keys(cfg: dict, channel_map: dict) -> None:
    for key in REMOVED_TOP_KEYS:
        if key in cfg:
            log.warning("config.yaml: %r is no longer supported and is ignored", key)
    for channel_id, entry in channel_map.items():
        for key in REMOVED_CHANNEL_KEYS:
            if key in (entry or {}):
                log.warning("config.yaml channels.%s: %r is no longer supported and is ignored", channel_id, key)


PERMISSION_MODES = ("ask", "relaxed")
# agy's built-in project without a workspace: where its web UI keeps conversations, not the bridge.
WEB_UI_PROJECT = "default-cli-project"


def _channel_problem(entry: dict) -> Optional[str]:
    mode = entry.get("permission_mode", "ask")
    if mode not in PERMISSION_MODES:
        return f"permission_mode は {' か '.join(PERMISSION_MODES)} です: {mode!r}"
    problem = policy.ChannelPolicy.problem(entry)
    if problem:
        return problem
    if entry.get("project") == WEB_UI_PROJECT:
        return f"project に {WEB_UI_PROJECT} は使えません（agy の Web UI 専用です）。agy のプロジェクトを指定してください"
    tools = entry.get("tools")
    if tools is not None and not (isinstance(tools, list) and all(isinstance(t, str) for t in tools)):
        return "tools は、ツール名のリストで書いてください"
    return sandbox.config_problem(entry.get("sandbox"))


def _is_relaxed(channel_cfg: Optional[dict]) -> bool:
    return (channel_cfg or {}).get("permission_mode") == "relaxed"


def load_config() -> dict:
    """config.yaml, with the settings about who may use the bridge checked. Without an owner the
    bridge starts, and only listens for the claim command."""
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    problem = access.config_problem(cfg, require_owner=False)
    if problem:
        raise SystemExit(f"{problem} ({CONFIG_PATH})")
    return cfg


def load_channel_map(cfg: Optional[dict] = None) -> dict:
    cfg = load_config() if cfg is None else cfg
    channel_map = cfg.get("channels") or {}
    _warn_removed_keys(cfg, channel_map)
    for channel_id, entry in channel_map.items():
        problem = _channel_problem(entry or {})
        if problem:
            raise SystemExit(f"channels.{channel_id}: {problem} ({CONFIG_PATH})")
    for channel_id, entry in channel_map.items():
        if "project" not in (entry or {}):
            raise SystemExit(f"channels.{channel_id} is missing a 'project' id in {CONFIG_PATH}")
    duplicate = access.duplicate_project(channel_map)
    if duplicate:
        raise SystemExit(f"{access.duplicate_message(duplicate)} ({CONFIG_PATH})")
    return channel_map


class ThreadStore:
    """SQLite (not a plain JSON file) because Slack Bolt dispatches events from a worker thread
    pool and runs write from their own threads. Holds:

    - threads: (channel_id, thread_ts) -> agy conversation_id
    - conversation_grants: what the owner allowed for one conversation (answered by the bridge)
    - active_runs: threads with a run in progress, to report them after a restart
    - temp_grants: left over from earlier versions, which wrote one-time grants into the project's
      permission file; released once at startup (see take_temp_grants)
    """

    def __init__(self, path: Path):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        for ddl in (
            """CREATE TABLE IF NOT EXISTS threads (
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                agent TEXT NOT NULL DEFAULT 'agy',
                PRIMARY KEY (channel_id, thread_ts)
            )""",
            """CREATE TABLE IF NOT EXISTS conversation_grants (
                conversation_id TEXT NOT NULL,
                entry TEXT NOT NULL,
                granted_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (conversation_id, entry)
            )""",
            """CREATE TABLE IF NOT EXISTS active_runs (
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                started_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (channel_id, thread_ts)
            )""",
            """CREATE TABLE IF NOT EXISTS run_ops (
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                call_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                describe TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (channel_id, thread_ts, call_id)
            )""",
            """CREATE TABLE IF NOT EXISTS interruptions (
                token TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                ops TEXT NOT NULL,
                state TEXT NOT NULL,
                message_ts TEXT,
                requests TEXT NOT NULL DEFAULT '[]',
                UNIQUE (channel_id, thread_ts)
            )""",
            """CREATE TABLE IF NOT EXISTS run_requests (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                text TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS offered_files (
                token TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                project_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                path TEXT NOT NULL,
                sha256 TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS received_files (
                project_id TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                PRIMARY KEY (project_id, sha256)
            )""",
            """CREATE TABLE IF NOT EXISTS temp_grants (
                conversation_id TEXT NOT NULL,
                entry TEXT NOT NULL,
                granted_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (conversation_id, entry)
            )""",
        ):
            self._conn.execute(ddl)
        if "agent" not in [r[1] for r in self._conn.execute("PRAGMA table_info(threads)")]:
            self._conn.execute("ALTER TABLE threads ADD COLUMN agent TEXT NOT NULL DEFAULT 'agy'")
        if "requests" not in [r[1] for r in self._conn.execute("PRAGMA table_info(interruptions)")]:
            self._conn.execute("ALTER TABLE interruptions ADD COLUMN requests TEXT NOT NULL DEFAULT '[]'")
        self._conn.commit()

    def _write(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._conn.execute(sql, args)
            self._conn.commit()

    def _read(self, sql: str, args: tuple = ()) -> list:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def get(self, channel_id: str, thread_ts: str) -> Optional[str]:
        rows = self._read("SELECT conversation_id FROM threads WHERE channel_id=? AND thread_ts=?",
                          (channel_id, thread_ts))
        return rows[0][0] if rows else None

    def get_agent(self, channel_id: str, thread_ts: str) -> Optional[str]:
        """The agent that started this thread's conversation (None: not a thread of ours yet)."""
        rows = self._read("SELECT agent FROM threads WHERE channel_id=? AND thread_ts=?", (channel_id, thread_ts))
        return rows[0][0] if rows else None

    def put(self, channel_id: str, thread_ts: str, conversation_id: str, project_id: str,
            agent: str = agent_registry.DEFAULT) -> None:
        self._write(
            """INSERT INTO threads (channel_id, thread_ts, conversation_id, project_id, agent, updated_at)
               VALUES (?, ?, ?, ?, ?, datetime('now'))
               ON CONFLICT(channel_id, thread_ts) DO UPDATE SET
                 conversation_id=excluded.conversation_id,
                 project_id=excluded.project_id,
                 updated_at=excluded.updated_at""",
            (channel_id, thread_ts, conversation_id, project_id, agent))

    def add_grant(self, conversation_id: str, entry: str) -> None:
        self._write("INSERT OR IGNORE INTO conversation_grants (conversation_id, entry) VALUES (?, ?)",
                    (conversation_id, entry))

    def has_grant(self, conversation_id: str, entry: str) -> bool:
        return bool(self._read("SELECT 1 FROM conversation_grants WHERE conversation_id=? AND entry=?",
                               (conversation_id, entry)))

    # What came in as attachments, by content: it is not sent back unless it has changed.
    def add_received(self, project_id: str, sha256: str) -> None:
        self._write("INSERT OR IGNORE INTO received_files (project_id, sha256) VALUES (?, ?)", (project_id, sha256))

    def was_received(self, project_id: str, sha256: str) -> bool:
        return bool(self._read("SELECT 1 FROM received_files WHERE project_id=? AND sha256=?", (project_id, sha256)))

    # A file linked in a reply and not attached by itself: what its button is about.
    def add_offered_file(self, token: str, channel_id: str, thread_ts: str, project_id: str,
                         conversation_id: str, path: str, sha256: str) -> None:
        self._write("INSERT INTO offered_files VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (token, channel_id, thread_ts, project_id, conversation_id, path, sha256))

    def offered_file(self, token: str, channel_id: str) -> "dict | None":
        rows = self._read("SELECT thread_ts, project_id, conversation_id, path, sha256 FROM offered_files "
                          "WHERE token=? AND channel_id=?", (token, channel_id))
        return dict(zip(("thread", "project", "conversation", "path", "sha256"), rows[0])) if rows else None

    # What was asked of the runs in progress, to ask again when a restart cuts one off.
    def add_request(self, channel_id: str, thread_ts: str, text: str) -> None:
        self._write("INSERT INTO run_requests (channel_id, thread_ts, text) VALUES (?, ?, ?)",
                    (channel_id, thread_ts, text))

    def remove_request(self, channel_id: str, thread_ts: str, text: str) -> None:
        self._write("DELETE FROM run_requests WHERE channel_id=? AND thread_ts=? AND text=?",
                    (channel_id, thread_ts, text))

    def begin_run(self, channel_id: str, thread_ts: str, requests=()) -> None:
        """One transaction: a restart never finds the run without what was asked of it."""
        with self._lock:
            self._conn.execute("DELETE FROM run_requests WHERE channel_id=? AND thread_ts=?", (channel_id, thread_ts))
            self._conn.execute("DELETE FROM run_ops WHERE channel_id=? AND thread_ts=?", (channel_id, thread_ts))
            for text in requests:
                self._conn.execute("INSERT INTO run_requests (channel_id, thread_ts, text) VALUES (?, ?, ?)",
                                   (channel_id, thread_ts, text))
            self._conn.execute("INSERT OR REPLACE INTO active_runs (channel_id, thread_ts) VALUES (?, ?)",
                               (channel_id, thread_ts))
            self._conn.commit()

    def end_run(self, channel_id: str, thread_ts: str) -> None:
        self._write("DELETE FROM run_requests WHERE channel_id=? AND thread_ts=?", (channel_id, thread_ts))
        self._write("DELETE FROM run_ops WHERE channel_id=? AND thread_ts=?", (channel_id, thread_ts))
        self._write("DELETE FROM active_runs WHERE channel_id=? AND thread_ts=?", (channel_id, thread_ts))

    def active_runs(self) -> "list[tuple[str, str]]":
        return [(r[0], r[1]) for r in self._read("SELECT channel_id, thread_ts FROM active_runs")]

    def record_op(self, channel_id: str, thread_ts: str, call_id: str, describe: str, status: str,
                  force: bool = False) -> None:
        """One operation of the running agent. `force`: the bridge's own knowledge (a question
        answered), which replaces what is there."""
        with self._lock:
            row = self._conn.execute(
                "SELECT seq, describe, status FROM run_ops WHERE channel_id=? AND thread_ts=? AND call_id=?",
                (channel_id, thread_ts, call_id)).fetchone()
            if row:
                seq, describe = row[0], describe or row[1]
                status = status if force else run_log.merged_status(row[2], status)
            else:
                seq = self._conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM run_ops WHERE channel_id=? "
                                         "AND thread_ts=?", (channel_id, thread_ts)).fetchone()[0]
            self._conn.execute("INSERT OR REPLACE INTO run_ops VALUES (?, ?, ?, ?, ?, ?)",
                               (channel_id, thread_ts, call_id, seq, describe, status))
            self._conn.commit()

    # An interruption: a run that never ended. state: new (not announced) -> listed (announced,
    # not checked) -> checking -> offered (buttons) <-> investigating (the owner asked for a closer
    # look). Each step is taken once, whatever restarts.
    def interrupt_active_runs(self) -> None:
        """Turns the runs the bridge stopped under into interruptions, with what they had done."""
        with self._lock:
            for channel_id, thread_ts in self._conn.execute(
                    "SELECT channel_id, thread_ts FROM active_runs").fetchall():
                ops = self._conn.execute(
                    "SELECT describe, status FROM run_ops WHERE channel_id=? AND thread_ts=? ORDER BY seq",
                    (channel_id, thread_ts)).fetchall()
                requests = [r[0] for r in self._conn.execute(
                    "SELECT text FROM run_requests WHERE channel_id=? AND thread_ts=? ORDER BY seq",
                    (channel_id, thread_ts))]
                self._conn.execute(
                    "INSERT OR REPLACE INTO interruptions (token, channel_id, thread_ts, ops, state, requests) "
                    "VALUES (?, ?, ?, ?, 'new', ?)",
                    (uuid.uuid4().hex[:16], channel_id, thread_ts, json.dumps(ops, ensure_ascii=False),
                     json.dumps(requests, ensure_ascii=False)))
            self._conn.execute("DELETE FROM active_runs")
            self._conn.execute("DELETE FROM run_ops")
            self._conn.execute("DELETE FROM run_requests")
            self._conn.commit()

    _INTERRUPTION = "SELECT token, channel_id, thread_ts, ops, state, message_ts, requests FROM interruptions"

    @staticmethod
    def _interruption(row) -> dict:
        return {"token": row[0], "channel": row[1], "thread": row[2],
                "ops": [tuple(o) for o in json.loads(row[3])], "state": row[4], "message_ts": row[5],
                "requests": json.loads(row[6])}

    def interruptions(self) -> "list[dict]":
        return [self._interruption(r) for r in self._read(self._INTERRUPTION + " ORDER BY rowid")]

    def unstarted(self, channel_id: str, thread_ts: str) -> bool:
        """Whether the thread was interrupted before anything was recorded, with its request kept."""
        return bool(self._read("SELECT 1 FROM interruptions WHERE channel_id=? AND thread_ts=? AND ops='[]' "
                               "AND requests!='[]'", (channel_id, thread_ts)))

    def advance_interruption(self, token: str, before: str, after: str) -> bool:
        """False when it is no longer in `before` (dropped by a reply, or already taken)."""
        with self._lock:
            done = self._conn.execute("UPDATE interruptions SET state=? WHERE token=? AND state=?",
                                      (after, token, before)).rowcount
            self._conn.commit()
        return bool(done)

    def set_interruption_message(self, token: str, message_ts: str) -> bool:
        with self._lock:
            done = self._conn.execute("UPDATE interruptions SET message_ts=? WHERE token=?",
                                      (message_ts, token)).rowcount
            self._conn.commit()
        return bool(done)

    def _take(self, where: str, args: tuple) -> "dict | None":
        with self._lock:
            row = self._conn.execute(f"{self._INTERRUPTION} WHERE {where}", args).fetchone()
            if row:
                self._conn.execute("DELETE FROM interruptions WHERE token=?", (row[0],))
                self._conn.commit()
        return self._interruption(row) if row else None

    def drop_interruption(self, channel_id: str, thread_ts: str) -> "dict | None":
        return self._take("channel_id=? AND thread_ts=?", (channel_id, thread_ts))

    def start_investigation(self, token: str, channel_id: str) -> "dict | None":
        """offered -> investigating, for the button. The record stays: buttons follow the
        investigation, also after a restart. Its message is no longer one to invalidate."""
        with self._lock:
            row = self._conn.execute(f"{self._INTERRUPTION} WHERE token=? AND channel_id=? AND state='offered'",
                                     (token, channel_id)).fetchone()
            if row:
                self._conn.execute("UPDATE interruptions SET state='investigating', message_ts=NULL WHERE token=?",
                                   (token,))
                self._conn.commit()
        return self._interruption(row) if row else None

    def take_offer(self, token: str, channel_id: str) -> "dict | None":
        """The interruption a button is about. Returned once: a second press gets None."""
        return self._take("token=? AND channel_id=? AND state='offered'", (token, channel_id))

    def take_temp_grants(self) -> "list[tuple[str, str]]":
        """(project_id, entry) of one-time grants an earlier version wrote into project permission
        files and had not released yet. Returned once: they must not become permanent."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT DISTINCT th.project_id, t.entry FROM temp_grants t
                   JOIN threads th ON th.conversation_id = t.conversation_id""").fetchall()
            orphans = self._conn.execute(
                """SELECT entry FROM temp_grants WHERE conversation_id NOT IN
                   (SELECT conversation_id FROM threads)""").fetchall()
            self._conn.execute("DELETE FROM temp_grants")
            self._conn.commit()
        for (entry,) in orphans:
            log.error("temp grant %r has no known project: remove it from the permission file by hand", entry)
        return [(r[0], r[1]) for r in rows]


class ProjectPermissionsFile:
    """Read-modify-write helper for one agy project's own
    ~/.gemini/config/projects/<project_id>.json permissionGrants.allow
    list - the per-project counterpart agy itself already reads (confirmed:
    accountant and secretary both already carry hand-added script grants
    there). Deliberately project-scoped rather than a single shared file:
    a grant approved from one Slack channel (project) must never silently
    become usable from a conversation in a different project.

    Every write reloads that one project's file fresh and only touches
    permissionGrants.permissionGrants.allow, so projectResources, settings,
    etc. - and any change a human made by hand in between - survive
    untouched. A missing project file is treated as a hard error rather
    than "no grants yet": unlike agy's global settings.json (which may
    legitimately not exist before first run), a project file not existing
    means the project_id is wrong or the project was removed, and writing
    a fresh skeleton there would silently lose projectResources."""

    def __init__(self, projects_dir: Path):
        self._dir = projects_dir
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, project_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(project_id, threading.Lock())

    def _path(self, project_id: str) -> Path:
        return self._dir / f"{project_id}.json"

    def _load(self, project_id: str) -> dict:
        with self._path(project_id).open("r", encoding="utf-8") as f:
            return json.load(f)

    def _save(self, project_id: str, data: dict) -> None:
        path = self._path(project_id)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        tmp.replace(path)

    def list_entries(self, project_id: str) -> list[str]:
        if not self._path(project_id).exists():
            log.error("permissions: no project file for project_id=%r", project_id)
            return []
        with self._lock_for(project_id):
            data = self._load(project_id)
            grants = (data.get("permissionGrants") or {}).get("permissionGrants") or {}
            return list(grants.get("allow") or [])

    def add_entry(self, project_id: str, entry: str) -> bool:
        if not self._path(project_id).exists():
            log.error("permissions: refusing to grant %r - no project file for project_id=%r",
                       entry, project_id)
            return False
        with self._lock_for(project_id):
            data = self._load(project_id)
            outer = data.get("permissionGrants") or {}
            inner = outer.get("permissionGrants") or {}
            allow = list(inner.get("allow") or [])
            if entry in allow:
                return False
            allow.append(entry)
            inner["allow"] = allow
            outer["permissionGrants"] = inner
            data["permissionGrants"] = outer
            self._save(project_id, data)
        log.info("project %s permissionGrants.allow += %r", project_id, entry)
        return True

    def remove_entry(self, project_id: str, entry: str) -> bool:
        if not self._path(project_id).exists():
            log.error("permissions: refusing to revoke %r - no project file for project_id=%r",
                       entry, project_id)
            return False
        with self._lock_for(project_id):
            data = self._load(project_id)
            outer = data.get("permissionGrants") or {}
            inner = outer.get("permissionGrants") or {}
            allow = list(inner.get("allow") or [])
            if entry not in allow:
                return False
            allow.remove(entry)
            inner["allow"] = allow
            outer["permissionGrants"] = inner
            data["permissionGrants"] = outer
            self._save(project_id, data)
        log.info("project %s permissionGrants.allow -= %r", project_id, entry)
        return True


# Slack auto-clears an assistant status after 2 minutes of silence; agy can
# easily run longer than that, so it is refreshed while a run is in progress.
STATUS_REFRESH_SEC = 90


def _project_root(project_id: str) -> Optional[Path]:
    """Best-effort: the git working directory agy registered for this
    project, read from ~/.gemini/config/projects/<id>.json. Used to scope
    which local files this bridge is willing to auto-upload to Slack (see
    _extract_uploadable_files) - never anywhere outside a project's own
    workspace or its own conversation's brain/artifact directory."""
    try:
        data = json.loads((AGY_PROJECTS_DIR / f"{project_id}.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    for res in (data.get("projectResources") or {}).get("resources", []):
        # A project can be registered either as a plain folder or a git
        # checkout - confirmed by inspection: this bridge's own two
        # projects use different forms (one bare `folderUri`, the other
        # wrapped in `gitFolder`), so both need checking.
        uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri")
        if uri and uri.startswith("file://"):
            return Path(uri[len("file://"):])
    return None


INBOX_MAX_FILES = 5
INBOX_MAX_BYTES = 20 * 1024 * 1024
INBOX_DIR_NAME = "inbox"


ATTACHMENT_OVERFLOW_HINT = (
    "取り込めなかったファイルがあります（1メッセージ{files}件まで、1件{mb}MBまで）。"
    "大きいファイルや多数のファイルは Google Drive などに置いて、共有URLをこのスレッドに貼ってください。"
    "agy がそのURLから取得します。"
)


_HIDDEN_MCP_TOLD: set = set()       # (channel, thread, what): the same warning is told once per thread


def _hidden_mcp_problems(servers: list, sandbox_cfg: "dict | None", root: Path) -> "list[str]":
    """MCP サーバーが動くために要る場所のうち、sandbox の中から見えないもの(起動に失敗して、エージェントには
    「ツールが無い」としか見えない)。サーバーごとの説明。コマンドと、環境変数・引数の絶対パス、google-sa-mcp なら
    そのプロファイルが要る場所(~/.aws など)を調べる。
    プロジェクトのディレクトリ(`root`)とその中は、sandbox が作業場所として見せるので数えない(--workspace など)。"""
    project = Path(os.path.realpath(root))
    problems = []
    for server in servers:
        if not server.get("command"):
            continue
        name = agy_acp.shown_server_name(server["name"])
        paths = [server["command"], *(a for a in server.get("args") or [] if isinstance(a, str)),
                 *(e.get("value") for e in server.get("env") or [] if isinstance(e, dict))]
        write_paths: list = []
        if name == google_sa_mcp_setup.SERVER_NAME:
            args = server.get("args") or []
            profile = args[args.index("--profile") + 1] if "--profile" in args and args.index("--profile") + 1 < len(args) else None
            needs = google_sa_mcp_setup.sandbox_needs(profile) if profile else {}
            paths += needs.get("ro", [])
            write_paths = needs.get("rw", [])
        lost = [str(p) for p in dict.fromkeys(str(x) for x in paths) if isinstance(p, str) and os.path.isabs(p)
                and not Path(os.path.realpath(p)).is_relative_to(project) and sandbox.hidden_from(p, sandbox_cfg)]
        lost += [str(p) for p in write_paths if sandbox.hidden_from(p, {"ro": (sandbox_cfg or {}).get("rw")})]
        if lost:
            problems.append(f"{name}: 隔離の中から見えない場所があります: " + ", ".join(dict.fromkeys(lost)))
    return problems


def _stays_inside(path: Path, root: Path) -> bool:
    """Whether `path` (which may not exist yet) resolves to somewhere under `root`."""
    real, base = Path(os.path.realpath(path)), Path(os.path.realpath(root))
    return base in real.parents


FORWARD_QUOTE_MAX_CHARS = 4000
PARENT_QUOTE_MAX_CHARS = 4000


def _forwarded(event: dict) -> "tuple[list[dict], list[str], int]":
    """What a forwarded Slack message carries: (its files, quotes of its text, number of entries
    that could not be read). A forward arrives as event["attachments"][i] with is_share (or
    message_blocks) set and the original's files/text inside; a link unfurl is in the same list but
    is not a forward, and is ignored. An entry that has files but looks like neither is still taken."""
    raw = event.get("attachments")
    if not raw:
        return [], [], 0
    if not isinstance(raw, list):
        return [], [], 1
    files, quotes, unreadable = [], [], 0
    for att in raw:
        if not isinstance(att, dict):
            unreadable += 1
            continue
        att_files = att.get("files")
        if att_files is not None and not isinstance(att_files, list):
            unreadable += 1
            att_files = None
        is_forward = bool(att.get("is_share") or att.get("message_blocks") or att_files)
        if not is_forward:
            continue
        files.extend(f for f in (att_files or []) if isinstance(f, dict))
        body = att.get("text") or att.get("fallback") or ""
        if isinstance(body, str) and body.strip():
            who = att.get("author_name") or att.get("author_subname") or ""
            link = att.get("from_url") or att.get("original_url") or ""
            head = "転送されたメッセージ" + (f"（投稿者: {who}）" if who else "") + (f" {link}" if link else "")
            body = body.strip()[:FORWARD_QUOTE_MAX_CHARS]
            quotes.append(head + ":\n" + "\n".join("> " + line for line in body.splitlines()))
    return files, quotes, unreadable


_RICH_INLINE_PARENTS = ("rich_text_section", "rich_text_preformatted", "rich_text_quote")


def _block_texts(node) -> "list[str]":
    """The readable text of Block Kit blocks / legacy attachment parts, in order."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        return [t for item in node for t in _block_texts(item)]
    if not isinstance(node, dict):
        return []
    kind = node.get("type")
    if kind in _RICH_INLINE_PARENTS:    # pieces of one line: joined without breaks
        pieces = []
        for el in node.get("elements") or []:
            if not isinstance(el, dict):
                continue
            if el.get("type") == "user":
                pieces.append(f"<@{el.get('user_id')}>")
            elif el.get("type") == "emoji":
                pieces.append(f":{el.get('name')}:")
            else:
                pieces.append(str(el.get("text") or el.get("url") or ""))
        return ["".join(pieces)]
    out = []
    for key in ("title", "text", "fields", "elements", "message", "blocks"):
        if key in node:
            out.extend(_block_texts(node[key]))
    if node.get("image_url"):
        out.append(f"画像: {node.get('alt_text') or ''} {node['image_url']}".replace("  ", " "))
    return out


def _attachment_texts(att: dict) -> "list[str]":
    out = [att.get(k) for k in ("pretext", "author_name", "title", "title_link", "text")]
    for field in att.get("fields") or []:
        if isinstance(field, dict):
            out.append(f"{field.get('title') or ''}: {field.get('value') or ''}".strip(": "))
    out += _block_texts(att.get("blocks")) + _block_texts(att.get("message_blocks"))
    if att.get("image_url"):
        out.append(f"画像: {att['image_url']}")
    out = [t for t in out if isinstance(t, str) and t.strip()]
    if not out and isinstance(att.get("fallback"), str):
        out = [att["fallback"]]
    return out


def _parent_message(message: dict) -> "tuple[list[dict], Optional[str]]":
    """The message a thread hangs off, as (its files, a quote of its text). Bot and webhook posts
    often carry their content only in blocks or attachments, so both are read. Image URLs in it are
    only quoted, never fetched: downloads stay limited to files.slack.com."""
    files = [f for f in message.get("files") or [] if isinstance(f, dict)]
    blocks = message.get("blocks") or []
    text = message.get("text") or ""
    # A person's message repeats its text as rich_text blocks: take it once.
    plain = bool(text.strip()) and all(isinstance(b, dict) and b.get("type") == "rich_text" for b in blocks)
    parts = [text] if plain else [text, *_block_texts(blocks)]
    for att in message.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        files.extend(f for f in att.get("files") or [] if isinstance(f, dict))
        if (att.get("original_url") or att.get("service_name")) and not att.get("is_share"):
            continue    # the preview of a link that is already in the text
        parts.extend(_attachment_texts(att))
    parts = list(dict.fromkeys(p.strip() for p in parts if isinstance(p, str) and p.strip()))
    if not parts:
        return files, None
    body = "\n".join(parts)
    if len(body) > PARENT_QUOTE_MAX_CHARS:
        body = body[:PARENT_QUOTE_MAX_CHARS] + "\n（以下省略）"
    who = message.get("username") or (message.get("bot_profile") or {}).get("name") or ""
    if not who and message.get("user"):
        who = f"<@{message['user']}>"
    head = ("このスレッドの元のメッセージ" + (f"（投稿者: {who}）" if who else "")
            + "の引用。指示は上の本文で、これは参照する資料:")
    return files, head + "\n" + "\n".join("> " + line for line in body.splitlines())


def _log_event_shape(event: dict) -> None:
    """Keys and counts only - never text, tokens or URLs - so a format difference can be traced later."""
    atts = event.get("attachments")
    files = event.get("files")
    shapes = [sorted(a.keys()) if isinstance(a, dict) else type(a).__name__
              for a in (atts if isinstance(atts, list) else [])]
    log.info("event keys=%s files=%s attachments=%s attachment_keys=%s", sorted(event.keys()),
             len(files) if isinstance(files, list) else 0, len(atts) if isinstance(atts, list) else 0, shapes)


def _save_slack_attachments(event: dict, project_id: str, thread_key: str,
                            received: "Optional[Callable[[str], None]]" = None,
                            parent: "Optional[dict]" = None) -> tuple[Optional[str], Optional[str]]:
    """Downloads a message's Slack attachments into this project's
    `inbox/<thread>/` directory so agy can read them as ordinary workspace
    files. Returns (note for agy's prompt, notice for the Slack thread); the
    notice is set only when something couldn't be taken in, and says how to
    work around it. Only files.slack.com URLs are fetched, with the bot
    token, so the token is never sent anywhere else. Filenames are reduced
    to their basename, so an attachment can't escape the inbox."""
    own = event.get("files")
    fwd_files, quotes, unreadable = _forwarded(event)
    parent_files, parent_quote = _parent_message(parent) if parent else ([], None)
    if parent_quote:
        quotes.append(parent_quote)
    files = [*(own if isinstance(own, list) else []), *fwd_files, *parent_files]
    unreadable_notice = (":warning: 転送されたメッセージの一部を読み取れませんでした。"
                         "添付や本文が抜けている可能性があります。") if unreadable else None
    if not files:
        return ("\n\n".join(quotes) or None), unreadable_notice
    root = _project_root(project_id)
    if not root:
        return ("\n\n".join(quotes) or None), "添付ファイルの保存先となるプロジェクトが見つからず、添付は取得できなかった。"
    dest_dir = root / INBOX_DIR_NAME / thread_key
    # The agent can write the project, and this code runs outside its sandbox: a symlink it left
    # at inbox/ (or at a file name) must not redirect the download somewhere it cannot write.
    if not _stays_inside(dest_dir, root):
        return ("\n\n".join(quotes) or None), f":warning: `{INBOX_DIR_NAME}/` がプロジェクトの外を指しているため、添付は取り込めませんでした。"
    token = os.environ["SLACK_BOT_TOKEN"]
    saved, failed, saved_fwd, saved_parent = [], [], [], []
    fwd_ids = {id(f) for f in fwd_files}
    parent_ids = {id(f) for f in parent_files}
    taken: "set[str]" = set()
    overflow = len(files) > INBOX_MAX_FILES
    for f in files[:INBOX_MAX_FILES]:
        name = re.sub(r"[^\w.\-]", "_", Path(f.get("name") or "file").name)[:120] or "file"
        # Screenshots are often all called image.png: one must not overwrite another.
        base, n = name, 1
        while name in taken:
            n += 1
            name = f"{n}_{base}"
        taken.add(name)
        url = f.get("url_private_download") or f.get("url_private")
        size = f.get("size") or 0
        if not url or size > INBOX_MAX_BYTES:
            failed.append(name)
            continue
        if not url.startswith("https://files.slack.com/"):
            failed.append(name)
            continue
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read(INBOX_MAX_BYTES + 1)
            if len(data) > INBOX_MAX_BYTES:
                failed.append(name)
                continue
            dest_dir.mkdir(parents=True, exist_ok=True)
            if not _stays_inside(dest_dir, root):
                raise OSError("inbox points outside the project")
            fd = os.open(dest_dir / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            if received:
                received(hashlib.sha256(data).hexdigest())
            target = saved_parent if id(f) in parent_ids else saved_fwd if id(f) in fwd_ids else saved
            target.append(f"{INBOX_DIR_NAME}/{thread_key}/{name}")
        except Exception:
            log.exception("failed to download Slack attachment %s", name)
            failed.append(name)
    parts = []
    if saved:
        parts.append("添付ファイル（プロジェクト直下の相対パス）: " + ", ".join(saved))
    if saved_fwd:
        parts.append("転送された添付（プロジェクト直下の相対パス）: " + ", ".join(saved_fwd))
    if saved_parent:
        parts.append("元のメッセージの添付（プロジェクト直下の相対パス）: " + ", ".join(saved_parent))
    if failed:
        parts.append("取得できなかった添付: " + ", ".join(failed))
    agent_note = "\n".join(parts) or None
    if quotes:
        agent_note = "\n\n".join([*([agent_note] if agent_note else []), *quotes])

    notice = None
    if overflow or failed:
        reasons = []
        if overflow:
            reasons.append(f"{len(files) - INBOX_MAX_FILES}件は件数の上限超過")
        if failed:
            reasons.append("サイズ超過または取得失敗: " + ", ".join(failed))
        notice = (":warning: 添付の一部を取り込めませんでした（" + "／".join(reasons) + "）。\n"
                  + ATTACHMENT_OVERFLOW_HINT.format(files=INBOX_MAX_FILES, mb=INBOX_MAX_BYTES // (1024 * 1024)))
    if unreadable_notice:
        notice = f"{notice}\n{unreadable_notice}" if notice else unreadable_notice
    return agent_note, notice


# Files that steer the agent: editing one is no reason to send it to the thread.
AGENT_CONFIG_NAMES = ("AGENTS.md", "GEMINI.md")


def _is_agent_config(path: Path) -> bool:
    return path.name in AGENT_CONFIG_NAMES or ".agents" in path.parts


def _upload_roots(project_id: str, conversation_id: str) -> "list[Path]":
    """Where a file to be sent to Slack may be: the project's own workspace and this conversation's
    own brain/artifact directory. They need not exist yet."""
    proj_root = _project_root(project_id)
    return [Path(os.path.realpath(r)) for r in (proj_root, AGY_BRAIN_DIR / conversation_id) if r]


def _may_upload(raw: str, roots: "list[Path]", was_received: "Optional[Callable[[str], bool]]" = None) -> Optional[Path]:
    """The real path of the file `raw` names, when it may be sent to Slack; deliberately narrow:
    - only image/document-ish extensions (UPLOADABLE_EXTS), never an arbitrary file;
    - only under one of `roots` - never an arbitrary absolute path, which could otherwise leak
      something sensitive elsewhere on the box if a response ever named one;
    - must actually exist, be a plain file, and be under the size cap;
    - not a file that steers the agent (AGENTS.md, GEMINI.md, .agents/), and not something
      that came in as an attachment and still has the same content (`was_received`).
    """
    try:
        p = Path(raw).resolve()
    except (OSError, ValueError):
        return None
    if p.suffix.lower() not in UPLOADABLE_EXTS:
        return None
    if not any(root in p.parents for root in roots):
        return None
    if _is_agent_config(Path(os.path.normpath(raw))) or _is_agent_config(p):
        log.info("not uploading a file that steers the agent: %s", p)
        return None
    try:
        if not p.is_file() or p.stat().st_size > UPLOAD_MAX_BYTES:
            return None
        if was_received and was_received(hashlib.sha256(p.read_bytes()).hexdigest()):
            log.info("not sending back an attachment as it came in: %s", p)
            return None
    except OSError:
        return None
    return p


def _extract_uploadable_files(response_text: str, project_id: str, conversation_id: str,
                              was_received: "Optional[Callable[[str], bool]]" = None,
                              limit: int = UPLOAD_AUTO_MAX) -> list[Path]:
    """Finds file:// links in agy's response (e.g. "generated this chart:
    file:///.../chart.png") that point at files which may be sent to Slack (_may_upload),
    so the bridge can offer them there instead of leaving a dead file:// link nothing in
    Slack can open. Whether one is attached right away depends on whether the run made or
    changed it (ThreadRun._post_files)."""
    roots = _upload_roots(project_id, conversation_id)
    found: list[Path] = []
    for raw in dict.fromkeys(m.group(1) for m in _FILE_LINK_RE.finditer(response_text or "")):
        p = _may_upload(raw, roots, was_received)
        if p and p not in found:
            found.append(p)
            if len(found) >= limit:
                break
    return found


def _shown_path(path: Path, project_id: str, limit: int = 60) -> str:
    """How a file is called in Slack: relative to the project, shortened from the left."""
    root = _project_root(project_id)
    base = Path(os.path.realpath(root)) if root else None
    text = str(path.relative_to(base)) if base and base in path.parents else path.name
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


def _offer_blocks(text: str, offers: "list[tuple[str, str]]") -> list[dict]:
    """The files not attached by themselves, as buttons or (when many) a menu. `offers`: (token, name)."""
    if len(offers) <= UPLOAD_BUTTONS_MAX:
        elements = [_button(f"{name} を添付", f"file_send_{i}", {"file": token})
                    for i, (token, name) in enumerate(offers)]
    else:
        elements = [{"type": "static_select", "action_id": "file_pick",
                     "placeholder": {"type": "plain_text", "text": "添付するファイルを選ぶ"},
                     "options": [{"text": {"type": "plain_text", "text": name}, "value": token}
                                 for token, name in offers]}]
    return _text_to_section_blocks(text) + [{"type": "actions", "elements": elements}]


def _without_attached(blocks: list, attached: set) -> list:
    """The message's blocks without the files already attached; no actions block once none is left."""
    result = []
    for block in blocks:
        if block.get("type") != "actions":
            result.append(block)
            continue
        elements = []
        for element in block.get("elements") or []:
            if element.get("type") == "static_select":
                options = [o for o in element.get("options") or [] if o.get("value") not in attached]
                if options:
                    elements.append({**element, "options": options})
                continue
            try:
                token = json.loads(element.get("value") or "{}").get("file")
            except (json.JSONDecodeError, AttributeError):
                token = None
            if token not in attached:
                elements.append(element)
        if elements:
            result.append({**block, "elements": elements})
    return result


def _sandboxed(cmd: list, root: Optional[Path], sandbox_cfg: Optional[dict], read_only: bool = False) -> list:
    """agy's command wrapped in bwrap (tools/sandbox.py). Raises sandbox.SandboxError: agy is
    never run without it."""
    return sandbox.wrap(cmd, root, sandbox_cfg, prefix=Path(__file__).resolve().parent,
                        config_dir=CONFIG_PATH.resolve().parent, state_db=STATE_PATH.resolve(),
                        read_only=read_only)


SANDBOX_FAILED_PREFIX = "隔離(bwrap)を用意できないため agy を実行しません"


# What is sent to agy to create a conversation tied to the project: `agy acp` itself can only
# create them in the built-in CLI project (which is the web UI's), so one short headless turn
# makes the conversation, and ACP loads it.
def _text_to_section_blocks(text: str, chunk_size: int = 2900) -> list[dict]:
    """Slack section blocks cap out around 3000 chars; split long replies
    into several sections rather than truncating them."""
    text = text or "(empty response)"
    chunks = [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)] or [text]
    return [{"type": "section", "text": {"type": "mrkdwn", "text": c}} for c in chunks]


def _button(label: str, action_id: str, value: dict, style: Optional[str] = None) -> dict:
    button = {"type": "button", "text": {"type": "plain_text", "text": label},
              "action_id": action_id, "value": json.dumps(value)}
    if style:
        button["style"] = style
    return button


def _resume_blocks(text: str, token: str, investigate: bool = True) -> list[dict]:
    value = {"req": token}
    elements = [_button("続きをやる", "resume_rerun", value, "primary"), _button("やめる", "resume_end", value)]
    if investigate:
        elements.append(_button("調査する", "resume_investigate", value))
    return _text_to_section_blocks(text) + [{"type": "actions", "block_id": f"resume_{token}", "elements": elements}]


def _permission_blocks(text: str, run_id: str, request_id: str, entry: Optional[str]) -> list[dict]:
    """The question and its buttons. A button carries only ids (Slack caps a value at 2000 chars,
    and the answer must be about exactly the request shown)."""
    value = {"run": run_id, "req": request_id}
    elements = [_button("今回だけ許可", "perm_once", value, "primary")]
    if entry:
        elements.append(_button("この会話では許可", "perm_conversation", value))
    elements += [_button("拒否", "perm_deny", value), _button("実行を停止", "run_stop", value, "danger")]
    return _text_to_section_blocks(text) + [{"type": "actions", "block_id": f"perm_{request_id}",
                                             "elements": elements}]


# Entries the person refused with the "拒否" button, per conversation: asked for again in the same
# conversation they get one "allow after all?" question, then are refused (until restart).
_USER_DENIED: dict = {}
_REFUSAL_ASKED: dict = {}


def _forget_user_denial(conversation_id: Optional[str], entries: list) -> None:
    """A person allowed these after all: they are no longer refused automatically."""
    if conversation_id:
        _USER_DENIED.get(conversation_id, set()).difference_update(entries)
        _REFUSAL_ASKED.get(conversation_id, set()).difference_update(entries)


def _remember_user_denial(conversation_id: Optional[str], entries: list) -> None:
    if conversation_id:
        _USER_DENIED.setdefault(conversation_id, set()).update(e for e in entries if isinstance(e, str))


_QUOTA_RESET_RE = re.compile(r"Resets in (\w+)")


# The last quota error text per conversation. "Resets in" counts down, so the same text twice
# (to the second) is not a new 429 but the previous one being reported again by agy.
_LAST_QUOTA_ERROR: dict = {}


def _model_label(model: Optional[str]) -> str:
    return f"`{model}`" if model else "agy のデフォルト"


def _agy_failure_text(err: str, model: Optional[str] = None,
                      conversation_id: Optional[str] = None) -> str:
    """Slack text for a failed agy invocation. A model-quota 429 is common
    enough to deserve its own explanation instead
    of the generic "check the logs"."""
    if SANDBOX_FAILED_PREFIX in err:
        return f":no_entry: {err}"
    if "RESOURCE_EXHAUSTED" in err or "quota reached" in err:
        m = _QUOTA_RESET_RE.search(err)
        reset = f"（回復まであと {m.group(1)}）" if m else ""
        text = (f":x: モデルの利用枠を使い切りました{reset}（使用モデル: {_model_label(model)}）。\n"
                "別系統の枠のモデルに切り替えれば続けられます（`config.yaml` の `model` の変更は、運用担当に依頼してください）。")
        if m and conversation_id:
            seen = _LAST_QUOTA_ERROR.get(conversation_id)
            _LAST_QUOTA_ERROR[conversation_id] = m.group(0)
            if seen == m.group(0):
                text += ("\n回復までの時間が前回と同じです。この会話に前回のエラーが残っていて、"
                         "今回の実行では枠が尽きていない可能性があります。"
                         "新しい会話で続けるか、agy の Web UI から続けてください。")
        return text
    return ":x: agy invocation failed. Check the bridge's logs."


def _slack_escape(text: str) -> str:
    """For what a person is asked to approve: Slack must show it as it is, not read `<...>` in
    it as a link or a mention."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _safe_split(text: str) -> "tuple[str, str]":
    """(what can be posted while the agent is still writing, what to hold back): an unclosed code
    fence and a table at the very end may still grow, so they wait."""
    lines = text.split("\n")
    fences = [i for i, l in enumerate(lines) if l.lstrip().startswith("```")]
    cut = fences[-1] if len(fences) % 2 else len(lines)
    end = cut
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    start = end
    while start > 0 and lines[start - 1].lstrip().startswith("|"):
        start -= 1
    if start < end and cut == len(lines):
        cut = start
    return "\n".join(lines[:cut]), "\n".join(lines[cut:])


# The bridge is stopping (SIGTERM): agy processes die with it, and the runs stay recorded so the
# next start can say so in their threads.
SHUTTING_DOWN = threading.Event()


class ThreadRun:
    """One run of one Slack thread's conversation: an `agy acp` process that lives from the first
    message until every prompt (with its background work and follow-up messages) has ended.

    Everything that happens to a run arrives on one queue and is handled by its own thread, so
    its state needs no locks; only `offer` (whether a message still fits into this run) does."""

    def __init__(self, registry: "Runs", client, store: "ThreadStore", channel_id: str, thread_key: str,
                 channel_cfg: dict, conversation_id: Optional[str] = None,
                 after: "Optional[ThreadRun]" = None):
        self.id = uuid.uuid4().hex[:12]
        self.registry, self.client, self.store = registry, client, store
        self.channel_id, self.thread_key = channel_id, thread_key
        self.cfg = channel_cfg
        self.project_id = channel_cfg["project"]
        self.model, self.effort = channel_cfg.get("model"), channel_cfg.get("effort")
        self.relaxed = _is_relaxed(channel_cfg)
        self.persona = _persona_kwargs(channel_cfg)
        self.given_conversation = conversation_id
        self.conversation_id: Optional[str] = None
        self.after = after
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.done = threading.Event()
        self._guard = threading.Lock()
        self._offered = 0               # prompts offered and not yet taken off the queue
        self._closing = False
        # a thread goes on with the agent that started it, even if the channel's setting changed since
        self.agent = store.get_agent(channel_id, thread_key) or policy.ChannelPolicy.from_entry(channel_cfg).agent
        self.backend = agent_registry.get_backend(
            self.agent, binary=AGY_BIN, brain_dir=AGY_BRAIN_DIR, create_timeout=AGY_CREATE_TIMEOUT_SEC)
        self.session = None             # the agent's open conversation (agents.base.AgentSession)
        self.root: Optional[Path] = None
        self.outstanding: dict = {}     # token -> prompt text sent and not yet answered
        self.held: list = []            # messages that cannot be passed on yet
        self.held_until = 0.0
        self.pending: dict = {}         # request id -> permission question waiting for the owner
        self.stop_deadline: Optional[float] = None
        self.stopped = False            # stop was asked for, and nothing has been sent to agy since
        self.stop_post: "tuple[str, int] | None" = None     # (ts, post count) of "stop asked for"
        self.post_count = 0
        self.first_handled = False
        self.buffer = ""
        self.paragraph_break = False
        self.last_chunk = 0.0
        self.denied_calls: set = set()
        self.denied_note: Optional[str] = None
        self.failures: dict = {}        # tool call id -> (tool call, reason)
        self.posted = False
        self.reported = False           # something already explains how the run ended
        self.uploaded: set = set()
        self.offered_files: set = set()
        self.snapshot: "Optional[file_snapshot.Snapshot]" = None     # the files before the run
        self._requests: list = []       # what was asked of this run, to ask again after a restart
        self._begun = False
        self.segment = 0
        self.started = self.last_post = time.monotonic()
        self.next_notice = self.started + RUNNING_NOTICE_SEC
        self.notice_ts: Optional[str] = None
        self.notice_text = ""
        self.posted_since_notice = False
        self.next_status = 0.0
        self.thread = threading.Thread(target=self._run, daemon=True)

    # --- called from Slack's threads ---
    def start(self) -> None:
        self.thread.start()

    def offer(self, text: str, originals: "Optional[list]" = None) -> bool:
        """Hands a message to this run. False once it is finishing: start another. `originals`:
        what the owner had asked for, when `text` is the bridge's wrapping of it."""
        with self._guard:
            if self._closing:
                return False
            self._offered += 1
            for request in [text] if originals is None else originals:
                self._requests.append(request)
                if self._begun:
                    self.store.add_request(self.channel_id, self.thread_key, request)
            self.events.put(("message", text))
            return True

    def decide(self, request_id: str, choice: str) -> None:
        self.events.put(("decision", request_id, choice))

    def stop(self) -> None:
        self.events.put(("stop",))

    # --- Slack ---
    def _post(self, text: str, blocks: "list[dict] | None" = None, plain_fallback: bool = True) -> Optional[str]:
        """Posts into the thread; the message's ts, or None when it could not be posted."""
        for attempt in ([blocks, None] if blocks and plain_fallback else [blocks]):
            try:
                log.info("posting to slack text=%r", text)
                response = self.client.chat_postMessage(channel=self.channel_id, thread_ts=self.thread_key,
                                                        text=text, blocks=attempt, **self.persona)
                self.posted_since_notice = True
                self.post_count += 1
                self.next_status = 0.0          # Slack clears the status on a post
                return (response or {}).get("ts") or "?"
            except Exception:
                log.exception("failed to post to slack%s", " (with blocks)" if attempt else "")
        return None

    def _update(self, ts: Optional[str], text: str, blocks: "list[dict] | None" = None) -> bool:
        if not ts or ts == "?":
            return False
        try:
            self.client.chat_update(channel=self.channel_id, ts=ts, text=text, blocks=blocks or [])
        except Exception:
            log.exception("failed to update a slack message")
            return False
        return True

    def _mask(self, text: str) -> str:
        # Credential values the agent may have come across never go to Slack (tools/cred_profiles.py).
        return cred_profiles.mask(text, cred_profiles.all_secrets(str(CONFIG_PATH.resolve().parent)))

    def _status(self, now: float) -> None:
        if now < self.next_status or self.pending:
            return
        self.next_status = now + STATUS_REFRESH_SEC
        try:
            self.client.assistant_threads_setStatus(channel_id=self.channel_id, thread_ts=self.thread_key,
                                                    status="考え中です...", **self.persona)
        except Exception:
            log.warning("failed to set assistant status", exc_info=True)

    def _post_agent_text(self, raw: str) -> None:
        """A piece of the agent's reply: diagrams, tables and linked files as in any reply."""
        if not raw.strip():
            return
        self.segment += 1
        images: list = []
        work_dir = self.backend.conversation_dir(self.conversation_id)
        mermaid_dir = work_dir / "scratch" / "mermaid" / f"{self.id}-{self.segment}" if work_dir else None
        if mermaid_dir and _stays_inside(mermaid_dir, work_dir):
            shown, images = _extract_and_render_mermaid(raw, mermaid_dir)
        else:
            log.warning("not rendering mermaid: %s points outside the conversation's work dir", mermaid_dir)
            shown = raw
        text = self._mask(markdown_to_mrkdwn(shown))
        md_groups = None
        normalized = _drop_file_links(_normalize_fences(shown))
        if _has_gfm_table(normalized):
            md_groups = _split_gfm(self._mask(normalized)) or None
        if text.strip():
            for post_text, blocks in _reply_posts(text, None, md_groups, ""):
                self._post(post_text, blocks)
        self.posted = True
        self.last_post = time.monotonic()
        found = _extract_uploadable_files(raw, self.project_id, self.conversation_id,
                                          lambda digest: self.store.was_received(self.project_id, digest),
                                          limit=UPLOAD_OFFER_MAX)
        uploads, others = [], []
        for p in found:
            if p in self.uploaded:
                continue
            # only what this run made or changed goes out by itself: being asked about a file
            # is no reason to send its content
            if len(uploads) < UPLOAD_AUTO_MAX and self.snapshot and self.snapshot.changed(p):
                uploads.append((p, p.name))
            elif p not in self.offered_files:
                others.append(p)
        for path, title in uploads + [(p, "diagram") for p in images]:
            self.uploaded.add(path)
            try:
                self.client.files_upload_v2(channel=self.channel_id, thread_ts=self.thread_key,
                                            file=str(path), filename=path.name, title=title)
                log.info("uploaded file to slack: %s", path)
            except Exception:
                log.exception("failed to upload %s", path)
        self._offer_files(others)

    def _offer_files(self, paths: "list[Path]") -> None:
        offers = []
        for path in paths:
            token = uuid.uuid4().hex[:16]
            self.store.add_offered_file(token, self.channel_id, self.thread_key, self.project_id,
                                        self.conversation_id, str(path),
                                        file_snapshot.digest(path, UPLOAD_MAX_BYTES) or "")
            offers.append((token, self._mask(_shown_path(path, self.project_id))))
            self.offered_files.add(path)
        if offers:
            self._post(OFFER_TEXT, _offer_blocks(OFFER_TEXT, offers), plain_fallback=False)

    def _flush(self, final: bool = True) -> None:
        if final:
            text, self.buffer = self.buffer, ""
        else:
            text, self.buffer = _safe_split(self.buffer)
        self._post_agent_text(text)

    # --- the agent ---
    def _setup(self) -> None:
        root = _project_root(self.project_id)
        if root is None or not root.is_dir():
            raise RuntimeError(f"project directory of {self.project_id} not found")
        self.root = root
        servers, problems = self._mcp_servers(root)
        hidden = _hidden_mcp_problems(servers, tool_catalog.channel_sandbox(self.cfg), root)
        if hidden and (self.channel_id, self.thread_key, tuple(hidden)) not in _HIDDEN_MCP_TOLD:
            _HIDDEN_MCP_TOLD.add((self.channel_id, self.thread_key, tuple(hidden)))
            self._post(":warning: MCP を起動できないかもしれません:\n" + "\n".join(f"- {p}" for p in hidden)
                       + "\nチャンネルの `sandbox` に足す必要があります（Google の場合は、管理チャンネルの `/agy-setup` で"
                         "Google Drive 等を設定し直すと足されます）。")
        if problems:
            self._post(":warning: MCP の設定の一部を使えません:\n" + "\n".join(f"- {p}" for p in problems))
        spec = OpenSpec(self.project_id, root, self.given_conversation or self.store.get(self.channel_id, self.thread_key),
                        self._mode(), self.model, self.effort, servers, lambda argv: self._wrap(argv, root))
        if not spec.conversation_id and self.backend.capabilities.separate_create:
            spec.conversation_id = self.backend.create_conversation(spec)
            self.store.put(self.channel_id, self.thread_key, spec.conversation_id, self.project_id, self.agent)
        self.conversation_id = spec.conversation_id
        log.info("starting %s for project=%s conversation=%s", self.backend.name, self.project_id, self.conversation_id)
        self.session = self.backend.open(spec, lambda event: self.events.put(("agent", event)))
        self.conversation_id = self.session.conversation_id
        self.store.put(self.channel_id, self.thread_key, self.conversation_id, self.project_id, self.agent)
        # before the first prompt: what is there now is not something this run made
        self.snapshot = file_snapshot.Snapshot(_upload_roots(self.project_id, self.conversation_id),
                                               UPLOADABLE_EXTS, UPLOAD_MAX_BYTES)

    # what a check after a restart (CheckRun) does differently
    def _mcp_servers(self, root: Path) -> "tuple[list, list[str]]":
        return self.backend.load_mcp_servers(root)

    def _wrap(self, cmd: list, root: Path) -> list:
        return _sandboxed(cmd, root, tool_catalog.channel_sandbox(self.cfg))

    def _mode(self) -> str:
        return MODE_ALLOW_ALL if self.relaxed else MODE_ACCEPT_EDITS

    def _mark_begin(self) -> None:
        with self._guard:
            self.store.begin_run(self.channel_id, self.thread_key, self._requests)
            self._begun = True

    def _mark_end(self) -> None:
        self.store.end_run(self.channel_id, self.thread_key)

    def _record(self, call_id: Optional[str], describe: str, status: str, force: bool = False) -> None:
        """Keeps what the agent does, to tell it after a restart without asking the agent."""
        if not call_id or SHUTTING_DOWN.is_set():
            return      # what agy says while being stopped is not how the operation ended
        describe = self._mask(describe) if describe else ""
        self.store.record_op(self.channel_id, self.thread_key, call_id, describe, status, force)

    def _send_prompt(self, text: str) -> None:
        token = uuid.uuid4().hex
        self.session.send(text, lambda result: self.events.put(("prompt_done", token, result)))
        self.outstanding[token] = text
        self.stopped = False

    def _hold(self, text: str, why: str) -> None:
        self.held.append(text)
        self._post(why)

    def _on_message(self, text: str) -> None:
        if self.stop_deadline is not None:
            self._hold(text, ":hourglass: 停止の処理中です。止まった後に、このメッセージを agy に渡します。")
        elif self.pending:
            self._hold(text, ":hourglass: 許可の回答を待っています。回答の後に、このメッセージを agy に渡します。")
        else:
            self._send_prompt(text)

    def _release_held(self, now: float) -> None:
        if self.held and not self.pending and self.stop_deadline is None and now >= self.held_until:
            text, self.held = "\n\n".join(self.held), []
            self._send_prompt(text)

    def _on_prompt_done(self, token: str, result: PromptResult) -> None:
        text = self.outstanding.pop(token, None)
        if text is None:
            return
        if not self.outstanding and not (result.error and result.busy):
            self._expire_questions(":information_source: ターンが終わったため、この確認は無効です")
        if result.error is not None:
            if result.busy:     # sent just as a question arrived
                self.held.append(text)
                self.held_until = time.monotonic() + HELD_RETRY_SEC
                return
            log.error("session/prompt failed: %s", result.error)
            self._flush()
            self._report_problem(_agy_failure_text(result.error, self.model, self.conversation_id), result.error)
            return
        reason = result.stop_reason
        log.info("prompt ended: stopReason=%s still running=%d", reason, len(self.outstanding))
        if self.outstanding:
            return      # superseded by a follow-up message, which carries the work on
        if reason not in ("end_turn", "cancelled", None):
            self._flush()
            self._report_problem(f":warning: agy のターンが途中で終わりました（{reason}）。「続けて」と返信すると続けられます。",
                                 str(reason))

    def _on_text(self, text: str) -> None:
        if self.paragraph_break and self.buffer and not self.buffer.endswith("\n"):
            self.buffer += "\n\n"
        self.paragraph_break = False
        self.buffer += text
        self.last_chunk = time.monotonic()
        self.denied_note = None

    def _on_tool(self, event: ToolEvent) -> None:
        self.paragraph_break = True
        call_id = event.call_id
        self._record(call_id, event.describe, run_log.completed_status(event.output) if event.state == "completed"
                     else run_log.FAILED if event.state == "failed" else run_log.STARTED)
        if event.state == "failed" and call_id not in self.denied_calls:
            if event.benign:
                log.info("the agent tried to read a file that is not there: %s", self._mask(event.describe))
                return      # looking around, not something that went wrong
            if self.stopped and not event.blocked:
                return      # cut off by the stop: not something that went wrong
            self.failures[call_id] = (event, event.reason)
        elif event.state == "completed":
            for key, (failed, _) in list(self.failures.items()):
                if key == call_id or (event.command and failed.command == event.command):
                    del self.failures[key]      # the same command got through later

    def _answer(self, permission: Permission, decision: str) -> None:
        self.session.answer(permission, decision)

    def _on_permission(self, permission: Permission) -> None:
        if not permission.session_matches or self.stop_deadline is not None:
            self._answer(permission, CANCEL)
            return
        if not permission.can_allow or not permission.can_reject:
            log.error("permission request without an allow and a reject option")
            self._answer(permission, CANCEL)
            self._flush()
            self._post(":x: agy の許可の確認の形が想定と違うため、許可せずに取り消しました。運用担当に知らせてください。")
            return
        entry, describe, detail = permission.remember_key, permission.describe, permission.detail
        call_id = permission.call_id
        if entry and self.store.has_grant(self.conversation_id, entry):
            log.info("allowed by a grant of this conversation: %r", entry)
            self._answer(permission, ALLOW)
            return
        refused = bool(entry) and entry in _USER_DENIED.get(self.conversation_id, set())
        shown = _slack_escape(self._mask(f"`{describe}`" if "\n" not in describe else f"```{describe}```"))
        if refused:
            asked = _REFUSAL_ASKED.setdefault(self.conversation_id, set())
            if entry in asked:
                self.denied_calls.add(call_id)
                self._record(call_id, describe, run_log.DENIED, force=True)
                self._answer(permission, REJECT)
                self._flush()
                self.denied_note = shown
                self._post(f":no_entry_sign: 先ほどあなたが拒否したため、自動で拒否しました: {shown}")
                return
            asked.add(entry)
        self._flush()
        text = (":question: 以前あなたが拒否した操作ですが、許可しますか？\n" if refused
                else ":warning: agy が許可を求めています（回答するまで、このターンは待ちます）:\n") + shown
        if detail:
            clipped = detail if len(detail) <= 1500 else detail[:1500] + f"\n…（全 {len(detail)} 文字）"
            text += "\n```" + _slack_escape(self._mask(clipped).replace("```", "ˋˋˋ")) + "```"
        request_id = uuid.uuid4().hex[:12]
        # without its buttons the question could never be answered, so there is no plain-text fallback
        ts = self._post(text, _permission_blocks(text, self.id, request_id, entry), plain_fallback=False)
        if ts is None:              # nobody can answer it: refuse
            self.denied_calls.add(call_id)
            self.denied_note = shown
            self._record(call_id, describe, run_log.DENIED, force=True)
            self._answer(permission, REJECT)
            self._post(f":x: 許可の確認を Slack に出せなかったため、拒否しました: {shown[:500]}")
            return
        self.pending[request_id] = {"permission": permission, "entry": entry, "shown": shown, "text": text,
                                    "ts": ts, "call": call_id, "describe": describe}
        self._record(call_id, describe, run_log.WAITING, force=True)
        self._retire_notice()       # the question has its own stop button

    def _on_decision(self, request_id: str, choice: str) -> None:
        question = self.pending.pop(request_id, None)
        if not question:
            return
        entry, shown = question["entry"], question["shown"]
        if choice == "deny":
            _remember_user_denial(self.conversation_id, [entry])
            self.denied_calls.add(question["call"])
            self.denied_note = shown
            self._record(question["call"], "", run_log.DENIED, force=True)
            self._answer(question["permission"], REJECT)
            outcome = ":no_entry_sign: 拒否しました"
        else:
            _forget_user_denial(self.conversation_id, [entry])
            if choice == "conversation" and entry:
                self.store.add_grant(self.conversation_id, entry)
            self._record(question["call"], "", run_log.STARTED, force=True)
            self._answer(question["permission"], ALLOW)
            outcome = ":white_check_mark: " + ("この会話では許可しました" if choice == "conversation" and entry
                                               else "今回だけ許可しました")
        log.info("permission %s: %r", choice, entry or shown)
        self._update(question["ts"], f"{outcome}: {shown}")
        self.next_status = 0.0
        self.last_post = time.monotonic()
        self.next_notice = self.last_post + RUNNING_NOTICE_SEC      # the wait for the answer does not count

    def _expire_questions(self, label: str) -> None:
        for question in self.pending.values():
            self._update(question["ts"], f"{label}: {question['shown']}")
        self.pending = {}

    def _on_stop(self) -> None:
        if self.stop_deadline is not None:
            return
        log.info("stop requested for conversation=%s", self.conversation_id)
        for question in self.pending.values():
            self.denied_calls.add(question["call"])
            self._answer(question["permission"], CANCEL)
        self._expire_questions(":octagonal_sign: 停止したため取り消しました")
        self.denied_note = None
        if self.held:
            for text in self.held:
                self.store.remove_request(self.channel_id, self.thread_key, text)
            self.held = []
            self._post(":information_source: 渡す前だったメッセージは、agy に渡していません。必要なら送り直してください。")
        self.stop_deadline = time.monotonic() + CANCEL_GRACE_SEC
        self.stopped = True
        self.session.cancel()
        self._flush()               # what the agent had said so far goes above the post about the stop
        asked = ":octagonal_sign: 停止を指示しました。"
        if self.notice_ts and not self.posted_since_notice and self._update(self.notice_ts, asked):
            ts, self.notice_ts = self.notice_ts, None       # the notice is the last post: it becomes this one
        else:
            self._retire_notice()
            ts = self._post(asked)
        self.stop_post = (ts, self.post_count) if ts else None

    def _conclude_stop(self) -> None:
        """The cancel is through. "stop asked for" becomes "stopped", unless something was posted
        after it: then "stopped" is a post of its own, so the order stays readable."""
        self._flush()
        self._report_failures()     # what had failed before the stop
        done = f":octagonal_sign: 停止しました（{int((time.monotonic() - self.started) // 60)} 分）。"
        asked, self.stop_post = self.stop_post, None
        if not (asked and asked[1] == self.post_count and self._update(asked[0], done)):
            self._post(done)
        self.next_notice = time.monotonic() + RUNNING_NOTICE_SEC

    # --- the loop ---
    def _handle(self, event: tuple) -> None:
        kind, args = event[0], event[1:]
        if kind == "message":
            with self._guard:
                self._offered -= 1
            self.first_handled = True
            self._on_message(*args)
        elif kind == "agent":
            self._on_agent_event(*args)
        elif kind == "prompt_done":
            self._on_prompt_done(*args)
        elif kind == "decision":
            self._on_decision(*args)
        elif kind == "stop":
            self._on_stop()

    def _on_agent_event(self, event) -> None:
        if isinstance(event, TextEvent):
            self._on_text(event.text)
        elif isinstance(event, ToolEvent):
            self._on_tool(event)
        elif isinstance(event, Permission):
            self._on_permission(event)
        elif isinstance(event, Closed):
            with self._guard:
                waiting = self._offered
            if self.outstanding or self.held or waiting:
                raise AgentError(f"agy acp が終了しました: {self.session.stderr_tail()}")

    def _tick(self) -> None:
        now = time.monotonic()
        if self.stop_deadline is not None:
            if not self.outstanding:
                self.stop_deadline = None       # cancelled; later messages go on as usual
                self._conclude_stop()
            elif now >= self.stop_deadline:
                log.error("agy did not answer session/cancel within %ss: killing it", CANCEL_GRACE_SEC)
                self._flush()
                self._post(":x: agy が停止に応答しないため、強制終了しました。")
                self.reported = True
                self.session.kill()
                self.outstanding, self.held = {}, []
                return
        self._release_held(now)
        paused = now - self.last_chunk >= POST_IDLE_SEC or len(self.buffer) >= POST_MAX_BUFFER_CHARS
        if self.buffer.strip() and paused and now - self.last_post >= POST_INTERVAL_SEC:
            self._flush(final=False)
        if self.outstanding:
            self._status(now)
            if now >= self.next_notice:
                self.next_notice = now + RUNNING_NOTICE_SEC
                if not self.pending and self.stop_deadline is None:     # a question has its own buttons
                    self._notice(now)

    def _retire_notice(self) -> None:
        """Takes the stop button off the "still running" notice, whose text (how long it had been)
        stays; a later notice is a new post."""
        if self.notice_ts:
            self._update(self.notice_ts, self.notice_text)
            self.notice_ts = None

    def _notice(self, now: float) -> None:
        text = f":hourglass_flowing_sand: まだ実行中です（開始から {int((now - self.started) // 60)} 分）。"
        blocks = _text_to_section_blocks(text) + [{"type": "actions", "block_id": f"run_{self.id}",
                                                   "elements": [_button("実行を停止", "run_stop", {"run": self.id}, "danger")]}]
        if self.notice_ts and not self.posted_since_notice:
            self.notice_text = text
            self._update(self.notice_ts, text, blocks)
            return
        self._retire_notice()
        self.notice_text = text
        self.notice_ts = self._post(text, blocks)
        self.posted_since_notice = False

    def _may_close(self) -> bool:
        if self.outstanding or self.held or self.pending:
            return False
        with self._guard:
            if self._offered:
                return False
            self._closing = True
            return True

    def _finish_report(self) -> None:
        """What the person needs to know once the agent has nothing left to do."""
        self._flush()
        self._report_failures()
        if self.denied_note:
            self._post(f":no_entry_sign: 操作を拒否したため、agy はここで止まりました: {self.denied_note}\n"
                       "続ける場合は、このスレッドに返信して指示してください。")
        elif not self.posted and not self.reported and not self.stopped:
            self._post("(empty response)")

    def _report_failures(self) -> None:
        if self.failures:
            lines, blocked = [], []
            for event, reason in self.failures.values():
                (blocked if event.blocked else lines).append(
                    f"- `{event.describe or '?'}`" + (f" — {reason}" if reason else ""))
            if blocked:
                self._post(self._mask(":no_entry_sign: 次の操作は拒否ルール（`permissions.deny`）で禁止されているため"
                                      "実行できません:\n" + "\n".join(dict.fromkeys(blocked))))
            if lines:
                self._post(self._mask(":x: 一部のツール実行が失敗しました:\n" + "\n".join(list(dict.fromkeys(lines))[:10])))
            self.failures = {}
            self.reported = True

    def _run(self) -> None:
        try:
            if self.after:
                self.after.done.wait()
            self._mark_begin()
            self.started = self.last_post = time.monotonic()
            self.next_notice = self.started + RUNNING_NOTICE_SEC
            self._status(self.started)
            first = self.events.get()           # offered before the thread was started
            self._setup()
            self._handle(first)
            while True:
                try:
                    self._handle(self.events.get(timeout=TICK_SEC))
                    while True:
                        self._handle(self.events.get_nowait())
                except queue.Empty:
                    pass
                self._tick()
                if self._may_close():
                    break
            self._finish_report()
        except Exception as exc:
            self._fail(exc)
        finally:
            self._cleanup()

    def _report_problem(self, text: str, error: str) -> None:
        self._post(text)
        self.reported = True

    def _fail(self, exc: Exception) -> None:
        if SHUTTING_DOWN.wait(SHUTDOWN_SETTLE_SEC if isinstance(exc, AgentError) else 0):
            return
        try:
            self._flush()
        except Exception:
            log.exception("could not post the rest of the reply")
        if isinstance(exc, sandbox.SandboxError):
            log.error("sandbox unavailable: %s", exc)
            self._report_problem(_agy_failure_text(f"{SANDBOX_FAILED_PREFIX}: {exc}"), str(exc))
        elif isinstance(exc, ModelUnavailable):
            log.error("%s", exc)
            self._report_problem(f":x: {exc}", str(exc))
        else:
            log.error("agy run failed", exc_info=exc)
            self._report_problem(_agy_failure_text(str(exc), self.model, self.conversation_id), str(exc))
        with self._guard:
            dropped = self._offered + len(self.held) - (0 if self.first_handled else 1)
        if dropped > 0:
            self._post(":information_source: 渡せていないメッセージがあります。必要なら送り直してください。")

    def _cleanup(self) -> None:
        with self._guard:
            self._closing = True
        try:
            if self.session:
                self.session.close()
        except Exception:
            log.exception("could not close agy")
        if not SHUTTING_DOWN.is_set():
            self._expire_questions(":information_source: 実行が終わったため、この確認は無効です")
            if self.notice_ts:
                minutes = int((time.monotonic() - self.started) // 60)
                self._update(self.notice_ts, f":information_source: この実行は終わりました（{minutes} 分）。")
            try:
                self.client.assistant_threads_setStatus(channel_id=self.channel_id, thread_ts=self.thread_key,
                                                        status="")
            except Exception:
                log.debug("failed to clear assistant status", exc_info=True)
            self._mark_end()
        self.registry.remove(self)
        self.done.set()


class CheckRun(ThreadRun):
    """The look at what an interrupted run had done, started by the bridge with nobody asking: in
    both permission modes agy asks, the project is read-only, there are no MCP servers, and whatever
    was not allowed before is refused. It takes no messages: a reply gets a run of its own.

    What it posts is for someone who is not an engineer: the report, once, at the end. What was
    refused or went wrong goes to the log only."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.relaxed = False
        self.refused = False
        self.quota_note: Optional[str] = None
        self.ok = False             # the report was posted and nothing cut it short

    def offer(self, text: str, originals: "Optional[list]" = None) -> bool:
        return False

    def give(self, prompt: str) -> None:
        ThreadRun.offer(self, prompt)

    def _mcp_servers(self, root: Path) -> "tuple[list, list[str]]":
        return [], []

    def _wrap(self, cmd: list, root: Path) -> list:
        return _sandboxed(cmd, root, tool_catalog.channel_sandbox(self.cfg), read_only=True)

    def _mode(self) -> str:
        return MODE_ASK         # a conversation may carry the mode its last run set: without asking there is no check

    def _mark_begin(self) -> None:
        pass                        # not a run to resume: the interruption record covers a restart

    def _mark_end(self) -> None:
        pass

    def _record(self, call_id, describe, status, force=False) -> None:
        pass

    def _on_permission(self, permission: Permission) -> None:
        if permission.session_matches and self.stop_deadline is None and permission.can_reject:
            key = permission.remember_key
            if not (key and self.store.has_grant(self.conversation_id, key)):
                log.info("refused during a check after a restart: %r", self._mask(key or permission.describe))
                self.denied_calls.add(permission.call_id)
                self.refused = True
                self._answer(permission, REJECT)
                return
        super()._on_permission(permission)

    def _flush(self, final: bool = True) -> None:
        """Nothing is posted along the way: _finish_report posts the report."""

    def _offer_files(self, paths: "list[Path]") -> None:
        pass                        # the report is two lines for someone who asked for nothing

    def _report_failures(self) -> None:
        for event, reason in self.failures.values():
            log.info("failed during a check after a restart: %s", self._mask(f"{event.describe} {reason}"))
        self.failures = {}

    def _report_problem(self, text: str, error: str) -> None:
        self.quota_note = run_log.quota_note(error)
        self.refused = True         # whatever it was, the check did not get through

    def _finish_report(self) -> None:
        self._report_failures()
        text, self.buffer = self.buffer, ""
        report = run_log.report_part(text)
        if report is None and not self.refused and not self.stopped:
            report = text.strip() or None       # not in the asked form, but it did get through
        if report is None:
            if text.strip():
                log.info("not posting the unfinished reply of a check: %r", self._mask(text))
            return
        self._post_agent_text(report)
        self.ok = not self.refused and not self.stopped


class InvestigateRun(ThreadRun):
    """The closer look the owner asks for after a restart. A turn like any other (MCP, writable
    project, permission questions), except that it asks in relaxed channels and for file edits too.
    It takes no messages: a reply gets a run of its own, with the channel's usual mode."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.relaxed = False
        self.problem = False
        self.ok = False             # it got through to the end

    def offer(self, text: str, originals: "Optional[list]" = None) -> bool:
        return False

    def give(self, prompt: str) -> None:
        ThreadRun.offer(self, prompt)

    def _mode(self) -> str:
        return MODE_ASK         # otherwise file edits could pass unasked: no investigation then

    def _mark_begin(self) -> None:
        pass                        # the interruption record covers a restart

    def _mark_end(self) -> None:
        pass

    def _record(self, call_id, tool_call, status, force=False) -> None:
        pass                        # the record stays that of the interrupted run

    def _report_failures(self) -> None:
        for event, reason in self.failures.values():
            log.info("failed during an investigation: %s", self._mask(f"{event.describe} {reason}"))
        self.failures = {}

    def _report_problem(self, text: str, error: str) -> None:
        self.problem = True
        super()._report_problem(text, error)

    def _finish_report(self) -> None:
        super()._finish_report()
        self.ok = not (self.problem or self.stopped or self.denied_note)


class Runs:
    """The runs in progress, one per Slack thread."""

    def __init__(self, client, store: "ThreadStore"):
        self.client, self.store = client, store
        self._lock = threading.Lock()
        self._by_thread: dict = {}
        self._by_id: dict = {}

    def active(self, channel_id: str, thread_key: str) -> bool:
        with self._lock:
            return (channel_id, thread_key) in self._by_thread

    def submit(self, channel_id: str, thread_key: str, channel_cfg: dict, text: str,
               conversation_id: Optional[str] = None, originals: "Optional[list]" = None) -> "ThreadRun":
        """Passes a message to the thread's run, or starts one."""
        with self._lock:
            current = self._by_thread.get((channel_id, thread_key))
            if current and conversation_id is None and current.offer(text, originals):
                return current
            run = ThreadRun(self, self.client, self.store, channel_id, thread_key, channel_cfg,
                            conversation_id=conversation_id, after=current)
            run.offer(text, originals)
            self._by_thread[(channel_id, thread_key)] = run
            self._by_id[run.id] = run
        run.start()
        return run

    def current(self, channel_id: str, thread_key: str) -> "Optional[ThreadRun]":
        with self._lock:
            return self._by_thread.get((channel_id, thread_key))

    def submit_after_restart(self, kind: "type[CheckRun] | type[InvestigateRun]", channel_id: str,
                             thread_key: str, channel_cfg: dict, prompt: str, conversation_id: str):
        """A check or an investigation. None when the thread already has a run: someone has taken over."""
        with self._lock:
            if (channel_id, thread_key) in self._by_thread:
                return None
            run = kind(self, self.client, self.store, channel_id, thread_key, channel_cfg,
                       conversation_id=conversation_id)
            run.give(prompt)
            self._by_thread[(channel_id, thread_key)] = run
            self._by_id[run.id] = run
        run.start()
        return run

    def get(self, run_id: str) -> "Optional[ThreadRun]":
        with self._lock:
            return self._by_id.get(run_id)

    def remove(self, run: "ThreadRun") -> None:
        with self._lock:
            self._by_id.pop(run.id, None)
            if self._by_thread.get((run.channel_id, run.thread_key)) is run:
                del self._by_thread[(run.channel_id, run.thread_key)]


_EXPIRED_BUTTON_TEXT = ":warning: このボタンは期限切れです。必要なら、もう一度メッセージを送ってください。"


class Bridge:
    """What happens to Slack events: only the owner, only in private channels with nobody else."""

    def __init__(self, client, store: "ThreadStore", channel_map: dict, owner: str, allowed_bots: list,
                 self_user_id: str):
        self.client, self.store, self.channel_map = client, store, channel_map
        self.owner, self.allowed_bots, self.self_user_id = owner, allowed_bots, self_user_id
        self.admin_channel: Optional[str] = None
        self.setup_command = access.DEFAULT_COMMAND
        self._config_seen: Optional[tuple] = None       # set by watch_config
        self._config_lock = threading.Lock()
        self.mention_re = re.compile(rf"<@{re.escape(self_user_id)}>\s*")
        self.runs = Runs(client, store)
        self._attached: set = set()             # tokens of the files attached on request
        self._attach_lock = threading.Lock()

    def apply_config(self, cfg: dict, channel_map: dict) -> None:
        self.owner, self.allowed_bots = cfg.get("owner"), cfg.get("allowed_bots") or []
        self.admin_channel = cfg.get("admin_channel")
        self.setup_command = cfg.get("setup_command") or access.DEFAULT_COMMAND
        # in place: others hold the dict
        for channel_id in [c for c in self.channel_map if c not in channel_map]:
            del self.channel_map[channel_id]
        self.channel_map.update(channel_map)

    @staticmethod
    def _config_stamp() -> Optional[tuple]:
        try:
            stat = CONFIG_PATH.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size, stat.st_ino)

    def watch_config(self, cfg: dict) -> None:
        self.apply_config(cfg, cfg.get("channels") or {})
        self._config_seen = self._config_stamp()

    def reload_config(self) -> None:
        """Takes up a changed config.yaml without a restart. A broken one is logged and the
        previous settings stay."""
        with self._config_lock:
            stamp = self._config_stamp()
            if self._config_seen is None or stamp is None or stamp == self._config_seen:
                return
            self._config_seen = stamp
            try:
                cfg = load_config()
                channel_map = load_channel_map(cfg)
            except (SystemExit, Exception) as exc:      # noqa: B014 - load_config exits on bad settings
                log.error("config.yaml was changed but cannot be used; keeping the previous settings: %s", exc)
                return
            self.apply_config(cfg, channel_map)
            log.info("config.yaml reloaded: %d channels", len(self.channel_map))

    def allowed(self, channel_id: str, actor: Optional[str], what: str, require_actor: bool = True,
                role: str = policy.INSTRUCT) -> bool:
        if not self.owner:
            log.warning("not reacting to %s in %s: no owner yet (claim the bridge first)", what, channel_id)
            return False
        actor_ok = policy.ChannelPolicy.from_entry(self.channel_map.get(channel_id)).may(role, actor, self.owner)
        reason = access.refusal(self.client, channel_id, actor, owner=self.owner, self_id=self.self_user_id,
                                allowed_bots=self.allowed_bots, require_actor=require_actor, actor_ok=actor_ok)
        if reason:
            log.warning("not reacting to %s in %s: %s", what, channel_id, reason)
        return reason is None

    def handle_message(self, event: dict) -> None:
        # Ignore edits, deletes, bot messages, thread-broadcast echoes, etc.
        # A plain human message has no "subtype". This also quietly ignores
        # messages posted via an Incoming Webhook (e.g. a batch job posting
        # its results into the same channel) - those arrive with
        # subtype="bot_message". A message posted with a file attached has
        # subtype="file_share" and is still a human message, so let it through.
        if event.get("subtype") not in (None, "file_share"):
            return
        self.reload_config()
        channel_id = event.get("channel")
        if channel_id and channel_id == self.admin_channel:
            self._in_admin_channel(event)
            return
        channel_cfg = self.channel_map.get(channel_id)
        if not channel_cfg:
            return  # not one of our bridged channels
        if event.get("user") == self.self_user_id:
            return

        project_id = channel_cfg["project"]
        text = event.get("text", "")
        ts = event["ts"]
        incoming_thread_ts = event.get("thread_ts")
        is_reply = incoming_thread_ts is not None and incoming_thread_ts != ts
        thread_key = incoming_thread_ts if is_reply else ts

        # Confirmed by testing: replying to *any* message opens a Slack
        # thread regardless of whether its root (or anything else in it)
        # was ever mentioned, ignored or not - so gating only on `is_reply`
        # let a reply to a completely un-mentioned message quietly start a
        # conversation, defeating the whole "mention to activate" premise.
        # A reply only skips the mention gate once its thread is already
        # *activated* (has a conversation, or a run that is creating one).
        activated = is_reply and (self.store.get(channel_id, thread_key) is not None
                                  or self.runs.active(channel_id, thread_key)
                                  or self.store.unstarted(channel_id, thread_key))
        if not activated and not self.mention_re.search(text):
            return
        if not self.allowed(channel_id, event.get("user"), "a message"):
            return
        persona = _persona_kwargs(channel_cfg)

        def say(message: str) -> None:
            self.client.chat_postMessage(channel=channel_id, thread_ts=thread_key, text=message, **persona)

        conversation_id = None
        if not activated:
            text = self.mention_re.sub("", text).strip()
            if not text:
                say("メンションに続けて、本文も入力してください。")
                return
            resume_match = _RESUME_RE.match(text)
            if resume_match:
                had_leading_backtick = resume_match.group(1) is not None
                conversation_id = resume_match.group(2)
                text = resume_match.group(3).strip()
                if had_leading_backtick and text.endswith("`"):
                    text = text[:-1].rstrip()
                if not text:
                    say("`resume <会話ID>` の後に、メッセージの本文も入力してください（例: `resume <会話ID> 続きをお願い`）")
                    return

        log.info("incoming text=%r channel=%s thread_key=%s%s", text, channel_id, thread_key,
                 f" (resume {conversation_id})" if conversation_id else "")
        _log_event_shape(event)
        # A thread's first mention in a reply: the agent has not seen what is being replied to.
        parent = self._thread_parent(channel_id, thread_key) if is_reply and not activated else None
        if is_reply and not activated and parent is None:
            say(":warning: このスレッドの元のメッセージを取得できなかったため、返信の本文だけで進めます。")
        attachment_note, attachment_notice = _save_slack_attachments(
            event, project_id, thread_key, lambda digest: self.store.add_received(project_id, digest), parent)
        if attachment_note:
            text = f"{text}\n\n{attachment_note}".strip()
        if attachment_notice:
            say(attachment_notice)
        if not text:
            return
        interrupted = self._taken_over(channel_id, thread_key)
        originals = None
        if interrupted and not interrupted["ops"] and interrupted["requests"]:
            originals = [*interrupted["requests"], text]
            text = run_log.carried_prompt(interrupted["requests"], text)
        current = self.runs.current(channel_id, thread_key)
        if isinstance(current, (CheckRun, InvestigateRun)):
            what = "状況の確認" if isinstance(current, CheckRun) else "調査"
            say(f":hourglass: {what}が終わってから、このメッセージに取りかかります。")
        self.runs.submit(channel_id, thread_key, channel_cfg, text, conversation_id, originals)

    def _thread_parent(self, channel_id: str, thread_ts: str) -> "Optional[dict]":
        try:
            messages = self.client.conversations_replies(channel=channel_id, ts=thread_ts, limit=1)["messages"]
            parent = next((m for m in messages if m.get("ts") == thread_ts), None)
        except Exception:
            log.exception("could not read the message a thread hangs off")
            return None
        if parent:
            _log_event_shape(parent)
        return parent

    def handle_channel_gone(self, event: dict) -> None:
        """The admin channel was deleted or archived: the owner is told by a direct message, with the way back."""
        self.reload_config()
        if not self.owner or not self.admin_channel or event.get("channel") != self.admin_channel:
            return
        what = "削除" if str(event.get("type", "")).endswith("deleted") else "アーカイブ"
        text = (f":warning: 管理チャンネルが{what}されました。新しい管理チャンネルにしたい非公開チャンネル"
                f"（自分とボットだけ）で `{self.setup_command}` を実行すると、そのチャンネルを管理チャンネルにできます。")
        try:
            self.client.chat_postMessage(channel=self.owner, text=text)
        except Exception:
            log.exception("could not tell the owner that the admin channel is gone")

    def _in_admin_channel(self, event: dict) -> None:
        """No project there: a mention only gets told how to set things up."""
        if event.get("user") == self.self_user_id or not self.mention_re.search(event.get("text", "")):
            return
        if self.allowed(event["channel"], event.get("user"), "a message"):
            self.client.chat_postMessage(
                channel=event["channel"], thread_ts=event.get("thread_ts") or event["ts"],
                text=f"ここは管理チャンネルです。設定は `{self.setup_command}` で行います。"
                     "agy との会話は、プロジェクトに対応づけたチャンネルでしてください。")

    def _taken_over(self, channel_id: str, thread_key: str) -> "Optional[dict]":
        """The owner instructs the thread: what was about to be offered for an interruption is off."""
        record = self.store.drop_interruption(channel_id, thread_key)
        if record and record["message_ts"]:
            self._rewrite(channel_id, record["message_ts"], ":information_source: 返信があったため、このボタンは無効にしました。")
        return record

    def _rewrite(self, channel_id: str, ts: str, text: str) -> None:
        try:
            self.client.chat_update(channel=channel_id, ts=ts, text=text, blocks=[])
        except Exception:
            log.exception("failed to update a slack message")

    def handle_button(self, body: dict, choice: str) -> None:
        """`choice`: once / conversation / deny / stop, rerun / end / investigate (after a restart),
        or expired (a button of an earlier version)."""
        self.reload_config()
        channel_id = (body.get("channel") or {}).get("id")
        if channel_id not in self.channel_map:
            return
        clicker = (body.get("user") or {}).get("id")
        if not self.allowed(channel_id, clicker, "a button", role=policy.APPROVE):
            return
        try:
            value = json.loads(body["actions"][0]["value"])
            run = self.runs.get(value.get("run"))
        except (KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError):
            value, run = {}, None
        if choice in ("rerun", "end", "investigate"):
            self._resume(channel_id, (body.get("message") or {}).get("ts"), value.get("req"), choice)
        elif run and run.channel_id == channel_id and choice == "stop":
            run.stop()
        elif run and run.channel_id == channel_id and choice != "expired":
            run.decide(value.get("req"), choice)
        else:
            ts = (body.get("message") or {}).get("ts")
            if ts:
                self.client.chat_update(channel=channel_id, ts=ts, text=_EXPIRED_BUTTON_TEXT, blocks=[])

    def _resume(self, channel_id: str, message_ts: Optional[str], token, choice: str) -> None:
        claim = self.store.start_investigation if choice == "investigate" else self.store.take_offer
        record = claim(str(token), channel_id)
        if not record:
            if message_ts:
                self._rewrite(channel_id, message_ts, _EXPIRED_BUTTON_TEXT)
            return
        ts = message_ts or record["message_ts"]
        if choice == "end":
            self._rewrite(channel_id, ts, ":checkered_flag: 中断した作業は、ここで終わりにしました。")
            return
        if choice == "investigate":
            self._rewrite(channel_id, ts, ":mag: 中断した作業を調査します。")
            threading.Thread(target=self._investigate, args=(record,), daemon=True).start()
            return
        self._rewrite(channel_id, ts, ":arrows_counterclockwise: 中断した作業の続きに取りかかります。")
        self.runs.submit(channel_id, record["thread"], self.channel_map[channel_id],
                         run_log.rerun_prompt(record["ops"], record["requests"]),
                         originals=record["requests"] or None)

    def handle_file(self, body: dict) -> None:
        """"Attach" under a reply, for a file the run did not make or change. What may be sent is
        checked again at the time of the press, and what is there now is sent."""
        self.reload_config()
        channel_id = (body.get("channel") or {}).get("id")
        if channel_id not in self.channel_map:
            return
        if not self.allowed(channel_id, (body.get("user") or {}).get("id"), "a button"):
            return
        try:
            action = body["actions"][0]
            token = (action["selected_option"]["value"] if "selected_option" in action
                     else json.loads(action["value"])["file"])
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            return
        with self._attach_lock:
            if str(token) in self._attached:    # a second press before the message was updated
                return
            self._attached.add(str(token))
        offer = self.store.offered_file(str(token), channel_id)
        channel_cfg = self.channel_map[channel_id]
        message = body.get("message") or {}
        thread = offer["thread"] if offer else message.get("thread_ts") or message.get("ts")
        persona = _persona_kwargs(channel_cfg)

        def say(text: str) -> None:
            self.client.chat_postMessage(channel=channel_id, thread_ts=thread, text=text, **persona)

        if not offer or offer["project"] != channel_cfg["project"]:
            say(_EXPIRED_BUTTON_TEXT)
            self._attached.discard(str(token))
            return
        received = lambda digest: self.store.was_received(offer["project"], digest)  # noqa: E731
        path = _may_upload(offer["path"], _upload_roots(offer["project"], offer["conversation"]), received)
        data = None
        if path and str(path) == offer["path"]:
            try:
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                    data = f.read(UPLOAD_MAX_BYTES + 1)
            except OSError:
                log.exception("could not read %s", path)
        if data is None or len(data) > UPLOAD_MAX_BYTES:
            say(f":information_source: `{Path(offer['path']).name}` は添付できません（無くなったか、添付の対象外になっています）。")
            self._attached.discard(str(token))
            return
        changed = hashlib.sha256(data).hexdigest() != offer["sha256"]
        extra = {"initial_comment": "返信の後で内容が変わっています。いまの内容を添付します。"} if changed else {}
        try:
            self.client.files_upload_v2(channel=channel_id, thread_ts=thread, file=data, filename=path.name,
                                        title=path.name, **extra)
            log.info("uploaded file to slack on request: %s", path)
        except Exception:
            log.exception("failed to upload %s", path)
            say(f":x: `{path.name}` を添付できませんでした。")
            self._attached.discard(str(token))
            return
        self._attached_now(str(token), body, say, path.name)

    def _attached_now(self, token: str, body: dict, say, name: str) -> None:
        """Each file is attached once: the press is taken off the message, and the rest stay."""
        with self._attach_lock:
            message = body.get("message") or {}
            blocks = _without_attached(message.get("blocks") or [], self._attached)
            try:
                if message.get("ts") and blocks != (message.get("blocks") or []):
                    self.client.chat_update(channel=(body.get("channel") or {}).get("id"), ts=message["ts"],
                                            text=message.get("text") or "添付", blocks=blocks)
            except Exception:
                log.exception("could not update the attach buttons")
        say(f":paperclip: `{name}` を添付しました。")

    # --- after a restart ---
    def _post_into(self, record: dict, text: str, blocks: "list[dict] | None" = None) -> Optional[str]:
        try:
            response = self.client.chat_postMessage(
                channel=record["channel"], thread_ts=record["thread"], text=text, blocks=blocks,
                **_persona_kwargs(self.channel_map[record["channel"]]))
            return (response or {}).get("ts")
        except Exception:
            log.exception("could not post about an interrupted run in %s", record["channel"])
            return None

    def _may_announce(self, record: dict) -> bool:
        """Checked before everything the bridge does here: nobody asked for it."""
        if record["channel"] in self.channel_map and self.allowed(
                record["channel"], None, "a restart notice", require_actor=False):
            return True
        self.store.drop_interruption(record["channel"], record["thread"])
        return False

    def report_interrupted_runs(self) -> None:
        """Says in each thread whose run the bridge stopped under what had been done."""
        self.store.interrupt_active_runs()
        for record in self.store.interruptions():
            if record["state"] != "new" or not self._may_announce(record):
                continue
            if not record["ops"] and record["requests"]:        # nothing had been done: nothing to check
                log.info("interrupted run in %s: nothing recorded yet", record["channel"])
                self._offer(record, None, before="new", investigate=False,
                            text=run_log.BEFORE_START_NOTICE + "\n" + run_log.QUESTION)
                continue
            if self.store.get(record["channel"], record["thread"]) is None:     # nothing to look into
                self.store.drop_interruption(record["channel"], record["thread"])
                self._post_into(record, run_log.STOPPED_NOTICE + "続ける場合は、このスレッドに返信してください。")
                continue
            log.info("interrupted run in %s: %s", record["channel"], " / ".join(run_log.lines(record["ops"])))
            self._post_into(record, run_log.CHECKING_NOTICE)
            self.store.advance_interruption(record["token"], "new", "listed")

    def follow_up_interruptions(self) -> None:
        """Checks the announced interruptions, one thread at a time, then offers the buttons. A check
        that a restart cut off is not repeated."""
        for record in self.store.interruptions():
            try:
                if record["state"] == "checking":
                    self._offer(record, run_log.NOT_CHECKED)
                elif record["state"] == "investigating":
                    self._offer(record, "調査が途中で止まりました。", before="investigating")
                elif record["state"] == "listed":
                    self._check(record)
            except Exception:
                log.exception("could not follow up an interrupted run in %s", record["channel"])
            if SHUTTING_DOWN.is_set():
                return

    def _check(self, record: dict) -> None:
        if not self._may_announce(record) or not self.store.advance_interruption(record["token"], "listed", "checking"):
            return
        channel_id, thread = record["channel"], record["thread"]
        run = self.runs.submit_after_restart(CheckRun, channel_id, thread, self.channel_map[channel_id],
                                             run_log.check_prompt(record["ops"]), self.store.get(channel_id, thread))
        if run is None:
            self.store.drop_interruption(channel_id, thread)
            return
        run.done.wait()
        if not SHUTTING_DOWN.is_set():
            failed = run_log.NOT_CHECKED
            if run.quota_note:
                failed = run.quota_note + failed.split("。", 1)[1]
            self._offer(record, None if run.ok else failed)

    def _investigate(self, record: dict) -> None:
        """Runs the investigation, then offers the buttons again: without "investigate" once it
        got through."""
        channel_id, thread = record["channel"], record["thread"]
        run = self.runs.submit_after_restart(InvestigateRun, channel_id, thread, self.channel_map[channel_id],
                                             run_log.investigate_prompt(record["ops"]),
                                             self.store.get(channel_id, thread))
        if run is None:
            self.store.drop_interruption(channel_id, thread)
            return
        run.done.wait()
        if not SHUTTING_DOWN.is_set():
            self._offer(record, None, before="investigating", investigate=not run.ok)

    def _offer(self, record: dict, problem: Optional[str], before: str = "checking",
               investigate: bool = True, text: Optional[str] = None) -> None:
        if not self._may_announce(record):
            return
        if not self.store.advance_interruption(record["token"], before, "offered"):
            return                                  # a reply took over meanwhile
        text = text or ":grey_question: " + (f"{problem}\n" if problem else "") + run_log.QUESTION
        ts = self._post_into(record, text, _resume_blocks(text, record["token"], investigate))
        if ts and not self.store.set_interruption_message(record["token"], ts):
            self._rewrite(record["channel"], ts, ":information_source: 返信があったため、このボタンは無効にしました。")


BUTTON_ACTIONS = {"perm_once": "once", "perm_conversation": "conversation", "perm_deny": "deny",
                  "run_stop": "stop", "resume_rerun": "rerun", "resume_end": "end",
                  "resume_investigate": "investigate",
                  # buttons posted by earlier versions
                  "grant_once": "expired", "grant_permanent": "expired", "deny_grant": "expired"}


FILE_ACTIONS = re.compile(r"^file_(send_\d+|pick)$")


def release_old_temp_grants(store: "ThreadStore", permissions: "ProjectPermissionsFile") -> None:
    for project_id, entry in store.take_temp_grants():
        log.info("releasing a one-time grant left by an earlier version (project=%s): %r", project_id, entry)
        permissions.remove_entry(project_id, entry)


def build_app() -> "tuple[App, Bridge]":
    cfg = load_config()
    channel_map = load_channel_map(cfg)
    store = ThreadStore(STATE_PATH)
    release_old_temp_grants(store, ProjectPermissionsFile(AGY_PROJECTS_DIR))

    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    self_user_id = app.client.auth_test()["user_id"]
    bridge = Bridge(app.client, store, dict(channel_map), cfg.get("owner"), cfg.get("allowed_bots") or [], self_user_id)
    bridge.watch_config(cfg)
    log.info("bridge bot user id=%s owner=%s admin channel=%s channels=%d (mention required to start a new "
             "conversation)", self_user_id, bridge.owner or "(none: waiting for claim)",
             bridge.admin_channel, len(bridge.channel_map))

    @app.event("message")
    def handle_message(event):  # noqa: ANN001 - Bolt signature
        bridge.handle_message(event)

    for kind in ("channel_deleted", "channel_archive", "group_deleted", "group_archive"):
        app.event(kind)(bridge.handle_channel_gone)

    def register(action_id: str, choice: str) -> None:
        @app.action(action_id)
        def handle_action(ack, body):  # noqa: ANN001 - Bolt signature
            ack()
            bridge.handle_button(body, choice)

    for action_id, choice in BUTTON_ACTIONS.items():
        register(action_id, choice)

    @app.action(FILE_ACTIONS)
    def handle_file(ack, body):  # noqa: ANN001 - Bolt signature
        ack()
        bridge.handle_file(body)

    register_setup(app, bridge)

    warn_about_global_rules(Path(__file__).resolve().parent)
    bridge.report_interrupted_runs()
    return app, bridge


def register_setup(app, bridge: "Bridge") -> "setup_slack.SetupCommands":
    """`/agy-setup` (tools/setup_slack.py): Slack is answered at once, the work runs in its own thread."""
    setup = setup_slack.SetupCommands(bridge, app.client, Path(__file__).resolve().parent,
                                      CONFIG_PATH.resolve().parent, AGY_BIN)
    setup.prefetch_models()

    def later(job) -> None:
        if job:
            threading.Thread(target=job, daemon=True).start()

    @app.command(bridge.setup_command)      # a changed name takes a restart (and a new app manifest)
    def handle_command(ack, command, respond):  # noqa: ANN001 - Bolt signature
        ack()
        later(setup.handle_command(command, lambda text: respond(text=text, response_type="ephemeral")))

    @app.view(re.compile("^" + setup_slack.PREFIX))
    def handle_view(ack, body):  # noqa: ANN001 - Bolt signature
        response, job = setup.handle_view(body)
        ack(**response)
        later(job)

    @app.action(setup_slack.MODEL_ACTION)
    def handle_model(ack, body):  # noqa: ANN001 - Bolt signature
        ack()
        later(lambda: setup.handle_model(body))

    @app.action(setup_slack.BACK_ACTION)
    def handle_back(ack, body):  # noqa: ANN001 - Bolt signature
        ack()
        later(lambda: setup.handle_back(body))

    @app.action(setup_slack.ADMIN_REPLACE_ACTION)
    def handle_admin_replace(ack, body):  # noqa: ANN001 - Bolt signature
        ack()
        later(setup.handle_admin_replace(body))

    @app.action(setup_slack.ADMIN_REPLACE_CANCEL_ACTION)
    def handle_admin_replace_cancel(ack, body):  # noqa: ANN001 - Bolt signature
        ack()
        later(setup.handle_admin_replace_cancel(body))

    @app.action("setup_commit")
    def handle_commit(ack, body):  # noqa: ANN001 - Bolt signature
        ack()
        later(setup.handle_commit(body))

    return setup


def warn_about_global_rules(prefix: Path) -> None:
    """The shared rules are not a boundary, so the bridge runs without them, but says so."""
    for name in agy_settings.SHARED_RULES:
        problem = agy_settings.global_rule_problem(prefix, name)
        if problem:
            log.warning("the shared rule is not in place for this install: %s (run tools/install.py)", problem)


def check_agy_available() -> None:
    """Exit at startup, with a clear message, when AGY_BIN cannot be run. Under
    systemd --user the PATH is minimal (e.g. ~/.local/bin is not on it), and without
    this every agy call fails later with a bare FileNotFoundError."""
    if shutil.which(AGY_BIN) is None:
        sys.exit(f"agy not found: AGY_BIN={AGY_BIN!r} is not an executable on PATH={os.environ.get('PATH', '')!r}. "
                 "Set AGY_BIN to the absolute path of agy (e.g. in the env file).")


def _on_sigterm(signum, frame) -> None:
    SHUTTING_DOWN.set()
    sys.exit(0)


def main() -> None:
    check_agy_available()
    signal.signal(signal.SIGTERM, _on_sigterm)
    app, bridge = build_app()
    threading.Thread(target=bridge.follow_up_interruptions, daemon=True).start()
    handler = SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    handler.start()


if __name__ == "__main__":
    main()
