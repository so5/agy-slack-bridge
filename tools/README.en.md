# tools/ — Tools You Install and Use

Safety rules shared by agy projects run through the Slack bridge,
plus the scripts that set them up for a project. **Do not use them directly from this
repository's checkout; install them to a fixed location with `install.py` and use them from
there** (reasons below).

| File | Contents |
|---|---|
| `install.py` | Installs the bridge itself, `tools/`, and a venv into the install location. Also creates a template for the config directory |
| `setup_agy_project.py` | Configures an agy project (interactive, idempotent). Run it from the install location. It does the questions and menus (and takes the secrets) |
| `setup_core.py` | The setup operations themselves. They neither ask for text nor print, so something other than a terminal (setup from Slack) can call them |
| `report.py` | Where the setup operations' result lines go (printed, or collected by the caller) |
| `agy_settings.py` | Reads and writes agy's machine-wide `settings.json` (deny / trustedWorkspaces only). Shared by install and setup |
| `bridge_config.py` | Component that rewrites `config.yaml` / `env` while preserving comments |
| `setup_slack.py` | `/agy-setup` in the management channel (dialogs and actions; used by `bridge.py`). `claim.py` makes the first-registration code |
| `safe_files.py` | Reads and writes in directories the agent can write, without following symlinks |
| `tool_catalog.py` | Reads the definitions of the tools the agent may be given (from the root-owned place) |
| `chef/` | What goes to the root-owned places: recipes, tool definitions (`tool_catalog.json`), the dedicated command (`agy_tool_install.py`). Not copied into the install location |
| `install.sh.in` / `build_release.py` / `version.py` | Build the release's `install.sh` and archive (shared by the GitHub workflow `.github/workflows/release.yml` and local trials), and version numbers. The version line is in `VERSION` at the top |
| `manifest.py` | Prints the Slack app manifest with chosen names and command |
| `deps.py` | Checks and installs the required OS dependencies (used by `install.py`). Version and checksums in `cinc_release.json`. Also compares and updates the root-owned place |
| `check_rules.py` | Checks that the shared rules are placed, and that agy reads them (`--ask-agy`) |
| `agent-safety-rules.md` | Behavioral rules for agents ("get permission before ...": looking into the bridge internals, working around a denial, etc.) |
| `agy_acp.py` | Client of `agy acp` (Agent Client Protocol), and the conversion of permission requests, MCP settings and model IDs (used by `bridge.py`) |
| `access.py` | Decides who the bridge reacts to (only the owner, only private channels where the owner is alone) |
| `run_log.py` | How the record of a run's operations is shown, and the fixed instructions given to agy after an interruption (used by `bridge.py`) |
| `check_channels.py` | Shows whether the configured channels qualify (posts nothing) |
| `sandbox.py` | Builds the bubblewrap command agy runs in (used by `bridge.py`). See "Isolation (bwrap) and permission_mode" in docs/usage.en.md |
| `commit_check.py` | Secret check on commits: installs gitleaks (`install.py`) and places the git hooks in `git-hooks/` (`setup_agy_project.py`). Version and checksums are in `gitleaks_release.json`. See "Secret check on commits" in docs/usage.en.md |
| `google_sa_mcp_setup.py` | Helpers that register google-sa-mcp (a separate repository's MCP server for Drive, Docs, Sheets and Slides) in a project (used by `setup_agy_project.py`) |
| `cred_run.py` | A prefix that runs a command with a credential profile's environment variables (`<config dir>/credentials/NAME.json`) and masks their values as `***` in its output. `cred_profiles.py` is the shared part. See README 3-5 and "Credentials" in docs/permissions.en.md |

## Why install

If the components that support the permission model (policy and the bridge itself) are in a
place the agent can write to (inside the project, or in a git checkout), the agent can modify
them. So the following approach is used.

- `install.py` makes the install location (default `~/.local/share/agy-slack-bridge`) and the
  config directory (default `~/.config/agy-slack-bridge`) targets of agy's
  `permissions.deny` (read and write).
- Policy (calendar/mail policy etc.) lives in profiles in the config directory.

The agent runs as the same OS user. agy run through the bridge is inside bwrap, where the
install location is read-only and the config directory is invisible; the `deny` rules are added
on top (they are all that applies to agy used interactively). For the strongest setup, install
as root, e.g. with `--prefix /opt/agy-slack-bridge`.

## Releases

When `master` is updated (documentation-only changes excepted), the GitHub workflow runs the tests and publishes the
release `v<VERSION>.<run number>` (archive and `install.sh`). On `feature/` branches it only builds (nothing is
published). To try locally, build with `python3 tools/build_release.py --out <dir>` and install with the command shown.
A locally built version (`<VERSION>.0.dev<commit count>`) counts as older than any release.

## Usage

```sh
# 1. Install (from the checkout, as a normal user)
python3 tools/install.py [--prefix DIR] [--config-dir DIR] [--with-gdrive] [--with-google-sa-mcp]

#    To install under /opt as root
sudo python3 tools/install.py --prefix /opt/agy-slack-bridge [--with-gdrive]
python3 /opt/agy-slack-bridge/tools/install.py --prefix /opt/agy-slack-bridge --config-only
#    (--config-only does not touch the code; as a normal user it configures only the config directory and settings.json)

# 2. Project setup (run by a human from a terminal; uses the copy in the install location)
<prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py [<project path>] \
    [--prefix <install location>] [--bridge-config-dir <config directory>]
```

On a terminal, `install.py` asks for the missing settings installing needs (Slack tokens, owner, projects directory), and
at the end, `install.py` asks whether to run `setup_agy_project.py` next (Y runs it
immediately; N prints the command to run later). `--no-setup` skips the prompt.
Re-running `install.py` replaces the code (an upgrade). Files you placed in the install
location yourself are deleted. Existing files in the config directory are not overwritten.
Installed files are 0444 (this prevents accidents; it is not a defense). The checkout itself
cannot be used as `--prefix`.

`setup_agy_project.py` is an interactive menu. First it shows the project list (plus new project, Slack tokens and quit);
choosing a project shows that project's menu (set up everything, rules, Slack channel, Google, state).
With `--all` it runs everything in order without the menu. Path prompts complete with Tab. "Set up everything" is safe to run any number of times, and current
values appear as defaults, so changing or repairing settings uses the same command (Enter:
keep as is, `-`: clear the value). It performs the following in order.

0. Choosing the target: if the path is omitted, either pick a number from the list of
   projects already registered with agy, or enter the path of a new directory (an existing
   project uses its directory. A project without a directory only gets the channel mapping
   and the channel mapping).
1. Prepare the directory (create it if missing). Git management is required, so run `git init`
   if it is not a git repository.
2. Register with agy (run `agy --new-project -p hi` in that directory. The project name
   becomes the directory name. This calls the model once).
3. Add the target to `trustedWorkspaces` in `~/.gemini/antigravity-cli/settings.json`, and add
   write `deny` rules for `.agents/mcp_config.json` and `.agents/hooks.json` (rules in
   `.agents/rules/` and `AGENTS.md` remain editable). `allow` is not written here.
   (The machine-wide `deny` that protects the install location and config directory is added by
   `install.py`.) Remove the per-project script-integrity hook an earlier setup put in
   `.agents/hooks.json`.
4. Link the shared rules into `~/.gemini/config/rules/` if missing, and remove the links an earlier
   setup put in the project's `.agents/rules/` (agy does not read a link that leaves the project).
   `AGENTS.md` is not touched. Remove the links directly under `.agents/` and the `AGENTS.md`
   include lines created by earlier setups. Append `scratch/` to `.gitignore` (only if nothing about
   scratch is written there).
5. Slack channel mapping (`channels` in `config.yaml`; only the channel ID is required, then it asks whether to set the optional items): display name, icon,
   model (chosen from the `agy models` list, fetched in the background at start and cached in `<config dir>/models-cache.json`, 1 hour), effort. Optional items can be skipped. Only the relevant entry is rewritten; other comments and items are preserved
   (the original file is kept as `config.yaml.bak`).
6. The Slack tokens in `env`, if not yet set.
7. (Optional, after the required setup) Ask whether to use Google Drive, Docs, Sheets and Slides (the MCP server google-sa-mcp; installed with `install.py --with-google-sa-mcp`; only for "set up everything"); if so, use the profile name derived from the agy project ID (never colliding; if other projects have profiles, choose between a new profile and sharing that project's service account) and create the profile (`<google-sa-mcp config directory>/profiles/NAME.json`) from a service-account JSON key (imported into `keys/NAME.sa.json`, 0600) or from a command that prints the key.
   - Register the MCP server `google-sa-mcp` (`google-sa-mcp --profile NAME --workspace <project>`; agy does not start MCP servers in the project directory, so `--workspace` carries the absolute path) in the project's `.agents/mcp_config.json` (other servers are kept). The agent cannot write this file (per-project deny).
   - Add the read tools (`drive_list` `drive_search` `drive_meta` `drive_read` `drive_download` `drive_export_pdf` `drive_comments_list` `docs_read` `sheets_info` `sheets_read` `slides_read`) only to that project's own `permissionGrants.allow` as `mcp(google-sa-mcp/tool)`. Write tools are not added; they require approval every time.
   - The range of access is only what is shared with the service account (Viewer, Commenter, Editor). The bridge has no narrowing setting.
   - Write the agent-facing skill `.agents/skills/google-drive/SKILL.md` (write tools one at a time, waiting for approval; no new files in My Drive; ...). If a file the script did not create already exists, you are asked whether to replace it (default N). It also creates a short always-on rule `.agents/rules/skills-first.md` (run fixed commands one at a time, unchained; read the skill before such an operation), rebuilt from the skills this script created and removed when none are left.
   - If the project still has the former Drive CLI (`gdrive_cli.py`, removed) allow entries, skill or rule (those this script created), delete them and carry the service-account key of the old profile (`<config directory>/gdrive/NAME.json`) over (OAuth cannot be carried over; allowed folders and enabled commands are not carried over).
   - The profile is written with 0600 and its directory with 0700.
   - Choosing item 7 for an already configured project opens an update menu: refresh registration, allow entries and skill / re-enter the credentials / switch to another profile (back to a dedicated one, or share another project's) / remove this project's Google settings. A profile that no project uses after removing or switching can be deleted after confirmation (default: keep).

After changing settings, a bridge restart may be needed.

### Machine-specific files (optional)

If the following files exist in `<config directory>/shared/`, they are **copied** into the
project's `.agents/rules/` (not linked: the config directory is denied to the agent's `read_file`, and `deny` beats `allow` with no way to exempt a sub-path, so the agent itself could not read a link target there. After editing the original, re-run to update; if the copy differs, you are asked whether to overwrite it). They are specific to each machine and operator, so they are not
included in this repository.

- `local-tools.md` — a list of the tools available on this machine

Rule files in `.agents/rules/` need frontmatter at the top (`---` / `trigger: always_on` /
`---`). Without it, the file is silently ignored with no error (confirmed on a real agy).
`setup_agy_project.py` warns if it is missing.
Rules in `.agents/rules/` (both regular files and symbolic links) and the per-file
`write_file` deny have been confirmed to work on a real agy. Deletion or moving via the shell
(`rm` / `mv`, etc.) is outside the scope of deny; it is guarded by the normal approval flow
and by safety rule 6.

## About the scope of permissions

The bridge itself does not create any permission that applies across all projects (see
`docs/permissions.en.md`). This script follows the same policy: what it writes to
`settings.json` is only `deny` and `trustedWorkspaces` (specified by absolute path, and safe
to share regardless of project). `allow` is written only to the target project's own
`permissionGrants`.

MCP permissions have the form `mcp(google-sa-mcp/tool)` and are granted per tool (only read tools are permanently allowed; write tools require approval every time). Through the bridge (ACP), agy renames a server whose name equals the key in the config file, so the bridge passes the name with `-acp` added. Both `mcp(google-sa-mcp/tool)` (agy used directly) and `mcp(google-sa-mcp-acp/tool)` (through the bridge) are written as allows. The `-acp` is hidden in what people see. The profile (`--profile`) is fixed in the project's `.agents/mcp_config.json` registration, which the agent cannot rewrite (per-project deny), so it cannot choose another project's service account. google-sa-mcp's install directory and config directory (keys, profiles) are machine-wide denies written by `install.py`. The range of access is only what is shared with the service account.

### Google Calendar and Mail

`tools/google_calendar.py` (`list` `search` `create` `update` `delete`) and `tools/google_mail.py` (`search` `read` `attachment` `draft-reply` `draft-new`; no send or delete). They need `--with-gdrive` at install time (the Google packages, and `pypdf` for PDF attachments). Each account is a profile `<config dir>/google/NAME.json` (format: [google-profile.en.md](google-profile.en.md)) holding the token and policy, chosen with `--profile NAME`. Item `10` of `setup_agy_project.py` creates the profile, the permissions, the skills (`.agents/skills/google-calendar`, `google-mail`) and the pointer rule (`.agents/rules/skills-first.md`). What is allowed, and the limits: "Google Calendar and Mail" in [docs/permissions.en.md](../docs/permissions.en.md).

### Prerequisites for using google-sa-mcp

- Install with `--with-google-sa-mcp` to put google-sa-mcp into its own venv (default `~/.local/share/google-sa-mcp`; `--google-sa-mcp-src` also accepts a local directory).
- A command that retrieves credentials (`aws`, `op`, etc.), if used, must be runnable by the user running the bridge.
- Share the target folders and files with the service account's email address (Viewer, Commenter or Editor).
- There are no tools for deleting or changing sharing settings. Files cannot be created or copied in My Drive (only inside shared drives).

## When adding shared files

Everything placed in `tools/` is synced wholesale by `install.py`. To add a rule every project's agy should read,
add it to `SHARED_RULES` in `agy_settings.py` (it needs frontmatter and a password line at the end for the check).
Anything put in a project's `.agents/rules/` is copied, not linked: agy does not read, as a rule, a link that points
outside the project.
