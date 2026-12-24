# Installation and operation

## Prerequisites

- A Linux machine with `systemd` user services. See "Supported systems" below.
- `curl`, `tar`, `sha256sum`, Python 3.10+. `git`, `bubblewrap` and Python's `venv` are installed by `install.py` if missing (supported systems only).
- `agy` (Antigravity CLI) installed and **logged in as the user that runs the bridge**.
- A Slack workspace and the two tokens of the Slack app you create ([slack-app.en.md](slack-app.en.md)).
- `bubblewrap` (`bwrap`). The bridge always runs agy inside it and does not run agy without it. Where unprivileged user namespaces are restricted, make sure bwrap can start (`install.py` checks).
- Optional: `playwright` and Chromium to render Mermaid diagrams ("Mermaid diagrams" in [usage.en.md](usage.en.md)).

## Supported systems

**An Ubuntu-family system is recommended.** What is supported for now (x86_64):

| System | Status | Dependencies installed for you |
|---|---|---|
| Ubuntu 26.04 | **Recommended.** Run and checked on a real machine | yes |
| Rocky Linux 10 | Tested (installation and the test suite pass in an LXD container). **Not checked with SELinux enforcing, nor with the real `agy`** | yes |
| Other Ubuntu releases, other Linux | not checked | no (it tells you what is missing; install it by hand) |
| Arch, Gentoo, Alpine, macOS | no support planned | no |

## Installing the required dependencies

`install.py` checks for `bubblewrap`, `git` and Python's `venv` (on Ubuntu also the AppArmor profile for `bwrap`) and,
**only when something is missing**, asks on the terminal and installs it (nothing already there is upgraded).

- It uses [Cinc Client](https://cinc.sh/) (the community build of Chef; no license key) in local mode. Version and
  SHA-256 are pinned in `tools/cinc_release.json`; the downloaded package is verified before it is installed. The
  recipes are in `tools/chef/` of the repository.
- Only this part uses root (`sudo`). Run `install.py` itself as a normal user.
- Recipes run as root, so they are placed in the root-owned `/opt/agy-slack-bridge-chef` and run from there.
- Without a terminal nothing is installed. `--install-deps` installs without asking; `--no-deps` neither checks nor
  installs.
- `agy` is not installed. Install it the official way and log in as the user that runs the bridge.

## What is changed on the machine

Besides the install location (`<prefix>`) and the config directory, these places are changed. **They are not separate
per install**: a second install on the same machine (for trials, say) shares them.

**With root (`sudo`)** (only to install missing dependencies, and to prepare or perform tool installation)

| Place | | When |
|---|---|---|
| OS packages | `bubblewrap`, `git`, Python's `venv` etc.; Cinc Client (package `cinc`, `/opt/cinc`) | a dependency is missing, or the tool installer is prepared |
| `/opt/agy-slack-bridge-chef` | recipes, tool definitions and their version ("Recipes in the root-owned place" below) | same, and when a version with different contents is installed |
| `/usr/local/sbin/agy-tool-install` | the command that installs tools | `--enable-tool-install` |
| `/etc/sudoers.d/agy-slack-bridge` | allows that command only, without password, to the bridge's user | `--enable-tool-install` |
| `/opt/agy-tools`, OS packages | the installed tools | a tool is installed from `/agy-setup` |

### Recipes in the root-owned place

Recipes, tool definitions and the dedicated command live only in root-owned places (they are not copied into the
install location). **Every install on the machine shares them**: updating them from a trial install also changes the
tool list the production bridge uses.

- The installer reads and compares them, and updates with `sudo`, saying why, **only when something changed**.
- If you decline, without a terminal, or with `--no-setup`, the old ones stay and a warning shows the command that
  updates them. `--update-recipes` updates without asking.
- If the machine has a newer version, it is not replaced. `--replace-recipes` replaces it.
- The bridge ignores definition fields it does not know (so an older bridge can read newer definitions).

**agy's settings (`~/.gemini`, shared by every agy on the machine)**

| Place | How | When |
|---|---|---|
| `antigravity-cli/settings.json` | **only adds** to `deny` and `trustedWorkspaces`; existing entries are neither changed nor removed; never an `allow` | install, project setup |
| `config/hooks.json` | removes only the script-integrity hook earlier versions registered | install |
| `config/rules/` | links the shared rules; something else of the same name is left alone | install, setup |
| `config/projects/<ID>.json` | agy creates the file of a new project. An existing one is changed **only when that project is the one operated on** (adding and removing Google and other permissions) | setup |

Changing the Calendar/Mail write permission changes the permissions of every project using that profile through this
install (the confirmation lists them). An install with `--no-settings` leaves `~/.gemini` alone (project setup still
changes it).

## The order

**1. Create the Slack app → 2. Install → 3. Start → 4. Register and set up from Slack.** Setting up a project on the
machine (5) is only for registering credentials and the like, or for doing without Slack.

## 1. Create the Slack app

Following [slack-app.en.md](slack-app.en.md):

1. Create the app from the bundled manifest and note the App token (`xapp-…`) and the Bot token (`xoxb-…`).
2. Create a private channel with just you and the bot, to be the **management channel**, and `/invite` the bot there.

## 2. Install

Run this one line **as the user that runs the bridge**:

```sh
curl -fsSL https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh | sh
```

Options go after `sh -s --`:

```sh
curl -fsSL https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh | sh -s -- --with-gdrive --with-google-sa-mcp
```

To read it before running it:

```sh
curl -fsSLO https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh
less install.sh
sh install.sh --with-gdrive
```

- `install.sh` downloads the archive of its release, checks it against the SHA-256 written in `install.sh`, and runs
  the `tools/install.py` inside. Only published releases are fetched, never the `master` under development.
- Questions can be answered on the terminal even when piped.
- It puts the bridge, `tools/` (safety rules, setup script) and a venv in a **fixed install location**: the parts the
  permission model relies on must live where the agent cannot write (see
  [tools/README.en.md](../tools/README.en.md)).
- The installed version is in `<prefix>/release.json`.
- The config directory it uses is in `<prefix>/install.json`. The tools in the install directory (`setup_agy_project.py`,
  `check_channels.py`) and a reinstall without `--config-dir` use the recorded one (so that the tools of a trial install
  elsewhere do not touch the production config).

Options of `install.sh` only:

| Option | Meaning |
|---|---|
| `--release vX.Y.Z` | install that release |
| `--branch NAME` | install the current contents of a branch (for trials; no checksum) |
| `--archive FILE` | install an archive built locally (for trials; `python3 tools/build_release.py` makes it with its `install.sh`) |

Running `python3 tools/install.py` from a checkout does the same (for development). Options written below as
`install.py --…` can be passed to `install.sh` as they are.

| Option | Meaning |
|---|---|
| `--prefix DIR` | install location (default `~/.local/share/agy-slack-bridge`) |
| `--config-dir DIR` | config directory (default `~/.config/agy-slack-bridge`) |
| `--with-gdrive` | also install the Google client libraries for the Google Calendar/Mail CLIs (including `pypdf` for PDF attachments) |
| `--with-google-sa-mcp` | install the MCP server for Google Drive, Docs, Sheets and Slides (google-sa-mcp, a separate repository) into its own venv (default `~/.local/share/google-sa-mcp`). `--google-sa-mcp-src SRC` sets where to get it (a git URL or a local directory; default `git+https://github.com/so5/google-sa-mcp.git`). This install directory and google-sa-mcp's config directory (default `~/.config/google-sa-mcp`) become deny targets for the agent (the deny rules are added even without this option) |
| `--gitleaks-version X.Y.Z` | install this version of gitleaks, used by the secret check on commits (replaces `~/.local/bin/gitleaks`) |
| `--no-gitleaks` | neither check nor install gitleaks |
| `--install-deps` / `--no-deps` | install missing required dependencies without asking / neither check nor install |
| `--enable-tool-install` | allow installing tools from `/agy-setup` ("Installing tools" in [usage.en.md](usage.en.md); uses `sudo`) |
| `--update-recipes` / `--replace-recipes` | update the root-owned recipes without asking / replace them even if the machine has newer ones ("Recipes in the root-owned place" above) |
| `--no-setup` | ask nothing on the terminal (tool installer, recipe update, Slack tokens) and show no claim code |
| `--no-settings` | do not touch agy's `settings.json` / `hooks.json` / shared rules (`~/.gemini/config/rules/`) |
| `--config-only` | leave the code alone; only set up the config dir and agy's settings |
| `--no-venv`, `--no-config` | do not create the venv / the config dir |

What it does:

- Installs the code read-only (0444) and creates `<prefix>/.venv`.
- Creates sample `config.yaml` and `env` in the config dir (0700). **Existing files are never overwritten.**
- Links the shared rules (safety and tool usage) into `~/.gemini/config/rules/`. **Every agy on the machine reads them** ("Where the shared rules live" in [usage.en.md](usage.en.md)).
- Adds `deny` rules to agy's `~/.gemini/antigravity-cli/settings.json` (no read or write of the
  install dir and config dir for the agent). The script-integrity hook that earlier versions registered in
  `~/.gemini/config/hooks.json` is retired and removed (other hooks stay). It never writes an `allow`.
- Checks that `bwrap` can start (a warning if not; the bridge will not run agy that way).
- When gitleaks is missing, asks on a terminal, then downloads the pinned version into `~/.local/bin/gitleaks` (checksum verified; without a terminal it installs nothing and warns). An existing gitleaks is left alone whatever its version ("Secret check on commits" in [usage.en.md](usage.en.md)).
- Generates the systemd unit (`<prefix>/systemd/agy-slack-bridge.service`) with the absolute
  path of `agy` as `AGY_BIN` (a warning if it cannot find it).
- On a terminal, asks whether to prepare the tool installer (default No), and for whichever of the two Slack tokens is
  missing.
- Finally shows how to start the bridge, and the code for registering the owner and management channel from Slack
  (`/agy-setup claim <code>`, valid 60 minutes). Without a terminal no code is shown (make one with
  `setup_agy_project.py --claim-code`).

### Installing as root under `/opt` (strongest)

The agent runs as your OS user, so a user-owned install dir is protected only by the deny rules.
A root-owned one is protected more strongly.

```sh
curl -fsSLO https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh
sudo sh install.sh --prefix /opt/agy-slack-bridge --with-gdrive
python3 /opt/agy-slack-bridge/tools/install.py --prefix /opt/agy-slack-bridge --config-only
```

To prepare the tool installer too, as your normal user: `sh install.sh --prefix /opt/agy-slack-bridge --config-only --enable-tool-install`.

Run the second line as your normal user (so the config goes to your home, not root's).

## 3. Start

```sh
mkdir -p ~/.config/systemd/user
cp <prefix>/systemd/agy-slack-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-slack-bridge.service
loginctl enable-linger "$USER"   # to keep it running after logout / start at boot
```

To just try it in a terminal:

```sh
set -a; . ~/.config/agy-slack-bridge/env; set +a
AGY_BRIDGE_CONFIG=~/.config/agy-slack-bridge/config.yaml \
AGY_BRIDGE_STATE_DB=~/.config/agy-slack-bridge/state.sqlite3 \
  <prefix>/.venv/bin/python <prefix>/bridge.py
```

Under systemd:

- The `PATH` of `systemd --user` is minimal and does not include `~/.local/bin`. Pass `agy` as an
  absolute `AGY_BIN` (the generated unit does; for a hand-written unit put it in the env file). If
  `agy` is not runnable at startup the bridge exits with a clear message.
- Logs go to the journal, not a file: `journalctl --user -u agy-slack-bridge.service -f`
- If a credential command (`aws`, `op`, ...) lives outside `PATH`, write its absolute path or add
  `Environment=PATH=...` to the unit.

## 4. Register and set up from Slack

1. In the management channel, run the `/agy-setup claim <code>` shown at the end of the installation. Whoever runs it
   becomes the **owner** (the one person who may instruct the bridge), and that channel the management channel. If the
   code expired, make a new one with `<prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py --claim-code`.
2. Run `/agy-setup` there to get a project ready (a new one, or mapping an agy project you already have; both can
   create the channel. "Setting up from Slack" in [usage.en.md](usage.en.md)).

## 5. Setting up a project on the machine (credentials, or without Slack)

**Normally this is done from Slack, as in 4 above.** Registering credentials and Google keys / tokens, or doing without
Slack, is done on a terminal as follows.

```sh
<prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py [<path-to-project>]
```

Interactive; a human runs it from a terminal (the agent must not run it).

A project-list menu opens: choose the project to set up, or create a new one. Choosing "Set up everything" in the
project menu asks the following in order (the settings installing needs are `t` in the list menu). With `--all` it runs everything
in order without showing the menu.

1. Picks the target (choose from the projects agy already knows, or enter a new directory path).
   A directory that is not a git repository gets `git init` (git is mandatory), and the files setup created (`.agents/`, `.gitignore`) are committed there. An existing repository is never committed to without asking: if files are uncommitted it asks whether to commit them (default Yes; only those files are committed; on No it prints the command to run later). `scratch/` and `inbox/` (where Slack attachments are saved) are added to `.gitignore`, which is created if there is none (left alone if already mentioned).
2. Registers it with agy (`agy --new-project`, one model call) if needed.
3. Sets up the shared rules and trustedWorkspaces. The shared rules are placed in `~/.gemini/config/rules/` if missing, and links an earlier setup put in the project's `.agents/rules/` (agy does not read them) are removed. It also adds deny rules against writing the project's `.agents/mcp_config.json` and `.agents/hooks.json` (MCP server and hook configuration), even when the files do not exist yet: if the agent could write them, a command would start in the next session without approval. Existing projects pick this up when setup is run again.
   It also places the git hooks of the secret check on commits (not in a project that has other hooks or `core.hooksPath`; it warns instead).
4. Maps a Slack channel (only the channel ID is required; you are asked whether to continue with the optional items: display name, icon, model, ...).
5. Asks for the settings installing needs (Slack tokens, owner, projects directory; with `--all`).
6. (Optional) For Google Drive, Docs, Sheets and Slides (google-sa-mcp): creates the profile (the service-account key) and registers the MCP
   server in the project with its permissions. Moving from the former Drive CLI (`gdrive_cli.py`, removed) is also done here. Asked after the required setup is done.
   If this project has a channel in config.yaml, its `sandbox` (`ro` / `rw`) also gets the places the MCP needs (the install directory, the config directory, `~/.aws` for a profile whose key is fetched with `aws`, and write access to `actions.log`); nothing already there is added again. With no channel, what to add is printed.

It is idempotent: the current values are the defaults (Enter keeps, `-` clears), so changing or
repairing a setup is the same command. Details in [tools/README.en.md](../tools/README.en.md).

## 6. Check that it works

1. In a channel the bot was invited to, **mention** it: `@agy hello`. A new top-level message
   needs the mention.
2. A reply in a thread means success. Follow-up replies inside that thread need no mention.
3. When agy asks for permission with buttons, answer as described under "Tool permissions" in [usage.en.md](usage.en.md).
   Expect many of them at first.

## 7. Day-to-day

- Changes to `config.yaml` apply without a restart. Restart after changing `env` or `setup_command`:
  `systemctl --user restart agy-slack-bridge.service`
- Adding a project: `/agy-setup` in the management channel (or run `setup_agy_project.py` again).
- Permission buttons work in Slack. To change models or permanent grants, edit `config.yaml` and the project's permission file ([usage.en.md](usage.en.md)).

## 8. Upgrade

```sh
curl -fsSL https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh | sh -s -- --no-setup [same options as when installing]      # root install: see above
systemctl --user restart agy-slack-bridge.service
```

Only the code is replaced; your config (`config.yaml`, `env`, state DB) is untouched. For a version whose recipes or
tool definitions changed, a warning shows the command that updates them (without `--no-setup` it asks right away).

**When to upgrade, and what can happen**

- Upgrade (restart) while no conversation is running. A run in progress is cut off by the restart, and Slack shows
  buttons to settle it.
- In some versions the form of what the state DB remembers as "allowed for this conversation" (conversation-level
  permissions) changes. A permission that no longer applies after the update means **the same operation is simply asked
  for again** (permissions never become wider). No action is needed; if it bothers you, upgrade once the conversations
  are over.
- The app keeps no code to read data written by older versions. Follow the steps of the latest version when updating
  across versions.

### Rename to google-sa-mcp (from this version)

The Google MCP server is now named **`google-sa-mcp`** (it was `google-mcp`, and `google` in the config file). agy renames a
server called `google` that is passed over ACP to `google_<digits>`, so permanent allows `mcp(google/...)` never matched.
Renamed: the command, the package, the install location (`~/.local/share/google-sa-mcp`), the config directory
(`~/.config/google-sa-mcp`), the environment variables (`GOOGLE_SA_MCP_HOME`, `GOOGLE_SA_MCP_CONFIG_DIR`), the `install.py`
options (`--with-google-sa-mcp`, `--google-sa-mcp-src`), and the server name and allows in the config file
(`mcp(google-sa-mcp/...)`).

To update (the app keeps no code that reads the old names):

1. Move the config directory: `mv ~/.config/google-mcp ~/.config/google-sa-mcp` (it holds the profiles and keys). If you set
   `GOOGLE_MCP_CONFIG_DIR`, rename the variable to `GOOGLE_SA_MCP_CONFIG_DIR`.
2. Run `install.py` with `--with-google-sa-mcp` (it installs to the new place; delete the old `~/.local/share/google-mcp` after
   checking).
3. Run the setup of each project again. The server name in `.agents/mcp_config.json` and the permanent allows get the new
   names. Remove the old `google` server and the `mcp(google/...)` allows by hand. Two allows are written, `mcp(google-sa-mcp/...)` and `mcp(google-sa-mcp-acp/...)` (the second is the one used through the bridge).

Until this is done, the Google MCP is unavailable or asks every time. The profile directory (`google/` under the config
directory) does not change.

### Updating from an earlier version (before M3.5)

From a version that called agy with `-p` (including the earlier published `master`):

1. **Slack app:** apply the new `slack-app-manifest.yaml` under **App Manifest** and reinstall (adds `channels:read`,
   `groups:read`, `commands`, `groups:write` and `/agy-setup`; the old slash commands, shortcut and Home tab go away).
   If the Bot token changed, update `env`.
2. **`config.yaml`:** add `owner: U…` (your user ID) at the top level, and `allowed_bots` for channels with other bots.
   Map channels using `project: default-cli-project` to another project.
3. Run the line of "2. Install" with the same options as before (missing `bubblewrap` and the like are installed after
   asking).
4. **Run each project's setup again** (`setup_agy_project.py`: new deny rules, the commit check, removal of retired
   hooks and of rule links agy never read).
5. Before restarting, check: `<prefix>/.venv/bin/python <prefix>/tools/check_channels.py` (posts nothing) and
   `<prefix>/.venv/bin/python <prefix>/tools/check_rules.py --ask-agy`.
6. Restart, and run `/agy-setup` in the private channel that is to be the management channel.

**What changes (read before updating)**

- Only the owner is obeyed, and only in **private channels** with nobody but the owner, the app and `allowed_bots`.
  Public channels and channels with other people no longer work.
- agy always runs inside the sandbox (`bwrap`). A project's `scripts/`, `aws-lambda/`, `.venv/` etc. are read-only, and
  most of the home is invisible; add credentials and the like with the channel's `sandbox`.
- Slash commands such as `/agy-permissions`, permanent grants from Slack, script review and the like are gone
  (leftover settings are ignored).
- The shared rules apply to every agy on the machine.

To go back, install the earlier version again and restart. Carrying on conversations of threads started with an earlier
version has not been checked.

From an intermediate M3.5 version (owner already set), do steps 1, 3, 4 and 6.

## 9. Uninstall

1. `systemctl --user disable --now agy-slack-bridge.service` and delete the unit file.
2. Delete the install dir (`<prefix>`).
3. Delete the config dir (it holds the tokens and the state DB; keep it if you want them). If `install.py` installed
   dependencies, also remove `/opt/agy-slack-bridge-chef` and Cinc Client (package `cinc`) if you do not need them. If you
   prepared the tool installer, delete `/etc/sudoers.d/agy-slack-bridge` and `/usr/local/sbin/agy-tool-install` too
   (installed tools are in `/opt/agy-tools` and the system packages).
4. Remove what the bridge added to agy's settings: the install-dir / config-dir `deny` entries and
   each project's `trustedWorkspaces` in `settings.json`.
5. The `agent-safety-rules.md` and `tool-usage-rules.md` links in `~/.gemini/config/rules/` (and, in projects not set up again since, links of the same names in `.agents/rules/`), and any bridge-created grants in each project's `permissionGrants`.

## Troubleshooting

| Symptom | What to check |
|---|---|
| The bot does not answer (`not reacting to` in the log) | Is it the owner? Is the channel private, with nobody but the owner, the app and `allowed_bots`? The scopes `channels:read` / `groups:read` (check with `tools/check_channels.py`) |
| The bot does not answer | Is the bot invited to the channel? Did the new message **mention** it? Is the channel ID in `channels` of `config.yaml`? Is the service running (`systemctl --user status …`)? Errors in the journal. The tokens in `env`, and the app's event subscriptions / Socket Mode |
| Exits right after start (`agy not found`) | Set `AGY_BIN` to the absolute path of `agy`. Under systemd's minimal `PATH` a bare `agy` is not found |
| `agy invocation failed` in Slack | Look at the journal. When `agy` exits non-zero, the tail of its stdout is logged. Is `agy` logged in (`agy -p hi` as the bridge user)? |
| `RESOURCE_EXHAUSTED` | Model quota used up. Change `model` in `config.yaml` to another family and restart |
| Permission buttons appear | Normal. Answer with the buttons; add what is needed permanently to the project's permission file |
| "隔離(bwrap)を用意できないため agy を実行しません" (cannot set up the sandbox) | Read the reason shown: is `bwrap` there, do the paths in `sandbox` exist, is there a `~/.gemini/antigravity-cli/settings.json` (`install.py` creates it)? |
| The thread says "MCP may not start" (「MCP を起動できないかもしれません」) | The MCP's executable, its config, or the credentials its key command needs (such as `~/.aws`) are not visible from the channel's `sandbox`. Set up Google Drive etc. again with `/agy-setup` in the admin channel and they are added; by hand, add them to `sandbox.ro` (`actions.log` to `rw`) |
| agy fails with "Read-only file system" | It wrote to a read-only place of the sandbox ("Isolation (bwrap) and permission_mode" in [usage.en.md](usage.en.md)) |
| A commit is stopped with "検査ができません" (cannot check) | gitleaks is missing. Run `install.py --gitleaks-version X.Y.Z`, or put it at `~/.local/bin/gitleaks` by hand ("Secret check on commits" in [usage.en.md](usage.en.md)) |
| A config change has no effect | Look for `config.yaml was changed but cannot be used` in the journal. `env` and `setup_command` need a restart |
| `/agy-setup` does nothing | Does the manifest have the command and the `commands` / `groups:write` scopes, and was the app reinstalled? Is the name the same as `setup_command`? Are you the owner? The journal |
| The safety rules do not seem to apply | Run `<prefix>/tools/check_rules.py` (`--ask-agy` also checks that agy reads them). If they are not placed, run `install.py`. A rule file needs frontmatter (`trigger: always_on`); without it it is silently ignored |
| The Google MCP tools (`drive_*` etc.) are unavailable | Was google-sa-mcp installed with `install.py --with-google-sa-mcp`? Does the project's `.agents/mcp_config.json` have `google-sa-mcp` (item 7 of `setup_agy_project.py`)? Write tools need approval every time; for problems with the MCP settings, see the reply ("MCP の設定の一部を使えません") and the journal |
| `setup_agy_project.py` says it is not installed | Run `tools/install.py` first |
| `setup_agy_project.py` says it is interactive | Run it from a terminal (TTY) |
