#!/usr/bin/env python3
"""PreToolUse hook for `run_command` (registered in agy's global ~/.gemini/config/hooks.json by install.py).

Enforces agent-safety-rules.md #7: closes the gap where a command string
once granted a *permanent* permissions.allow entry (e.g. a fixed CLI like
scratch_clean.py) would otherwise keep running whatever its script file
currently contains, not just what it held when the grant was made - by
requiring the file to be git-committed (so every version that ever ran is
in history) before each run.

Two different checks, depending on whether the command's resolved script
path (see `find_script_targets`) is in this project's own
`<config dir>/integrity/<project key>/permanent.json` (absolute script path ->
sha256 of the content that was approved, written by the bridge's
`/agy-permissions add`, never by hand; see `state_dir`). Matching is by resolved path, not by
raw command-line text: a permanent grant is for a *script*, and the same
script can be invoked many different ways (absolute path, `./`-relative,
a different leading interpreter flag, ...) that would never agree as
strings but all resolve to the same file.

- **Permanent commands**: the referenced script's current content must hash
  to the value recorded when the grant was approved (the seal), and it must
  also be git-committed and clean (see `blocked_reason`). Being committed
  alone is not approval - anyone can commit a changed script - so the pin is
  what gates the run. Re-approving (`/agy-permissions add` again) re-seals
  the current content.
- **Everything else** (scratch/ one-off scripts, ordinary one-time Slack
  grants): no git involvement at all - scratch/ is meant to be disposable,
  and forcing a commit for something that's granted for one conversation
  and then expires was solving a much smaller problem than the permanent
  case. Instead, a lightweight local content ledger
  (`<state dir>/hashes.json`, hook-owned) remembers each
  exact command string's script content the first time it's seen; a *later*
  run of the identical command string with *different* script content is
  denied (forcing a visible pause instead of a silent swap, with a
  unified diff of what changed in the deny message, so whoever's approving
  can actually judge it). The new content is kept as *pending* only: the
  same command is denied again until a person approves it (the bridge does
  that when a grant button is pressed or script review grants it), so the
  agent cannot get through by simply sending it again. A command never seen
  before has nothing to compare with: it is recorded and passes.

Anything this can't confidently identify as "running a script" (most
commands) falls through as "ask" - i.e. exactly the normal permission flow,
unchanged. Never invents a "deny" for a command that isn't actually
executing a script; on any internal error, also falls back to "ask" rather
than blocking work over a bug in this hook itself.
"""
import argparse
import difflib
import hashlib
import json
import os
import shlex
import subprocess
import sys

MAX_DIFF_CHARS = 4000

INTERPRETER_BASENAMES = {
    "python", "python3", "python3.10", "python3.11", "python3.12", "python3.13",
    "python3.14", "bash", "sh", "zsh", "node", "ruby", "perl",
}
SCRIPT_EXTS = (".py", ".sh", ".js", ".mjs", ".rb", ".pl")
SHELL_OPERATORS = {";", "&&", "||", "|", "&"}

DEFAULT_CONFIG_DIR = os.path.expanduser("~/.config/agy-slack-bridge")
PERMANENT_COMMANDS_NAME = "permanent.json"
COMMAND_HASHES_NAME = "hashes.json"
PENDING_NAME = "pending.json"


def state_dir(config_dir: str, root: str) -> str:
    """Per-project state (the permanent-command seals the bridge writes, and this
    hook's own content ledger) lives in the bridge's config dir, not in the
    project: the project is writable by the agent, the config dir is not
    (permissions.deny). Keyed by the project root's real path; a project whose
    directory doesn't exist here has not been set up, and the hook leaves it
    alone. bridge.py computes the same path (tests/test_integrity_state.py
    keeps the two in step)."""
    key = hashlib.sha256(os.path.realpath(root).encode("utf-8")).hexdigest()[:16]
    return os.path.join(config_dir, "integrity", key)


def split_segments(cmdline: str) -> list[list[str]]:
    """Splits a shell command line into its individual pipeline/sequence
    segments (on ; && || | &), each already shlex-tokenized. Best-effort -
    falls back to treating the whole line as one segment if it doesn't
    parse as a shell command at all (e.g. genuinely malformed quoting)."""
    try:
        lexer = shlex.shlex(cmdline, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return [cmdline.split()]
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in SHELL_OPERATORS:
            if current:
                segments.append(current)
            current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def unwrap_credential_command(seg: list[str]) -> list[str]:
    """`<python> -I .../cred_run.py --profile NAME -- op run --env-file=.env -- python x.py`
    runs x.py, so x.py is what to look at (the wrapper is the bridge's own code). Looks past
    the wrapper's `--` and, when what follows is not itself a script run, past one more `--`
    (the runner's: op run, aws-vault exec, ...). Anything else comes back unchanged.
    bridge.py's `_unwrap_credential_command` is the same (tests/test_cred_run.py keeps them in step)."""
    for i, tok in enumerate(seg[:4]):
        if os.path.basename(tok) == "cred_run.py" and "--" in seg[i + 1:]:
            inner = seg[i + 1:][seg[i + 1:].index("--") + 1:]
            if inner:
                head = inner[0]
                if os.path.basename(head) not in INTERPRETER_BASENAMES and not head.endswith(SCRIPT_EXTS) \
                        and "--" in inner[1:]:
                    inner = inner[inner.index("--", 1) + 1:]
            return inner
    return seg


def find_script_targets(cmdline: str, root: str) -> list[str]:
    """The script file(s) a command line actually executes - a direct
    `./foo.py`, or an interpreter (python/bash/node/...) followed by a
    script-looking path - resolved to absolute paths under `root`. Deliberately
    narrow: a .py path that's merely an *argument* to some other command
    (`grep`, `cat`, `ls`, ...) is not "executing" anything and is ignored."""
    targets: list[str] = []
    for seg in split_segments(cmdline):
        seg = unwrap_credential_command(seg)
        if not seg:
            continue
        head = seg[0]
        head_base = os.path.basename(head)
        candidate = None
        if head_base in INTERPRETER_BASENAMES:
            for tok in seg[1:]:
                if tok.startswith("-"):
                    continue
                candidate = tok
                break
        elif head.endswith(SCRIPT_EXTS):
            candidate = head
        if candidate and candidate.endswith(SCRIPT_EXTS):
            path = os.path.normpath(candidate if os.path.isabs(candidate) else os.path.join(root, candidate))
            if os.path.isfile(path):
                targets.append(path)
    # dedupe, keep order
    seen = set()
    out = []
    for t in targets:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def outside_redirects(cmdline: str, root: str) -> list[str]:
    """Redirection targets (`> f`, `>> f`, `2> f`, `&> f`) of a command line that lie outside
    the project. agy's allow matching is a prefix match, so a granted `python3 a.py` also
    allows `python3 a.py > /anywhere`; for a command that runs a script this closes that
    gap. /dev/null and fd duplication (`2>&1`) are fine."""
    try:
        lexer = shlex.shlex(cmdline, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []
    real_root = os.path.realpath(root)
    bad: list[str] = []
    for i, tok in enumerate(tokens[:-1]):
        if not tok or set(tok) - set("<>&") or ">" not in tok:
            continue
        target = tokens[i + 1]
        if target in SHELL_OPERATORS or target == "/dev/null" or target.isdigit() or target == "-":
            continue
        path = os.path.realpath(target if os.path.isabs(target) else os.path.join(real_root, target))
        if path != real_root and not path.startswith(real_root + os.sep):
            bad.append(target)
    return bad


def load_permanent_pins(state: str) -> dict:
    """`<state>/permanent.json`: resolved absolute script path ->
    sha256 of the content approved at grant time. A bare string entry (the
    old unpinned format) maps to None, so it's treated as permanent but
    unapproved until re-sealed."""
    try:
        data = json.loads(open(os.path.join(state, PERMANENT_COMMANDS_NAME)).read())
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if isinstance(data, list):
        return {e: None for e in data if isinstance(e, str)}
    if isinstance(data, dict):
        return {k: v for k, v in data.items() if isinstance(k, str)
                and (v is None or isinstance(v, str))}
    return {}


def file_hash(path: str) -> "str | None":
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def pin_reason(path: str, pinned: "str | None", root: str) -> "str | None":
    rel = os.path.relpath(path, root)
    if pinned is None:
        return f"{rel} は恒久許可の承認（seal）がまだ無い"
    if file_hash(path) != pinned:
        return f"{rel} は承認時から中身が変わっている（再承認＝seal が必要）"
    return None


def blocked_reason(path: str, root: str) -> "str | None":
    """None if safe to run; otherwise a human-readable reason (permanent-
    command path: requires git).

    A single `git status --porcelain --ignored=matching -- <path>` call
    distinguishes all three states: empty output means clean *and* tracked
    (plain `--porcelain`, without `--ignored`, can't tell that apart from a
    gitignored file - both print nothing); `??` means untracked; `!!` means
    gitignored."""
    rel = os.path.relpath(path, root)
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain", "--ignored=matching", "--", rel],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
        line = res.stdout.strip()
        if not line:
            return None
        if line.startswith("!!"):
            return f"{rel} is excluded via .gitignore (outside git's management)"
        return f"{rel} is not committed ({line.split()[0]})"
    except Exception:
        return None  # not a git repo / git missing - don't block over our own failure


def read_text(path: str) -> "str | None":
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def load_hashes(state: str) -> dict:
    try:
        return json.loads(open(os.path.join(state, COMMAND_HASHES_NAME)).read())
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _save_json(state: str, name: str, data: dict) -> None:
    path = os.path.join(state, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def save_hashes(state: str, data: dict) -> None:
    _save_json(state, COMMAND_HASHES_NAME, data)


def load_pending(state: str) -> dict:
    try:
        return json.loads(open(os.path.join(state, PENDING_NAME)).read())
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def save_pending(state: str, data: dict) -> None:
    _save_json(state, PENDING_NAME, data)


def approve_pending(state: str, cmdlines: "list[str]") -> list:
    """What a person's approval does (the bridge calls this when a grant button is
    pressed or script review grants automatically): the content a changed command was
    last denied with becomes the approved one, so the command runs. Returns the command
    strings approved. Nothing else ever moves content from pending to approved."""
    pending = load_pending(state)
    approved = [c for c in cmdlines if c in pending]
    if approved:
        hashes = load_hashes(state)
        for c in approved:
            hashes[c] = pending.pop(c)
        save_hashes(state, hashes)
        save_pending(state, pending)
    return approved


def changed_reason(cmdline: str, targets: list[str], root: str, state: str) -> "str | None":
    """None if safe to run; otherwise a reason (non-permanent-command path:
    a lightweight, bridge-independent content ledger instead of git). First
    sighting of a command string just records its script(s)' current
    content and allows it - nothing to compare against yet. A later run of
    the *identical* command string whose script content has since changed
    is denied, with a unified diff of the change in the deny message (so the
    human approving can actually tell what changed). The new content is only
    kept as *pending*: the approved content in the ledger does not move, so
    sending the same command again is denied again until a person approves
    (approve_pending, called by the bridge). Changing the script back to the
    approved content clears the pending entry."""
    all_entries = load_hashes(state)
    prior = all_entries.get(cmdline)
    current = {os.path.relpath(p, root): read_text(p) for p in targets}

    if prior is not None and prior != current:
        pending = load_pending(state)
        pending[cmdline] = current
        save_pending(state, pending)
        changed = [p for p in current if prior.get(p) != current.get(p)]
        diff_chunks = []
        for relpath in changed:
            old = prior.get(relpath) or ""
            new = current.get(relpath) or ""
            diff = "".join(difflib.unified_diff(
                old.splitlines(keepends=True), new.splitlines(keepends=True),
                fromfile=f"{relpath} (前回実行時)", tofile=f"{relpath} (今回)", n=2,
            ))
            diff_chunks.append(diff or f"--- {relpath}: 差分生成に失敗（バイナリ等）")
        diff_text = "\n".join(diff_chunks)
        if len(diff_text) > MAX_DIFF_CHARS:
            diff_text = diff_text[:MAX_DIFF_CHARS] + "\n...(長いため省略)"
        return (f"{', '.join(changed)} の中身が、前回この同じコマンドを実行した時から変わっています。\n"
                f"変更内容:\n{diff_text}\n"
                "人の承認があるまで、同じコマンドを送り直しても実行できません。"
                "承認の確認（Slack の許可ボタン）が出るので、それを待ってください。")

    if prior is None:
        all_entries[cmdline] = current
        save_hashes(state, all_entries)
    else:
        pending = load_pending(state)
        if cmdline in pending:
            del pending[cmdline]
            save_pending(state, pending)
    return None


def main(argv: "list[str] | None" = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR)
    args, _ = ap.parse_known_args(argv)
    try:
        payload = json.load(sys.stdin)
        cmdline = ((payload.get("toolCall") or {}).get("args") or {}).get("CommandLine") or ""
        roots = payload.get("workspacePaths") or []
        root = roots[0] if roots else os.getcwd()

        state = state_dir(args.config_dir, root)
        targets = find_script_targets(cmdline, root)
        if not targets or not os.path.isdir(state):
            print(json.dumps({"decision": "ask"}))
            return

        outside = outside_redirects(cmdline, root)
        if outside:
            print(json.dumps({
                "decision": "deny",
                "reason": ("スクリプトを実行するコマンドの出力を、プロジェクトの外（" + ", ".join(outside) +
                           "）へリダイレクトすることはできません。出力先はプロジェクトの中にしてください。"),
            }))
            return

        pins = load_permanent_pins(state)
        if any(p in pins for p in targets):
            reasons = []
            for p in targets:
                if p not in pins:
                    continue
                r = pin_reason(p, pins[p], root) or blocked_reason(p, root)
                if r:
                    reasons.append(r)
            if reasons:
                print(json.dumps({
                    "decision": "deny",
                    "reason": ("; ".join(reasons) + ". このコマンドは恒久的に許可されているため、"
                               "内容を確認して再承認（seal）し、git commit してから実行してください"
                               "（agent-safety-rules.md #7）。"),
                }))
                return
        else:
            reason = changed_reason(cmdline, targets, root, state)
            if reason:
                print(json.dumps({"decision": "deny", "reason": reason}))
                return
    except Exception as exc:  # never let a bug in this hook block real work
        print(json.dumps({"decision": "ask", "reason": f"script_integrity hook error (ignored): {exc}"}))
        return

    print(json.dumps({"decision": "ask"}))


if __name__ == "__main__":
    main()
