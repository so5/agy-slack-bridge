# Usage and behavior reference

Setup is in [install.en.md](install.en.md) and [slack-app.en.md](slack-app.en.md);
where permissions are stored is in [permissions.en.md](permissions.en.md).

## What it does

- Each configured Slack channel maps 1:1 to one `agy` project, and each project to one channel (messages cannot be addressed, so several projects in a channel leave it open which answers, and an agent covering several channels is hard to manage: context, tool permissions). Writing one project under two channels in `config.yaml` stops the bridge from starting (a reload keeps the previous settings); `/agy-setup` and the terminal setup refuse such a mapping.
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

  - A conversation started via `agy -p` stays fully in sync both ways (confirmed with the version that called
    `-p`). The web UI can open it directly via a URL of the form
    `.../r/<your-instance-id>/?p=c%2F<conversation-id>%3Fsection%3D<project-id>` (grab the exact
    `<your-instance-id>` from any conversation URL the web UI already gives you). This bridge creates a
    conversation with `-p` and continues it with `agy acp`. **How the turns made over `agy acp` show up in the web
    UI, and what happens when the same conversation is used from the web UI at the same time, has not been checked.**
  - A conversation started *interactively in the web UI* can be *read* from Slack with `resume` (confirmed with
    `-p`), but its Slack-side continuation does not show up in the web UI.

  Practically: if you want a conversation you can pick up from **either** side, start it from Slack.
- Markdown in `agy`'s response (bold, links, tables, headers, ...) is
  converted to Slack's own `mrkdwn` dialect before posting, since Slack
  doesn't render standard Markdown as-is (e.g. it has no table syntax, and
  uses `*bold*`/`_italic_` instead of `**bold**`/`*italic*`).
  The exception is a **reply that contains a table**: the whole body is posted as Slack markdown
  blocks, so the table is a real table, links and bold work, and it can be copy-pasted (the
  notification text is the usual converted one). Markdown blocks are capped at 12,000 characters
  per post, so a long reply is split over several posts, never in the middle of a table.
- While `agy` is working, the thread shows Slack's "考え中です..." status (`assistant.threads.setStatus`). The
  reply is posted without waiting for the turn to end (see "How a run goes" below).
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
- **Only files the run created or whose content it changed are attached by themselves** (20MB each, 5 per reply), so
  that merely asking for a list of files does not send their content to Slack. Files that were already there and are
  unchanged, and anything beyond the 5, are not attached: a "<name> を添付" (attach) button appears under the reply (a
  menu from 4 files on).
  - The agent is told so by the shared rule (`tools/tool-usage-rules.md`): saving a file is enough, the bridge attaches it. Asked to "show the file", it saves it and says it will be attached.
  - This compares against a record (content hashes of the files of the uploadable types) taken before agy gets the
    request; the wording of the request is not interpreted. What cannot be recorded (inside `.git`, `node_modules`,
    `.venv` and the like, or when there are very many files) get a button. A file under a new name is attached as
    made, even when its content equals that of an existing file.
  - A file attached with a button or the menu is taken off that message and a "attached" note appears (each file can
    be attached once). The menu stays until no file is left.
  - A file changed by a person or another thread during the run counts as changed.
  - Only the owner can press the button. Eligibility is checked again at that moment, and the content as it is then is
    attached (with a note if it changed since the reply).
  - The status check after a restart offers no buttons.
- These are neither attached nor offered, even when a reply links them:
  - the files that steer the agent (`AGENTS.md`, `GEMINI.md`, anything under `.agents/`);
  - a file received as an attachment whose content is still what came in (copies elsewhere included;
    once changed, it is uploaded).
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
- When agy needs permission for something, Slack shows buttons **in the middle of the run**, and answering
  continues the same turn (see "Tool permissions" below).

The bridge drives agy over the [Agent Client Protocol](https://agentclientprotocol.com) (`agy acp`, JSON-RPC on
standard input/output). It passes Slack messages into agy's conversation, relays the reply and the permission
questions to Slack, and keeps the mapping from threads to conversation IDs.

## How a run goes

- **Process:** a message starts an `agy acp` process, inside the sandbox, for the thread's conversation, which it
  loads (`session/load`); the process ends once every instruction and background task is done. The next message
  starts a new one. Changes to settings, rules, MCP servers and the sandbox's read-only places apply from the next start.
- **New conversations:** `agy acp` alone cannot create a conversation belonging to a project (it makes them in the
  built-in project of the web UI), so a short headless turn (`agy -p --project <id>`) creates it first and ACP loads
  it. The first reply is therefore slower and costs a little quota. If creation fails, the error is posted.
- **Progress:** text is posted when agy pauses for a moment (5 s by default), at least 15 s apart; permission
  questions and the end of a turn post at once. An unclosed code block, or a table at the very end, waits for the rest.
- **Follow-ups:** a reply in a thread that is running goes into the same conversation. A reply sent while a
  permission question is open is held by the bridge and passed on after the answer.
- **No time limit.** After 10 minutes (`AGY_RUNNING_NOTICE_SEC`) the thread is told it is still running, with a stop
  button. A permission question takes that button off the notice (its text stays; the question has its own button), and the time is counted
  again from the answer. "実行を停止" (stop) tells agy to cancel, which also stops its background work; if agy has not stopped within
  30 s (`AGY_CANCEL_GRACE_SEC`) its processes are killed.
  When the notice is the last post, it becomes "stop asked for" and then "stopped (N minutes)". When something was
  posted after it, the notice keeps its text and loses its button, and "stop asked for" is posted and rewritten to
  "stopped (N minutes)" (a new post if something came in between). Operations cut off by the stop are not reported as
  failures.
- **Restarts:** stopping the bridge stops running agy processes. See [Interrupted runs](#interrupted-runs) for what
  happens at the next start.
- The automatic re-sending after an empty reply, and the `AGY_TIMEOUT_SEC` cut-off, are gone.

### Interrupted runs

While a run is going, the bridge records what agy does (commands, file edits, MCP calls) in its state database. When
stopping or restarting the bridge cuts a run off, the next start does this in the thread. The posts are short ones,
written for a reader who is not an engineer:

**If it stopped before doing anything** (no operation recorded), there is no check: the bridge says it stopped before
starting the work ("作業を始める前に止まりました") and offers "続きをやる" and "やめる". "続きをやる" hands the original
request to agy again (asking it to first make sure nothing was already done). A reply in the thread is passed on with
the original request too. The request text is kept in the bridge's state database until the run ends.

With operations recorded, it goes like this:

1. **Says the work stopped part way** (without calling agy). The list of operations is not posted; it goes to the
   bridge's log (✅ done / ⚠️ exit code other than 0 / ❌ failed / ⏳ completion not confirmed / ✋ waiting for
   permission / 🚫 refused).
2. **agy checks the state and reports in two lines**: what it stopped in the middle of (⏳), and how the work up to
   there went (✅ all fine / ⚠️ some result cannot be confirmed). For an operation that exited with a code other than
   0, agy judges from the request (reading files if needed) whether that was intended; ⚠️ is only for a problem or
   for what it cannot judge (the judgement is agy's and can be wrong; the record of each operation stays in the log).
   The record is attached to its instruction. Once per interruption, one thread at a time. In this check:
   - permissions are asked even in a `permission_mode: relaxed` channel, and file edits are not passed automatically;
   - the project and the `sandbox.rw` places are read-only, and no MCP servers are used;
   - "allow in this conversation" and the project's permanent grants apply; any other request is refused automatically
     (which ends the check there). **What an allowed operation writes elsewhere over the network cannot be stopped.**
   - progress, refused operations and errors are not posted; they go to the log. If the check did not get through, only
     that is said (with the expected recovery time when the quota is the reason).
3. **Buttons.**
   - "続きをやる" (carry on) asks, in the normal mode, to redo the interrupted work after making sure finished writes
     are not repeated. The original request is included.
   - "やめる" (leave it) ends it without calling agy.
   - "調査する" (look into it) asks agy to examine the unconfirmed results and the operation it stopped in, and report
     (it is told not to redo or continue the work). As in a normal run, MCP servers are available and the project is
     writable, but permissions are asked even in a `relaxed` channel, and for file edits too. Operations allowed "in
     this conversation" or by the project's permanent grants run unasked. Afterwards "続きをやる" and "やめる" are
     offered (and "調査する" again if the investigation did not get through).

Replying in the thread with an instruction cancels the check and the buttons still to come (a reply sent while a
check or an investigation is running is passed on after it). If the bridge is cut off during either, it is not
repeated; only the buttons are offered.

## Who may use it

The bridge reacts only in **private channels where the owner (one Slack user who may instruct it) is alone**.

- The top-level `owner` (a user ID) in `config.yaml` is required; the bridge does not start without it.
- Only the owner, this app and `allowed_bots` (a list of bot user IDs, optional) may be members. Listed bots cannot
  instruct either.
- On every message and every button click it checks that the sender is the owner, that the channel is private and
  that nobody else is in it. When that cannot be checked (a missing scope, for instance), it does not react.
- Not reacting means posting nothing; the reason goes to the bridge's log (`not reacting to …`).
- If someone joins while a run is going, that run keeps posting. With no time limit that can last long. Buttons and
  follow-ups are refused.
- Public channels cannot be used (people who have not joined can read them).
- The Slack app needs the scopes `channels:read` and `groups:read`.
- `<prefix>/.venv/bin/python <prefix>/tools/check_channels.py` shows whether the channels qualify (it posts nothing).

## Setting up from Slack (`/agy-setup`)

Only the **owner** is obeyed, and only in the **management channel** (a private channel with just the owner and the
bot; no project is mapped there, and a mention only gets a hint). Dialogs are modals; results are recorded in the
management channel, and changes in behaviour are also announced in the channel concerned. Run elsewhere, it tells the
owner alone to use the management channel.

- **First registration:** while there is no owner, the bridge reacts only to `/agy-setup claim <code>`. The code is
  made on the machine (at the end of `install.py`, or `setup_agy_project.py --claim-code`). It expires after 60
  minutes and after 5 wrong tries.
- **After updating from an earlier version:** with an owner but no management channel, running `/agy-setup` in a
  private channel with no project makes it the management channel.
- **When the management channel was deleted or archived:** no need to edit `config.yaml`. With the management channel
  gone, run `/agy-setup` in the private channel that should become the new one (only the owner and the bot, no project
  mapped): a "make this the management channel" button appears. Only the owner can press it, and the conditions are
  checked again at the press. If the app subscribes to `channel_deleted` and the like (`slack-app-manifest.yaml`), the
  owner is also told by direct message when it is deleted or archived.
- `/agy-setup` (menu), `/agy-setup new`, `/agy-setup status`.
- Every dialog except the menu has a "← 戻る" (back) button, to any depth, keeping what was entered. From a dialog opened
  directly with `new` or `status`, and after a bridge restart, it goes to the menu. Running an operation closes the
  dialog, so there is no undo.

| Can do | |
|---|---|
| New project | creates a private channel and invites you, creates a **new directory** under the projects directory (`projects_root`), registers it with agy and maps them. An existing directory is never used |
| Map an existing project | maps a project registered with agy to a private channel (with a confirmation). The channel is newly created with you invited (named after the project if left empty), or one the bot was already invited to |
| Appearance and model | display name (only how posts look; you still mention the bot), icon emoji, model, effort. Model and effort are separate fields; effort offers only what the model has (no field for a model without any, or "unspecified") |
| Automatic commits of setting files | see "Committing the setting files" below |
| Google Drive etc., Calendar/Mail, credentials | only **choosing profiles prepared beforehand**; keys and tokens are registered on the machine. Google Drive etc. profiles are shown as "for this project only", "same as <project>" or "unassigned" (no project uses it), with the service account name (the part of its address before `@`) |
| Calendar/Mail write permission | ask every time / permanent permission, confirmed with the list of projects affected |
| `.env` | add or delete references (`op://…`) and non-secret values. Token-like values and names such as `PATH` are refused. Never committed; added to `.gitignore`. `.env` gets mode 600 (readable and writable by you only) |
| Permission mode | `ask` / `relaxed` (with a confirmation) |
| Tools | see "Installing tools" below |
| Others | re-place rules and hooks, remove a mapping, change the projects directory |

- What would need a confirmation to replace something (a hand-written file, say) is not done from Slack, only
  recorded. Do it from a terminal.
- `sandbox` cannot be changed from Slack (status shows it). Lists of permanent grants are not managed there.
- No AI is called, except once when registering a new project (`agy --new-project -p hi`: fixed text, in the directory
  just created and still empty, outside the sandbox).
- Setup touches, from outside the sandbox, directories the agent can write: it writes without following symlinks, and
  runs git inside the sandbox.
- The command name can be changed with `setup_command` in `config.yaml` (name it the same in the manifest, and
  restart). For a second app in the same workspace, make its manifest with `tools/manifest.py --command /agy-setup-test`.

### Committing the setting files

`/agy-setup` changes a project's setting files (`.agents/`, `.gitignore`). How they are committed is the channel's
`auto_commit` (switched with "設定ファイルの自動コミット" in `/agy-setup`; independent of `permission_mode`).

- **Off (the default for an existing git repository):** nothing is committed unasked: uncommitted files are listed with a
  "コミットする" button.
- **On (the default for a new project, and for one that got `git init` while being mapped):** **only what the bridge
  changed in that operation** is committed, without asking. A person's or the agent's earlier uncommitted changes stay in
  the working tree. The button is offered when the same place was changed, a change is staged, the file was made by a
  person and is untracked, a merge is in progress, or the check before commits stops it.

### Installing tools

Tools for the agent are only those defined in `tools/chef/tool_catalog.json` (on the machine, the copy in the root-owned place), enabled per project.

| Tool | | Systems |
|---|---|---|
| `poppler-utils` | PDF text extraction and conversion | Ubuntu, Rocky Linux |
| `text-tools` | ripgrep, zip, sqlite3 | Ubuntu |
| `playwright` | Playwright, Chromium, WebKit, Japanese fonts (`/opt/agy-tools/playwright`) | Ubuntu |

- Prepare on the machine: run the installer with `--enable-tool-install` (or answer y on the terminal). Recipes and
  definitions are placed in the root-owned `/opt/agy-slack-bridge-chef`, `/usr/local/sbin/agy-tool-install` is placed,
  and **only that command** is allowed to the bridge's user with passwordless `sudo`. It accepts one tool name from the
  definitions.
- **A tool that is already usable counts as installed.** Even without the recipe, a command in a system place
  (`/usr/bin`, `/usr/local/bin`, ...) or in `~/.local/bin` is used as it is (`~/.local/bin` is added at the end of the
  `PATH` inside the sandbox). Other places in the home (`pipx`, `nvm`, a project's `venv`, links into them) are not
  visible inside the sandbox and do not count. Playwright counts when the system `python3` can import it or there is a
  `playwright` command, and the bridge's environment variable `PLAYWRIGHT_BROWSERS_PATH` (the `env` file) points at
  browsers outside the home.
- An installation posts one line on success and the few lines showing the cause on failure; all of it is in the
  bridge's log.
- The bridge reads tool definitions only from the root-owned place; if there are none, `/agy-setup` says how to prepare.
  Updating to a version with more tools, the installer asks to update that place ("Recipes in the root-owned place" in
  [install.en.md](install.en.md)). Recipes or definitions made by users are not accepted.
- Note: if the owner's Slack account or the bridge is taken over, the defined tools can be installed (no arbitrary
  command can be run). agy inside the sandbox cannot use `sudo`; agy used directly from a terminal can call the command
  if permitted.
- Installation is machine-wide; use is enabled for the chosen project (`channels.<ID>.tools` and
  `.agents/rules/tools.md`). If a definition adds to the sandbox (`ro` / `rw`), the confirmation shows it, and it is
  added to that channel's sandbox only (the three bundled ones add nothing). Disabling does not uninstall.

## Per-channel settings (`config.yaml`)

`tools/setup_agy_project.py` writes these; you can also edit
`~/.config/agy-slack-bridge/config.yaml` by hand (see `config.example.yaml`).
Changes apply without a restart (a file with a mistake is logged and the previous settings stay); changing
`setup_command` needs a restart.

- `admin_channel` (top level): the management channel. `setup_command` (top level, optional): the setup command's name
  (default `/agy-setup`).
- `tools`: the tools this channel may use (written by `/agy-setup`).
- `project`: the agy project ID this channel maps to (1 channel = 1 project).
- `display_name` / `icon_emoji` (or `icon_url`): post under a different name and avatar per
  channel. Needs the `chat:write.customize` scope (the manifest includes it).
  Give `icon_emoji` as the **English name**, e.g. `":test_tube:"`. A Japanese name such as
  `:試験管:` is converted in Slack's message box, but not in the bridge's posts (made through
  the API), which then show the literal text `:試験管:`.
- `auto_commit`: with `true`, setting files changed by `/agy-setup` are committed automatically (see above).
- `model` / `effort`: the model of the conversation. agy is given a model ID; with `effort` it is
  `<model>-<effort>` (without `model`, the effort of the conversation's current model changes). A combination that
  does not exist is reported with the available IDs, and nothing runs on another model.
- `owner` (top level, required) / `allowed_bots` (top level, optional): see "Who may use it" above.
- `project` cannot be agy's built-in `default-cli-project` (it belongs to the web UI).
- `permission_mode`: `ask` (default) or `relaxed`. See "Isolation (bwrap) and permission_mode" below.
- `sandbox`: additions to this channel's sandbox (`ro` / `rw` / `project_ro`). Same section.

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
      rw: [~/.config/google-sa-mcp/actions.log]                 # also writable
      project_ro: ["*.py"]                                   # more read-only places inside the project (globs)
```

- `ro` / `rw` are absolute paths or start with `~`. A path that does not exist makes the sandbox fail to start, so agy does not run.
- Entries that would expose the bridge's `env` or state DB, or let the install dir or agy's settings be rewritten, are refused.
- `/run/user/<uid>` is always a writable tmpfs (enough for `op`; `run_user_dir_rw` is accepted but has no effect).

**Limits**

- Read-only globs are expanded when agy starts (each run); scripts created during a run are not covered until it ends.
- When a protected place is a symlink, its target is protected but the link itself can be replaced (a warning is logged).
- Protecting the `*.py` at the project root still leaves room to change behaviour by adding a module of the same name or a `__pycache__`.

**`permission_mode`**

- `ask` (default): agy is put in its `accept-edits` mode. File edits inside the project need no confirmation;
  commands not on the allow list, MCP tools, writes outside the project and the like are asked with Slack buttons.
- `relaxed`: agy runs as `agy acp --dangerously-skip-permissions`. **Neither prompts nor `permissions.deny` apply.**
  The only boundary is the sandbox. Do not use it for a channel that needs a way to stop external effects.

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

In a `permission_mode: ask` channel (the default) agy asks before doing something that is not allowed. The bridge
turns the question into Slack buttons and answers it **inside the same turn**. agy waits as long as it takes.

| Button | Effect |
|---|---|
| 今回だけ許可 (allow once) | runs it this one time |
| この会話では許可 (allow in this conversation) | the same command (the same path for a file edit, the same tool for MCP) runs without asking for the rest of the conversation |
| 拒否 (refuse) | not run. **agy's turn ends there.** Reply in the thread to continue |
| 実行を停止 (stop) | cancels the whole run |
| 続きをやる / やめる / 調査する (carry on / leave it / look into it) | offered after an [interrupted run](#interrupted-runs) |

- "Allow in this conversation" is remembered by the bridge, which answers agy "once" each time. The project's allow
  list is not changed, so it does not apply to other conversations. Commands match exactly. Where the form cannot be
  determined (an MCP name that cannot be split into server and tool, for instance) the button is not offered.
- When agy asks again for something you refused in the same conversation, you are asked once more ("you refused this
  earlier, allow it?"), then it is refused automatically (until the bridge restarts).
- There is no button for permanent grants. The operator adds them to the project's
  `~/.gemini/config/projects/<project-id>.json` (`permissionGrants.allow`); they apply from the next turn.
- Permission and stop buttons pressed after the run ended, or after a restart, are expired.

### How the allow lists match

The project's `permissionGrants.allow` and `permissions.allow` / `deny` in `settings.json` are matched by agy itself
(behaviour confirmed with `-p`). Matching is a *whole-token prefix* match: `command(git diff)` matches
`git diff --stat` and `git diff HEAD~1`, not `git diffX` or `git status`. A trailing `*` does not work reliably; do
not use it. A compound command (`&&` etc.) is matched part by part, and one unmatched part stops the whole line.
Avoid bare grants such as `command(rm)` or `command(git)`.

### Keeping the agent inside its lane

The agent runs as your OS user, so none of this is a hard security boundary. It makes the ordinary mistakes (and
casual probing) fail clearly.

- **`permissions.deny` in `settings.json`** (deny beats allow; a read deny implies a write deny): the bridge's install
  directory, its config / state directory (which holds the Slack tokens) and agy's own `settings.json` / `config`.
  `tools/install.py` writes these (and the matching `write_file` denies). They cover agy's built-in file tools only.
  An operation stopped by a deny rule gets no buttons; the reply says so. Keeping `trustedWorkspaces` to real project
  directories is recommended too.
- **Keep each project's allow list short.** Rules are prefix matches: `echo` also allows `echo x > file`, `cat` /
  `grep` / `tail` read anything, `agy` allows `agy --dangerously-skip-permissions ...`.
- **The shared rules** (the safety rules `agent-safety-rules.md` and the tool-usage rules `tool-usage-rules.md`) tell
  the agent, as "get permission before doing X", about what the sandbox cannot protect. See the next section.

### Where the shared rules live

`tools/install.py` places links to the files in the install location's `tools/` under `~/.gemini/config/rules/`
(upgrading the install updates them). **agy does not read, as a rule, a symlink in a project's `.agents/rules/` that
points outside the project** (confirmed with agy 1.5.23-1.5.24; regular files are read).

- **agy run without the bridge (from a terminal, the web UI) reads them too.** The text is written to apply there as
  well (items that concern only Slack say so). On a machine where you do not want that, delete the two links (the
  bridge says so in its log at startup and runs without the rules).
- If something else already has the name (a link to another install, a file put there by hand), it is left as it is
  with a warning. Delete it and run `install.py` again to replace it. A link whose target is gone is replaced.
- With a second install (for trials, say) only one of them can be linked. A bridge's sandbox shows only its own
  install, so assume its agy cannot read a link pointing into the other one.
- Links an earlier setup put in a project's `.agents/rules/` are removed when that project's setup is run again
  (left in place, they are merely not read).

To check:

```sh
<prefix>/.venv/bin/python <prefix>/tools/check_rules.py             # placement only (agy is not called)
<prefix>/.venv/bin/python <prefix>/tools/check_rules.py --ask-agy   # asks agy for the passwords (uses the model once)
```

Correct placement does not guarantee agy still reads them after an update. **Run `--ask-agy` after updating agy.**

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
