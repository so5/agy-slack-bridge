# agy-slack-bridge

Bridge Slack channels to [Antigravity CLI](https://antigravity.google.com) (`agy`) projects, so you
can talk to your agy agents from Slack.

[日本語](README.md)

- Each Slack channel maps 1:1 to one agy project.
- A message that **@-mentions the bot** starts a conversation; the reply is posted in a thread.
  Follow-up replies inside the thread need no mention. When you mention it in a reply under a
  thread that has no conversation yet (a bot notification, say), agy also gets the text and files
  of the message being replied to.
- When something needs permission, Slack shows **permission buttons** in the middle of the run, and answering continues the same turn, even from a phone.
- Long tasks post their progress; replies sent meanwhile join the same conversation, and a stop button cancels.
- Only you (the configured owner) can instruct it, and it reacts only in private channels where the owner is alone.
- agy always runs inside an OS sandbox (bubblewrap).
- Images, PDFs, CSVs etc. that agy generates are uploaded to the thread; Mermaid diagrams become images.

## Related project: google-sa-mcp

[google-sa-mcp](https://github.com/so5/google-sa-mcp) is an MCP server that lets an AI agent work with Google Drive. It lives in its own repository and can be used on its own (with any agent that speaks stdio MCP).

- It runs on a **service account key alone**. What the agent can see is decided by Drive sharing: only the folders and files shared with the service account's email address are visible, Viewer means read-only, Editor means it can edit too. Unlike a user OAuth token, it never reaches the user's whole Drive.
- 30 tools for Drive, Docs, Sheets and Slides (11 read, 19 write), including search across shared drives.
- Nothing irreversible is implemented: no deletion, no permission changes, no sending mail.
- In this bridge a write tool runs once, and only when you press the permission button in Slack. Item 7 of `setup_agy_project.py` sets up the per-project registration and the key location.

See the [google-sa-mcp overview](https://github.com/so5/google-sa-mcp/blob/master/docs/overview.en.md).

## How it looks

![Driving agy from Slack](docs/images/overview.en.svg)

```mermaid
sequenceDiagram
    actor U as You (Slack)
    participant B as Bridge (your machine)
    participant A as agy (project directory)
    U->>B: @agy tidy up the invoices (in the channel)
    B->>A: run in that channel's project
    A-->>B: asks before an action that needs permission
    B-->>U: permission buttons (once / in this conversation / refuse)
    U->>B: press a button (even from a phone)
    B->>A: answer, and the same turn goes on
    A-->>B: results and files
    B-->>U: reply in the thread, upload files
```

## ⚠ Security assumptions

**Principles:**

- Each user authenticates with the official CLI.
- The bridge does not handle the AI CLI's credentials.
- Only the owner can give instructions.

Whoever can instruct the bridge can have agy run commands, edit files and more with the permissions of the user
running agy. So the bridge **takes instructions only from the owner (one user set in config.yaml) and reacts only in
private channels whose members are the owner, the app and the bots you list** ("Who may use it" in
[docs/usage.en.md](docs/usage.en.md)).

agy always runs inside an OS sandbox (bubblewrap); where that is not available it does not run. See "Isolation (bwrap) and permission_mode" in [docs/usage.en.md](docs/usage.en.md) and [docs/permissions.en.md](docs/permissions.en.md).

## Setup walkthrough

**Supported systems**: **an Ubuntu-family system is recommended** (26.04 is what is checked). Rocky Linux 10 is
tested ("Supported systems" in [docs/install.en.md](docs/install.en.md)).

**You need**: Linux with `systemd --user`, Python 3.10+, **`agy` logged in as the user that runs the bridge**, and a
Slack workspace where you may create an app. `git`, `bubblewrap` (`bwrap`) and Python's `venv` are installed during
installation if missing (uses `sudo`).

A human runs the setup from a terminal. The setup screen is in Japanese; each prompt below is quoted as
shown, with its meaning. `[...]` in a prompt is the default: **Enter keeps it, `-` clears the value**.
When you re-run it, the current values appear as defaults.

### 1. Create the Slack app

1. <https://api.slack.com/apps> → **Create New App** → **From an app manifest** → choose the workspace.
2. Paste the contents of [`slack-app-manifest.yaml`](slack-app-manifest.yaml) and create the app.
3. **Basic Information** → **App-Level Tokens** → **Generate Token and Scopes**: create a token with the
   scope `connections:write`. The value starting with `xapp-…` is the **App token** (`SLACK_APP_TOKEN`).
4. **Install App** → **Install to Workspace**. The `xoxb-…` shown is the **Bot token** (`SLACK_BOT_TOKEN`).
5. Create a private channel (you and the bot only) to be the **management channel**, and invite the bot
   (`/invite @agy` in the channel).

> If the app cannot be created from the manifest, configure it by hand using the list in
> [docs/slack-app.en.md](docs/slack-app.en.md).

### 2. Install

```sh
# leave out --with-gdrive if you will not use Calendar/Mail, --with-google-sa-mcp if you will not use Drive etc.
curl -fsSL https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh | sh -s -- --with-gdrive --with-google-sa-mcp
```

The install location is `~/.local/share/agy-slack-bridge` (`<prefix>` below); the config is
`~/.config/agy-slack-bridge`. For reading the script before running it, installing as root under `/opt`, and the options, see
[docs/install.en.md](docs/install.en.md).

| Prompt | Answer |
|---|---|
| `Slack の /agy-setup から、定義にあるツールを入れられるようにしますか? [y/N]` (allow installing the defined tools from `/agy-setup`?) | On **y**, exactly one dedicated command is allowed with passwordless `sudo` ("Installing tools" in [docs/usage.en.md](docs/usage.en.md)) |
| `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN` | the two tokens of step 1 (not echoed) |

At the end it shows how to start the bridge and **`/agy-setup claim <code>`** (valid for 60 minutes).

### 2-1. Start, then set up from Slack

1. Start the bridge as in "4. Start" below.
2. In the management channel run the `/agy-setup claim <code>` shown. Whoever runs it becomes the **owner** (the one
   person who may instruct the bridge), and that channel the management channel.
3. Run `/agy-setup` there.
   - **A new project** (`/agy-setup new`): give a name; it creates a private channel and a directory (under
     `~/agy-projects` by default), registers it with agy and maps them.
   - **An agy project you already use**: choose "map an existing project". The private channel is created there, or pick
     one you made and invited the bot to.
4. Talk to it in the mapped channel: `@agy hello`.

Credentials and Google keys / tokens are secrets, so they are registered on the machine as in step 3. See "Setting up
from Slack" in [docs/usage.en.md](docs/usage.en.md).

### 3. Setting up on the machine (`setup_agy_project.py`; credentials, or without Slack)

Run:

```sh
~/.local/share/agy-slack-bridge/.venv/bin/python ~/.local/share/agy-slack-bridge/tools/setup_agy_project.py
```

A menu opens. Choose by typing a number or key (the `[...]` item is chosen with Enter).

1. **First screen**: the projects registered in agy are listed with their setup status. Choose the number of the project to set up, or `n`
   (create a new project). `t` is "Slack app settings" (the tokens; shared by everything; 3-3) and `q` quits.
2. **Project menu**: after choosing a project you get the items below. **The first time, choose `1`.**

| Item | What it does |
|---|---|
| `1` Set up everything | 3-1 → 3-2 → 3-4 → 3-6 → 3-5 in order (first time, or updating). Required items come first; the optional Google Drive etc. (3-4), Google Calendar/Mail (3-6) and credentials (3-5) come last |
| `2` Place / update the rules | Only the placement part of 3-1 |
| `3` Set up the Slack channel mapping | Only the `チャンネル ID` prompt of 3-2 |
| `4` Set up the channel appearance | The `表示名` / `アイコン絵文字` / `アイコン画像 URL` prompts of 3-2. Needs item `3` first |
| `5` Set up the channel model | The `モデル` / `effort` prompts of 3-2. Needs item `3` first |
| `7` Set up Google Drive, Docs, Sheets and Slides (google-sa-mcp) | 3-4 |
| `8` Show the current state | |
| `9` Set up credentials (op and others) | 3-5 |
| `10` Set up Google Calendar and Mail | 3-6 |
| `b` Back to the project list | |
| `q` Quit | |

Items `2`–`7` show their current state on the right (`[設定済み]` = set / `[未設定]` = not set).

**Quitting and cancelling**: `q` quits from a menu at any level, and from a y/n question. **Ctrl-C** (or Ctrl-D) at any question asks `セットアップを終了しますか? [y/N]` (`y` quits; Enter or `n` returns to the same question). It then shows which operation was in progress, which menu item to redo it from, and which operations finished in this run. Settings are saved once, when an operation (Drive policy, channel appearance, Slack tokens, …) ends: finished operations are saved, the one in progress is not applied. Placing the rules and hook, and switching or detaching a Drive profile, make several changes in turn, so some may remain saved (run the same item again; the saved values appear as defaults and Enter keeps them).

**Statuses in the list**

| Shown | Meaning |
|---|---|
| `[利用可能]` (available) | The required settings (the safety rules and `deny`, and a Slack channel) are in place, so it can be used from Slack. "Available" does **not** mean setup is finished: every unset optional item is listed after `未設定（任意）:` (Drive CLI, credentials, display name, icon, model, watched files, permission-button stats). Leave alone what you do not use |
| `[利用不可]` (unavailable) | Some required settings are missing, so it cannot be used from Slack; they are listed after `未設定（必須）:` |
| `[未設定]` (not set up) | None of the required settings exist (exactly one of available / unavailable / not set up is shown) |
| `⚠ …` | An inconsistency (a Drive permission without its profile, etc.) |

The `t` line of the first screen (`Slack app の設定`) also shows the Slack token status (`設定済み` / `未設定（必須）: …`).

To set up another project, go back with `b` and choose again. Prompts that ask for a path complete it with Tab.

#### Committing the files (an existing git repository)

If the files setup created in 3-1 and later (`.agents/`, `.gitignore`, and `.agents/rules/credentials.md` once credentials are set) are not committed yet, you are asked.

| Prompt | How to answer |
|---|---|
| `コミットしますか? [Y/n]` (commit?) | **Y** (default): commits only those files; they stay in the history and can be undone later. **n**: no commit; the command to run later is shown. In a repository setup just created with `git init`, it commits without asking (and the channel commits later `/agy-setup` changes automatically too) |

#### 3-2. Mapping a Slack channel

| Prompt | Answer |
|---|---|
| `Slack チャンネルを対応づけますか? [Y/n]` (map a Slack channel?) | Asked only for item `1` (set up everything). **N** to skip (go on); **Y** to map |
| `チャンネル ID` (channel ID) | **The only required item.** The `C…` / `G…` from step 1 |
| `任意の項目（表示名・アイコン・モデル・effort）も設定しますか? [y/N]` (also set the optional items?) | Asked only for item `1` (set up everything); item `3` does not ask, items `4`–`5` go straight to their group of questions. **N** (default): stop here. No display name etc. is set and the defaults apply (values already set are kept). **y**: go on to the questions below |

Questions when you answer **y** to the optional items:

| Prompt | Answer |
|---|---|
| `表示名` (display name) | Optional. The name on the bot's replies (needs `chat:write.customize`) |
| `アイコン絵文字` (icon emoji) | Optional, e.g. `test_tube` (the surrounding `:` are optional). **English names only** (lowercase letters, digits, `_` `-` `+`). In a Slack message box, typing a Japanese name such as `:試験管:` is converted by the client, but a post made through the API (as the bridge does) is not converted and shows the literal text `:試験管:`. To find the English name, type `:` and a few letters in the message box, or use an emoji list site (a custom emoji is the name it was registered with). If given, the image URL is not asked |
| `アイコン画像 URL` (icon image URL) | Only when the emoji is empty. A URL starting with `https://` |
| `モデル` (model) | choose by number from the list `agy models` gives (fetched in the background when setup starts; a cache younger than an hour is reused), shown without the trailing `-high`, `-low` and the like. `-` is "unspecified", agy's default model (no effort either). If the list cannot be fetched, type the ID |
| `effort` | reasoning depth, chosen by number from the values the chosen model has; not asked for a model without any |

The original `config.yaml` is kept as `config.yaml.bak`.

#### 3-3. Slack tokens

| Prompt | Answer |
|---|---|
| `SLACK_BOT_TOKEN（xoxb-…）` | Paste the Bot token from step 1 (input is not echoed). Empty skips |
| `SLACK_APP_TOKEN（xapp-…）` | Paste the App token from step 1 |
| `owner の Slack ユーザー ID` | **Required**: your user ID (Slack profile → ︙ → "Copy member ID"). The bridge does not start without it |
| `設定済みのトークンを入れ直しますか?（…）` | Asked only when one of them is already set. **N** (default): keep as is. **y**: asks again for the ones already set too (empty keeps the current value). `env` is outside git, so this cannot be undone |

The tokens are saved to `~/.config/agy-slack-bridge/env` (0600). Ones already set are not asked again unless you answer that you want to re-enter them.

#### 3-4. Google Drive, Docs, Sheets and Slides (google-sa-mcp; optional, skip if unused)

Drive, Docs, Sheets and Slides are used through **google-sa-mcp** ([so5/google-sa-mcp](https://github.com/so5/google-sa-mcp), command name `google-sa-mcp`), an MCP server in its own repository that works only with service accounts. It replaces the former `gdrive_cli.py`, which has been removed.

- **The range of access is decided by Google Drive sharing.** Only what you share with the service account (SA) is visible: Viewer means read only, Commenter means comments too, Editor means editing too. The bridge has no allowed-folder or command narrowing (to separate ranges, use one SA per project).
- Deleting, changing sharing permissions and sending mail are not possible. An SA has no storage quota, so **it cannot create or copy files in My Drive** (only inside shared drives). A human creates an empty file and shares it with the SA as Editor, and the agent updates it.
- Install google-sa-mcp first by giving the installer `--with-google-sa-mcp` (its own venv, default `~/.local/share/google-sa-mcp`; `--google-sa-mcp-src` also accepts a local directory). google-sa-mcp's install directory and config directory (`~/.config/google-sa-mcp`) are denied to the agent.
- Setup creates, in google-sa-mcp's config directory, a profile (`profiles/<profile>.json`) and a key (`keys/<profile>.sa.json`, 0600), and registers the MCP server `google-sa-mcp` (`google-sa-mcp --profile … --workspace <project>`) in the project's `.agents/mcp_config.json`. Read tools go into the project's allow list. Write tools ask for **approval** in Slack every time. It also writes the agent-facing skill `.agents/skills/google-drive/SKILL.md`.
- The profile name defaults to the agy project ID (unique per project). If another project has a profile, you can create a new one or use the same SA (`n`: new; a number: the same SA as that project).

| Question | How to answer |
|---|---|
| `Google Drive・ドキュメント・スプレッドシート・スライド（google-sa-mcp）を使いますか? [y/N]` (Do you want to use google-sa-mcp?) | Asked only for item `1` (everything in order). **N** to skip; **y** to use it |
| `サービスアカウントの JSON 鍵のパス` (path to the service account JSON key) | The path of the downloaded key file. It is saved to `<google-sa-mcp config dir>/keys/<profile>.sa.json` (0600) and the e-mail address to share with is shown. Then `元の鍵ファイルを削除しますか?` (delete the original? default N; cannot be undone). Leave empty to use a command instead |
| `鍵（サービスアカウントの JSON）を標準出力に出すコマンド` (command printing the key) | When the key path was left empty. Examples: `op read 'op://Vault/Drive key/credential'`, `aws secretsmanager get-secret-value --secret-id NAME --query SecretString --output text` (run directly, not through a shell) |
| `` `…` というコマンドが見つかりません。このまま使いますか? [y/N]`` (command not found; use anyway?) | Shown only when the command cannot be found. Answer **N** if it is a typo |

**Preparing the service account** (before setup):

1. Create a project in the [Google Cloud console](https://console.cloud.google.com/) (an existing one is fine).
2. **APIs & Services** → **Library**: enable the **Google Drive API**, **Google Docs API**, **Google Sheets API** and **Google Slides API** (only those you use).
3. **IAM & Admin** → **Service Accounts** → **Create service account** (no role needed).
4. Open it → **Keys** → **Add key** → **Create new key** → **JSON**, and download the key file.
5. Enter the key file path in setup. Share the folders or files you want to use in Drive with the shown address (`…@….iam.gserviceaccount.com`).

> ⚠ **The key file is stored on disk as plain JSON.** Any process running as the same OS user can read it
> (agy is configured not to, but this is not a perfect wall). If the key leaks, anyone can operate what is shared.
> Share as little as needed, and as "Viewer" if no writing is required. If it leaks, delete the key in the Cloud console.
> To keep it more securely, leave the key path empty and use a command that fetches it from a password manager.

**Moving from the former Drive CLI (`gdrive_cli.py`)**: run setup again and choose item `7`. It removes the old Drive CLI's allow entries and skill, and carries the SA key of the old profile (`<config dir>/gdrive/…`) over into a google-sa-mcp profile (OAuth profiles cannot be carried over: prepare an SA). The old profile's allowed folders and enabled commands are not carried over (sharing decides the range). The old profile files are not deleted automatically; delete them by hand after the move.

**Updating a configured Google setup**

Choose item `7` of the project menu in a configured project to open the update menu.

| Item | What it does |
|---|---|
| `1` Refresh registration, allow entries and skill | Rewrites the MCP registration, allow entries and skill to match the current content |
| `2` Re-enter credentials | For an expired, leaked or replaced key. The stored key file is replaced (deleted when you switch to a command). For a shared profile you are asked to confirm, because other projects are affected. **When a key leaked or was replaced, also disable the old key on Google's side** (the script cannot): Cloud console → **IAM & Admin** → **Service Accounts** → the account → **Keys**, and delete the old key |
| `3` Switch profile | `n`: switch to this project's dedicated profile (created if missing). A number: switch to the same SA as another project. When the old profile is no longer used by any project you are asked whether to delete it (default N) |
| `4` Remove Google from this project | Removes the MCP registration, allow entries and skill. When the profile is no longer used by any project you are asked whether to delete it with its key (default N) |
| `b` Back | |

#### 3-5. Credentials (op and others; optional, skip if unused)

For letting the agent use an external service's credentials (a 1Password CLI token, AWS keys, ...). The token is kept not in the project's `.env` but, as environment variables, in `<config dir>/credentials/<profile name>.json` (0600), where the agent cannot read it. The `.env` holds **only references** such as `op://…`. The agent is told (in a generated `.agents/rules/credentials.md`) to run commands with a fixed `tools/cred_run.py` prefix, which runs the command with the profile's environment variables and masks their values as `***` in its output. How it works and where it stops: "Credentials" in [docs/permissions.en.md](docs/permissions.en.md).

| Prompt | How to answer |
|---|---|
| `認証情報（op など）を使いますか? [y/N]` (use credentials?) | Asked only for item `1` (set up everything). **N** to skip |
| `認証情報のプロファイル` (`選択`) (credential profile) | Only when another project has a profile. `n` (default): create a new one. A number: use that profile (the token is shared; changing the value affects both) |
| `プロファイル名` (profile name) | When creating one. Default `op`. Letters, digits, `_`, `-` |
| `認証情報の種類` (`選択`) (kind) | `1`: 1Password CLI (`OP_SERVICE_ACCOUNT_TOKEN`), `2`: AWS (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`), `3`: other (name the variables yourself) |
| `環境変数の名前（カンマ区切り）` (variable names) | For `3`. Names that change how programs load (`PATH`, `LD_*`, `PYTHON*`, ...) are refused |
| `<name> の値（表示されません…）` (value; not echoed) | Type the value (not shown). Blank skips it (keeps the current one for an existing profile). A value under 6 characters is flagged: it would not be masked in output |
| `値を入れ直しますか?（…）` (re-enter?) | Only when the profile exists. **N** (default): keep it. **y**: re-enter. The profile is outside git, so this cannot be undone |

Choosing item `9` in a configured project offers `1` re-enter the values, `2` switch to another profile, `3` remove this project's setting (deletes only the rules file; the profile file stays).

**Moving from an existing `.env` + `op run` setup**: (1) create the profile with item `9`; (2) delete the `OP_SERVICE_ACCOUNT_TOKEN` line from `.env` (keep the `op://…` references); (3) drop the hand-written `op run …` instructions from `AGENTS.md`/skills in favour of the generated `.agents/rules/credentials.md`; (4) the operator may want to rotate the token that sat in `.env` on the 1Password side (an agent that could read `.env` could see it).

#### 3-6. Google Calendar and Mail (optional; skip if unused)

Lets the agent use Google Calendar and Gmail (`tools/google_calendar.py` and `tools/google_mail.py`; they need the Google packages that `--with-gdrive` installs). Calendar: `list` `search` `create` `update` `delete`. Mail: `search` `read` `attachment` `draft-reply` `draft-new`. **Sending and deleting mail are not supported** (drafts only).

- **An account is a profile.** `<config dir>/google/<profile name>.json` (0600; the agent cannot read it) holds the token and the policy. One project can use several profiles (personal, work, ...). To use the same account with a different mail search condition (for example only a university's mail), make another profile and share the token.
- **The token is the JSON from an OAuth flow (it contains the refresh token).** This setup does not obtain it. See Google's documentation: [Create an OAuth client ID](https://developers.google.com/workspace/guides/create-credentials#oauth-client-id), [OAuth 2.0 overview](https://developers.google.com/identity/protocols/oauth2). Scopes needed: `https://www.googleapis.com/auth/calendar` for Calendar (plus `…/auth/meetings.space.settings` for Meet transcription) and `https://www.googleapis.com/auth/gmail.modify` for Mail (creating drafts needs it). The setup imports the `token.json` you obtained. Format details: [tools/google-profile.md](tools/google-profile.md).
- **Permissions.** Read commands (Calendar `list` `search`; Mail `search` `read` `attachment`) are permanently allowed. Write commands (Calendar `create` `update` `delete`; Mail drafts) are chosen per profile: **confirm every time with a Slack grant button (default)**, or **permanently allowed (the agent must report every command it ran to the user)**. Either way, each run is recorded as one line in `<config dir>/google/actions.log` (the contents of bodies are not recorded).
- Notification emails to guests (`--send-updates`) are not sent by default; a command has to ask for them explicitly.
- Mail attachments are saved under the project's `scratch/mail/<message ID>/`.
- Usage is generated as the skills `.agents/skills/google-calendar/SKILL.md` and `google-mail/SKILL.md` (the commands exactly as allowed, no chained commands, no mixing write and read commands in one turn, ...). A short always-on rule `.agents/rules/skills-first.md` tells the agent to read the skill first.

| Prompt | How to answer |
|---|---|
| `Google カレンダー・メールを使いますか? [y/N]` | Asked only for item `1` (everything in order). **N** to skip |
| `プロファイル名` (profile name) | A name for the account (e.g. `personal`); letters, digits, `_`, `-`. Entering the name of an existing profile uses it |
| `トークンのファイルのパス` (token file path) | For a new profile that imports a token file: a JSON with `client_id`, `client_secret` and `refresh_token`. Refused if one is missing. Other keys (such as the access token) are not imported |
| `プロファイル … のトークン` (`選択`) | For a new profile. `1` (default): import a token file. A number: use another profile's token (to change the mail search condition for the same account; the token is shared). `n`: do not create |
| `方針を変更しますか? [Y/n]` (change the policy?) | Default **Y** for a new profile. **n**: keep the defaults (all commands, writes confirmed each time, no search condition, timezone Asia/Tokyo) |
| `有効にするコマンド（カンマ区切り、または all）` (enabled commands) | `calendar.list` `calendar.search` `calendar.create` `calendar.update` `calendar.delete` `mail.search` `mail.read` `mail.attachment` `mail.draft-reply` `mail.draft-new`; include at least one read command |
| `書き込み系（…）の扱い` (`選択`) | Only when a write command is enabled. `1` (default): confirm every time. `2`: permanently allowed (every run must be reported) |
| `メールの検索条件` (mail search condition) | Optional Gmail search condition (e.g. `(to:a@example.com OR from:example.com)`). Always added to `search`; `read`, `attachment` and `draft-reply` only work on mail matching it. **It narrows; it is not a permission boundary** (another profile using the same token reads the same mail without it). The condition's text is not written into the skill files |
| `緩める変更を適用しますか? [y/N]` (apply the loosening?) | Only when the change widens permissions (enabling commands, permanent write permission, changing or removing the condition) |
| `取り込み元のトークンのファイル … を削除しますか? [y/N]` (delete the imported token file?) | Right after importing a token. **N** (default): keep the original. **y**: delete it (so the token is not left in two places) |
| `… は、このスクリプトが作ったものではありません。使い方に置き換えますか? [y/N]` (replace a skill file this script did not create?) | When a skill file exists that this script did not create. **N** (default): leave it |
| `プロファイル … はどのプロジェクトからも使われていません。トークンごと削除しますか? [y/N]` (delete the unused profile?) | After detaching, when no project uses the profile any more. **N** (default) |

For a configured project, item `10` opens: `1` add an account (profile), `2` change a profile's policy, `3` detach a profile from this project. Detaching updates the permissions, the skills and the pointer rule.

**Moving from a project that kept its own scripts (such as secretary)**: (1) create a profile per account with item `10` (import the existing `token.json`). (2) Delete the old scripts and hand-written skills and permissions only after checking the move. (3) For aliases that used a personal token plus a search condition (such as a university account), create a profile with `token_from` pointing at the personal profile's token, and put the condition in `メールの検索条件`. (4) Business-specific features of the old `mail_client.py`, such as its labeling, are not bundled.

### 4. Start

```sh
mkdir -p ~/.config/systemd/user
cp ~/.local/share/agy-slack-bridge/systemd/agy-slack-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-slack-bridge.service
loginctl enable-linger "$USER"      # keep it running after logout / start at boot
```

If it fails to start, look at `journalctl --user -u agy-slack-bridge.service -f` (if `agy` cannot be run, the
bridge says so and exits). Details: [docs/install.en.md](docs/install.en.md).

### 5. Check that it works

In the channel, send `@agy hello` as a mention. If a reply appears in the thread, you are done. If it says
permission is missing, press the **permission button** (common at first).

For usage (`resume`, permission buttons, per-channel settings) see [docs/usage.en.md](docs/usage.en.md).

## Operation

- Changes to `config.yaml` apply without a restart. Restart after changing the tokens (`env`) or `setup_command`: `systemctl --user restart agy-slack-bridge.service`
- Logs: `journalctl --user -u agy-slack-bridge.service -f`
- Adding a project / changing settings: `/agy-setup` in the management channel, or `setup_agy_project.py` (idempotent).
- Upgrade (from earlier versions see "Updating from an earlier version" in [docs/install.en.md](docs/install.en.md)): run `curl -fsSL https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh | sh -s -- --no-setup` (with the options you installed with), restart (your config is not overwritten).
- Uninstall and troubleshooting: [docs/install.en.md](docs/install.en.md).

## Documentation

| Document | Contents |
|---|---|
| [docs/install.en.md](docs/install.en.md) | prerequisites, install, start, check, upgrade, uninstall, troubleshooting |
| [docs/slack-app.en.md](docs/slack-app.en.md) | creating the Slack app (manifest) and the full list of required settings |
| [docs/usage.en.md](docs/usage.en.md) | using it from Slack (threads, `resume`, permission buttons, isolation and `permission_mode`, Mermaid) and per-channel settings |
| [docs/permissions.en.md](docs/permissions.en.md) | how permissions work and where they are stored; credentials |
| [tools/README.en.md](tools/README.en.md) | the installer and setup script in detail |

Japanese editions: [README.md](README.md), `docs/*.md`, `tools/*.md`.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

## License

MIT — see [LICENSE](LICENSE).
