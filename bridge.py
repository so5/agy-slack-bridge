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

import difflib
import hashlib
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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import yaml
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
import agy_models  # noqa: E402
import agy_settings  # noqa: E402
import cred_profiles  # noqa: E402
import grant_scope  # noqa: E402
import script_review  # noqa: E402
import safety_stack  # noqa: E402  (tools/ sits next to bridge.py in the install directory)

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
# Read-only here (see _safety_mechanism_problems): agy's global hook list and settings.
AGY_GLOBAL_HOOKS_PATH = Path("~/.gemini/config/hooks.json").expanduser()
AGY_GLOBAL_SETTINGS_PATH = Path("~/.gemini/antigravity-cli/settings.json").expanduser()
SAFETY_RULES_RELPATH = Path(".agents") / "rules" / "agent-safety-rules.md"
SAFETY_HOOK_NAME = "script-integrity"
SAFETY_MISSING_PREFIX = "安全機構が見つからないため agy を実行しません"
# Extensions worth auto-uploading a local file agy mentions by file:// link
# (a generated chart, report, etc.) - deliberately narrow so this can't turn
# into a generic "fetch me any file on the box" primitive.
UPLOADABLE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf", ".csv", ".xlsx", ".md", ".txt"}
UPLOAD_MAX_BYTES = 20 * 1024 * 1024

# --- Locally-operated config drift detection -------------------------------
# "Category B" files (local-tools.md's content, a project's own Drive/API
# access setup, ...) are deliberately NOT distributed from a shared
# template - they're specific to whoever runs this bridge and what they've
# installed/authorized. There's nothing upstream to diff against, so the
# trusted baseline is whatever a human last explicitly confirmed via the
# config_seal/config_restore Slack buttons (see _check_config_drift).
AGY_CONFIG_BACKUP_DIR = Path(
    os.environ.get("AGY_CONFIG_BACKUP_DIR", str(Path.home() / ".config" / "agy-slack-bridge" / "config-backups"))
)
AGY_CONFIG_DRIFT_CHECK_INTERVAL_SEC = int(os.environ.get("AGY_CONFIG_DRIFT_CHECK_INTERVAL_SEC", "1800"))


def _file_hash(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _config_backup_path(abs_path: str) -> Path:
    name = hashlib.sha256(abs_path.encode("utf-8")).hexdigest()[:20]
    return AGY_CONFIG_BACKUP_DIR / f"{name}.bak"


def _config_seal_blocks(rel_path: str, abs_path: str, text: str) -> list[dict]:
    value = json.dumps({"path": abs_path, "rel_path": rel_path})
    blocks = _text_to_section_blocks(text)
    blocks.append({
        "type": "actions",
        "elements": [{
            "type": "button",
            "text": {"type": "plain_text", "text": "この内容を正として確定"},
            "style": "primary",
            "action_id": "config_seal",
            "value": value,
        }],
    })
    return blocks


def _config_drift_blocks(rel_path: str, abs_path: str, text: str) -> list[dict]:
    value = json.dumps({"path": abs_path, "rel_path": rel_path})
    blocks = _text_to_section_blocks(text)
    blocks.append({
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "今の内容を新しく確定"},
                "style": "primary",
                "action_id": "config_seal",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "確定済みの内容に戻す"},
                "style": "danger",
                "action_id": "config_restore",
                "value": value,
            },
        ],
    })
    return blocks


CONFIG_PREVIEW_MAX_CHARS = 2500  # leaves room for the notice line so the
# whole message (notice + fence + preview) stays under _text_to_section_blocks'
# own 2900-char chunk size - otherwise a long preview could get split mid-fence.


def _read_text_preview(path: Path, max_chars: int = CONFIG_PREVIEW_MAX_CHARS) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"(読み取り失敗: {exc})"
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... (省略、全{len(text)}文字)"
    return text


def _config_diff_preview(old_text: str, new_text: str, max_chars: int = CONFIG_PREVIEW_MAX_CHARS) -> str:
    diff = "\n".join(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile="確定済み", tofile="現在", lineterm="",
    ))
    if not diff:
        return "(差分なし - 改行コード等、見た目に出ない違いの可能性があります)"
    if len(diff) > max_chars:
        diff = diff[:max_chars] + f"\n... (省略、全{len(diff)}文字)"
    return diff


def _check_config_drift(store: "ThreadStore", client, channel_id: str, channel_cfg: dict) -> None:
    """Hashes each of this channel's `watched_config_files` (relative to its
    agy project's workspace root) against the last sealed baseline, and
    posts a one-time (per hash) Slack message - with the actual content (or
    a diff) attached, not just a bare notice, so sealing isn't a blind click
    - with seal/restore buttons if it's unsealed or has drifted. A clean
    match is silent."""
    rel_paths = channel_cfg.get("watched_config_files") or []
    if not rel_paths:
        return
    proj_root = _project_root(channel_cfg["project"])
    if not proj_root:
        return
    persona = _persona_kwargs(channel_cfg)
    for rel_path in rel_paths:
        abs_path = proj_root / rel_path
        cur_hash = _file_hash(abs_path)
        if cur_hash is None:
            continue  # doesn't exist (yet) - nothing to protect
        abs_str = str(abs_path)
        baseline = store.get_config_baseline(abs_str)
        if baseline and baseline["content_hash"] == cur_hash:
            continue  # matches the sealed baseline - clean
        if store.get_last_notified_hash(abs_str) == cur_hash:
            continue  # already notified about this exact state; don't spam
        try:
            if baseline is None:
                notice = f":new: `{rel_path}` はまだ内容が確定(seal)されていません。内容:"
                preview = _read_text_preview(abs_path)
                text = f"{notice}\n```\n{preview}\n```"
                blocks = _config_seal_blocks(rel_path, abs_str, text)
            else:
                notice = (f":warning: `{rel_path}` の内容が、最後に確定した内容と一致しません"
                          f"（{baseline['sealed_at']} に {baseline['sealed_by'] or '?'} が確定）。差分:")
                old_text = _read_text_preview(Path(baseline["backup_path"]))
                new_text = _read_text_preview(abs_path)
                diff = _config_diff_preview(old_text, new_text)
                text = f"{notice}\n```\n{diff}\n```"
                blocks = _config_drift_blocks(rel_path, abs_str, text)
            client.chat_postMessage(channel=channel_id, text=text, blocks=blocks, **persona)
            store.mark_config_notified(abs_str, cur_hash)
        except Exception:
            log.exception("failed to post config-drift notice for %s", abs_str)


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


TELEMETRY_FEATURES = ("permission_stats",)
TELEMETRY_DEFAULTS = {feature: False for feature in TELEMETRY_FEATURES}
CHANNEL_TELEMETRY: dict = {}


def _set_yaml_value(text: str, path: list, value: str) -> str:
    """Sets `path` (e.g. ["channels", "C1", "telemetry", "permission_stats"]) to a
    scalar in a block-style YAML document, editing only that line (or
    inserting the missing keys) so every other line and comment stays as it
    was. Indentation is taken from the existing lines."""
    lines = text.splitlines(keepends=True)

    def indent_of(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def content_lines(start: int, end: int):
        return [i for i in range(start, end)
                if lines[i].strip() and not lines[i].lstrip().startswith("#")]

    region_start, region_end, parent_indent = 0, len(lines), -1
    for depth, key in enumerate(path[:-1]):
        found = None
        idx = content_lines(region_start, region_end)
        level_indent = indent_of(lines[idx[0]]) if idx else (parent_indent + 2 if parent_indent >= 0 else 0)
        for i in idx:
            if indent_of(lines[i]) == level_indent and re.match(r"^\s*" + re.escape(key) + r":(\s|$)", lines[i]):
                found = i
                break
        if found is None:
            child_indent = parent_indent + 2 if parent_indent >= 0 else 0
            new = []
            for k in path[depth:]:
                new.append(" " * child_indent + k + ":" + ("" if k != path[-1] else " " + value) + "\n")
                child_indent += 2
            if region_end > 0 and not lines[region_end - 1].endswith("\n"):
                lines[region_end - 1] += "\n"
            lines[region_end:region_end] = new
            return "".join(lines)
        k_indent = indent_of(lines[found])
        end = found + 1
        while end < region_end and (not lines[end].strip() or indent_of(lines[end]) > k_indent):
            end += 1
        region_start, region_end, parent_indent = found + 1, end, k_indent

    key = path[-1]
    idx = content_lines(region_start, region_end)
    child_indent = indent_of(lines[idx[0]]) if idx else (parent_indent + 2 if parent_indent >= 0 else 0)
    for i in idx:
        if indent_of(lines[i]) == child_indent and re.match(r"^\s*" + re.escape(key) + r":(\s|$)", lines[i]):
            lines[i] = " " * child_indent + key + ": " + value + "\n"
            return "".join(lines)
    insert_at = region_end
    if insert_at > 0 and not lines[insert_at - 1].endswith("\n"):
        lines[insert_at - 1] += "\n"
    lines.insert(insert_at, " " * child_indent + key + ": " + value + "\n")
    return "".join(lines)


def set_telemetry_flag(feature: str, enabled: bool, channel_id: Optional[str] = None) -> None:
    """Writes one telemetry entry into config.yaml - under the channel's own
    `telemetry:` block when channel_id is given, otherwise the top-level
    one - then updates the running value. Everything else in the file is
    left as it was."""
    path = (["telemetry", feature] if channel_id is None
            else ["channels", channel_id, "telemetry", feature])
    text = CONFIG_PATH.read_text(encoding="utf-8")
    new_text = _set_yaml_value(text, path, "true" if enabled else "false")
    tmp = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    if channel_id is None:
        TELEMETRY_DEFAULTS[feature] = enabled
    else:
        CHANNEL_TELEMETRY.setdefault(channel_id, {})[feature] = enabled


def telemetry_enabled(channel_id: Optional[str], feature: str) -> bool:
    """A channel's own setting wins, then the top-level one, then off."""
    if channel_id is not None and feature in CHANNEL_TELEMETRY.get(channel_id, {}):
        return CHANNEL_TELEMETRY[channel_id][feature]
    return TELEMETRY_DEFAULTS.get(feature, False)


def apply_permission_throttle(block) -> None:
    """Top-level `permission_throttle:` in config.yaml overrides the button / auto-grant limits
    (DENIAL_BUTTON_LIMIT, DENIAL_BUTTON_WINDOW_SEC, AUTO_GRANT_LIMIT). A missing key keeps the
    built-in default; a value that is not a positive integer is ignored with a warning."""
    global DENIAL_BUTTON_LIMIT, DENIAL_BUTTON_WINDOW_SEC, AUTO_GRANT_LIMIT
    DENIAL_BUTTON_LIMIT = _DEFAULT_DENIAL_BUTTON_LIMIT
    DENIAL_BUTTON_WINDOW_SEC = _DEFAULT_DENIAL_BUTTON_WINDOW_SEC
    AUTO_GRANT_LIMIT = _DEFAULT_AUTO_GRANT_LIMIT
    if not isinstance(block, dict):
        return
    for key in block:
        if key not in ("button_limit", "window_seconds", "auto_grant_limit"):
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
    AUTO_GRANT_LIMIT = pick("auto_grant_limit", AUTO_GRANT_LIMIT)


def load_channel_map() -> dict:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    for feature, enabled in (cfg.get("telemetry") or {}).items():
        if feature in TELEMETRY_DEFAULTS:
            TELEMETRY_DEFAULTS[feature] = bool(enabled)
    apply_permission_throttle(cfg.get("permission_throttle"))
    channel_map = cfg.get("channels") or {}
    for channel_id, entry in channel_map.items():
        CHANNEL_TELEMETRY[channel_id] = {
            feature: bool(enabled)
            for feature, enabled in ((entry or {}).get("telemetry") or {}).items()
            if feature in TELEMETRY_DEFAULTS
        }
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
        # Every permission ask and its outcome, args included, so that
        # entries asked for over and over can be reviewed (see
        # `/agy-permissions stats`) and promoted to a permanent grant.
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS permission_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL DEFAULT (datetime('now')),
                channel_id TEXT,
                conversation_id TEXT,
                event TEXT NOT NULL,
                entry TEXT NOT NULL,
                user TEXT
            )"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS channel_settings (
                channel_id TEXT PRIMARY KEY,
                model TEXT,
                effort TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )"""
        )
        # "Category B" locally-operated config files (local-tools.md, Drive
        # access config, ...) have no published upstream to re-fetch and
        # diff against, unlike the GitHub-distributed safety rules/hooks -
        # so the trusted baseline here is whatever a human last explicitly
        # "sealed" via the config_seal/config_restore buttons (see
        # _check_config_drift). last_notified_hash exists only so an
        # unresolved drift doesn't re-post the same Slack message every
        # sweep interval - it's set whenever we post, and compared against
        # on the next sweep so only an actual *change* re-notifies.
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS config_baselines (
                path TEXT PRIMARY KEY,
                content_hash TEXT,
                backup_path TEXT,
                sealed_at TEXT,
                sealed_by TEXT,
                last_notified_hash TEXT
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

    def latest_conversation(self, channel_id: str) -> Optional[str]:
        """The most recently active conversation in a channel - what
        `/agy-link` means by "current", since Slack won't deliver a slash
        command from inside a thread."""
        with self._lock:
            row = self._conn.execute(
                "SELECT conversation_id FROM threads WHERE channel_id=? "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (channel_id,),
            ).fetchone()
            return row[0] if row else None

    def get_config_baseline(self, path: str) -> Optional[dict]:
        """None only if this path has never been sealed - it may still have
        a row (just to remember `last_notified_hash` pre-seal; see
        mark_config_notified) with content_hash NULL, which doesn't count
        as a real baseline."""
        with self._lock:
            row = self._conn.execute(
                "SELECT content_hash, backup_path, sealed_at, sealed_by, last_notified_hash "
                "FROM config_baselines WHERE path=? AND content_hash IS NOT NULL",
                (path,),
            ).fetchone()
        if not row:
            return None
        return {"content_hash": row[0], "backup_path": row[1], "sealed_at": row[2],
                "sealed_by": row[3], "last_notified_hash": row[4]}

    def seal_config(self, path: str, content_hash: str, backup_path: str, sealed_by: Optional[str]) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO config_baselines (path, content_hash, backup_path, sealed_at, sealed_by, last_notified_hash)
                   VALUES (?, ?, ?, datetime('now'), ?, ?)
                   ON CONFLICT(path) DO UPDATE SET
                     content_hash=excluded.content_hash, backup_path=excluded.backup_path,
                     sealed_at=excluded.sealed_at, sealed_by=excluded.sealed_by,
                     last_notified_hash=excluded.last_notified_hash""",
                (path, content_hash, backup_path, sealed_by, content_hash),
            )
            self._conn.commit()

    def get_last_notified_hash(self, path: str) -> Optional[str]:
        """Works pre-seal too (unlike get_config_baseline), so an unsealed
        file's "still not sealed" notice doesn't repeat every sweep."""
        with self._lock:
            row = self._conn.execute(
                "SELECT last_notified_hash FROM config_baselines WHERE path=?", (path,),
            ).fetchone()
            return row[0] if row else None

    def mark_config_notified(self, path: str, content_hash: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO config_baselines (path, last_notified_hash) VALUES (?, ?)
                   ON CONFLICT(path) DO UPDATE SET last_notified_hash=excluded.last_notified_hash""",
                (path, content_hash),
            )
            self._conn.commit()

    def log_permission(self, channel_id: Optional[str], conversation_id: Optional[str],
                       event: str, entries: list, user: Optional[str] = None) -> None:
        if not telemetry_enabled(channel_id, "permission_stats"):
            return
        with self._lock:
            self._conn.executemany(
                "INSERT INTO permission_log (channel_id, conversation_id, event, entry, user) "
                "VALUES (?, ?, ?, ?, ?)",
                [(channel_id, conversation_id, event, e, user) for e in entries],
            )
            self._conn.commit()

    def permission_stats(self, days: int = 30, limit: int = 15, channel_id: Optional[str] = None) -> list:
        """(entry, requested, granted_once, granted_permanent, denied) for the
        most-asked-for entries in the last `days` days; channel_id None means
        all channels."""
        where, params = "ts >= datetime('now', ?)", [f"-{int(days)} days"]
        if channel_id is not None:
            where += " AND channel_id = ?"
            params.append(channel_id)
        with self._lock:
            return self._conn.execute(
                f"""SELECT entry,
                          SUM(event IN ('requested', 'throttled')),
                          SUM(event = 'granted_once'),
                          SUM(event = 'granted_permanent'),
                          SUM(event = 'denied')
                   FROM permission_log
                   WHERE {where}
                   GROUP BY entry
                   ORDER BY SUM(event IN ('requested', 'throttled')) DESC, MAX(id) DESC
                   LIMIT ?""",
                (*params, limit),
            ).fetchall()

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

    def get_channel_settings(self, channel_id: str) -> Optional[dict]:
        """The per-channel model/effort override set via `/agy-model set`,
        if any - takes precedence over that channel's static `model`/`effort`
        in config.yaml. None means "no override, use the config default"."""
        with self._lock:
            row = self._conn.execute(
                "SELECT model, effort FROM channel_settings WHERE channel_id=?",
                (channel_id,),
            ).fetchone()
        return {"model": row[0], "effort": row[1]} if row else None

    def set_channel_settings(self, channel_id: str, model: Optional[str], effort: Optional[str]) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO channel_settings (channel_id, model, effort, updated_at)
                   VALUES (?, ?, ?, datetime('now'))
                   ON CONFLICT(channel_id) DO UPDATE SET
                     model=excluded.model, effort=excluded.effort, updated_at=excluded.updated_at""",
                (channel_id, model, effort),
            )
            self._conn.commit()

    def clear_channel_settings(self, channel_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM channel_settings WHERE channel_id=?", (channel_id,))
            self._conn.commit()
            return cur.rowcount > 0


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
    if _is_script_changed_error(err):
        return f"{head} — スクリプトの内容が前回から変わっています"   # the hook's diff isn't shown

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
# Whether a string typed into /agy-permissions add/remove already looks like
# a full "<kind>(...)" entry (e.g. "read_url(example.com)") rather than a
# bare shell command that should get wrapped as command(<that>).
_FULL_ENTRY_RE = re.compile(r"^[a-z_]+\(.*\)$")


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


# The wording tools/hooks/script_integrity.py uses when a non-permanent script's content changed
# since the same command last ran (the hook stops it once; the ledger is already updated).
_SCRIPT_CHANGED_MARK = "の中身が、前回この同じコマンドを実行した時から変わっています"


def _is_script_changed_error(err: dict) -> bool:
    return err.get("tool_name") == "run_command" and _SCRIPT_CHANGED_MARK in (err.get("message") or "")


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


_GRANT_SCOPE_RULES: Optional[list] = None


def _grant_scopes() -> list:
    """tools/grant_scopes.json (installed with the code): see tools/grant_scope.py."""
    global _GRANT_SCOPE_RULES
    if _GRANT_SCOPE_RULES is None:
        here = Path(__file__).resolve().parent
        _GRANT_SCOPE_RULES = grant_scope.load_rules(here / "tools" / "grant_scopes.json", here)
    return _GRANT_SCOPE_RULES


def _permission_line(err: dict) -> str:
    """What a denied command is listed as above the buttons: the question for a command a
    grant scope covers, else the usual description."""
    g = _grantable_entry(err)
    if g and g.get("label"):
        return f"「{g['label']}」を許可しますか?\n  `{g['describe']}`"
    return _describe_tool_error(err)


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
        scope = grant_scope.match(cmd, _grant_scopes())
        if scope:
            return {"entry": f"command({scope['entry_command']})", "describe": cmd, "label": scope["label"]}
        return {"entry": f"command({cmd})", "describe": cmd}

    m = _ENTRY_IN_MESSAGE_RE.search(err.get("message") or "")
    if not m:
        return None
    entry = m.group(1)
    describe = params.get("Url") or params.get("FilePath") or params.get("Path") or entry
    return {"entry": entry, "describe": describe}


def _approve_changed_scripts(project_id: str, entries: list) -> None:
    """A person (grant button) or script review approved these entries: the content the
    integrity hook last denied a changed command with becomes the approved content, so the
    command runs. Mirrors tools/hooks/script_integrity.py approve_pending (the hook's own
    files: pending.json -> hashes.json, in the config dir the agent cannot write)."""
    try:
        root = _project_root(project_id)
        if root is None or not entries:
            return
        state = _integrity_state_dir(root)
        pending_path, hashes_path = state / "pending.json", state / "hashes.json"
        pending = json.loads(pending_path.read_text(encoding="utf-8")) if pending_path.exists() else {}
        if not pending:
            return
        try:
            hashes = json.loads(hashes_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            hashes = {}
        approved = []
        for cmdline in list(pending):
            g = _grantable_entry({"tool_name": "run_command", "parameters": {"CommandLine": cmdline}})
            if g and g["entry"] in entries:
                hashes[cmdline] = pending.pop(cmdline)
                approved.append(cmdline)
        if approved:
            for path, data in ((hashes_path, hashes), (pending_path, pending)):
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
                os.replace(tmp, path)
            log.info("approved changed script content for %d command(s)", len(approved))
    except Exception:
        log.exception("could not approve pending script content")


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


def _integrity_state_dir(root: Path) -> Path:
    """Where the script-integrity hook (tools/hooks/script_integrity.py) keeps
    this project's permanent-command seals: under the bridge's config dir, not
    in the (agent-writable) project. Must match the hook's `state_dir`."""
    key = hashlib.sha256(os.path.realpath(root).encode("utf-8")).hexdigest()[:16]
    return CONFIG_PATH.resolve().parent / "integrity" / key

class SafetyMechanismMissing(RuntimeError):
    """The safety mechanisms (rules, hook, deny rules) are absent for a project."""


_safety_repair_notices: list = []
_safety_repair_lock = threading.Lock()


def _safety_paths(project_id: str):
    prefix = Path(__file__).resolve().parent
    config_dir = CONFIG_PATH.resolve().parent
    root = _project_root(project_id)
    state_dir = _integrity_state_dir(root) if root is not None else None
    return prefix, config_dir, root, state_dir


def _safety_mechanism_problems(project_id: str) -> list:
    """What is missing of the safety mechanisms agy must never run without
    (see tools/safety_stack.py): the project's agent-safety rules, the global
    script-integrity hook and its script, the hook's state directory for this
    project, and the deny rules that keep the agent out of the bridge's
    install and config dirs. Only *presence* is checked: a policy the user
    deliberately loosened is theirs to make, but a mechanism that was deleted
    or never installed is not something the bridge will run without. An empty
    list = fine. A project without a workspace (agy's built-in chat-only
    project) has no project-side mechanisms; the machine-wide ones still apply."""
    prefix, config_dir, root, state_dir = _safety_paths(project_id)
    return safety_stack.check(prefix, config_dir, root, state_dir,
                              AGY_GLOBAL_HOOKS_PATH, AGY_GLOBAL_SETTINGS_PATH)


def _ensure_safety_mechanisms(project_id: str) -> list:
    """Checks; puts back what setup would have put there (only what is missing,
    never a user's own file); returns the problems that remain. What was
    repaired is logged and queued for a notice in the channel - something
    deleted them, and that is worth knowing."""
    problems = _safety_mechanism_problems(project_id)
    if any(p.fixable for p in problems):
        prefix, config_dir, root, state_dir = _safety_paths(project_id)
        done = safety_stack.repair(prefix, config_dir, root, state_dir,
                                   AGY_GLOBAL_HOOKS_PATH, AGY_GLOBAL_SETTINGS_PATH, problems)
        for line in done:
            log.warning("safety mechanism repaired (project=%s): %s", project_id, line)
        with _safety_repair_lock:
            _safety_repair_notices.extend(done)
        problems = _safety_mechanism_problems(project_id)
    return problems


def _take_safety_repair_notices() -> list:
    with _safety_repair_lock:
        notes = list(_safety_repair_notices)
        _safety_repair_notices.clear()
    return notes


def _require_safety_mechanisms(project_id: str) -> None:
    problems = _ensure_safety_mechanisms(project_id)
    if problems:
        raise SafetyMechanismMissing(
            f"{SAFETY_MISSING_PREFIX}（project={project_id}）:\n- " + "\n- ".join(p.message for p in problems)
            + "\n自動では直せませんでした。`tools/setup_agy_project.py` を実行して、足りないものを配置してください。")


_SCRIPT_INTERPRETER_BASENAMES = {
    "python", "python3", "python3.10", "python3.11", "python3.12", "python3.13",
    "python3.14", "bash", "sh", "zsh", "node", "ruby", "perl",
}
_SCRIPT_EXTS = (".py", ".sh", ".js", ".mjs", ".rb", ".pl")


def _unwrap_credential_command(tokens: list) -> list:
    """Same as script_integrity.unwrap_credential_command: the script behind a
    `cred_run.py --profile NAME -- [op run ... --] <script run>` prefix is what gets reviewed."""
    for i, tok in enumerate(tokens[:4]):
        if os.path.basename(tok) == "cred_run.py" and "--" in tokens[i + 1:]:
            inner = tokens[i + 1:][tokens[i + 1:].index("--") + 1:]
            if inner:
                head = inner[0]
                if os.path.basename(head) not in _SCRIPT_INTERPRETER_BASENAMES and not head.endswith(_SCRIPT_EXTS) \
                        and "--" in inner[1:]:
                    inner = inner[inner.index("--", 1) + 1:]
            return inner
    return tokens


def _resolve_permanent_script_path(entry: str, root: Path) -> Optional[str]:
    """Extracts the script a `command(...)` permission entry would run and
    resolves it to an absolute, normalized path under `root` - mirrors
    script_integrity.py's own find_script_targets so the two stay in
    agreement. Matching between the hook and this manifest is by resolved
    script path, not raw command text (text would miss the same script
    invoked a different way - absolute path, `./`-relative, ...). Returns
    None for anything that isn't "run this script" (e.g. a bare command
    with no script argument, or a non-command() entry kind like
    read_url(...)) - there's no script path to track for those."""
    if not (entry.startswith("command(") and entry.endswith(")")):
        return None
    cmdline = entry[len("command("):-1]
    try:
        tokens = shlex.split(cmdline)
    except ValueError:
        return None
    tokens = _unwrap_credential_command(tokens)
    if not tokens:
        return None
    head = tokens[0]
    head_base = os.path.basename(head)
    candidate = None
    if head_base in _SCRIPT_INTERPRETER_BASENAMES:
        for tok in tokens[1:]:
            if tok.startswith("-"):
                continue
            candidate = tok
            break
    elif head.endswith(_SCRIPT_EXTS):
        candidate = head
    if not candidate or not candidate.endswith(_SCRIPT_EXTS):
        return None
    return os.path.normpath(candidate if os.path.isabs(candidate) else os.path.join(str(root), candidate))


def _mark_permanent_command(project_id: str, entry: str, present: bool) -> None:
    """Keeps a project's `<config dir>/integrity/<key>/permanent.json` in sync
    with its *permanent* permissions.allow entries (never its one-time/temp
    grants) - the manifest script_integrity.py (the
    PreToolUse hook) reads to decide whether a run_command target needs
    git-commit enforcement or just the lighter hash-ledger check. Stores
    resolved script paths (see _resolve_permanent_script_path), not the
    raw entry text. Called from /agy-permissions add/remove, so the manifest stays
    accurate for every permanent grant made from Slack. (The installed Drive
    CLI is not sealed here: it lives in the install prefix, which the agent
    cannot write, not in the project.) Each path maps to the sha256 of the
    script content approved at grant time (the seal); re-adding re-seals."""
    root = _project_root(project_id)
    if not root:
        return
    script_path = _resolve_permanent_script_path(entry, root)
    if script_path is None:
        return
    path = _integrity_state_dir(root) / "permanent.json"
    try:
        pins = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (json.JSONDecodeError, OSError):
        pins = {}
    if not isinstance(pins, dict):
        pins = {}
    if present:
        digest = _file_hash(Path(script_path))
        if digest is None:
            log.warning("not sealing %s: cannot read it", script_path)
            return
        pins[script_path] = digest
    else:
        pins.pop(script_path, None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(sorted(pins.items())), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        log.exception("failed to update %s", path)


INBOX_MAX_FILES = 5
INBOX_MAX_BYTES = 20 * 1024 * 1024
INBOX_DIR_NAME = "inbox"


ATTACHMENT_OVERFLOW_HINT = (
    "取り込めなかったファイルがあります（1メッセージ{files}件まで、1件{mb}MBまで）。"
    "大きいファイルや多数のファイルは Google Drive などに置いて、共有URLをこのスレッドに貼ってください。"
    "agy がそのURLから取得します。"
)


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
            (dest_dir / name).write_bytes(data)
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


# How long a fetched `agy models` list is trusted before refetching, for
# /agy-model's validation and listing - that call shells out and can be slow,
# and the model catalog doesn't change within the lifetime of one bridge run.
AGY_MODELS_CACHE_TTL_SEC = 300
# The `agy models` list is cached in <config dir>/models-cache.json, shared with
# setup_agy_project.py (tools/agy_models.py): whichever fetches first saves it.
AGY_MODELS_FILE_TTL_SEC = 3600


_QUOTE_CHARS = "`\"'\u2018\u2019\u201c\u201d"


def _strip_quotes(text: str) -> str:
    """Drops backticks and quotes: IDs copied from the `/agy-model` list arrive wrapped in them."""
    return text.translate({ord(c): None for c in _QUOTE_CHARS})


def _fetch_agy_models() -> list[tuple[str, str]]:
    """The `agy models` list as (id, label). Best-effort: on any failure returns the
    last cached list (possibly empty) rather than raising, since this only feeds a UX
    nicety (listing/validating choices in /agy-model), not the actual --model flag
    passed to run_agy."""
    try:
        return agy_models.get_models(CONFIG_PATH.resolve().parent, AGY_BIN, AGY_MODELS_FILE_TTL_SEC)
    except Exception:
        log.warning("failed to fetch agy models", exc_info=True)
        return []


def _effective_model_effort(store: "ThreadStore", channel_id: str, channel_cfg: dict) -> tuple:
    """A /agy-model override for this channel, if set, otherwise the
    channel's static model/effort from config.yaml."""
    override = store.get_channel_settings(channel_id)
    if override:
        return override.get("model"), override.get("effort")
    return channel_cfg.get("model"), channel_cfg.get("effort")


_AGY_INSTALL_UUID_RE = re.compile(r'installation_uuid:\s*"([0-9a-fA-F-]+)"')
AGY_STATE_PBTXT = Path.home() / ".gemini" / "antigravity-cli" / "antigravity_state.pbtxt"


def _remote_instance_id() -> Optional[str]:
    """The <instance> in antigravity.google.com/r/<instance>. It's not the
    human-readable name `agy remote-control status` prints; it's the CLI's
    installation uuid plus "-v2" (the id the daemon logs as its
    remote-control connection). AGY_REMOTE_INSTANCE overrides it."""
    override = os.environ.get("AGY_REMOTE_INSTANCE")
    if override:
        return override
    try:
        m = _AGY_INSTALL_UUID_RE.search(AGY_STATE_PBTXT.read_text())
        return f"{m.group(1)}-v2" if m else None
    except Exception:
        log.warning("failed to read agy installation uuid", exc_info=True)
        return None


def _web_ui_link(conversation_id: str) -> Optional[str]:
    instance = _remote_instance_id()
    if not instance:
        return None
    return f"https://antigravity.google.com/r/{instance}?p={quote('c/' + conversation_id, safe='')}"


_NO_INSTANCE_TEXT = ":x: agy のインスタンスID（installation_uuid）が取得できません。"


# agy's built-in slash commands (the ones handled locally by the CLI itself,
# as opposed to skill commands like /plan or /boost, which are just prompts
# for the agent) come back instantly with a `command` field in the result
# and no conversation. `/agy <name>` uses this set to decide between
# "answer right here, ephemerally" and "run it as a normal agent turn".
# Fetched from `/help` so it tracks the installed agy; this is only the
# fallback for when that fetch fails.
_AGY_BUILTIN_FALLBACK = frozenset({
    "agents", "changelog", "config", "settings", "credits", "effort", "help",
    "hooks", "model", "permissions", "skills", "usage", "quota",
})
_agy_builtin_cache: dict = {"ts": 0.0, "names": frozenset()}
_HELP_LINE_RE = re.compile(r"^/(\S+)(?: \(([^)]*)\))?\t")


def _fetch_agy_builtin_commands(project_id: str) -> frozenset:
    now = time.time()
    if _agy_builtin_cache["names"] and now - _agy_builtin_cache["ts"] < AGY_MODELS_CACHE_TTL_SEC:
        return _agy_builtin_cache["names"]
    try:
        result = run_agy("/help", project_id, None)
        names = set()
        for line in (result.get("response") or "").splitlines():
            m = _HELP_LINE_RE.match(line)
            if m:
                names.add(m.group(1).lower())
                names.update(a.strip().lower() for a in (m.group(2) or "").split(",") if a.strip())
        if names:
            _agy_builtin_cache["ts"] = now
            _agy_builtin_cache["names"] = frozenset(names)
            return _agy_builtin_cache["names"]
    except Exception:
        log.warning("failed to fetch agy builtin slash commands", exc_info=True)
    return _agy_builtin_cache["names"] or _AGY_BUILTIN_FALLBACK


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


def run_agy(text: str, project_id: str, conversation_id: Optional[str],
            model: Optional[str] = None, effort: Optional[str] = None,
            permissions: Optional["ProjectPermissionsFile"] = None) -> dict:
    # --output-format json only gives denied_actions as a bare
    # {"action": "command", "display_name": "RunCommand"} - not what was
    # actually denied. stream-json emits a step_update per tool call, so a
    # denied one carries the exact command line / file path / etc. Parse
    # that stream ourselves and fold the detail into the final result dict
    # under "_tool_errors" for the caller to report.
    _require_safety_mechanisms(project_id)
    cmd = [
        AGY_BIN, "-p", text,
        "--project", project_id,
        "--output-format", "stream-json",
        "--print-timeout", "0",
        "--mode", "accept-edits",
    ]
    if conversation_id:
        cmd += ["--conversation", conversation_id]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    log.info("running agy for project=%s conversation=%s", project_id, conversation_id or "(new)")
    # agy's shell tool starts in the process's working directory. Without this it is the
    # bridge's own (the install dir under systemd), so relative paths, `scratch/` and
    # installed tools like scratch_clean.py would act on the install dir instead of the project.
    root = _project_root(project_id)
    child = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             cwd=str(root) if root is not None and root.is_dir() else None)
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
    if "auto-denied" in proc.stderr or ended_in_error:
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
# conversation they are refused without a review or a button (until restart or /agy-permissions add).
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


# Entries that run a script and were allowed in a conversation (automatically, or by a click) stay
# allowed until the age sweep (AGY_TEMP_GRANT_MAX_AGE_SEC) instead of at the first clean turn, so
# running the same script again in that conversation is not asked again. Lost on restart, which
# only means they are released at the next clean turn, as before.
_KEPT_SCRIPT_GRANTS: dict = {}


def _keep_for_conversation(project_id: str, conversation_id: str, entry: str) -> None:
    """Grants for a script, or widened by a grant scope, last for the conversation (the age
    sweep, at most an hour) instead of being released at the first clean turn."""
    root = _project_root(project_id)
    scoped = (entry.startswith("command(") and entry.endswith(")")
              and grant_scope.is_scope_entry(entry[len("command("):-1], _grant_scopes()))
    if scoped or _is_cleanup_entry(entry) or (root is not None and _resolve_permanent_script_path(entry, root)):
        _KEPT_SCRIPT_GRANTS.setdefault(conversation_id, set()).add(entry)


_SCRATCH_CLEAN_PATH = Path(__file__).resolve().parent / "tools" / "scratch_clean.py"


def _is_cleanup_entry(entry: str) -> bool:
    return entry.startswith("command(") and f" -I {_SCRATCH_CLEAN_PATH} --root " in entry


def _cleanup_for(project_id: str, entries: list) -> Optional[dict]:
    """The deletion grant that goes with allowing a script the agent made under the project's
    scratch/: {"entry", "prefix"}, or None. `rm` cannot be granted for one path (agy's prefix match
    lets more paths follow), so the grant is for tools/scratch_clean.py, which checks its own
    arguments, with the project root fixed in the granted prefix."""
    root = _project_root(project_id)
    if root is None:
        return None
    scratch = os.path.realpath(root / "scratch")
    for entry in entries:
        path = _resolve_permanent_script_path(entry, root)
        if path and os.path.realpath(path).startswith(scratch + os.sep) and _writable_by_us(path):
            py = Path(__file__).resolve().parent / ".venv" / "bin" / "python"
            parts = [str(py), "-I", str(_SCRATCH_CLEAN_PATH), "--root", str(root)]
            if any(re.search(r"\s", x) or _SHELL_SYNTAX.search(x) for x in parts):
                return None
            prefix = " ".join(parts)
            return {"entry": f"command({prefix})", "prefix": prefix}
    return None


def _cleanup_note(cleanup: dict) -> str:
    return (f"(使い終わった `scratch/` のスクリプトを削除するときは、`rm` ではなく、必ず次の形で実行してください: "
            f"`{cleanup['prefix']} <削除するパス>`)\n")


def _grant_cleanup(store: "ThreadStore", permissions: "ProjectPermissionsFile", project_id: str,
                   conversation_id: str, cleanup: dict) -> None:
    if permissions.add_entry(project_id, cleanup["entry"]):
        store.add_temp_grant(conversation_id, cleanup["entry"])
    _keep_for_conversation(project_id, conversation_id, cleanup["entry"])


_SHELL_SYNTAX = re.compile(r"[<>|&;`$(){}\n]")


def _is_plain_command(command: str) -> bool:
    """No redirection, pipe, substitution or chaining. agy's allow matching is a prefix match, so a
    granted `command(python3 a.py)` also lets `python3 a.py > /anywhere` through; only a command
    without shell syntax is granted automatically, so what was reviewed is what was granted."""
    return not _SHELL_SYNTAX.search(command or "")


SCRIPT_SHOWN_CHARS = 2500
# Said wherever a script is about to be allowed: the hook only stops a changed script once, and a
# repeat of the same command (by the agent, unasked) is fine - the person's OK covers the conversation.
SCRIPT_GRANT_NOTE = "（許可は、この会話の間（最大 1 時間）有効です。同じコマンドの再実行も許可されます）"
_FILE_RULE_PREFIXES = ("read_file(", "write_file(")


def _file_rules(project_id: str, permissions: "ProjectPermissionsFile") -> dict:
    """The file read/write rules agy enforces on its own tools: machine-wide
    settings.json deny/allow plus the project's allow list. They don't bind what a
    script does itself, so the script review (stage 1) checks the script against them."""
    try:
        perms = (agy_settings.load_json(AGY_GLOBAL_SETTINGS_PATH).get("permissions") or {})
    except Exception:
        perms = {}

    def pick(entries):
        return [e for e in entries or [] if isinstance(e, str) and e.startswith(_FILE_RULE_PREFIXES)]
    return {"deny": pick(perms.get("deny")),
            "allow": pick(perms.get("allow")) + pick(permissions.list_entries(project_id))}


def _script_listing(text: str, truncated: bool) -> str:
    shown = text[:SCRIPT_SHOWN_CHARS].replace("```", "ˋˋˋ")   # keep the script from closing our code block
    cut = len(text) > SCRIPT_SHOWN_CHARS or truncated
    return "```\n" + shown + "\n```" + ("\n（長いため先頭のみ表示しています）" if cut else "")


def _summary_text(path: str, root: str, command: str) -> str:
    """Stage 3 of the script review, as the Slack text: summary, then the script itself."""
    res = script_review.summarize(path, command, AGY_BIN)
    return (f"`{os.path.relpath(path, root)}` の要約: {res['summary'] or '（要約を作れませんでした）'}\n"
            + _script_listing(res["script_text"], res["truncated"]))


def _writable_by_us(path: str) -> bool:
    """Could the agent (running as this user) have created or changed this file? Its shell
    commands run as this user, so a file neither writable itself nor inside a writable
    directory cannot be the agent's work."""
    real = os.path.realpath(path)
    return os.access(real, os.W_OK) or os.access(os.path.dirname(real), os.W_OK)


def _review_scripts(permission_errors: list[dict], project_id: str, user_request: str,
                    permissions: "ProjectPermissionsFile",
                    reviewed: "list | None" = None) -> tuple[list[str], list[dict], list[str]]:
    """Before the grant buttons go out, reviews every script the denied commands would
    run (tools/script_review.py: harm check, then intent check) and returns (short notes
    to show above the buttons, errors to grant automatically, entries that get a "show
    summary" button - only scripts that don't look like the request). Every error that got a
    note (not the auto-granted ones) is appended to `reviewed`: the note speaks for it.
    A command whose script passed stage 1 completely (nothing harmful, whole script
    checked) is returned in the second list: the caller grants it for this
    conversation only, without a button. Every other command keeps its button and the
    review only informs the person pressing it. A review failure adds a "not checked"
    note and never grants anything."""
    root = _project_root(project_id)
    file_rules = _file_rules(project_id, permissions)
    notes: list[str] = []
    auto: list[dict] = []
    offer: list[str] = []
    for err in permission_errors:
        grantable = _grantable_entry(err)
        path = None
        if grantable and root is not None and err.get("tool_name") == "run_command":
            path = _resolve_permanent_script_path(grantable["entry"], root)
        if not path or not os.path.isfile(path):
            continue
        if not _writable_by_us(path):
            continue    # root-owned (/usr/local, /opt, ...): the agent cannot have written it, nothing to review
        name = os.path.relpath(path, str(root))
        noted = len(notes)
        try:
            res = script_review.review(path, user_request, grantable["describe"], AGY_BIN,
                                       str(root), file_rules)
        except script_review.ReviewError as exc:
            log.warning("script review failed for %s: %s", path, exc)
            notes.append(f":grey_question: `{name}` は自動チェックできませんでした（{exc}）。"
                         "中身を自分で確認してから許可してください。")
            if reviewed is not None:
                reviewed.append(err)
            continue
        log.info("script review %s: %s ops=%r reasons=%r", path, res["outcome"], res["operations"], res["reasons"])
        cut = "（長いため先頭のみ検査）" if res["truncated"] else ""
        if res["outcome"] == "harmless":
            if cut:      # only part of it was checked: not enough to skip the person
                notes.append(f":grey_question: `{name}` は長いため、先頭のみ自動チェックしました。")
            elif not _is_plain_command(grantable["describe"]):
                notes.append(f":grey_question: `{name}`: コマンドにリダイレクトやパイプなどが含まれるため、"
                             "自動では許可しません。コマンドを確認してください。")
            else:
                auto.append(err)
        elif res["outcome"] == "intended":
            ops = "".join(f"\n  • {o}" for o in res["operations"])
            notes.append(f":white_check_mark: `{name}`: 次の操作を行なうスクリプトを実行しようとしています。{cut}"
                         f"{ops}\n内容を確認して、下のボタンで許可するか決めてください。")
        else:
            lines = "".join(f"\n  • {r}" for r in res["reasons"] or res["operations"])
            note = f":warning: `{name}` は、依頼と合わない処理を含む可能性があります。{cut}{lines}"
            note += "\n（AI の判定です。内容を確認して、許可するか決めてください）"
            note += "\n「要約を見る」を押すと、要約とスクリプトの内容を表示します（20 秒ほどかかります）。"
            if grantable["entry"] not in offer:
                offer.append(grantable["entry"])
            notes.append(note)
        if len(notes) > noted:
            if _is_script_changed_error(err):
                notes[-1] = f"`{name}` の内容が前回から変わっています。\n" + notes[-1]
            if reviewed is not None:
                reviewed.append(err)
    return [f"{n}\n{SCRIPT_GRANT_NOTE}" for n in notes], auto, offer


def _build_reply_blocks(outgoing_text: str, tool_errors: list[dict], retry_id: str,
                        summary_entries: "list[str] | tuple" = (),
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
    `summary_entries` also gets a "show summary" button (the script review's stage 3). An entry in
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
        value = json.dumps({"retry_id": retry_id, "entries": [entry], "describe": describe,
                            **({"label": g["label"]} if g.get("label") else {})})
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
        if entry in summary_entries:
            blocks[-1]["elements"].append({
                "type": "button",
                "text": {"type": "plain_text", "text": "要約を見る"},
                "action_id": "script_summary",
                "value": json.dumps({"retry_id": retry_id, "entry": entry, "describe": describe}),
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
# Denials that script review passed and granted automatically need no human, so they are not
# counted here (a conversation writing one fresh scratch/ script after another is normal: each
# is denied once, reviewed, granted, re-run). They get a looser limit of their own, because each
# review is an LLM call: past it, denials go through the button limit above like any other.
_DEFAULT_DENIAL_BUTTON_LIMIT = 3
_DEFAULT_DENIAL_BUTTON_WINDOW_SEC = 600
_DEFAULT_AUTO_GRANT_LIMIT = 10
# Overridable in config.yaml under `permission_throttle:` (see apply_permission_throttle).
DENIAL_BUTTON_LIMIT = _DEFAULT_DENIAL_BUTTON_LIMIT
DENIAL_BUTTON_WINDOW_SEC = _DEFAULT_DENIAL_BUTTON_WINDOW_SEC
AUTO_GRANT_LIMIT = _DEFAULT_AUTO_GRANT_LIMIT
_denial_log: dict = {}
_auto_grant_log: dict = {}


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


def _auto_grants_exhausted(conversation_id: str) -> bool:
    return len(_recent(_auto_grant_log, conversation_id)) >= AUTO_GRANT_LIMIT


def _count_auto_grant(conversation_id: str) -> None:
    _recent(_auto_grant_log, conversation_id).append(time.time())


def _reset_denial_throttle(conversation_id: Optional[str]) -> None:
    """A human just clicked a grant in this conversation: they're watching
    and engaged, so it isn't an unattended agent provoking prompts. Restart
    the count (a legit trial-and-error session used to trip the limit while
    the user was approving every step)."""
    if conversation_id:
        _denial_log.pop(conversation_id, None)
        _auto_grant_log.pop(conversation_id, None)


AUTO_RETRY_TEXT = (
    "作業の続きをお願いします。直前のターンが途中で終わっているので、そのまま続行してください。"
    "ツールが「キャンセル」された場合は、権限が無いだけです。原因調査のために、"
    "ブリッジやagyの内部（ソース・設定・ログ）を調べないでください。"
    "必要な操作を実行しようとして、拒否されたらそれを報告してください。"
)


# --- usage (model quota) -------------------------------------------------
# `/usage` is answered locally by agy (no model call, no quota spent), so it
# is cheap - but still a ~4s process start, hence the short cache.
USAGE_CACHE_TTL_SEC = 60
USAGE_WARN_PCT = 10            # warn under a reply once a window drops to this
USAGE_WARN_CACHE_SEC = 300     # ...checked against data at most this old
USAGE_WARN_INTERVAL_SEC = 3600  # ...and at most once per hour per model group
JST = timezone(timedelta(hours=9))
_agy_usage_cache: dict = {"ts": 0.0, "rows": []}
_usage_warned: dict = {}
_USAGE_GROUP_LABEL = {"Gemini Models": "Gemini", "Claude and GPT models": "Claude / GPT"}


def _fetch_agy_usage(project_id: str, max_age: float = USAGE_CACHE_TTL_SEC) -> list[dict]:
    now = time.time()
    if _agy_usage_cache["rows"] and now - _agy_usage_cache["ts"] < max_age:
        return _agy_usage_cache["rows"]
    try:
        res = run_agy("/usage", project_id, None)
        rows = []
        for line in (res.get("response") or "").splitlines():
            cols = line.split("\t")
            if len(cols) < 4:
                continue
            m = re.match(r"(\d+)", cols[2])
            rows.append({"group": cols[0], "window": cols[1],
                          "pct": int(m.group(1)) if m else None, "reset": cols[3]})
        if rows:
            _agy_usage_cache["ts"] = now
            _agy_usage_cache["rows"] = rows
            return rows
    except Exception:
        log.warning("failed to fetch agy usage", exc_info=True)
    return _agy_usage_cache["rows"]


def _usage_group_for_model(model: Optional[str]) -> str:
    # agy's own default (no --model) is a Gemini model.
    return "Claude and GPT models" if (model or "").lower().startswith(("claude", "gpt")) else "Gemini Models"


def _usage_window_label(window: str) -> str:
    return "5時間枠" if "Five Hour" in window else "週次枠" if "Weekly" in window else window


def _format_reset(reset_iso: str) -> str:
    try:
        dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
    except ValueError:
        return reset_iso
    jst = dt.astimezone(JST).strftime("%m/%d %H:%M")
    secs = int((dt - datetime.now(timezone.utc)).total_seconds())
    if secs <= 0:
        return f"リセット {jst}（経過済み・表示は更新待ちの可能性）"
    hours, minutes = divmod(secs // 60, 60)
    rel = f"{hours // 24}日{hours % 24}時間" if hours >= 48 else f"{hours}時間{minutes}分"
    return f"リセットまで {rel}（{jst} JST）"


def _format_usage(rows: list[dict], highlight_group: Optional[str] = None) -> str:
    if not rows:
        return "(利用状況を取得できませんでした)"
    groups: dict = {}
    for r in rows:
        groups.setdefault(r["group"], []).append(r)
    out = []
    for group, items in groups.items():
        mark = "  ← このチャンネルのモデル" if group == highlight_group else ""
        out.append(f"*{_USAGE_GROUP_LABEL.get(group, group)}*{mark}")
        for r in items:
            pct = r["pct"]
            icon = (":white_circle:" if pct is None else ":large_green_circle:" if pct >= 30
                    else ":large_yellow_circle:" if pct >= USAGE_WARN_PCT else ":red_circle:")
            out.append(f"{icon} {_usage_window_label(r['window'])}: *{'?' if pct is None else pct}%*"
                       f"　{_format_reset(r['reset'])}")
        out.append("")
    return "\n".join(out).strip()


def _low_quota_warning(model: Optional[str], project_id: str) -> Optional[str]:
    group = _usage_group_for_model(model)
    low = [r for r in _fetch_agy_usage(project_id, max_age=USAGE_WARN_CACHE_SEC)
           if r["group"] == group and r["pct"] is not None and r["pct"] <= USAGE_WARN_PCT]
    now = time.time()
    if not low or now - _usage_warned.get(group, 0.0) < USAGE_WARN_INTERVAL_SEC:
        return None
    _usage_warned[group] = now
    detail = " / ".join(f"{_usage_window_label(r['window'])} {r['pct']}%" for r in low)
    return (f":warning: {_USAGE_GROUP_LABEL.get(group, group)} の残り枠が少なくなっています（{detail}）。"
            "`/agy-usage` で詳細、`/agy-model` で別系統のモデルに切り替えられます。")


_QUOTA_RESET_RE = re.compile(r"Resets in (\w+)")


def _post_safety_repair_notices(client, channel_id: str, thread_key: str, persona_kwargs: dict) -> None:
    notes = _take_safety_repair_notices()
    if notes:
        client.chat_postMessage(
            channel=channel_id, thread_ts=thread_key,
            text=(":wrench: 欠けていた安全機構を自動で修復しました。誰かが削除した可能性があります。"
                  "心当たりが無ければ確認してください:\n- " + "\n- ".join(notes)),
            **persona_kwargs,
        )


# The last quota error text per conversation. "Resets in" counts down, so the same text twice
# (to the second) is not a new 429 but the previous one being reported again by agy.
_LAST_QUOTA_ERROR: dict = {}


def _model_label(model: Optional[str]) -> str:
    return f"`{model}`" if model else "agy のデフォルト"


def _agy_failure_text(err: str, model: Optional[str] = None,
                      conversation_id: Optional[str] = None) -> str:
    """Slack text for a failed agy invocation. A model-quota 429 is common
    enough (and fixable from Slack) to deserve its own explanation instead
    of the generic "check the logs"."""
    if SAFETY_MISSING_PREFIX in err:
        return f":no_entry: {err}"
    if "timed out after" in err:
        minutes = AGY_TIMEOUT_SEC // 60
        return (f":x: agy が {minutes} 分で打ち切られました。途中で止まっていた処理（認証待ちなど）が無いか確認してください。"
                "止まっていた処理は、この bridge が停止させています。")
    if "RESOURCE_EXHAUSTED" in err or "quota reached" in err:
        m = _QUOTA_RESET_RE.search(err)
        reset = f"（回復まであと {m.group(1)}）" if m else ""
        text = (f":x: モデルの利用枠を使い切りました{reset}（使用モデル: {_model_label(model)}）。\n"
                "別系統の枠のモデルに切り替えれば続けられます（例: `/agy-model set claude-sonnet-4-6`）。"
                "枠の残りは `/agy usage` で確認できます。")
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
                    model: Optional[str] = None, effort: Optional[str] = None) -> None:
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
            model=model, effort=effort, permissions=permissions,
        )
    except Exception as exc:
        log.exception("agy invocation failed")
        _post_safety_repair_notices(client, channel_id, thread_key, persona_kwargs)
        client.chat_postMessage(
            channel=channel_id, thread_ts=thread_key,
            text=_agy_failure_text(str(exc), model, conversation_id),
            **persona_kwargs,
        )
        return
    _post_safety_repair_notices(client, channel_id, thread_key, persona_kwargs)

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
        # go away: when there is one, carry on so its button / auto-grant is still offered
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
    raw_response, mermaid_images = _extract_and_render_mermaid(
        result.get("response"), AGY_BRAIN_DIR / conversation_id / "scratch" / "mermaid"
    )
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
    if not tool_errors:
        # A turn with no fresh tool denials is our signal that whatever
        # this conversation needed permissions for is done (for now) -
        # release any temp grants it's been holding since an earlier
        # grant_once click (see _grant_and_retry), instead of tearing one
        # down the moment a *different* one gets granted. Safe across
        # conversations: clear_temp_grants only returns entries no other
        # conversation still needs.
        for entry in store.clear_temp_grants(conversation_id, project_id,
                                             keep=_KEPT_SCRIPT_GRANTS.get(conversation_id, ())):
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

    permission_candidates = _dedupe([e for e in tool_errors if _is_permission_error(e)])
    blocked_errors = _dedupe([e for e in tool_errors if _is_deny_rule_error(e)])
    script_changed_errors = _dedupe([e for e in tool_errors if _is_script_changed_error(e)])
    other_errors = _dedupe([e for e in tool_errors
                             if not _is_permission_error(e) and not _is_deny_rule_error(e)
                             and not _is_script_changed_error(e)])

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

    # A script that changed since its last run is reviewed like a first run (and then granted
    # or offered a button like a denied one): the hook keeps the new content as pending
    # until a person (or the review) approves it here (_approve_changed_scripts). It is never "stuck" - it may well be allowed already.
    permission_errors.extend(script_changed_errors)

    # Already refused by the person in this conversation: refuse again, no review, no button.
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
                f"{lines}\n許可したいときは、`/agy-permissions add <エントリ>` で明示的に許可してください。"
            )
        store.log_permission(channel_id, conversation_id, "refused_auto",
                              [(_grantable_entry(e) or {}).get("entry") or "?" for e in refused_errors])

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
        store.log_permission(channel_id, conversation_id, "blocked",
                              [_describe_tool_error(e) for e in blocked_errors])
    if stuck_errors:
        log.warning("agy denials that aren't really a permission gap: %r", stuck_errors)
        lines = "\n".join(f"- {_describe_tool_error(e)}\n  → {reason}" for e, reason in stuck_errors)
        parts.append(
            ":grey_question: 権限不足のように見えますが、許可しても直らないと判断したため、"
            "ボタンは出していません:\n"
            f"{lines}\n"
            "内容を確認し、別の指示を出してください。"
        )
        store.log_permission(channel_id, conversation_id, "stuck",
                              [_describe_tool_error(e) for e, _ in stuck_errors])
    # Only denials that would have needed a person count toward the button limit: ones that
    # script review grants automatically don't (they have AUTO_GRANT_LIMIT). Review is skipped
    # once either limit is reached - it is an LLM call an agent could otherwise keep provoking.
    review_notes: list[str] = []
    auto_errors: list[dict] = []
    summary_entries: list[str] = []
    reviewed_errors: list[dict] = []
    if (permission_errors and not _denial_throttle_reached(conversation_id)
            and not _auto_grants_exhausted(conversation_id)):
        review_notes, auto_errors, summary_entries = _review_scripts(
            permission_errors, project_id, remember_text if remember_text is not None else text,
            permissions, reviewed_errors)
    if auto_errors:
        _count_auto_grant(conversation_id)
    needs_person = [e for e in permission_errors if e not in auto_errors]
    buttons_throttled = bool(needs_person) and _denial_buttons_throttled(conversation_id)
    if buttons_throttled:
        # No button will be offered, so the review's "decide below" notes would mislead.
        review_notes, reviewed_errors = [], []
    auto_entries: list[str] = []
    if auto_errors:
        _approve_changed_scripts(project_id, [(_grantable_entry(e) or {}).get("entry") for e in auto_errors])
        for e in auto_errors:
            g = _grantable_entry(e)
            if g and g["entry"] not in auto_entries:
                auto_entries.append(g["entry"])
                if permissions.add_entry(project_id, g["entry"]):
                    store.add_temp_grant(conversation_id, g["entry"])
                _keep_for_conversation(project_id, conversation_id, g["entry"])
        store.log_permission(channel_id, conversation_id, "granted_auto", auto_entries)
        auto_cleanup = _cleanup_for(project_id, auto_entries)
        if auto_cleanup:
            _grant_cleanup(store, permissions, project_id, conversation_id, auto_cleanup)
        permission_errors = [e for e in permission_errors if e not in auto_errors]
        review_notes.insert(0, ":zap: 実害の出る操作が見つからなかったため、この会話の間だけ自動で許可しました:\n"
                               + "\n".join(f"  • `{a}`" for a in auto_entries) + f"\n{SCRIPT_GRANT_NOTE}"
                               + ("\n（実行後に、`scratch/` のスクリプトを削除することも許可しています）" if auto_cleanup else ""))
    if permission_errors:
        log.warning("agy permission errors: %r (buttons throttled=%s)", permission_errors, buttons_throttled)
        # A reviewed script's own note says what to decide; the generic warning would only repeat it.
        lines = "\n".join(f"- {_permission_line(e)}" for e in permission_errors if e not in reviewed_errors)
        if buttons_throttled:
            parts.append(
                ":no_entry: 短時間に権限拒否が続いたため、許可ボタンを一時停止しました"
                "（エージェントが権限確認を繰り返している可能性があります）。拒否された操作:\n"
                f"{lines}\n"
                "本当に必要な操作だけ `/agy-permissions add` で明示的に許可してください。"
            )
        elif lines:
            parts.append(
                ":warning: 一部のツール実行が権限不足で拒否されました:\n"
                f"{lines}\n"
                "下のボタンでこの会話だけ許可して再実行するか、今後もずっと許可したい場合は "
                "`/agy-permissions add <エントリ>` で恒久的に登録してください。"
            )
    if review_notes:
        parts.append("\n".join(review_notes))
    if auto_entries and not permission_errors and not other_errors and not blocked_errors and not stuck_errors:
        # Everything that was denied has been granted automatically: say so and run it again.
        client.chat_postMessage(channel=channel_id, thread_ts=thread_key,
                                text="\n".join(review_notes), **persona_kwargs)
        describe = ", ".join(auto_entries)
        retry_prompt = (
            f"(先ほど拒否された次の操作が許可されました。実行してください: `{describe}`)\n"
            + (_cleanup_note(auto_cleanup) if auto_cleanup else "") + "\n"
            f"{remember_text if remember_text is not None else text}"
        )
        _run_and_reply(
            client, store, permissions, channel_id, thread_key, project_id, conversation_id,
            retry_prompt, persona_kwargs, status_text="自動で許可して再実行しています...",
            remember_text=remember_text if remember_text is not None else text,
            model=model, effort=effort,
        )
        return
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
                model=model, effort=effort,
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
                "もう一度はっきり「実行して」と頼むか、`/agy-permissions` で先に許可しておいてください。"
            )
        else:
            parts.append(
                f":grey_question: この会話には過去に拒否された操作({denied_desc})が残っていますが、"
                "今回のターンでは新たなツール実行は発生しませんでした。"
                "もう一度はっきり「実行して」と頼むか、`/agy-permissions` で先に許可しておいてください。"
            )

    outgoing_text = "\n\n".join(parts) if parts else "(empty response)"
    # Credential values the agent may have come across never go to Slack (tools/cred_profiles.py).
    outgoing_text = cred_profiles.mask(outgoing_text, cred_profiles.all_secrets(str(CONFIG_PATH.resolve().parent)))

    if permission_errors:
        asked = []
        for e in permission_errors:
            g = _grantable_entry(e)
            if g and g["entry"] not in asked:
                asked.append(g["entry"])
        store.log_permission(channel_id, conversation_id,
                              "throttled" if buttons_throttled else "requested", asked)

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
                outgoing_text, button_errors, retry_id, summary_entries, refused_entries=refused,
                base_blocks=_markdown_last_blocks(md_groups[-1], md_extra))
        else:
            blocks = _build_reply_blocks(
                outgoing_text, button_errors, retry_id, summary_entries, refused_entries=refused)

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

    try:
        warning = _low_quota_warning(model, project_id)
        if warning:
            client.chat_postMessage(channel=channel_id, thread_ts=thread_key,
                                     text=warning, **persona_kwargs)
    except Exception:
        log.exception("low-quota check failed")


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

    for channel_id, channel_cfg in channel_map.items():   # tell the operator at startup, not on the first message
        for problem in _ensure_safety_mechanisms(channel_cfg["project"]):
            log.error("safety mechanism missing for channel=%s: %s (agy will not run for this channel)",
                      channel_id, problem.message)
    _take_safety_repair_notices()   # already logged above; don't repeat them in the first reply

    def _check_all_config_drift() -> None:
        for channel_id, channel_cfg in channel_map.items():
            try:
                _check_config_drift(store, app.client, channel_id, channel_cfg)
            except Exception:
                log.exception("config-drift check failed for channel=%s", channel_id)

    def _config_drift_loop() -> None:
        _check_all_config_drift()  # once at startup, not just after the first interval
        while True:
            time.sleep(AGY_CONFIG_DRIFT_CHECK_INTERVAL_SEC)
            _check_all_config_drift()

    threading.Thread(target=_config_drift_loop, daemon=True).start()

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

        model, effort = _effective_model_effort(store, channel_id, channel_cfg)
        with locks.get((channel_id, thread_key)):
            _run_and_reply(
                client, store, permissions, channel_id, thread_key, project_id,
                conversation_id, text, _persona_kwargs(channel_cfg),
                model=model, effort=effort,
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
        label = "恒久的に許可" if permanent else "今回だけ許可"
        conversation_id = ctx["conversation_id"]
        store.log_permission(ctx["channel_id"], conversation_id,
                              "granted_permanent" if permanent else "granted_once", entries, clicker)
        _reset_denial_throttle(conversation_id)
        _forget_user_denial(conversation_id, entries)
        _approve_changed_scripts(ctx["project_id"], entries)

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
                _keep_for_conversation(ctx["project_id"], conversation_id, entry)

        cleanup = None if permanent else _cleanup_for(ctx["project_id"], entries)
        if cleanup:
            _grant_cleanup(store, permissions, ctx["project_id"], conversation_id, cleanup)

        if message_ts:
            client.chat_update(
                channel=origin_channel_id, ts=message_ts,
                text=(f":gear: 「{payload['label']}」を許可して再実行しています... (`{describe}`)"
                      if payload.get("label") else f":gear: {label}して再実行しています... (`{describe}`)")
                     + ("\n（実行後に、`scratch/` のスクリプトを削除することも許可しています）" if cleanup else ""),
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
            + (_cleanup_note(cleanup) if cleanup else "") + "\n"
            f"{ctx['prompt_text']}"
        )

        model, effort = _effective_model_effort(store, ctx["channel_id"], channel_cfg)
        try:
            _run_and_reply(
                client, store, permissions, ctx["channel_id"], ctx["thread_ts"],
                ctx["project_id"], conversation_id, retry_prompt, persona,
                status_text="許可して再実行しています...",
                remember_text=ctx["prompt_text"],
                model=model, effort=effort,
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
        store.log_permission(ctx["channel_id"], ctx.get("conversation_id"), "denied",
                              payload.get("entries") or [describe], clicker)
        _remember_user_denial(ctx.get("conversation_id"), payload.get("entries") or [])

        # Deliberately no agy turn here: the permission_errors text this
        # button was attached to already told agy everything it knows about
        # the denial. Sending it a "you were denied" prompt just invited it
        # to guess at a workaround on its own initiative (exactly what
        # agent-safety-rules.md #2 tells it not to do) instead of waiting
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

    _summaries_shown: set = set()

    @app.action("script_summary")
    def handle_script_summary(ack, body, client):  # noqa: ANN001 - Bolt signature
        """Stage 3 of the script review, on request: a summary and the script text, in the thread."""
        ack()
        try:
            payload = json.loads(body["actions"][0]["value"])
        except (KeyError, json.JSONDecodeError):
            log.error("bad button value: %r", body["actions"][0].get("value"))
            return
        retry_id, entry = payload.get("retry_id"), payload.get("entry") or ""
        ctx = store.get_retry(retry_id) if retry_id else None
        if not ctx:
            client.chat_postMessage(channel=body["channel"]["id"], thread_ts=(body.get("message") or {}).get("ts"),
                                    text=":warning: このボタンは期限切れです。もう一度メッセージを送ってください。")
            return
        key = (retry_id, entry)
        if key in _summaries_shown:
            return
        _summaries_shown.add(key)
        persona = _persona_kwargs(channel_map.get(ctx["channel_id"], {}))
        root = _project_root(ctx["project_id"])
        path = _resolve_permanent_script_path(entry, root) if root is not None else None
        posted = client.chat_postMessage(channel=ctx["channel_id"], thread_ts=ctx["thread_ts"],
                                         text=":hourglass_flowing_sand: 要約を作っています...", **persona)
        try:
            if not path or not os.path.isfile(path):
                raise script_review.ReviewError("スクリプトが見つかりません")
            text = _summary_text(path, str(root), payload.get("describe") or entry)
        except script_review.ReviewError as exc:
            _summaries_shown.discard(key)
            log.warning("script summary failed for %s: %s", entry, exc)
            text = f":grey_question: 要約を作れませんでした（{exc}）。中身を自分で確認してください。"
        client.chat_update(channel=ctx["channel_id"], ts=posted["ts"], text=text)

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

    @app.action("config_seal")
    def handle_config_seal(ack, body, client):  # noqa: ANN001 - Bolt signature
        """Confirms the file's *current* on-disk content as the trusted
        baseline - the same action whether this is the first-ever seal or
        accepting a deliberate edit after a drift notice."""
        ack()
        action = body["actions"][0]
        try:
            payload = json.loads(action["value"])
        except (KeyError, json.JSONDecodeError):
            log.error("bad config_seal button value: %r", action.get("value"))
            return
        abs_path, rel_path = payload["path"], payload["rel_path"]
        clicker = (body.get("user") or {}).get("username") or (body.get("user") or {}).get("id") or "?"
        message, channel_id, ts = body.get("message") or {}, body["channel"]["id"], (body.get("message") or {}).get("ts")
        try:
            content = Path(abs_path).read_bytes()
        except OSError as exc:
            client.chat_update(channel=channel_id, ts=ts, text=f":x: 読み取りに失敗しました: {exc}", blocks=[])
            return
        content_hash = hashlib.sha256(content).hexdigest()
        backup_path = _config_backup_path(abs_path)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_bytes(content)
        store.seal_config(abs_path, content_hash, str(backup_path), clicker)
        log.info("config sealed: %s by %s", abs_path, clicker)
        client.chat_update(
            channel=channel_id, ts=ts,
            text=f":white_check_mark: `{rel_path}` の現在の内容を正として確定しました（{clicker}）。",
            blocks=[],
        )

    @app.action("config_restore")
    def handle_config_restore(ack, body, client):  # noqa: ANN001 - Bolt signature
        """Overwrites the live file with the last sealed backup - for when
        the drift was unwanted rather than a deliberate edit to accept."""
        ack()
        action = body["actions"][0]
        try:
            payload = json.loads(action["value"])
        except (KeyError, json.JSONDecodeError):
            log.error("bad config_restore button value: %r", action.get("value"))
            return
        abs_path, rel_path = payload["path"], payload["rel_path"]
        clicker = (body.get("user") or {}).get("username") or (body.get("user") or {}).get("id") or "?"
        channel_id, ts = body["channel"]["id"], (body.get("message") or {}).get("ts")
        baseline = store.get_config_baseline(abs_path)
        if not baseline:
            client.chat_update(channel=channel_id, ts=ts,
                                text=":warning: 確定済みの内容がありません（先に「正として確定」してください）。",
                                blocks=[])
            return
        try:
            backup_content = Path(baseline["backup_path"]).read_bytes()
            Path(abs_path).write_bytes(backup_content)
        except OSError as exc:
            client.chat_update(channel=channel_id, ts=ts, text=f":x: 復元に失敗しました: {exc}", blocks=[])
            return
        store.mark_config_notified(abs_path, baseline["content_hash"])
        log.info("config restored from backup: %s by %s", abs_path, clicker)
        client.chat_update(
            channel=channel_id, ts=ts,
            text=f":leftwards_arrow_with_hook: `{rel_path}` を確定済みの内容（{baseline['sealed_at']} / "
                 f"{baseline['sealed_by'] or '?'}）に復元しました（{clicker}）。",
            blocks=[],
        )

    @app.command("/agy-permissions")
    def handle_permissions_command(ack, respond, command):  # noqa: ANN001 - Bolt signature
        ack()
        channel_cfg = channel_map.get(command.get("channel_id"))
        if not channel_cfg:
            respond(text="このチャンネルは agy-slack-bridge の対象外です。", response_type="ephemeral")
            return
        project_id = channel_cfg["project"]

        text = (command.get("text") or "").strip()
        parts = text.split(maxsplit=1)
        sub = parts[0].lower() if parts else "list"
        arg = parts[1].strip() if len(parts) > 1 else ""

        if sub in ("", "list"):
            entries = permissions.list_entries(project_id)
            if not entries:
                respond(text="このプロジェクトの恒久許可リストは現在空です。", response_type="ephemeral")
                return
            # Plain text, no per-entry buttons - simpler and doesn't depend
            # on Slack's per-block length/count limits (a button+confirm
            # per entry hit both of those already; see git history).
            # Delete via `/agy-permissions remove <entry>` instead.
            listing = "\n".join(f"{i}. `{e}`" for i, e in enumerate(entries, 1))
            respond(
                text=f"このプロジェクトの恒久許可リスト ({len(entries)}件):\n{listing}\n\n"
                     "削除するには `/agy-permissions remove <エントリ>` を使ってください。",
                response_type="ephemeral",
            )
        elif sub == "stats":
            days = int(arg) if arg.isdigit() else 30
            rows = store.permission_stats(days, channel_id=command.get("channel_id"))
            if not rows:
                respond(text=f"直近{days}日の許可リクエストはありません。", response_type="ephemeral")
                return
            listing = "\n".join(
                f"{i}. 要求{req} / 今回{once} / 恒久{perm} / 拒否{den}  `{entry}`"
                for i, (entry, req, once, perm, den) in enumerate(rows, 1)
            )
            respond(
                text=f"直近{days}日に許可を求められた回数の多い順:\n{listing}\n\n"
                     "頻繁に「今回だけ許可」しているものは、`/agy-permissions add <エントリ>` で恒久許可を検討できます。"
                     "（`/agy-permissions stats [日数]`）",
                response_type="ephemeral",
            )
        elif sub in ("add", "remove"):
            # Slack's rendering of pasted text leaves backticks around code; a
            # permission entry never contains one, so drop them all.
            arg = arg.replace("`", "").strip()
            if not arg:
                respond(text=f"使い方: `/agy-permissions {sub} <コマンド または kind(引数)>`"
                             + ("（`remove 1 3 5` のように `list` の番号を複数指定も可）" if sub == "remove" else ""),
                        response_type="ephemeral")
                return

            if sub == "remove":
                # Accept one or more list numbers (as shown by `list`),
                # space/comma-separated, so removing several entries
                # doesn't mean retyping long command strings by hand on
                # mobile. Resolved against a single fresh snapshot, then
                # removed by exact entry string - safe regardless of
                # order, even if the list changes mid-way.
                tokens = [t for t in re.split(r"[,\s]+", arg.strip()) if t]
                if tokens and all(t.isdigit() for t in tokens):
                    snapshot = permissions.list_entries(project_id)
                    removed, invalid = [], []
                    for i in sorted({int(t) for t in tokens}):
                        if 1 <= i <= len(snapshot):
                            entry = snapshot[i - 1]
                            if permissions.remove_entry(project_id, entry):
                                removed.append(entry)
                                _mark_permanent_command(project_id, entry, present=False)
                        else:
                            invalid.append(i)
                    text = (":wastebasket: 削除しました:\n" + "\n".join(f"- `{e}`" for e in removed)
                            if removed else "該当エントリはありませんでした。")
                    if invalid:
                        text += f"\n無効な番号: {', '.join(map(str, invalid))}（`list` を確認してください）"
                    respond(text=text, response_type="ephemeral")
                    return

            # A bare shell command (no "kind(...)" wrapper typed) gets
            # wrapped as command(<that>), same as the old command-only
            # /agy-permissions; typing a full entry like read_url(example.com)
            # is used as-is.
            entry = arg if _FULL_ENTRY_RE.match(arg) else f"command({arg})"
            if sub == "add":
                ok = permissions.add_entry(project_id, entry)
                store.promote_temp_grant(project_id, entry)
                _mark_permanent_command(project_id, entry, present=True)
                respond(
                    text=(f":white_check_mark: `{entry}` を追加しました。" if ok
                          else f"`{entry}` はすでに登録されています。"),
                    response_type="ephemeral",
                )
            else:
                ok = permissions.remove_entry(project_id, entry)
                _mark_permanent_command(project_id, entry, present=False)
                respond(
                    text=(f":wastebasket: `{entry}` を削除しました。" if ok
                          else f"`{entry}` は登録されていません。"),
                    response_type="ephemeral",
                )
        else:
            respond(
                text="使い方: `/agy-permissions [list|stats [日数]|add <コマンド>|remove <コマンド>]`",
                response_type="ephemeral",
            )

    @app.command("/agy-model")
    def handle_model_command(ack, respond, command):  # noqa: ANN001 - Bolt signature
        ack()
        channel_id = command.get("channel_id")
        channel_cfg = channel_map.get(channel_id)
        if not channel_cfg:
            respond(text="このチャンネルは agy-slack-bridge の対象外です。", response_type="ephemeral")
            return

        tokens = _strip_quotes(command.get("text") or "").split()
        sub = tokens[0].lower() if tokens else "list"
        rest = tokens[1:]

        if sub in ("", "list"):
            override = store.get_channel_settings(channel_id)
            if override:
                current = override.get("model") or "(agyのデフォルト)"
                if override.get("effort"):
                    current += f" (effort={override['effort']})"
                note = "このチャンネル専用に切り替え中。config.yaml の既定に戻すには `/agy-model clear`"
            else:
                current = channel_cfg.get("model") or "(agyのデフォルト)"
                if channel_cfg.get("effort"):
                    current += f" (effort={channel_cfg['effort']})"
                note = "config.yaml の既定のまま"
            models = _fetch_agy_models()
            listing = "\n".join(f"- `{mid}`  {label}" for mid, label in models) if models else "(一覧の取得に失敗しました)"
            respond(
                text=f"現在のモデル: `{current}`\n({note})\n\n選べるモデル:\n{listing}\n\n"
                     "切り替え: `/agy-model set <モデルID> [low|medium|high|max]`\n"
                     "config.yaml の既定に戻す: `/agy-model clear`",
                response_type="ephemeral",
            )
        elif sub == "set":
            if not rest:
                respond(text="使い方: `/agy-model set <モデルID> [low|medium|high|max]`", response_type="ephemeral")
                return
            model_id = rest[0]
            effort = rest[1].lower() if len(rest) > 1 else None
            models = _fetch_agy_models()
            valid_ids = {mid for mid, _ in models}
            if models and model_id not in valid_ids:
                respond(
                    text=f":x: `{model_id}` は `agy models` に無いモデルIDです。`/agy-model list` で確認してください。",
                    response_type="ephemeral",
                )
                return
            if effort and effort not in ("low", "medium", "high", "max"):
                respond(text=":x: effort は low/medium/high/max のいずれかで指定してください。",
                         response_type="ephemeral")
                return
            store.set_channel_settings(channel_id, model_id, effort)
            respond(
                text=f":white_check_mark: このチャンネルのモデルを `{model_id}`"
                     + (f" (effort={effort})" if effort else "")
                     + " に切り替えました。次のメッセージから反映されます。",
                response_type="ephemeral",
            )
        elif sub == "clear":
            had = store.clear_channel_settings(channel_id)
            respond(
                text=(":leftwards_arrow_with_hook: config.yaml の既定モデルに戻しました。" if had
                      else "このチャンネルにモデルの切り替えはありませんでした（すでに既定のままです）。"),
                response_type="ephemeral",
            )
        else:
            respond(
                text="使い方: `/agy-model [list|set <モデルID> [effort]|clear]`",
                response_type="ephemeral",
            )

    @app.command("/agy")
    def handle_agy_command(ack, respond, command, client):  # noqa: ANN001 - Bolt signature
        """Transparent passthrough to agy's own slash commands:
        `/agy usage`, `/agy plan <task>`, `/agy boost <task>` ...

        agy's built-ins (usage/credits/skills/...) are answered ephemerally
        right here; anything else (skill commands like /plan) is sent to the
        agent as a normal turn in a fresh thread, exactly as if the same
        text had been typed after an @mention - so replies, permission
        buttons and the per-channel model all behave the same."""
        ack()
        channel_id = command.get("channel_id")
        channel_cfg = channel_map.get(channel_id)
        if not channel_cfg:
            respond(text="このチャンネルは agy-slack-bridge の対象外です。", response_type="ephemeral")
            return

        project_id = channel_cfg["project"]
        raw = (command.get("text") or "").strip().lstrip("/").strip()
        model, effort = _effective_model_effort(store, channel_id, channel_cfg)

        def _ephemeral_agy(cmd_text: str) -> str:
            try:
                res = run_agy(cmd_text, project_id, None, model=model, effort=effort)
            except SafetyMechanismMissing as e:
                log.error("%s", e)
                return f":no_entry: {e}"
            except Exception:
                log.exception("agy slash command failed: %r", cmd_text)
                return ":x: agy の実行に失敗しました。bridge のログを確認してください。"
            if res.get("status") != "SUCCESS":
                return f":x: {res.get('error') or res.get('status')}"
            out = (res.get("response") or "").strip() or "(出力なし)"
            if len(out) > 3500:
                out = out[:3500] + "\n... (省略)"
            return f"```\n{out}\n```"

        if not raw:
            respond(
                text="*agy のスラッシュコマンド*\n"
                     f"{_ephemeral_agy('/help')}\n"
                     f"スキル:\n{_ephemeral_agy('/skills')}\n"
                     "使い方: `/agy <コマンド> [引数]`（例: `/agy usage`, `/agy plan 〇〇を整理して`）\n"
                     "上の組み込みコマンドはここに表示、それ以外は通常の会話として新しいスレッドで実行します。"
                     "モデル切り替えは `/agy-model`。",
                response_type="ephemeral",
            )
            return

        name, _, args = raw.partition(" ")
        if name.lower() in _fetch_agy_builtin_commands(project_id):
            if name.lower() in ("model", "effort") and args.strip():
                respond(text="モデル/effort の切り替えは `/agy-model set <モデルID> [effort]` を使ってください。",
                         response_type="ephemeral")
                return
            respond(text=f"`/{raw}`\n{_ephemeral_agy('/' + raw)}", response_type="ephemeral")
            return

        shown = raw if len(raw) <= 200 else raw[:200] + "..."
        root = client.chat_postMessage(
            channel=channel_id,
            text=f"<@{command.get('user_id')}> が `/{shown}` を実行します",
            **_persona_kwargs(channel_cfg),
        )
        thread_key = root["ts"]
        log.info("slash passthrough text=%r channel=%s thread_key=%s", "/" + raw, channel_id, thread_key)
        with locks.get((channel_id, thread_key)):
            _run_and_reply(
                client, store, permissions, channel_id, thread_key, project_id,
                None, "/" + raw, _persona_kwargs(channel_cfg),
                model=model, effort=effort,
            )

    @app.command("/agy-stats")
    def handle_stats_command(ack, respond, command):  # noqa: ANN001 - Bolt signature
        """`/agy-stats` shows which features record usage for this channel and
        what they've recorded. `on|off <feature>` switches one on or off for
        this channel; add `all` to change it for every channel.
        `buttons [days]` shows the permission button stats for this channel."""
        ack()
        channel_id = command.get("channel_id")
        args = (command.get("text") or "").strip().split()
        sub = args[0].lower() if args else "status"
        rest = [a.lower() for a in args[1:]]
        scope_all = "all" in rest
        rest = [a for a in rest if a != "all"]

        if sub in ("on", "off"):
            # With a single feature there's nothing to choose, so the name is optional.
            feature = rest[0] if rest else (TELEMETRY_FEATURES[0] if len(TELEMETRY_FEATURES) == 1 else None)
            if feature not in TELEMETRY_FEATURES:
                respond(text=f"使い方: `/agy-stats {sub} <{'|'.join(TELEMETRY_FEATURES)}> [all]`",
                        response_type="ephemeral")
                return
            enabled = sub == "on"
            if scope_all:
                set_telemetry_flag(feature, enabled)
                for cid in channel_map:
                    set_telemetry_flag(feature, enabled, channel_id=cid)
                where = f"全チャンネル（{len(channel_map)}件、全体の既定値も含む）"
            else:
                if channel_id not in channel_map:
                    respond(text="このチャンネルは対象外です。全体の設定は `all` を付けてください。",
                            response_type="ephemeral")
                    return
                set_telemetry_flag(feature, enabled, channel_id=channel_id)
                where = "このチャンネル"
            respond(text=f"`{feature}` を{'有効' if enabled else '無効'}にしました（{where}, config.yaml に保存）。",
                    response_type="ephemeral")
            return

        days = next((int(a) for a in rest if a.isdigit()), 30)

        if sub == "buttons":
            rows = store.permission_stats(days, channel_id=channel_id)
            if not rows:
                respond(text=f"直近{days}日の一時許可ボタンの記録はありません（このチャンネル）。",
                        response_type="ephemeral")
                return
            listing = "\n".join(
                f"{i}. 要求{req} / 今回{once} / 恒久{perm} / 拒否{den}  `{entry}`"
                for i, (entry, req, once, perm, den) in enumerate(rows, 1)
            )
            note = ("" if telemetry_enabled(channel_id, TELEMETRY_FEATURES[0])
                    else "\n※ このチャンネルは現在記録が無効です。以下は無効化前に残った過去の記録です。")
            respond(text=f"直近{days}日の一時許可ボタンの記録（このチャンネル、要求の多い順）:\n{listing}{note}",
                    response_type="ephemeral")
            return

        feature = TELEMETRY_FEATURES[0]
        enabled = telemetry_enabled(channel_id, feature)
        if channel_id in CHANNEL_TELEMETRY and feature in CHANNEL_TELEMETRY[channel_id]:
            source = "このチャンネルの設定"
        else:
            source = "全体の設定を継承"
        lines = [f"*このチャンネルの許可統計: {'有効' if enabled else '無効'}*（{source}）",
                 "切替: `/agy-stats on|off [all]`　集計: `/agy-stats buttons [日数]`"]
        respond(text="\n".join(lines), response_type="ephemeral")

    @app.command("/agy-link")
    def handle_link_command(ack, respond, command):  # noqa: ANN001 - Bolt signature
        ack()
        channel_id = command.get("channel_id")
        if channel_id not in channel_map:
            respond(text="このチャンネルは agy-slack-bridge の対象外です。", response_type="ephemeral")
            return
        # Slack doesn't allow slash commands inside a thread, so "current"
        # = this channel's most recently active conversation; an explicit
        # conversation id (as shown by `resume <id>`) picks any other one.
        conversation_id = (command.get("text") or "").strip() or store.latest_conversation(channel_id)
        if not conversation_id:
            respond(text="このチャンネルにはまだ会話がありません。", response_type="ephemeral")
            return
        url = _web_ui_link(conversation_id)
        if not url:
            respond(text=_NO_INSTANCE_TEXT, response_type="ephemeral")
            return
        respond(text=f"<{url}|Web UI で開く>\n会話ID: `{conversation_id}`", response_type="ephemeral")

    @app.message_shortcut("agy_open_web_ui")
    def handle_open_web_ui_shortcut(ack, shortcut, client):  # noqa: ANN001 - Bolt signature
        """Message shortcut ("..." menu on a message in a thread): unlike
        /agy-link this knows exactly which thread it was invoked on."""
        ack()
        channel_id = (shortcut.get("channel") or {}).get("id")
        user_id = (shortcut.get("user") or {}).get("id")
        message = shortcut.get("message") or {}
        thread_key = message.get("thread_ts") or message.get("ts")
        if channel_id not in channel_map or not thread_key:
            text = "このチャンネルは agy-slack-bridge の対象外です。"
        else:
            conversation_id = store.get(channel_id, thread_key)
            if not conversation_id:
                text = "このスレッドにはまだ agy の会話がありません（メンションして会話を始めると作られます）。"
            else:
                url = _web_ui_link(conversation_id)
                text = (f"<{url}|Web UI で開く>\n会話ID: `{conversation_id}`" if url
                        else _NO_INSTANCE_TEXT)
        client.chat_postEphemeral(channel=channel_id, user=user_id, thread_ts=thread_key, text=text)

    @app.command("/agy-usage")
    def handle_usage_command(ack, respond, command):  # noqa: ANN001 - Bolt signature
        ack()
        channel_id = command.get("channel_id")
        channel_cfg = channel_map.get(channel_id)
        if not channel_cfg:
            respond(text="このチャンネルは agy-slack-bridge の対象外です。", response_type="ephemeral")
            return
        model, _ = _effective_model_effort(store, channel_id, channel_cfg)
        rows = _fetch_agy_usage(channel_cfg["project"])
        respond(text=f"*モデル利用枠*（このチャンネル: `{model or 'agyのデフォルト'}`）\n"
                     + _format_usage(rows, _usage_group_for_model(model)),
                response_type="ephemeral")

    @app.event("app_home_opened")
    def handle_home_opened(event, client):  # noqa: ANN001 - Bolt signature
        if event.get("tab") != "home" or not channel_map:
            return
        try:
            rows = _fetch_agy_usage(next(iter(channel_map.values()))["project"])
            lines = []
            for cid, cfg in channel_map.items():
                model, effort = _effective_model_effort(store, cid, cfg)
                lines.append(f"<#{cid}>  `{model or 'agyのデフォルト'}`" + (f"  (effort={effort})" if effort else ""))
            client.views_publish(user_id=event["user"], view={"type": "home", "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": "agy 利用状況"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": _format_usage(rows)}},
                {"type": "divider"},
                {"type": "section", "text": {"type": "mrkdwn",
                                              "text": "*チャンネルごとの現在のモデル*\n" + "\n".join(lines)}},
                {"type": "context", "elements": [{"type": "mrkdwn",
                    "text": f"取得: {datetime.now(JST):%H:%M} JST（開くたびに更新、最大1分キャッシュ）"}]},
            ]})
        except Exception:
            log.exception("failed to publish app home")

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
