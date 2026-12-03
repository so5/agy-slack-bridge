# Usage and behavior reference

Setup is in [install.en.md](install.en.md) and [slack-app.en.md](slack-app.en.md);
where permissions are stored is in [permissions.en.md](permissions.en.md).

## What it does

- Each configured Slack channel maps 1:1 to one `agy` project.
- A new top-level message starts a fresh `agy` conversation only if it
  **@-mentions the bot** — so other traffic in the channel (a batch job
  posting its results via an Incoming Webhook, ordinary chatter) isn't
  treated as a prompt. The mention is stripped before the rest of the text
  is sent to `agy`. The reply is posted as a thread on that message.
- Replying inside that Slack thread continues the same `agy` conversation
  (looked up by the thread's root timestamp) — **no mention needed for
  thread replies**, only for starting a new one - but only once that
  thread is actually *activated* (has a stored conversation, i.e. some
  message in it already passed the mention gate). Slack lets you
  reply-in-thread to *any* message regardless of whether its original
  poster (bot or human) ever got a response, so gating only on "is this a
  reply" would let a reply to a message nobody ever mentioned quietly
  start a conversation anyway - confirmed by testing, and a real UX
  problem for an app whose whole premise is "mention it to activate it."
  So a reply into an unactivated thread needs its own mention, exactly
  like a new top-level message (mention required, then stripped); once
  *any* message in a thread has passed that gate, every later reply in it
  is mention-free from then on, same as before. (Also matches for
  `resume <id>: ...` - see below - which now works the same way on a
  reply into an unactivated thread, not just on a new top-level message.)
  - **Editing** a message to add a mention it didn't originally have does
    *not* work, for two independent reasons: (1) confirmed by testing -
    Slack itself only evaluates @-mentions for notification purposes at
    the moment a message is first sent, not on a later edit (this is also
    true for mentioning a *human* this way - a known, if undocumented,
    Slack behavior), and (2) the bridge explicitly ignores every edited
    message regardless (`subtype` is set to `"message_changed"` on any
    edit, and the handler returns immediately whenever `subtype` isn't
    `None` - originally added to ignore Incoming-Webhook bot posts, but it
    catches edits the same way). Send a new message, or reply **with a
    mention** to the ignored one, instead of editing it.
- A new top-level message can also graft onto an *existing* conversation
  instead of starting a fresh one — handy for continuing, from Slack, a
  conversation you started in the [Antigravity web UI](https://antigravity.google.com).
  Start the message with an @-mention (required for any new top-level
  message, see above) followed by `resume <conversation-id>`:

  ```
  @your-bot resume db68d299-5a1c-475a-a1ed-09604f5537e4: 続きをお願い
  ```

  The resulting Slack thread is grafted onto that conversation ID, so every
  later reply in the thread continues it normally — no need to repeat
  `resume` after the first message.

  **Caveat, confirmed by testing**: whether this is visible from the
  [Antigravity web UI](https://antigravity.google.com) depends on where the
  conversation *started*:

  - A conversation that started via `agy -p` (including one this bridge
    created) stays fully in sync both ways. The web UI can open it directly
    via a URL of the form
    `.../r/<your-instance-id>/?p=c%2F<conversation-id>%3Fsection%3D<project-id>`
    (grab the exact `<your-instance-id>` from any conversation URL the web
    UI already gives you) — it appears in the sidebar once opened that way,
    even though it never showed up there on its own. From then on, messages
    sent from the web UI are visible to a later `agy -p --conversation`
    call (confirmed: asked it "what did I just send from the web UI?" and
    it correctly quoted the message and timestamp), and vice versa.
  - A conversation that started *interactively in the web UI* cannot be
    genuinely extended from `agy -p`. `agy` does echo back the same
    `conversation_id` and does append to the conversation's transcript log
    (`~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/`), so a
    `resume` onto one of these reads real history and gives a contextually
    correct answer — but nothing new shows up in the web UI even via the
    direct URL above. It's a read: agy can see and reason about that
    conversation's past content, but can't write to the part of it the web
    UI displays. (We don't know the exact mechanism the web UI renders
    from - it isn't simply the `.system_generated/steps/` trace, since
    plain conversational turns don't always get one of those either, in
    conversations of either origin.)

  Practically: if you want a conversation you can pick up from **either**
  Slack or the web UI, start it from Slack (or any other `agy -p` caller).
  A conversation started in the web UI can be *read* from Slack via
  `resume`, but its Slack-side continuation won't be visible back in the
  web UI.
- Markdown in `agy`'s response (bold, links, tables, headers, ...) is
  converted to Slack's own `mrkdwn` dialect before posting, since Slack
  doesn't render standard Markdown as-is (e.g. it has no table syntax, and
  uses `*bold*`/`_italic_` instead of `**bold**`/`*italic*`).
  The exception is a **reply that contains a table**: the whole body is posted as Slack markdown
  blocks, so the table is a real table, links and bold work, and it can be copy-pasted (the
  notification text is the usual converted one). Markdown blocks are capped at 12,000 characters
  per post, so a long reply is split over several posts, never in the middle of a table.
- While `agy` is working, the thread shows Slack's native "is thinking..."
  status indicator (`assistant.threads.setStatus`) instead of going quiet —
  useful since a real task can run for many minutes. No extra Slack scope
  needed beyond `chat:write`. The status is refreshed periodically (Slack
  clears it after ~2 minutes of silence on its own) and is cleared
  automatically once the reply is posted.
- Runs entirely over Slack's **Socket Mode** (an outbound websocket from your
  machine to Slack) — no inbound port, reverse proxy, or public URL needed.
- **Files you attach** to a message are downloaded into the project's workspace under
  `inbox/<thread timestamp>/`, and the prompt tells agy their relative paths, so agy can read
  them like any workspace file (needs the `files:read` scope). Up to 5 files per message and
  20 MB each; anything over the limits is not taken in, and the thread gets a notice suggesting
  to put large or many files on Google Drive and paste the shared URL instead. Only
  `files.slack.com` URLs are fetched, with the bot token, and file names are reduced to their
  basename so an attachment cannot escape the inbox directory.
- When agy's response mentions a `file://` link to something it generated
  (a chart, a report, ...), that link is dead in Slack - nothing can open a
  local filesystem path. So the bridge also uploads the file itself
  (`files_upload_v2`, needs the `files:write` scope) as a reply in the same
  thread, whenever it's a recognized type (image/PDF/CSV/etc., see
  `UPLOADABLE_EXTS`) and lives under either that agy project's own
  workspace directory or that conversation's own
  `~/.gemini/antigravity-cli/brain/<id>/` artifact directory - deliberately
  not "any absolute path agy happens to mention," to avoid ever turning a
  response into a way to exfiltrate an arbitrary file elsewhere on the box.
  Capped at 20MB and 5 files per reply.
- A fenced block agy tagged with a non-code language (` ```markdown `,
  ` ```text `, or no tag at all) isn't really code - Slack's mrkdwn code
  blocks don't support a language tag anyway, so it used to show up as a
  literal "markdown"/"text" line at the top of the block. That kind of
  fence is unwrapped entirely instead, so headers/bold/links/tables inside
  render normally; a fence tagged with a real language (python, bash, ...)
  keeps its monospace block, just with the now-useless tag dropped.
- A ` ```mermaid ` block is rendered to a PNG and uploaded as a file,
  instead of showing up as a fenced wall of diagram syntax nobody in Slack
  can read - see "Mermaid diagrams" below.
- When a reply comes back with a denied `run_command` call (see "Tool
  permissions" below), the message gets two buttons instead of just a text
  warning: **許可して再実行** (grant that exact command for this conversation
  only, retry the same prompt, then revoke it again once the retry finishes)
  and **拒否**. This makes a permission denial actionable straight from a
  phone, without SSHing in to edit the allow list by hand. Granting
  something permanently is a deliberate, separate step — see "Managing
  permissions from Slack" below — not a button click, since a button tied to
  a command string would silently cover whatever that command's target file
  contains *later*, not just what it contained when you clicked it.

This is intentionally a thin process wrapper around `agy -p ... --output-format
stream-json`, not a reimplementation of anything agy does. It just routes Slack
messages in and `agy`'s final result back out, and keeps a small local
mapping from Slack threads to `agy` conversation IDs.

## Per-channel settings (`config.yaml`)

`tools/setup_agy_project.py` writes these; you can also edit
`~/.config/agy-slack-bridge/config.yaml` by hand (see `config.example.yaml`).
Restart the bridge after changing it.

- `project`: the agy project ID this channel maps to (1 channel = 1 project).
- `display_name` / `icon_emoji` (or `icon_url`): post under a different name and avatar per
  channel. Needs the `chat:write.customize` scope (the manifest includes it).
  Give `icon_emoji` as the **English name**, e.g. `":test_tube:"`. A Japanese name such as
  `:試験管:` is converted in Slack's message box, but not in the bridge's posts (made through
  the API), which then show the literal text `:試験管:`.
- `model` / `effort`: passed straight through as agy's `--model` / `--effort` (`agy models`
  lists the options). Some model names already bake in a reasoning tier via a `-high` /
  `-low` suffix and conflict with `effort` if both are set. Pointing a channel at agy's
  built-in `default-cli-project` (no workspace) plus a high-reasoning model such as
  `gemini-3.1-pro-high` makes a plain thinking-mode chat channel with no file/tool access
  tied to a repo.
- `permission_mode`: `ask` (default) or `relaxed`. See "Isolation (bwrap) and permission_mode" below.
- `sandbox`: additions to this channel's sandbox (`ro` / `rw` / `project_ro`). Same section.
- `permission_throttle` (top level, optional): limits for the permission-button throttle:
  `button_limit` (default 3) and `window_seconds` (default 600), positive integers. See the button-throttle note below.

## Isolation (bwrap) and permission_mode

The bridge **always runs agy inside bubblewrap (`bwrap`)**. There is no setting that turns it off. When `bwrap` is
missing or cannot start, agy is not run and the reason is posted to Slack. It guards against accidents and runaway
behaviour, not malice (same Unix user; credentials you hand over are readable). The network stays open, and external
effects (cloud, mail, ...) are not stopped by the sandbox.

**What agy sees by default**

- The whole filesystem read-only. The home directory, `/tmp` and `/run/user/<uid>` are empty tmpfs (writable, gone afterwards).
- Of the home directory: `~/.local/bin`, the bridge's install dir, the agy binary, `~/.gemini` (read-only) and
  `~/.gemini/antigravity-cli` (writable, but `settings.json` and `builtin/` read-only, `bin/` a tmpfs).
  The bridge's config dir (Slack tokens, state DB) is invisible, and the Slack tokens are removed from the environment.
- Git settings: `~/.gitconfig`, `~/.config/git/config` and `~/.config/git/ignore` are visible read-only when present
  (so that commit identity, LFS and the like behave as usual). **A token written in them (an `insteadOf` URL,
  `http.extraHeader`, ...) is readable by the agent.** Credential stores (`~/.git-credentials`,
  `~/.config/git/credentials`, `~/.ssh`, ...) stay invisible.
- The project directory is writable, except (when present) read-only: `scripts/`, `aws-lambda/`, `.venv/`,
  `.git/hooks/`, `.git/config`, `.agents/skills/*/run.py`, `.agents/skills/*/scripts/`.
- `.agents/` is read-only (no adding MCP or hook configuration). `.agents/rules/`, `.agents/skills/` and `.agents/local-tools.md` are writable.
- Directories above a protected place cannot be renamed to swap it out ("Device or resource busy").

**Per-channel additions**

```yaml
channels:
  C0123ABCD456:
    project: "…"
    permission_mode: ask            # ask (default) | relaxed
    sandbox:
      ro: [~/.aws, ~/.config/agy-slack-bridge/credentials]   # also visible (read-only)
      rw: [~/.config/google-mcp/actions.log]                 # also writable
      project_ro: ["*.py"]                                   # more read-only places inside the project (globs)
```

- `ro` / `rw` are absolute paths or start with `~`. A path that does not exist makes the sandbox fail to start, so agy does not run.
- Entries that would expose the bridge's `env` or state DB, or let the install dir or agy's settings be rewritten, are refused.
- `/run/user/<uid>` is always a writable tmpfs (enough for `op`; `run_user_dir_rw` is accepted but has no effect).

**Limits**

- Read-only globs are expanded at start; scripts created afterwards are not covered.
- When a protected place is a symlink, its target is protected but the link itself can be replaced (a warning is logged).
- Protecting the `*.py` at the project root still leaves room to change behaviour by adding a module of the same name or a `__pycache__`.

**`permission_mode`**

- `ask` (default): as before. agy runs with `--mode accept-edits` and denied operations get permission buttons.
- `relaxed`: agy runs with `--dangerously-skip-permissions`. **Neither prompts nor `permissions.deny` apply.** The only
  boundary is the sandbox. Buttons, temporary grants and the denial interpretation/recovery are not used (tool failures
  are reported as they are). Do not use it for a channel that needs a way to stop external effects.

## Secret check on commits

`setup_agy_project.py` places hooks in the project's `.git/hooks/` that stop commits containing secrets. The content
is checked by [gitleaks](https://github.com/gitleaks/gitleaks); file names such as `.env`, `*.pem` and `token*.json`
are refused as well.

- **Two hooks:** `pre-commit`, and `reference-transaction`, a link to the same script. The latter stops commits made by
  paths that skip `pre-commit` (`git rebase --continue`, `--no-verify`, `commit-tree`, ...) before they reach a branch
  or `HEAD`.
- **gitleaks:** `~/.local/bin/gitleaks` (else `/usr/local/bin`, `/usr/bin`). The version `install.py` installs is pinned
  in `tools/gitleaks_release.json`. To change it, run `install.py --gitleaks-version X.Y.Z` (the download is verified
  against that release's `checksums.txt`), or edit the version and checksums in that file. A version you installed or
  upgraded yourself is used as it is (8.19 or later, which has `gitleaks git`; tested with 8.30.1 only).
  When gitleaks is missing or the check fails, the commit is stopped.
- **Tamper protection:** inside the sandbox `~/.local/bin` and `.git/hooks/` are read-only. `sandbox.rw` cannot make
  `~/.local/bin` writable. Do not list anything under `.git/hooks/` in `sandbox.rw`.
- **Exceptions (edited by a human):** add false positives to `[[allowlists]]` in `.git/hooks/gitleaks.toml`, or file
  name exceptions to `.git/hooks/secret-allow` (one path per line). A `.gitleaksignore` at the project root and inline
  `gitleaks:allow` do not work. Both kinds of exceptions survive re-running setup.
- **Not placed:** in a project with another `pre-commit` / `reference-transaction`, with `core.hooksPath` set, or whose
  `.git` is not a directory (worktrees etc.); setup warns instead. With git older than 2.31 only `pre-commit` is placed.

**Limits:** this prevents accidents. It can be bypassed, e.g. by disabling hooks (`git -c core.hooksPath=…`; the agent
safety rules say not to work around the check). A commit first put on a tag or stash is not checked when it later
reaches a branch. Secrets in forms that are not detected pass. In a repository whose history already holds a secret,
recreating that commit (`rebase` etc.) is stopped.

## Tool permissions

**Tool permissions**: there's no human present in a headless `agy -p` call to
click "approve" on a tool-permission prompt, so this bridge runs with
`--mode accept-edits` (in `permission_mode: ask`, the default) rather than `--dangerously-skip-permissions`. In
testing: `accept-edits` auto-approves file edits and safe read-only shell
commands (e.g. `ls`), but a command agy considers destructive (e.g. `rm`) is
still denied unless it matches an allow entry, either in the project's own `permissionGrants.allow` in
`~/.gemini/config/projects/<project-id>.json` (see "Managing permissions from
Slack" below) or in agy's machine-wide `~/.gemini/antigravity-cli/settings.json`
`permissions.allow` (shared by every `agy` project; the bridge never writes
there).

The match is **not** literal full-string equality, and it's **not** a bare
binary-name allow either — confirmed by testing, it's a *token-complete
prefix* match: `command(git diff)` matches `git diff --stat`, `git diff
HEAD~1`, any continuation, because each already-typed token (`git`, `diff`)
is complete and followed by a token boundary. It does **not** match
`git diffX` (not a token boundary) or `git status` (different second
token). A trailing `*` in an entry does **not** reliably help - tested and
found inconsistent, so don't use it. Grow the allow-list narrowly - a whole
subcommand prefix like `command(aws lambda)` or `command(git diff)` is fine
and typically the useful grain, but never a bare `command(rm)` or
`command(git)`, which would defeat the point. When agy silently skips an
action this way, the run still comes back `status: SUCCESS` with an
empty-looking response and a `denied_actions` field; this bridge detects that
and appends a `:warning:` note naming the denied action to the Slack reply,
instead of leaving you looking at a blank-seeming answer.

**Compound commands (`&&`, etc.)**: confirmed by testing, agy splits a
compound command line on shell operators like `&&` and checks **each
sub-command independently** against `permissions.allow` - it's not a literal
whole-string match, and it's not a blanket "any `&&` is denied" rule either.
`sleep 10 && aws logs ...` is denied only because `sleep 10 ...` on its own
isn't in the allow-list (even though `command(aws logs)` matches the second
half) - allow-listing `command(sleep)` too would make the whole line pass.
Conversely, chaining a disallowed action onto an allowed one doesn't sneak it
through: with only `command(echo hi)` allowed, `echo hi && touch
/tmp/whatever` is still denied outright (and nothing runs) because `touch
...` doesn't match anything on its own. So there's no `&&`-based bypass in
either direction - each piece of a compound command needs its own matching
allow entry, same as if it were run alone.

**Note on `grep`/`sleep`/`ls` seeming inconsistent**: there's no built-in
"safe commands are free" allowance for arbitrary shell invocations. A small
set of dedicated tools (directory listing, file viewing/writing, etc.) skip
the permission gate entirely because they aren't `run_command` calls at all -
that's why simple file/directory operations tend to just work. But the
moment agy chooses to run something as an actual shell command via
`run_command`, it needs a matching `permissions.allow` entry regardless of
how harmless that command is (confirmed: even a bare `grep` or `ls` invoked
this way is denied with zero entries configured, identical to `rm`). This
isn't something narrowing the allow-list can make worse, and it isn't new
behavior triggered by adding entries - headless `--mode accept-edits` has
always required an explicit match for every `run_command` call, full stop.

## Managing permissions from Slack

Acting on the project's allow list without leaving Slack:

- **Buttons on a denial reply**: click 許可して再実行 to grant that entry for
  *this conversation only* and immediately re-run the *exact same prompt*
  against the *exact same conversation*, so you see the real result instead
  of just "permission added, try again yourself." There is deliberately no
  one-click permanent grant (the operator edits the project's permission file). Not
  just `run_command` - any denial whose own message spells out the exact
  grantable entry gets a button too (confirmed for `read_url_content`, e.g.
  `read_url(support.yayoi-kk.co.jp)` - note that one's granted per-domain,
  not per-URL, since that's the granularity agy itself uses).
  - If a single turn hits **two or more distinct denials at once**, each
    gets its own button pair *and* one more pair appears offering to grant
    all of them together in one click - clicking the individual ones one at
    a time would only grant one and immediately retry, likely re-hitting the
    others.
  - The grant is **not** torn down the instant its own retry finishes - see
    "Temporary grant lifetime" below.
  - A second button, 拒否, is always there too: it grants nothing and just
    updates the message to say so, prompting you to reply in the thread with
    what to do next. It does **not** send anything to agy - the denial
    message already told it everything it knows, so there's nothing new to
    report, and nudging it to "find another way" on its own only invited it
    to work around the very thing you just said no to.
The buttons write to that **channel's own project**'s
`~/.gemini/config/projects/<project-id>.json` (`permissionGrants.allow`),
preserving everything else already in the file - never to agy's global
`~/.gemini/antigravity-cli/settings.json`. A grant approved from one channel
is never usable from a conversation in a different project. Every
change is logged.

### Keeping the agent inside its lane

The agent runs as your OS user, so none of this is a hard security boundary,
but these make the easy mistakes (and easy probing) fail loudly:

- **`permissions.deny` in `settings.json`** (deny beats allow, and deny-read
  implies deny-write): list the bridge's own install dir, its config/state dir
  (which holds the Slack tokens), and agy's own `settings.json`/`config`, e.g.
  `read_file(<prefix>)`, `read_file(~/.config/agy-slack-bridge)`. `tools/install.py`
  writes these (and the matching `write_file` denies) for you. They matter: `accept-edits`
  does not refuse writes outside the workspace by itself (confirmed on a real agy), so
  the deny rules are the barrier.
  This only covers agy's built-in file tools; a shell `cat` is a *command*, so
  it still goes through the normal grant flow. The bridge treats a deny-rule
  block as final: no grant buttons, a "blocked by a deny rule" note instead.
  Also worth keeping `trustedWorkspaces` down to the actual project dirs.
- **Keep each project's allow list short.** Allow rules are prefix matches:
  `echo` also allows `echo x > file`, `cat`/`grep`/`tail` read anything, `agy`
  allows `agy --dangerously-skip-permissions ...`.
- **Grant-button throttle**: more than 3 permission-button prompts in one
  conversation within 10 minutes stops offering buttons (and says so). The limits are
  `permission_throttle:` (`button_limit`, `window_seconds`) in `config.yaml`. Granting
  something yourself in that conversation resets the count.
- **A shared rules file in each project** (`.agents/rules/agent-safety-rules.md`, linked
  by `tools/setup_agy_project.py`) covering what the sandbox cannot, in the form "get permission
  before doing X" (looking into the bridge/agy internals, doing a refused operation another way,
  running commands the task does not need, starting other agents, changing the rules, ...). A
  headless run ends with its reply, so permission is asked in a reply and given in the next one.
- **Silent denials**: agy sometimes ends a denied `run_command` step as DONE
  with no error and no output (its stderr says "auto-denied"). The bridge
  recovers the command from the step itself and offers the normal grant
  button; such a step also doesn't count as progress for the empty-response
  auto-retry. A `DIAG` line is logged when agy reports a denial the bridge
  can't otherwise see.

**Temporary grant lifetime**: a one-time grant used to be removed the
instant its own retry finished, which turned out to be actively wrong for a
task needing *several* different grants in sequence - by the time the
second one got granted, the first was already gone, so a later retry that
needed both would just deny the first one again. Instead, a `grant_once`
entry is now tied to the conversation: it's released (and only *actually*
removed from the project's `permissionGrants.allow` if no other conversation
*in the same project* is also relying on the exact same entry) the next
time that conversation has a turn with **no** fresh denial at all - the
natural "this task is done for now" signal. As a backstop for a conversation
that's abandoned mid-task and never comes back clean, a background sweep
force-releases anything older than `AGY_TEMP_GRANT_MAX_AGE_SEC` (default
3600s), checked every `AGY_TEMP_GRANT_SWEEP_INTERVAL_SEC` (default 300s). If
the sweep fires before you're actually done, you'll just see a fresh denial
again - click the button again, no harm done.

**Caveat, confirmed by testing**: `denied_actions`/`duration_seconds`/`usage`
in agy's result are cumulative for the whole conversation, not scoped to one
turn - so a plain-text "一部のツール実行が権限不足で拒否されました" warning with
no buttons can mean the conversation has an *old*, unresolved denial in its
history rather than something that just happened (agy can silently choose
not to retry a denied command at all, rather than trying it again and
failing). Buttons only ever appear when agy's stream shows a *fresh*
denial this turn - only that case has an exact command line to grant. Also,
after clicking a button, the retry prompt sent back to agy explicitly names
the just-granted command and tells it to run it now, rather than resending
your original message verbatim - agy doesn't reliably retry on its own even
once the permission is in place.

This can even show up on a conversation's very first turn (confirmed by
testing) - a tool call that ran async (`WaitMsBeforeAsync`) can have its
permission check resolve *after* this print-mode call already captured its
stream and returned, so there's no fresh step_update to report even though
`denied_actions` already reflects it. The bridge only calls this "past" when
`num_turns` is more than 1; on turn 1 it says a fresh async denial likely
happened but couldn't be captured in time, since there's no earlier turn for
anything to actually be "past" from.

Before showing that note at all, the bridge silently resends "実行して" on
your behalf, up to `GREY_QUESTION_AUTO_RETRIES` (2) times - a log analysis
across every occurrence seen so far found this clears up within 2 tries every
time (usually the very next one), since it's often just the async-timing gap
above rather than a real, persistent denial. Bounded on purpose, not looped
until it stops happening, to cap the cost/time of a run that's stuck for a
real reason - only shows the note (asking you to help) once that's
exhausted. This can never fire back-to-back with a genuine, actionable
denial in the same turn: a fresh denial always comes with real
`_tool_errors`, and that alone routes to the permission_errors/other_errors
handling above (buttons and all) instead, with no auto-retry involved.

### Mermaid diagrams

A ` ```mermaid ` fenced block in agy's response is rendered to a PNG and
uploaded to the thread as a file, instead of being posted as raw diagram
syntax (which Slack has no way to render). This needs the optional
`playwright` package and a Chromium install:

```
.venv/bin/pip install playwright
.venv/bin/python -m playwright install chromium
```

If a machine already has Playwright's Chromium cached for another project
(e.g. under `~/.cache/ms-playwright`), installing the same `playwright`
version here reuses that cache instead of downloading a second copy.

- Renders via `mermaid.render()` (the official JS API, fetched once from a
  CDN and cached at `~/.cache/agy-slack-bridge/mermaid.min.js` or
  `$AGY_BRIDGE_CACHE_DIR/mermaid.min.js` - set that env var to change where
  it's cached) inside a headless Chromium - never by parsing the diagram
  source as HTML, so a label containing `<`, `>`, `&`, or an intentional
  `<br/>` all come through correctly instead of breaking the page.
- Without `playwright` installed, or if a given diagram fails to render
  (bad syntax, a render timeout, ...), the block is left as plain text
  instead of silently disappearing - nothing is lost, it just isn't
  rendered.
- Rendered PNGs are written under that conversation's own
  `~/.gemini/antigravity-cli/brain/<id>/scratch/mermaid/` and not cleaned
  up automatically; they're small, but worth an occasional `find` if
  diagrams are a frequent part of your usage.
