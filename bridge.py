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
- A reply inside a thread the bridge has no record of (e.g. a thread that
  predates this bot, or after state was cleared) falls back to starting a
  new agy conversation, keyed from that point on to the same thread_ts.

See README.md (quick start), docs/slack-app.md (Slack app: Socket Mode, scopes,
event subscriptions) and docs/install.md (install, systemd unit) for setup.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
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
from typing import Optional

import yaml
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
import cred_profiles  # noqa: E402
import sandbox  # noqa: E402

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("agy-slack-bridge")

CONFIG_PATH = Path(os.environ.get("AGY_BRIDGE_CONFIG", "config.yaml"))
STATE_PATH = Path(os.environ.get("AGY_BRIDGE_STATE_DB", "state.sqlite3"))
AGY_BIN = os.environ.get("AGY_BIN", "agy")
# Safety cap so a stuck agy invocation can't wedge the bridge forever.
AGY_TIMEOUT_SEC = int(os.environ.get("AGY_TIMEOUT_SEC", "1200"))
# Safety-net upper bound on how long a grant_once entry can outlive its own
# retry, for a conversation that's abandoned mid-task and never comes back
# to a clean turn (see _run_and_reply / ThreadStore.sweep_stale_temp_grants).
AGY_TEMP_GRANT_MAX_AGE_SEC = int(os.environ.get("AGY_TEMP_GRANT_MAX_AGE_SEC", "3600"))
AGY_TEMP_GRANT_SWEEP_INTERVAL_SEC = int(os.environ.get("AGY_TEMP_GRANT_SWEEP_INTERVAL_SEC", "300"))
# Each agy project keeps its own permissionGrants.allow list in
# ~/.gemini/config/projects/<id>.json. The bridge grants (once or
# permanent) are written there, per project - never to agy's global
# ~/.gemini/antigravity-cli/settings.json, which this bridge does not
# touch at all: a grant made from one Slack channel must never become
# usable from another channel's (different project's) conversations.
AGY_PROJECTS_DIR = Path("~/.gemini/config/projects").expanduser()
AGY_BRAIN_DIR = Path("~/.gemini/antigravity-cli/brain").expanduser()
# Extensions worth auto-uploading a local file agy mentions by file:// link
# (a generated chart, report, etc.) - deliberately narrow so this can't turn
# into a generic "fetch me any file on the box" primitive.
UPLOADABLE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf", ".csv", ".xlsx", ".md", ".txt"}
UPLOAD_MAX_BYTES = 20 * 1024 * 1024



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


def markdown_to_mrkdwn(text: str) -> str:
    """Best-effort conversion of the GitHub-flavored Markdown agy returns
    into Slack's "mrkdwn" dialect, so bold/links/tables actually render
    instead of showing up as literal '**' and '[text](url)' in Slack."""
    if not text:
        return text

    text = _normalize_fences(text)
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

    for idx, code in enumerate(code_spans):
        text = text.replace(f"\x00CODE{idx}\x00", code)

    return text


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


def apply_permission_throttle(block) -> None:
    """Top-level `permission_throttle:` in config.yaml overrides the button limits
    (DENIAL_BUTTON_LIMIT, DENIAL_BUTTON_WINDOW_SEC). A missing key keeps the
    built-in default; a value that is not a positive integer is ignored with a warning."""
    global DENIAL_BUTTON_LIMIT, DENIAL_BUTTON_WINDOW_SEC
    DENIAL_BUTTON_LIMIT = _DEFAULT_DENIAL_BUTTON_LIMIT
    DENIAL_BUTTON_WINDOW_SEC = _DEFAULT_DENIAL_BUTTON_WINDOW_SEC
    if not isinstance(block, dict):
        return
    for key in block:
        if key not in ("button_limit", "window_seconds"):
            log.warning("config.yaml permission_throttle: unknown key %r ignored", key)
    def pick(key: str, default: int) -> int:
        v = block.get(key)
        if v is None:
            return default
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            log.warning("config.yaml permission_throttle.%s must be a positive integer, got %r; using %d",
                        key, v, default)
            return default
        return v
    DENIAL_BUTTON_LIMIT = pick("button_limit", DENIAL_BUTTON_LIMIT)
    DENIAL_BUTTON_WINDOW_SEC = pick("window_seconds", DENIAL_BUTTON_WINDOW_SEC)


# Settings of features that no longer exist: accepted and ignored, so an old config.yaml still starts.
REMOVED_TOP_KEYS = ("telemetry",)
REMOVED_CHANNEL_KEYS = ("watched_config_files", "telemetry")


def _warn_removed_keys(cfg: dict, channel_map: dict) -> None:
    for key in REMOVED_TOP_KEYS:
        if key in cfg:
            log.warning("config.yaml: %r is no longer supported and is ignored", key)
    if "auto_grant_limit" in (cfg.get("permission_throttle") or {}):
        log.warning("config.yaml: permission_throttle.auto_grant_limit is no longer supported and is ignored")
    for channel_id, entry in channel_map.items():
        for key in REMOVED_CHANNEL_KEYS:
            if key in (entry or {}):
                log.warning("config.yaml channels.%s: %r is no longer supported and is ignored", channel_id, key)


PERMISSION_MODES = ("ask", "relaxed")


def _channel_problem(entry: dict) -> Optional[str]:
    mode = entry.get("permission_mode", "ask")
    if mode not in PERMISSION_MODES:
        return f"permission_mode は {' か '.join(PERMISSION_MODES)} です: {mode!r}"
    return sandbox.config_problem(entry.get("sandbox"))


def _is_relaxed(channel_cfg: Optional[dict]) -> bool:
    return (channel_cfg or {}).get("permission_mode") == "relaxed"


def load_channel_map() -> dict:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    apply_permission_throttle(cfg.get("permission_throttle"))
    channel_map = cfg.get("channels") or {}
    _warn_removed_keys(cfg, channel_map)
    for channel_id, entry in channel_map.items():
        problem = _channel_problem(entry or {})
        if problem:
            raise SystemExit(f"channels.{channel_id}: {problem} ({CONFIG_PATH})")
    if not channel_map:
        raise SystemExit(f"No channels configured in {CONFIG_PATH}")
    for channel_id, entry in channel_map.items():
        if "project" not in entry:
            raise SystemExit(f"channels.{channel_id} is missing a 'project' id in {CONFIG_PATH}")
    return channel_map


class ThreadStore:
    """Maps (channel_id, thread_ts) -> agy conversation_id, and holds
    short-lived "pending retry" records for the permission-grant buttons
    (see _build_reply_blocks / grant_once / grant_permanent below).

    Backed by sqlite (not a plain JSON file) because Slack Bolt dispatches
    events from a worker thread pool, so writes can race.
    """

    def __init__(self, path: Path):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS threads (
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (channel_id, thread_ts)
            )"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS pending_retries (
                retry_id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                project_id TEXT NOT NULL,
                conversation_id TEXT,
                prompt_text TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS temp_grants (
                conversation_id TEXT NOT NULL,
                entry TEXT NOT NULL,
                granted_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (conversation_id, entry)
            )"""
        )
        self._conn.commit()

    def get(self, channel_id: str, thread_ts: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT conversation_id FROM threads WHERE channel_id=? AND thread_ts=?",
                (channel_id, thread_ts),
            ).fetchone()
            return row[0] if row else None

    def put(self, channel_id: str, thread_ts: str, conversation_id: str, project_id: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO threads (channel_id, thread_ts, conversation_id, project_id, updated_at)
                   VALUES (?, ?, ?, ?, datetime('now'))
                   ON CONFLICT(channel_id, thread_ts) DO UPDATE SET
                     conversation_id=excluded.conversation_id,
                     project_id=excluded.project_id,
                     updated_at=excluded.updated_at""",
                (channel_id, thread_ts, conversation_id, project_id),
            )
            self._conn.commit()

    def put_retry(self, retry_id: str, channel_id: str, thread_ts: str, project_id: str,
                   conversation_id: Optional[str], prompt_text: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO pending_retries
                   (retry_id, channel_id, thread_ts, project_id, conversation_id, prompt_text, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, datetime('now'))""",
                (retry_id, channel_id, thread_ts, project_id, conversation_id, prompt_text),
            )
            self._conn.commit()

    def get_retry(self, retry_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                """SELECT channel_id, thread_ts, project_id, conversation_id, prompt_text
                   FROM pending_retries WHERE retry_id=?""",
                (retry_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "channel_id": row[0], "thread_ts": row[1], "project_id": row[2],
            "conversation_id": row[3], "prompt_text": row[4],
        }

    def delete_retry(self, retry_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM pending_retries WHERE retry_id=?", (retry_id,))
            self._conn.commit()

    def add_temp_grant(self, conversation_id: str, entry: str) -> None:
        """Records that `entry` is temporarily granted for `conversation_id`,
        so release can be deferred (see clear_temp_grants /
        sweep_stale_temp_grants) instead of happening right after the one
        retry that needed it - a second grant for a *different* entry in
        the same conversation must not undo this one."""
        with self._lock:
            self._conn.execute(
                """INSERT INTO temp_grants (conversation_id, entry, granted_at)
                   VALUES (?, ?, datetime('now'))
                   ON CONFLICT(conversation_id, entry) DO UPDATE SET granted_at=excluded.granted_at""",
                (conversation_id, entry),
            )
            self._conn.commit()

    def promote_temp_grant(self, project_id: str, entry: str) -> None:
        """Forgets every temp-grant record for `entry` in this project, because
        the entry was just made permanent. Without this, the clean-turn
        release / stale sweep would later remove it from the project's
        allow list as if it were still only a one-time grant, silently
        revoking the permanent one."""
        with self._lock:
            self._conn.execute(
                """DELETE FROM temp_grants WHERE entry=? AND conversation_id IN
                   (SELECT conversation_id FROM threads WHERE project_id=?)""",
                (entry, project_id),
            )
            self._conn.commit()

    def clear_temp_grants(self, conversation_id: str, project_id: str, keep=()) -> list[str]:
        """Releases every temp grant recorded for this conversation, and
        returns the subset now safe to actually remove from that project's
        own permissionGrants.allow - i.e. no *other* conversation **in the
        same project** still holds the same entry. Scoped to project_id
        (passed by the caller, who already knows it) rather than
        machine-wide, since each project now has its own grant file - a
        same-named entry held by some other project is irrelevant here.
        Entries in `keep` stay recorded (released later by the age sweep)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT entry FROM temp_grants WHERE conversation_id=?",
                (conversation_id,),
            ).fetchall()
            entries = [r[0] for r in rows if r[0] not in keep]
            if not entries:
                return []
            self._conn.executemany("DELETE FROM temp_grants WHERE conversation_id=? AND entry=?",
                                   [(conversation_id, e) for e in entries])
            self._conn.commit()
            to_revoke = []
            for entry in entries:
                remaining = self._conn.execute(
                    """SELECT COUNT(*) FROM temp_grants t
                       JOIN threads th ON th.conversation_id = t.conversation_id
                       WHERE t.entry=? AND th.project_id=?""",
                    (entry, project_id),
                ).fetchone()[0]
                if remaining == 0:
                    to_revoke.append(entry)
            return to_revoke

    def sweep_stale_temp_grants(self, max_age_seconds: int) -> list[tuple[str, str]]:
        """Safety net for a conversation that never comes back to a clean
        turn (abandoned mid-task, etc.) - force-releases anything older
        than max_age_seconds, with the same same-project cross-conversation
        check as clear_temp_grants. Returns (project_id, entry) pairs - the
        project_id is recovered via a join against `threads` (temp_grants
        itself only ever stored conversation_id), so a grant whose thread
        row is somehow gone can't be resolved to a file and is skipped
        rather than guessed at."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT t.conversation_id, t.entry, th.project_id FROM temp_grants t
                   LEFT JOIN threads th ON th.conversation_id = t.conversation_id
                   WHERE (strftime('%s','now') - strftime('%s', t.granted_at)) > ?""",
                (max_age_seconds,),
            ).fetchall()
            if not rows:
                return []
            self._conn.executemany(
                "DELETE FROM temp_grants WHERE conversation_id=? AND entry=?",
                [(cid, entry) for cid, entry, _ in rows],
            )
            self._conn.commit()
            to_revoke = []
            seen: set[tuple[str, str]] = set()
            for _, entry, project_id in rows:
                if project_id is None:
                    log.error("temp grant %r has no resolvable project_id (thread row missing) - "
                              "leaving it unrevoked", entry)
                    continue
                key = (project_id, entry)
                if key in seen:
                    continue
                seen.add(key)
                remaining = self._conn.execute(
                    """SELECT COUNT(*) FROM temp_grants t
                       JOIN threads th ON th.conversation_id = t.conversation_id
                       WHERE t.entry=? AND th.project_id=?""",
                    (entry, project_id),
                ).fetchone()[0]
                if remaining == 0:
                    to_revoke.append((project_id, entry))
            return to_revoke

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


class KeyedLocks:
    """One lock per (channel_id, thread_ts) so two quick messages in the same
    thread can't run agy concurrently and cross-talk on the same conversation.
    Different threads/channels still run fully in parallel."""

    def __init__(self):
        self._locks: dict[tuple[str, str], threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, key: tuple[str, str]) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())


# Slack auto-clears an assistant status after 2 minutes of silence; agy can
# easily run longer than that (we've seen many minutes on real tasks), so
# it needs to be refreshed periodically rather than set once.
STATUS_REFRESH_SEC = 90


def _run_with_status(client, channel_id: str, thread_ts: str, status_text: str,
                      persona_kwargs: dict, fn, *args, **kwargs):
    """Show a Slack "is thinking..." style status in the thread for as long
    as fn() is running. Best-effort: a failure to set/refresh the status
    never blocks or fails the actual agy call."""
    def set_status():
        try:
            client.assistant_threads_setStatus(
                channel_id=channel_id, thread_ts=thread_ts, status=status_text,
                **persona_kwargs,
            )
        except Exception:
            log.warning("failed to set assistant status", exc_info=True)

    stop_event = threading.Event()

    def keep_alive():
        while not stop_event.wait(STATUS_REFRESH_SEC):
            set_status()

    set_status()
    refresher = threading.Thread(target=keep_alive, daemon=True)
    refresher.start()
    try:
        return fn(*args, **kwargs)
    finally:
        stop_event.set()
        refresher.join(timeout=1)


def _describe_tool_error(err: dict) -> str:
    """Render one entry of run_agy()'s _tool_errors as a short, readable line
    (backtick-quoted so Slack shows it as inline code, not mangled markdown)."""
    tool_name = err.get("tool_name") or "?"
    params = err.get("parameters") or {}
    detail = (params.get("CommandLine") or params.get("FilePath") or params.get("Path")
              or params.get("TargetFile") or params.get("Url"))
    if detail is None and params:
        detail = json.dumps(params, ensure_ascii=False)
    head = f"`{tool_name}`: `{detail}`" if detail else f"`{tool_name}`"

    message = err.get("message") or ""
    if "denied permission" in message.lower():
        return head  # the grant button / surrounding text already covers this one

    # Not a permission issue (e.g. a file edit whose target text no longer
    # matches the file) - the reason itself is the useful part here, so
    # include it instead of leaving just the target name.
    reason = message.split("\nDo not attempt to circumvent")[0].strip()
    return f"{head} — {reason}" if reason else head


# Some tool kinds spell out the exact grantable permissions.allow entry
# right in their own denial message, e.g. read_url_content's:
#   'user denied permission for read_url(support.yayoi-kk.co.jp)'
# (confirmed by testing against a live denial) - trust that instead of
# guessing the syntax per tool kind ourselves.
_ENTRY_IN_MESSAGE_RE = re.compile(r"\b([a-z_]+\([^()]*\))")
def _is_permission_error(err: dict) -> bool:
    """Distinguishes a genuine permission denial (grantable via
    permissions.allow) from some other tool failure - e.g.
    replace_file_content failing because its target text didn't match the
    file's *current* content, or read_file failing because the model
    itself gave a wrong/nonexistent path, which are real bugs elsewhere,
    not a permission problem.

    Checks for the specific phrase "denied permission", not just
    "permission" - confirmed live that a bare substring check is too loose
    and produces false positives: a read_file failure's own message
    ("declaring permissions: ... convert tool call for permissions: ...
    failed to read file: stat ...: no such file or directory") mentions
    "permissions" in its internal plumbing description, with nothing to do
    with an actual denial, and got wrongly classified as one - shown with
    the "権限不足で拒否されました" wording and a "click the button below"
    instruction, but no button, since _grantable_entry correctly found
    nothing grantable in it. Every confirmed real denial's message
    literally says "user denied permission ..." (to run a command, or for
    read_file(...)/read_url(...)), so anchor on that instead."""
    return "denied permission" in (err.get("message") or "").lower()


def _is_deny_rule_error(err: dict) -> bool:
    """A hard block from a permissions.deny rule (e.g. the bridge's own
    source/config, off limits to agents). Not grantable - deny beats allow -
    so it must get neither buttons nor the "not a permission problem" text."""
    return "deny rule" in (err.get("message") or "").lower()


def _stuck_denial_reason(err: dict, permissions: "ProjectPermissionsFile", project_id: str) -> Optional[str]:
    """For a run_command denial that *looks* like an ordinary permission
    gap (passes _is_permission_error) but almost certainly isn't - clicking
    "grant and retry" can't fix either case, so it shouldn't get a button:

    - The command doesn't even parse as a shell command (e.g. an unclosed
      quote). Confirmed by testing: agy reports this with the exact same
      "auto-denied, needs permission" wording as a genuine denial - it
      can't tell "malformed" from "not yet granted" apart either. Almost
      always means the model's own output got cut off mid-string while
      writing a long argument (e.g. a long commit message); re-running the
      same (truncated) text verbatim can never succeed.
    - The exact command is already in permissions.allow. Whatever's wrong,
      it isn't a missing grant - re-granting what's already granted does
      nothing. (Confirmed live: a previously-granted, unmodified command
      kept failing identically across multiple grant/retry cycles.)
    """
    if err.get("tool_name") != "run_command":
        return None
    cmd = (err.get("parameters") or {}).get("CommandLine")
    if not cmd:
        return None
    try:
        list(shlex.shlex(cmd, posix=True, punctuation_chars=True))
    except ValueError:
        return ("コマンドの構文が壊れています（例: 引用符が閉じていない）。"
                "モデルの出力が途中で切れた可能性が高く、同じ内容を再試行しても直りません。")
    grantable = _grantable_entry(err)
    if grantable and grantable["entry"] in permissions.list_entries(project_id):
        return "このコマンドはすでに許可リストに入っています。権限不足ではなく、別の理由で失敗しています。"
    return None


def _grantable_entry(err: dict) -> Optional[dict]:
    """Figures out the literal permissions.allow entry that would have let
    one run_agy() tool error through, plus a short human-readable
    description of what it was trying to do (for confirm dialogs / retry
    prompts). Returns None if we can't tell - that error just stays
    text-only, no button."""
    tool_name = err.get("tool_name")
    params = err.get("parameters") or {}

    if tool_name == "run_command":
        cmd = params.get("CommandLine")
        if not cmd:
            return None
        return {"entry": f"command({cmd})", "describe": cmd}

    m = _ENTRY_IN_MESSAGE_RE.search(err.get("message") or "")
    if not m:
        return None
    entry = m.group(1)
    describe = params.get("Url") or params.get("FilePath") or params.get("Path") or entry
    return {"entry": entry, "describe": describe}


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


def _stays_inside(path: Path, root: Path) -> bool:
    """Whether `path` (which may not exist yet) resolves to somewhere under `root`."""
    real, base = Path(os.path.realpath(path)), Path(os.path.realpath(root))
    return base in real.parents


def _save_slack_attachments(event: dict, project_id: str, thread_key: str) -> tuple[Optional[str], Optional[str]]:
    """Downloads a message's Slack attachments into this project's
    `inbox/<thread>/` directory so agy can read them as ordinary workspace
    files. Returns (note for agy's prompt, notice for the Slack thread); the
    notice is set only when something couldn't be taken in, and says how to
    work around it. Only files.slack.com URLs are fetched, with the bot
    token, so the token is never sent anywhere else. Filenames are reduced
    to their basename, so an attachment can't escape the inbox."""
    files = event.get("files") or []
    if not files:
        return None, None
    root = _project_root(project_id)
    if not root:
        return None, "添付ファイルの保存先となるプロジェクトが見つからず、添付は取得できなかった。"
    dest_dir = root / INBOX_DIR_NAME / thread_key
    # The agent can write the project, and this code runs outside its sandbox: a symlink it left
    # at inbox/ (or at a file name) must not redirect the download somewhere it cannot write.
    if not _stays_inside(dest_dir, root):
        return None, f":warning: `{INBOX_DIR_NAME}/` がプロジェクトの外を指しているため、添付は取り込めませんでした。"
    token = os.environ["SLACK_BOT_TOKEN"]
    saved, failed = [], []
    overflow = len(files) > INBOX_MAX_FILES
    for f in files[:INBOX_MAX_FILES]:
        name = re.sub(r"[^\w.\-]", "_", Path(f.get("name") or "file").name)[:120] or "file"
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
            saved.append(f"{INBOX_DIR_NAME}/{thread_key}/{name}")
        except Exception:
            log.exception("failed to download Slack attachment %s", name)
            failed.append(name)
    parts = []
    if saved:
        parts.append("添付ファイル（プロジェクト直下の相対パス）: " + ", ".join(saved))
    if failed:
        parts.append("取得できなかった添付: " + ", ".join(failed))
    agent_note = "\n".join(parts) or None

    notice = None
    if overflow or failed:
        reasons = []
        if overflow:
            reasons.append(f"{len(files) - INBOX_MAX_FILES}件は件数の上限超過")
        if failed:
            reasons.append("サイズ超過または取得失敗: " + ", ".join(failed))
        notice = (":warning: 添付の一部を取り込めませんでした（" + "／".join(reasons) + "）。\n"
                  + ATTACHMENT_OVERFLOW_HINT.format(files=INBOX_MAX_FILES, mb=INBOX_MAX_BYTES // (1024 * 1024)))
    return agent_note, notice


def _extract_uploadable_files(response_text: str, project_id: str, conversation_id: str) -> list[Path]:
    """Finds file:// links in agy's response (e.g. "generated this chart:
    file:///.../chart.png") that point at real, safely-scoped local files,
    so the bridge can upload them to Slack directly instead of leaving a
    dead file:// link nothing in Slack can open. Deliberately narrow:
    - only image/document-ish extensions (UPLOADABLE_EXTS), never an
      arbitrary file agy happens to mention;
    - only under this project's own workspace (per _project_root) or this
      conversation's own brain/artifact directory - never an arbitrary
      absolute path, which could otherwise leak something sensitive
      elsewhere on the box if a response ever named one;
    - must actually exist, be a plain file, and be under the size cap.
    """
    roots = []
    proj_root = _project_root(project_id)
    if proj_root and proj_root.is_dir():
        roots.append(proj_root.resolve())
    brain_dir = AGY_BRAIN_DIR / conversation_id
    if brain_dir.is_dir():
        roots.append(brain_dir.resolve())
    if not roots:
        return []

    found: list[Path] = []
    seen: set[str] = set()
    for m in _FILE_LINK_RE.finditer(response_text or ""):
        raw = m.group(1)
        if raw in seen:
            continue
        seen.add(raw)
        try:
            p = Path(raw).resolve()
        except (OSError, ValueError):
            continue
        if p.suffix.lower() not in UPLOADABLE_EXTS:
            continue
        if not any(p == root or root in p.parents for root in roots):
            continue
        try:
            if not p.is_file() or p.stat().st_size > UPLOAD_MAX_BYTES:
                continue
        except OSError:
            continue
        found.append(p)
        if len(found) >= 5:  # sane cap per reply
            break
    return found


def _descendant_pids(pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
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


def _kill_process_tree(pid: int) -> None:
    """Kills agy and everything it started. Tool children (e.g. a script that
    opens a local OAuth callback server) can call setsid and survive a plain
    kill of agy, then keep holding their ports and files."""
    targets = _descendant_pids(pid) + [pid]
    for target in targets:
        try:
            os.kill(target, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _stdout_tail(stdout: str, lines: int = 20, max_chars: int = 6000) -> str:
    """Trailing slice of agy's stdout for crash diagnostics."""
    tail = "\n".join((stdout or "").splitlines()[-lines:])
    if not tail.strip():
        return "(empty)"
    return tail[-max_chars:]


def _sandboxed(cmd: list, root: Optional[Path], sandbox_cfg: Optional[dict]) -> list:
    """agy's command wrapped in bwrap (tools/sandbox.py). Raises sandbox.SandboxError: agy is
    never run without it."""
    return sandbox.wrap(cmd, root, sandbox_cfg, prefix=Path(__file__).resolve().parent,
                        config_dir=CONFIG_PATH.resolve().parent, state_db=STATE_PATH.resolve())


SANDBOX_FAILED_PREFIX = "隔離(bwrap)を用意できないため agy を実行しません"


def run_agy(text: str, project_id: str, conversation_id: Optional[str],
            model: Optional[str] = None, effort: Optional[str] = None,
            permissions: Optional["ProjectPermissionsFile"] = None,
            channel_cfg: Optional[dict] = None) -> dict:
    # --output-format json only gives denied_actions as a bare
    # {"action": "command", "display_name": "RunCommand"} - not what was
    # actually denied. stream-json emits a step_update per tool call, so a
    # denied one carries the exact command line / file path / etc. Parse
    # that stream ourselves and fold the detail into the final result dict
    # under "_tool_errors" for the caller to report.
    cmd = [
        AGY_BIN, "-p", text,
        "--project", project_id,
        "--output-format", "stream-json",
        "--print-timeout", "0",
    ]
    # relaxed: agy asks nothing. The boundary is the sandbox below, which both modes run in.
    relaxed = _is_relaxed(channel_cfg)
    cmd += ["--dangerously-skip-permissions"] if relaxed else ["--mode", "accept-edits"]
    if conversation_id:
        cmd += ["--conversation", conversation_id]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    log.info("running agy for project=%s conversation=%s", project_id, conversation_id or "(new)")
    # agy's shell tool starts in the process's working directory. Without this it is the
    # bridge's own (the install dir under systemd), so relative paths and
    # `scratch/` would act on the install dir instead of the project.
    root = _project_root(project_id)
    if root is not None and not root.is_dir():
        root = None
    boxed = _sandboxed(cmd, root, (channel_cfg or {}).get("sandbox"))
    child = subprocess.Popen(boxed, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             cwd=str(root) if root is not None else None)
    try:
        out, err = child.communicate(timeout=AGY_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        _kill_process_tree(child.pid)
        child.communicate()
        raise RuntimeError(f"agy timed out after {AGY_TIMEOUT_SEC}s")
    proc = subprocess.CompletedProcess(cmd, child.returncode, out, err)
    if proc.returncode != 0:
        # stderr is often empty on a crash; the stream-json stdout up to that
        # point (last tool call / step) is the only trace of what agy was
        # doing. Log it, but keep it out of the exception text, which
        # _agy_failure_text pattern-matches.
        log.error("agy exited %s; last stdout:\n%s", proc.returncode, _stdout_tail(proc.stdout))

    result = None
    tool_errors = []
    tool_steps = set()
    raw_tool_events = []  # kept only for diagnostics (see _run_and_reply)
    last_tool_step: dict = {}
    error_steps: list = []  # step index of each entry in tool_errors
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # stray non-JSON line; the real payload is line-delimited JSON
        if event.get("event") == "result":
            result = event.get("result")
        elif event.get("event") == "step_update":
            step = event.get("step_update", {})
            if step.get("step_type") == "tool":
                raw_tool_events.append(step)
                last_tool_step[step.get("step_index")] = step
                # Only steps that actually finished count as progress -
                # denied/cancelled ones (an agent probing for what it can
                # get away with) must not keep the auto-retry going.
                if step.get("state") == "DONE":
                    tool_steps.add(step.get("step_index"))
                else:
                    tool_steps.discard(step.get("step_index"))
            if step.get("state") == "ERROR" and step.get("step_type") == "tool":
                info = step.get("tool_info", {})
                tool_errors.append({
                    "tool_name": step.get("tool_name"),
                    "parameters": info.get("parameters"),
                    "message": (info.get("error") or {}).get("message"),
                })
                error_steps.append(step.get("step_index"))

    # A denial that the *same command* later got past in this run (it ran and produced output)
    # is history, not an open request: reporting it would show finished work as waiting for an
    # approval. A denial the person still has to decide stays (the hook keeps denying a changed
    # script until it is approved, so that case never gets a later success).
    succeeded: dict = {}
    for idx, st in last_tool_step.items():
        info = st.get("tool_info") or {}
        c = (info.get("parameters") or {}).get("CommandLine")
        if (st.get("tool_name") == "run_command" and st.get("state") == "DONE"
                and "output" in info and c and isinstance(idx, int)):
            succeeded[c] = max(succeeded.get(c, -1), idx)
    if succeeded:
        kept = []
        for err, idx in zip(tool_errors, error_steps):
            c = (err.get("parameters") or {}).get("CommandLine")
            if (err.get("tool_name") == "run_command" and c in succeeded
                    and isinstance(idx, int) and succeeded[c] > idx):
                log.info("dropping a denial of %r: the same command succeeded later in this run", c)
                continue
            kept.append(err)
        tool_errors[:] = kept

    if proc.returncode != 0 and result is None:
        raise RuntimeError(f"agy exited {proc.returncode}: {proc.stderr.strip()[-2000:]}")
    if result is None:
        raise RuntimeError(f"agy produced no result event: {proc.stdout[-2000:]}")

    # Confirmed by testing: a denied command normally comes back as an ERROR
    # step carrying the command, but *sometimes* (same command, seemingly a
    # race in agy's async permission check) as a step that just ends DONE
    # with no error and - unlike every command that actually ran, which
    # carries "output" - no output either, while agy's stderr says the
    # command was "auto-denied". That silent form used to leave us with
    # neither a button nor even the command. It's recoverable from the
    # step's own parameters, so report it like the loud form.
    #
    # But "no output" is structurally ambiguous: a command that's silent on
    # *success* (git add, git status -s/git diff with nothing to report,
    # rm -f, ...) looks identical to one that never ran because it was
    # denied - both simply lack an "output" key. Confirmed live: granting
    # an already-silent command and retrying kept reporting it as denied
    # again, forever, even though (being silent on success) there's no way
    # to tell from this step alone that it didn't just quietly succeed. If
    # the command is already in permissions.allow, a fresh denial of the
    # exact same text is far less likely than it simply having run and said
    # nothing - so skip the inference for those and let them count as the
    # progress they almost certainly are, instead of looping a grant that
    # can't fix a command that was never actually the problem.
    already_allowed = set(permissions.list_entries(project_id)) if permissions else set()
    # A run that ends in an error (non-zero exit, a result with status ERROR) right after a
    # tool step was soft-denied leaves the same silent step, but agy's stderr then carries only
    # the error, not "auto-denied". The step in flight when the run ended is the one: report
    # it like the loud form, but only that last step (denied_actions is cumulative, so it
    # alone says nothing about this run).
    ended_in_error = proc.returncode != 0 and bool(result.get("denied_actions"))
    last_idx = max(last_tool_step) if last_tool_step else None
    if not relaxed and ("auto-denied" in proc.stderr or ended_in_error):
        for idx, step in last_tool_step.items():
            if "auto-denied" not in proc.stderr and idx != last_idx:
                continue
            info = step.get("tool_info") or {}
            # An MCP call headless agy auto-denied: the same silent form (DONE, no output),
            # with the stderr naming the "mcp" permission. The server/tool are in the
            # parameters, so report it like the loud form (message carries mcp(server/tool),
            # which _grantable_entry reads) and the grant button appears.
            if (step.get("tool_name") == "call_mcp_tool" and step.get("state") == "DONE"
                    and "output" not in info and 'required the "mcp" permission' in proc.stderr):
                p = info.get("parameters") or {}
                server, tool = p.get("ServerName"), p.get("ToolName")
                if server and tool and f"mcp({server}/{tool})" not in already_allowed:
                    tool_errors.append({
                        "tool_name": "call_mcp_tool",
                        "parameters": p,
                        "message": f'permission check failed for mcp "{server}/{tool}": '
                                   f"user denied permission for mcp({server}/{tool})\n"
                                   "(inferred: agy auto-denied the MCP call in headless mode)",
                    })
                    tool_steps.discard(idx)
                continue
            cmd = (info.get("parameters") or {}).get("CommandLine")
            if not (step.get("tool_name") == "run_command" and step.get("state") == "DONE"
                    and "output" not in info and cmd):
                continue
            if f"command({cmd})" in already_allowed:
                continue  # almost certainly a silent success, not a denial
            why = ("agy ended the step DONE with no output, and auto-denied it"
                   if "auto-denied" in proc.stderr else
                   "the run ended in an error right after this command ended DONE with no output")
            tool_errors.append({
                "tool_name": "run_command",
                "parameters": info.get("parameters"),
                "message": f'permission check failed for unsandboxed "{cmd}": '
                           f"user denied permission to run command:\n{cmd}\n(inferred: {why})",
            })
            tool_steps.discard(idx)  # a denied command is not progress

    result["_tool_errors"] = tool_errors
    result["_tool_steps"] = len(tool_steps)
    result["_tool_events"] = raw_tool_events
    result["_stderr"] = proc.stderr.strip()[-1500:]
    result["_exit_code"] = proc.returncode
    return result


def _text_to_section_blocks(text: str, chunk_size: int = 2900) -> list[dict]:
    """Slack section blocks cap out around 3000 chars; split long replies
    into several sections rather than truncating them."""
    text = text or "(empty response)"
    chunks = [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)] or [text]
    return [{"type": "section", "text": {"type": "mrkdwn", "text": c}} for c in chunks]


# Entries the person refused with the "拒否" button, per conversation: asked for again in the same
# conversation they are refused without a button (until restart).
_USER_DENIED: dict = {}


# Entries a refused-earlier question was already asked about, per conversation: the "you refused
# this earlier, allow it?" button is offered once per entry (an agent that keeps asking would
# otherwise bring a button back every turn).
_REFUSAL_ASKED: dict = {}


def _forget_user_denial(conversation_id: Optional[str], entries: list) -> None:
    """A person allowed these after all: they are no longer refused automatically."""
    if conversation_id:
        _USER_DENIED.get(conversation_id, set()).difference_update(entries)
        _REFUSAL_ASKED.get(conversation_id, set()).difference_update(entries)


def _remember_user_denial(conversation_id: Optional[str], entries: list) -> None:
    if conversation_id:
        _USER_DENIED.setdefault(conversation_id, set()).update(e for e in entries if isinstance(e, str))


def _build_reply_blocks(outgoing_text: str, tool_errors: list[dict], retry_id: str,
                        refused_entries: "set[str] | frozenset" = frozenset(),
                        base_blocks: "list[dict] | None" = None) -> list[dict]:
    """Reply blocks for a turn that hit at least one grantable denial: the
    text as usual, plus one pair of grant/retry buttons per distinct
    denied entry, and - only when 2 or more distinct entries showed up in
    this *same* turn - one more pair of "grant all of these at once"
    buttons, since clicking the individual ones one at a time would only
    ever grant one and immediately re-run the whole prompt, possibly
    hitting the others all over again. Denials we can't map to a
    permissions.allow entry (see _grantable_entry) stay text-only. An entry in
    `refused_entries` (the person refused it earlier in this conversation) gets only an
    "allow after all" button, and is left out of the grant-all pair. `base_blocks`, when given,
    replaces the section blocks made from `outgoing_text` (a reply shown as markdown blocks)."""
    blocks = list(base_blocks) if base_blocks is not None else _text_to_section_blocks(outgoing_text)
    entries: list[dict] = []
    seen: set[str] = set()
    for err in tool_errors:
        grantable = _grantable_entry(err)
        if not grantable or grantable["entry"] in seen:
            continue
        seen.add(grantable["entry"])
        entries.append(grantable)
        if len(entries) >= 9:  # stay well under Slack's block-count limit
            break

    for i, g in enumerate(entries):
        entry, describe = g["entry"], g["describe"]
        value = json.dumps({"retry_id": retry_id, "entries": [entry], "describe": describe})
        if entry in refused_entries:
            blocks.append({
                "type": "actions",
                "block_id": f"perm_{i}_{retry_id}",
                "elements": [{
                    "type": "button",
                    "text": {"type": "plain_text", "text": "やはり許可して再実行"},
                    "style": "primary",
                    "action_id": "grant_once",
                    "value": value,
                }],
            })
            continue
        blocks.append({
            "type": "actions",
            "block_id": f"perm_{i}_{retry_id}",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "許可して再実行"},
                    "style": "primary",
                    "action_id": "grant_once",
                    "value": value,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "拒否"},
                    "action_id": "deny_grant",
                    "value": value,
                },
            ],
        })
    entries = [g for g in entries if g["entry"] not in refused_entries]
    if len(entries) >= 2:
        all_entries = [g["entry"] for g in entries]
        all_describe = " / ".join(g["describe"] for g in entries)
        value = json.dumps({"retry_id": retry_id, "entries": all_entries, "describe": all_describe})
        blocks.append({
            "type": "actions",
            "block_id": f"perm_all_{retry_id}",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": f"表示された{len(entries)}件を全部許可して再実行"},
                    "style": "primary",
                    "action_id": "grant_once",
                    "value": value,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": f"表示された{len(entries)}件を全部拒否"},
                    "action_id": "deny_grant",
                    "value": value,
                },
            ],
        })

    return blocks


GREY_QUESTION_AUTO_RETRIES = 2
# The model (esp. the Flash tier) sometimes ends a turn with an empty response
# right after a tool result, mid-task. If the turn still ran tools, the task
# is progressing and the nudge is doing its job, so that doesn't spend the
# budget above - only a hard cap of its own.
GREY_QUESTION_PROGRESS_RETRIES = 5
# Permission buttons are a way for the agent to get a human to approve
# something, so an agent can (and one did: it read this file, then ran
# throwaway commands purely to make buttons appear) provoke denials on
# purpose. After this many button-bearing denials in a conversation within
# the window - without the user granting anything in between (see
# _reset_denial_throttle) - stop offering buttons and say so instead.
_DEFAULT_DENIAL_BUTTON_LIMIT = 3
_DEFAULT_DENIAL_BUTTON_WINDOW_SEC = 600
# Overridable in config.yaml under `permission_throttle:` (see apply_permission_throttle).
DENIAL_BUTTON_LIMIT = _DEFAULT_DENIAL_BUTTON_LIMIT
DENIAL_BUTTON_WINDOW_SEC = _DEFAULT_DENIAL_BUTTON_WINDOW_SEC
_denial_log: dict = {}


def _recent(log_: dict, conversation_id: str) -> list:
    now = time.time()
    recent = [t for t in log_.get(conversation_id, []) if now - t < DENIAL_BUTTON_WINDOW_SEC]
    log_[conversation_id] = recent
    return recent


def _denial_throttle_reached(conversation_id: str) -> bool:
    return len(_recent(_denial_log, conversation_id)) >= DENIAL_BUTTON_LIMIT


def _denial_buttons_throttled(conversation_id: str) -> bool:
    throttled = _denial_throttle_reached(conversation_id)
    if not throttled:
        _recent(_denial_log, conversation_id).append(time.time())
    return throttled


def _reset_denial_throttle(conversation_id: Optional[str]) -> None:
    """A human just clicked a grant in this conversation: they're watching
    and engaged, so it isn't an unattended agent provoking prompts. Restart
    the count (a legit trial-and-error session used to trip the limit while
    the user was approving every step)."""
    if conversation_id:
        _denial_log.pop(conversation_id, None)


AUTO_RETRY_TEXT = (
    "作業の続きをお願いします。直前のターンが途中で終わっているので、そのまま続行してください。"
    "ツールが「キャンセル」された場合は、権限が無いだけです。原因調査のために、"
    "ブリッジやagyの内部（ソース・設定・ログ）を調べないでください。"
    "必要な操作を実行しようとして、拒否されたらそれを報告してください。"
)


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
    if "timed out after" in err:
        minutes = AGY_TIMEOUT_SEC // 60
        return (f":x: agy が {minutes} 分で打ち切られました。途中で止まっていた処理（認証待ちなど）が無いか確認してください。"
                "止まっていた処理は、この bridge が停止させています。")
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


def _run_and_reply(client, store: "ThreadStore", permissions: "ProjectPermissionsFile",
                    channel_id: str, thread_key: str, project_id: str,
                    conversation_id: Optional[str], text: str, persona_kwargs: dict,
                    status_text: str = "考え中です...",
                    remember_text: Optional[str] = None,
                    auto_retries_left: int = GREY_QUESTION_AUTO_RETRIES,
                    progress_retries_left: int = GREY_QUESTION_PROGRESS_RETRIES,
                    model: Optional[str] = None, effort: Optional[str] = None,
                    channel_cfg: Optional[dict] = None) -> None:
    """Runs one agy turn and posts the reply, attaching permission-grant
    buttons if a run_command call got denied. Shared by the normal message
    handler and by the grant_once/grant_permanent retry flow.

    `remember_text` is what gets saved as the prompt to replay on a *future*
    grant-and-retry, if this turn hits another denial - defaults to `text`
    itself, but the retry flow passes the original, unwrapped prompt here so
    a chain of several denials in the same message doesn't nest another
    "please run <cmd> now" instruction inside the last one every time."""
    try:
        result = _run_with_status(
            client, channel_id, thread_key, status_text, persona_kwargs,
            run_agy, text, project_id, conversation_id,
            model=model, effort=effort, permissions=permissions, channel_cfg=channel_cfg,
        )
    except sandbox.SandboxError as exc:
        log.error("sandbox unavailable: %s", exc)
        client.chat_postMessage(channel=channel_id, thread_ts=thread_key,
                                text=_agy_failure_text(f"{SANDBOX_FAILED_PREFIX}: {exc}"), **persona_kwargs)
        return
    except Exception as exc:
        log.exception("agy invocation failed")
        client.chat_postMessage(
            channel=channel_id, thread_ts=thread_key,
            text=_agy_failure_text(str(exc), model, conversation_id),
            **persona_kwargs,
        )
        return

    log.info("agy result=%r", {k: v for k, v in result.items() if k not in ("_tool_events", "_stderr")})
    if result.get("denied_actions") and not result.get("_tool_errors"):
        # agy says something was denied, yet no tool step came back as an
        # error we can read (the "Tool execution was canceled" case): dump
        # the raw tool events and stderr, to find out whether the denied
        # command is recoverable from them (so a grant button could be
        # offered) or agy simply doesn't say.
        log.info("DIAG denied_actions without tool_errors: tool_events=%s stderr=%r",
                  json.dumps(result.get("_tool_events", [])[-12:], ensure_ascii=False)[:6000],
                  result.get("_stderr"))
    failure_text = None
    if result.get("status") != "SUCCESS":
        log.error("agy returned non-SUCCESS status: %r", result)
        failure_text = _agy_failure_text(result.get("error") or "", model, result.get("conversation_id") or conversation_id)
        if "利用枠" not in failure_text:
            failure_text = f":x: agy status={result.get('status')}: {result.get('error') or '(no error detail)'}"
        # An error that ended the run does not make a permission denial from the same run
        # go away: when there is one, carry on so its button is still offered
        # (otherwise the person sees only the error and can never allow the command).
        if not result.get("_tool_errors") or not result.get("conversation_id"):
            client.chat_postMessage(channel=channel_id, thread_ts=thread_key,
                                    text=failure_text, **persona_kwargs)
            return

    conversation_id = result["conversation_id"]
    store.put(channel_id, thread_key, conversation_id, project_id)
    # Pull out ```mermaid blocks and render them to PNGs *before* markdown
    # conversion - the placeholder text _extract_and_render_mermaid leaves
    # behind is plain prose, not something markdown_to_mrkdwn needs to
    # touch, and the images themselves are uploaded below, after the text
    # post, same as any other generated-file upload.
    mermaid_dir = AGY_BRAIN_DIR / conversation_id / "scratch" / "mermaid"
    if _stays_inside(mermaid_dir, AGY_BRAIN_DIR):
        raw_response, mermaid_images = _extract_and_render_mermaid(result.get("response"), mermaid_dir)
    else:
        log.warning("not rendering mermaid: %s points outside the brain dir", mermaid_dir)
        raw_response, mermaid_images = result.get("response") or "", []
    # Built up as separate parts and joined at the end, so "(empty
    # response)" only ever shows up when there's truly nothing else to
    # say - not as noise sitting above a warning/error section that
    # already explains why the response was empty.
    parts: list[str] = []
    response_text = markdown_to_mrkdwn(raw_response)
    # A reply with a table is shown as Slack markdown blocks (a real table, copy-pasteable);
    # everything else keeps the mrkdwn sections. The mrkdwn text stays as the fallback `text`.
    gfm_reply = _normalize_fences(raw_response) if raw_response and _has_gfm_table(_normalize_fences(raw_response)) else None
    if response_text:
        parts.append(response_text)
    if failure_text:
        parts.append(failure_text)

    tool_errors = result.get("_tool_errors") or []
    relaxed = _is_relaxed(channel_cfg)   # no buttons, no grants: whatever failed is just reported
    if not tool_errors and not relaxed:
        # A turn with no fresh tool denials is our signal that whatever
        # this conversation needed permissions for is done (for now) -
        # release any temp grants it's been holding since an earlier
        # grant_once click (see _grant_and_retry), instead of tearing one
        # down the moment a *different* one gets granted. Safe across
        # conversations: clear_temp_grants only returns entries no other
        # conversation still needs.
        for entry in store.clear_temp_grants(conversation_id, project_id):
            log.info("auto-releasing temp grant (clean turn, conversation=%s, project=%s): %r",
                      conversation_id, project_id, entry)
            permissions.remove_entry(project_id, entry)

    # Not every tool-step error is a permission denial - e.g.
    # replace_file_content can fail because its target text no longer
    # matches the file (a real edit bug, nothing a grant would fix).
    # Reporting that as "denied due to insufficient permission" with a
    # grant button would be actively misleading, so split them apart.
    # Each list is also de-duplicated by its rendered text - agy sometimes
    # reports the exact same failure more than once in one turn (e.g. two
    # identical replace_file_content attempts), which otherwise shows up
    # as the same line repeated verbatim.
    def _dedupe(errors: list[dict]) -> list[dict]:
        seen_lines: set[str] = set()
        out = []
        for e in errors:
            line = _describe_tool_error(e)
            if line in seen_lines:
                continue
            seen_lines.add(line)
            out.append(e)
        return out

    permission_candidates = [] if relaxed else _dedupe([e for e in tool_errors if _is_permission_error(e)])
    blocked_errors = _dedupe([e for e in tool_errors if _is_deny_rule_error(e)])
    other_errors = _dedupe([e for e in tool_errors
                             if (relaxed or not _is_permission_error(e)) and not _is_deny_rule_error(e)])

    # Split off denials that only *look* like an ordinary permission gap -
    # a button offering to "grant and retry" would be actively misleading
    # for these, since granting (again) can't fix either cause (see
    # _stuck_denial_reason).
    stuck_errors: list[tuple[dict, str]] = []
    permission_errors: list[dict] = []
    for e in permission_candidates:
        reason = _stuck_denial_reason(e, permissions, project_id)
        if reason:
            stuck_errors.append((e, reason))
        else:
            permission_errors.append(e)

    # Already refused by the person in this conversation: refuse again, no button.
    refused = _USER_DENIED.get(conversation_id) or set()
    refused_errors = [e for e in permission_errors if (_grantable_entry(e) or {}).get("entry") in refused]
    refused_offer: list[dict] = []
    if refused_errors:
        permission_errors = [e for e in permission_errors if e not in refused_errors]
        asked_before = _REFUSAL_ASKED.setdefault(conversation_id, set()) if conversation_id else set()
        refused_offer = [e for e in refused_errors
                         if (_grantable_entry(e) or {}).get("entry") not in asked_before]
        for e in refused_offer:
            asked_before.add((_grantable_entry(e) or {}).get("entry"))
        repeated = [e for e in refused_errors if e not in refused_offer]
        if refused_offer:
            lines = "\n".join(f"- {_describe_tool_error(e)}" for e in refused_offer)
            parts.append(
                ":question: 以前あなたが拒否した操作ですが、許可しますか？\n"
                f"{lines}\n許可する場合は、下のボタンでこの会話だけ許可して再実行できます。"
            )
        if repeated:
            lines = "\n".join(f"- {_describe_tool_error(e)}" for e in repeated)
            parts.append(
                ":no_entry_sign: 先ほどあなたが拒否したため、自動で拒否しました（確認のボタンは、さきほど出しています）:\n"
                f"{lines}\n恒久的に必要な操作は、運用担当にプロジェクトの許可リストへの追加を依頼してください。"
            )
    # other_errors (no buttons) is deliberately placed *before*
    # permission_errors (which gets buttons) in the text, not after -
    # confirmed by testing: the buttons always render at the very end of
    # the message, below every text section, regardless of which section
    # they logically belong to. Putting the button-less section last would
    # leave the buttons visually stuck right below unrelated text, making
    # it look like they applied to that instead of the (possibly much
    # earlier) permission-denied section.
    if other_errors:
        log.warning("agy non-permission tool errors: %r", other_errors)
        lines = "\n".join(f"- {_describe_tool_error(e)}" for e in other_errors)
        parts.append(
            ":x: 一部のツール実行が失敗しました（権限の問題ではありません。"
            "内容を確認してagyに指示し直してください）:\n"
            f"{lines}"
        )
    if blocked_errors:
        log.warning("agy hit deny rules: %r", blocked_errors)
        lines = "\n".join(f"- {_describe_tool_error(e)}" for e in blocked_errors)
        parts.append(
            ":no_entry_sign: 次の操作は拒否ルール（`permissions.deny`）で禁止されているため実行できません"
            "（許可はできません）:\n"
            f"{lines}"
        )
    if stuck_errors:
        log.warning("agy denials that aren't really a permission gap: %r", stuck_errors)
        lines = "\n".join(f"- {_describe_tool_error(e)}\n  → {reason}" for e, reason in stuck_errors)
        parts.append(
            ":grey_question: 権限不足のように見えますが、許可しても直らないと判断したため、"
            "ボタンは出していません:\n"
            f"{lines}\n"
            "内容を確認し、別の指示を出してください。"
        )
    buttons_throttled = bool(permission_errors) and _denial_buttons_throttled(conversation_id)
    if permission_errors:
        log.warning("agy permission errors: %r (buttons throttled=%s)", permission_errors, buttons_throttled)
        lines = "\n".join(f"- {_describe_tool_error(e)}" for e in permission_errors)
        if buttons_throttled:
            parts.append(
                ":no_entry: 短時間に権限拒否が続いたため、許可ボタンを一時停止しました"
                "（エージェントが権限確認を繰り返している可能性があります）。拒否された操作:\n"
                f"{lines}\n"
                "恒久的に必要な操作は、運用担当にプロジェクトの許可リストへの追加を依頼してください。"
            )
        else:
            parts.append(
                ":warning: 一部のツール実行が権限不足で拒否されました:\n"
                f"{lines}\n"
                "下のボタンでこの会話だけ許可して再実行できます（今後もずっと許可したい場合は、"
                "運用担当にプロジェクトの許可リストへの追加を依頼してください）。"
            )
    if not tool_errors and result.get("denied_actions") and not result.get("response"):
        # Confirmed by testing (see GREY_QUESTION_AUTO_RETRIES and the log
        # analysis behind its value): this situation usually clears up on
        # its own if you just ask again, since it's often an async
        # permission check that hadn't resolved yet rather than a real,
        # persistent denial - so try that automatically first, silently,
        # a bounded number of times, before bothering a human. Bounded
        # deliberately (never looped until it stops happening) to cap the
        # cost/time of a run that's stuck for a real reason. This can
        # never fire back-to-back with a genuine denial in the *same*
        # turn - tool_errors must be empty to get here at all, so the
        # moment a real, actionable denial shows up, this whole branch is
        # skipped in favor of the permission_errors/other_errors handling
        # above, buttons and all, with no further auto-retry.
        made_progress = (result.get("_tool_steps") or 0) > 0
        if (progress_retries_left > 0) if made_progress else (auto_retries_left > 0):
            log.info("empty response with stale denied_actions (num_turns=%s, tool_steps=%s) - "
                      "auto-retrying (no-progress left=%d, progress left=%d)",
                      result.get("num_turns"), result.get("_tool_steps"),
                      auto_retries_left, progress_retries_left)
            _run_and_reply(
                client, store, permissions, channel_id, thread_key, project_id,
                conversation_id, AUTO_RETRY_TEXT, persona_kwargs,
                status_text="反応が無かったので自動的に再試行しています...",
                remember_text=remember_text if remember_text is not None else text,
                auto_retries_left=auto_retries_left if made_progress else auto_retries_left - 1,
                progress_retries_left=progress_retries_left - 1 if made_progress else progress_retries_left,
                model=model, effort=effort, channel_cfg=channel_cfg,
            )
            return

        # `denied_actions` (like duration_seconds/usage in the same result)
        # is cumulative for the whole conversation, not scoped to this turn,
        # and never clears once set - confirmed by testing: it stays set on
        # every later turn even when that turn has real, substantive
        # content (agy did make genuine progress and reported back). So
        # this note is only useful/accurate on a turn that *also* came back
        # with an empty response - pairing it with real response text would
        # misleadingly suggest nothing happened when something clearly did.
        denied_desc = ", ".join(
            d.get("display_name") or d.get("action") or "?" for d in result["denied_actions"]
        )
        if made_progress:
            # Empty response, but tools did run this turn: the model just
            # keeps ending its turns early mid-task, and the automatic
            # nudges ran out. The old "past denial" wording would be
            # misleading here - the denial flag is stale, not the cause.
            parts.append(
                ":hourglass: モデルが作業の途中で空の応答を返してターンを終えることを繰り返しました"
                "（自動で続行を促しましたが、まだ作業の途中のようです）。"
                "「続けて」と送ると再開します。"
            )
        elif result.get("num_turns") == 1:
            # Confirmed by testing: this can happen on a conversation's
            # very first turn, when a tool call ran async (WaitMsBeforeAsync)
            # and its permission check only resolved *after* this print-mode
            # call had already captured its stream and returned - so there's
            # no earlier turn for anything to be "past" from; saying so
            # would be flatly wrong, not just imprecise.
            parts.append(
                f":grey_question: 今回の処理中に非同期実行されていた操作({denied_desc})が"
                "権限不足で拒否されたようですが、結果が確定する前にこのターンが終了したため詳細は表示できません。"
                "もう一度はっきり「実行して」と頼んでください。"
            )
        else:
            parts.append(
                f":grey_question: この会話には過去に拒否された操作({denied_desc})が残っていますが、"
                "今回のターンでは新たなツール実行は発生しませんでした。"
                "もう一度はっきり「実行して」と頼んでください。"
            )

    outgoing_text = "\n\n".join(parts) if parts else "(empty response)"
    # Credential values the agent may have come across never go to Slack (tools/cred_profiles.py).
    outgoing_text = cred_profiles.mask(outgoing_text, cred_profiles.all_secrets(str(CONFIG_PATH.resolve().parent)))

    secrets = cred_profiles.all_secrets(str(CONFIG_PATH.resolve().parent))
    md_groups = None
    md_extra = ""
    if gfm_reply is not None:
        md_groups = _split_gfm(cred_profiles.mask(gfm_reply, secrets))
        md_extra = cred_profiles.mask("\n\n".join(parts[1:]), secrets) if response_text else outgoing_text
        if not md_groups:
            md_groups = None

    blocks = None
    button_errors = ([] if buttons_throttled else list(permission_errors)) + refused_offer
    if button_errors:
        retry_id = uuid.uuid4().hex[:12]
        store.put_retry(retry_id, channel_id, thread_key, project_id, conversation_id,
                         remember_text if remember_text is not None else text)
        refused = {(_grantable_entry(e) or {}).get("entry") for e in refused_offer}
        if md_groups:
            blocks = _build_reply_blocks(
                outgoing_text, button_errors, retry_id, refused_entries=refused,
                base_blocks=_markdown_last_blocks(md_groups[-1], md_extra))
        else:
            blocks = _build_reply_blocks(
                outgoing_text, button_errors, retry_id, refused_entries=refused)

    posts = _reply_posts(outgoing_text, blocks, md_groups, md_extra)

    for post_text, post_blocks in posts:
        log.info("posting to slack text=%r", post_text)
        try:
            client.chat_postMessage(
                channel=channel_id, thread_ts=thread_key,
                text=post_text, blocks=post_blocks, **persona_kwargs,
            )
        except Exception:
            # Confirmed by testing: a malformed block (e.g. a confirm dialog
            # that used to embed an arbitrarily long command and blew past
            # Slack's 300-char limit) makes this call fail outright and the
            # *entire* reply silently never reaches Slack - no buttons, no
            # text, nothing. A plain-text-only retry is worth far more than
            # losing real progress to a formatting bug - kept as a backstop
            # even now that the confirm dialogs are fixed-length by design.
            log.exception("failed to post reply with blocks, retrying as plain text")
            try:
                client.chat_postMessage(
                    channel=channel_id, thread_ts=thread_key,
                    text=post_text, **persona_kwargs,
                )
            except Exception:
                log.exception("plain-text fallback post also failed")

    # agy often reports a generated artifact (a chart, a report PDF, ...)
    # as a file:// link, which nothing in Slack can actually open - upload
    # the file itself so it's viewable right in the thread instead.
    for path in _extract_uploadable_files(result.get("response"), project_id, conversation_id):
        try:
            client.files_upload_v2(
                channel=channel_id, thread_ts=thread_key,
                file=str(path), filename=path.name, title=path.name,
            )
            log.info("uploaded generated file to slack: %s", path)
        except Exception:
            log.exception("failed to upload generated file %s", path)

    for path in mermaid_images:
        try:
            client.files_upload_v2(
                channel=channel_id, thread_ts=thread_key,
                file=str(path), filename=path.name, title="diagram",
            )
            log.info("uploaded rendered mermaid diagram to slack: %s", path)
        except Exception:
            log.exception("failed to upload mermaid diagram %s", path)


def build_app() -> App:
    channel_map = load_channel_map()
    store = ThreadStore(STATE_PATH)
    permissions = ProjectPermissionsFile(AGY_PROJECTS_DIR)
    locks = KeyedLocks()

    def _sweep_temp_grants() -> None:
        while True:
            time.sleep(AGY_TEMP_GRANT_SWEEP_INTERVAL_SEC)
            try:
                for project_id, entry in store.sweep_stale_temp_grants(AGY_TEMP_GRANT_MAX_AGE_SEC):
                    permissions.remove_entry(project_id, entry)
                    log.info("swept stale temp grant %r (project=%s, older than %ss without a clean turn)",
                              entry, project_id, AGY_TEMP_GRANT_MAX_AGE_SEC)
            except Exception:
                log.exception("temp-grant sweep failed")

    threading.Thread(target=_sweep_temp_grants, daemon=True).start()

    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    self_user_id = app.client.auth_test()["user_id"]
    mention_re = re.compile(rf"<@{re.escape(self_user_id)}>\s*")
    log.info("bridge bot user id=%s (mention required to start a new conversation)", self_user_id)

    @app.event("message")
    def handle_message(event, client, logger):  # noqa: ANN001 - Bolt signature
        # Ignore edits, deletes, bot messages, thread-broadcast echoes, etc.
        # A plain human message has no "subtype". This also quietly ignores
        # messages posted via an Incoming Webhook (e.g. a batch job posting
        # its results into the same channel) - those arrive with
        # subtype="bot_message". A message posted with a file attached has
        # subtype="file_share" and is still a human message, so let it through.
        if event.get("subtype") not in (None, "file_share"):
            return

        channel_id = event.get("channel")
        channel_cfg = channel_map.get(channel_id)
        if not channel_cfg:
            return  # not one of our bridged channels

        project_id = channel_cfg["project"]
        text = event.get("text", "")
        ts = event["ts"]
        incoming_thread_ts = event.get("thread_ts")
        is_reply = incoming_thread_ts is not None and incoming_thread_ts != ts
        thread_key = incoming_thread_ts if is_reply else ts

        conversation_id = store.get(channel_id, thread_key) if is_reply else None

        # Confirmed by testing: replying to *any* message opens a Slack
        # thread regardless of whether its root (or anything else in it)
        # was ever mentioned, ignored or not - so gating only on `is_reply`
        # let a reply to a completely un-mentioned message quietly start a
        # conversation, defeating the whole "mention to activate" premise.
        # A reply only skips the mention gate once its thread is already
        # *activated* (has a stored conversation) - which only happens once
        # some message in it passed this same gate - so replying in a
        # brand-new/never-activated thread needs its own mention, exactly
        # like a new top-level message; every later reply in that thread is
        # then mention-free as before.
        is_activating = not is_reply or conversation_id is None
        if is_activating:
            if not mention_re.search(text):
                return
            text = mention_re.sub("", text).strip()
            if not text:
                # Confirmed by testing: a mention with nothing else in the
                # message leaves an empty prompt, which agy itself rejects
                # outright ("error: Error: empty prompt") - run_agy() then
                # raises, and the generic exception handler further down
                # can only report a vague "invocation failed". Catch it
                # here instead, with a message that actually explains it.
                client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_key,
                    text="メンションだけじゃなくて、本文も書いてや。",
                    **_persona_kwargs(channel_cfg),
                )
                return

        resume_match = _RESUME_RE.match(text) if is_activating else None
        if resume_match:
            had_leading_backtick = resume_match.group(1) is not None
            conversation_id = resume_match.group(2)
            text = resume_match.group(3).strip()
            if had_leading_backtick and text.endswith("`"):
                text = text[:-1].rstrip()
            if not text:
                client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_key,
                    text="resumeの後にメッセージ本文も書いてや（例: `resume <会話ID> 続きをお願い`）",
                    **_persona_kwargs(channel_cfg),
                )
                return

        log.info("incoming text=%r channel=%s thread_key=%s conversation=%s%s",
                  text, channel_id, thread_key, conversation_id,
                  " (resumed)" if resume_match else "")

        attachment_note, attachment_notice = _save_slack_attachments(event, project_id, thread_key)
        if attachment_note:
            text = f"{text}\n\n{attachment_note}".strip()
        if attachment_notice:
            client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_key,
                text=attachment_notice,
                **_persona_kwargs(channel_cfg),
            )

        model, effort = channel_cfg.get("model"), channel_cfg.get("effort")
        with locks.get((channel_id, thread_key)):
            _run_and_reply(
                client, store, permissions, channel_id, thread_key, project_id,
                conversation_id, text, _persona_kwargs(channel_cfg),
                model=model, effort=effort, channel_cfg=channel_cfg,
            )

    def _grant_and_retry(body: dict, client, permanent: bool) -> None:
        action = body["actions"][0]
        try:
            payload = json.loads(action["value"])
        except (KeyError, json.JSONDecodeError):
            log.error("bad button value: %r", action.get("value"))
            return
        retry_id = payload.get("retry_id")
        entries = payload.get("entries") or []
        describe = payload.get("describe") or ", ".join(entries)
        ctx = store.get_retry(retry_id) if retry_id else None

        message = body.get("message") or {}
        origin_channel_id = body["channel"]["id"]
        message_ts = message.get("ts")

        if not ctx or not entries:
            if message_ts:
                client.chat_update(
                    channel=origin_channel_id, ts=message_ts,
                    text=":warning: このボタンは期限切れです。もう一度メッセージを送ってください。",
                    blocks=[],
                )
            return

        clicker = (body.get("user") or {}).get("username") or (body.get("user") or {}).get("id") or "?"
        log.info("%s permission grant for entries=%r by user=%s",
                  "permanent" if permanent else "one-time", entries, clicker)

        channel_cfg = channel_map.get(ctx["channel_id"], {})
        persona = _persona_kwargs(channel_cfg)
        if _is_relaxed(channel_cfg):    # a button left from before the channel was relaxed grants nothing
            if message_ts:
                client.chat_update(channel=origin_channel_id, ts=message_ts, blocks=[],
                                   text=":information_source: このチャンネルは `permission_mode: relaxed` のため、"
                                        "許可ボタンは使いません。もう一度メッセージを送ってください。")
            store.delete_retry(retry_id)
            return
        label = "恒久的に許可" if permanent else "今回だけ許可"
        conversation_id = ctx["conversation_id"]
        _reset_denial_throttle(conversation_id)
        _forget_user_denial(conversation_id, entries)

        for entry in entries:
            newly_added = permissions.add_entry(ctx["project_id"], entry)
            if permanent:
                store.promote_temp_grant(ctx["project_id"], entry)
            if newly_added and not permanent:
                # Deferred release (see _run_and_reply's clean-turn check
                # and the sweep thread below) instead of tearing this down
                # the moment *this one* retry finishes - so granting a
                # different entry later in the same conversation doesn't
                # undo it.
                store.add_temp_grant(conversation_id, entry)

        if message_ts:
            client.chat_update(
                channel=origin_channel_id, ts=message_ts,
                text=f":gear: {label}して再実行しています... (`{describe}`)",
                blocks=[],
            )

        # Confirmed by testing: agy doesn't always actually retry a
        # previously-denied action just because you resend the same
        # prompt - it can non-deterministically choose to give up instead
        # (an empty response, no fresh tool call at all), especially since
        # the tool's own denial message tells the model not to try to work
        # around it. Prefix an explicit instruction naming what was just
        # allowed, so the retry actually exercises the grant.
        retry_prompt = (
            f"(先ほど拒否された次の操作が許可されました。実行してください: `{describe}`)\n"
            + "\n"
            f"{ctx['prompt_text']}"
        )

        model, effort = channel_cfg.get("model"), channel_cfg.get("effort")
        try:
            _run_and_reply(
                client, store, permissions, ctx["channel_id"], ctx["thread_ts"],
                ctx["project_id"], conversation_id, retry_prompt, persona,
                status_text="許可して再実行しています...",
                remember_text=ctx["prompt_text"],
                model=model, effort=effort, channel_cfg=channel_cfg,
            )
        finally:
            store.delete_retry(retry_id)

    def _deny_and_retry(body: dict, client) -> None:
        action = body["actions"][0]
        try:
            payload = json.loads(action["value"])
        except (KeyError, json.JSONDecodeError):
            log.error("bad button value: %r", action.get("value"))
            return
        retry_id = payload.get("retry_id")
        describe = payload.get("describe") or "?"
        ctx = store.get_retry(retry_id) if retry_id else None

        message = body.get("message") or {}
        origin_channel_id = body["channel"]["id"]
        message_ts = message.get("ts")

        if not ctx:
            if message_ts:
                client.chat_update(
                    channel=origin_channel_id, ts=message_ts,
                    text=":warning: このボタンは期限切れです。もう一度メッセージを送ってください。",
                    blocks=[],
                )
            return

        clicker = (body.get("user") or {}).get("username") or (body.get("user") or {}).get("id") or "?"
        log.info("denied grant for %r by user=%s", describe, clicker)
        _remember_user_denial(ctx.get("conversation_id"), payload.get("entries") or [])

        # Deliberately no agy turn here: the permission_errors text this
        # button was attached to already told agy everything it knows about
        # the denial. Sending it a "you were denied" prompt just invited it
        # to guess at a workaround on its own initiative (exactly what
        # agent-safety-rules.md #2 asks it to get permission first) instead of waiting
        # for one from the user - so the thread simply sits here until the
        # user replies with what to do next.
        if message_ts:
            client.chat_update(
                channel=origin_channel_id, ts=message_ts,
                text=f":no_entry_sign: 拒否しました (`{describe}`)。"
                     "このスレッドに返信して、次の指示を送ってください。",
                blocks=[],
            )
        store.delete_retry(retry_id)

    @app.action("grant_once")
    def handle_grant_once(ack, body, client):  # noqa: ANN001 - Bolt signature
        ack()
        _grant_and_retry(body, client, permanent=False)

    @app.action("grant_permanent")
    def handle_grant_permanent(ack, body, client):  # noqa: ANN001 - Bolt signature
        ack()
        _grant_and_retry(body, client, permanent=True)

    @app.action("deny_grant")
    def handle_deny_grant(ack, body, client):  # noqa: ANN001 - Bolt signature
        ack()
        _deny_and_retry(body, client)

    return app


def check_agy_available() -> None:
    """Exit at startup, with a clear message, when AGY_BIN cannot be run. Under
    systemd --user the PATH is minimal (e.g. ~/.local/bin is not on it), and without
    this every agy call fails later with a bare FileNotFoundError."""
    if shutil.which(AGY_BIN) is None:
        sys.exit(f"agy not found: AGY_BIN={AGY_BIN!r} is not an executable on PATH={os.environ.get('PATH', '')!r}. "
                 "Set AGY_BIN to the absolute path of agy (e.g. in the env file).")


def main() -> None:
    check_agy_available()
    app = build_app()
    handler = SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    handler.start()


if __name__ == "__main__":
    main()
