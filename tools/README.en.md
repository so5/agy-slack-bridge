# tools/ — Tools You Install and Use

Safety rules and hooks shared by agy projects run through the Slack bridge,
plus the scripts that set them up for a project. **Do not use them directly from this
repository's checkout; install them to a fixed location with `install.py` and use them from
there** (reasons below).

| File | Contents |
|---|---|
| `install.py` | Installs the bridge itself, `tools/`, and a venv into the install location. Also creates a template for the config directory |
| `setup_agy_project.py` | Configures an agy project (interactive, idempotent). Run it from the install location |
| `agy_settings.py` | Reads and writes agy's machine-wide `settings.json` (deny / trustedWorkspaces only). Shared by install and setup |
| `bridge_config.py` | Component that rewrites `config.yaml` / `env` while preserving comments |
| `agent-safety-rules.md` | Behavioral rules for agents (do not inspect the bridge internals, do not work around a denial, etc.) |
| `hooks.json`, `hooks/script_integrity.py` | PreToolUse hook for `run_command`. Checks that a permanently allowed script has not been quietly modified after approval |
| `google_mcp_setup.py` | Helpers that register google-mcp (a separate repository's MCP server for Drive, Docs, Sheets and Slides) in a project (used by `setup_agy_project.py`) |
| `cred_run.py` | A prefix that runs a command with a credential profile's environment variables (`<config dir>/credentials/NAME.json`) and masks their values as `***` in its output. `cred_profiles.py` is the shared part. See README 3-5 and "Credentials" in docs/permissions.en.md |

## Why install

If the components that support the permission model (hooks, policy, and the
bridge itself) are in a place the agent can write to (inside the project, or in a git
checkout), the agent can modify them. So the following approach is used.

- `install.py` makes the install location (default `~/.local/share/agy-slack-bridge`) and the
  config directory (default `~/.config/agy-slack-bridge`) targets of agy's
  `permissions.deny` (read and write).
- The hook is not copied into the project; the ones in the install location are
  used directly by absolute path. Since there is no script inside the project, no per-project
  seal is needed.
- Policy (allowed folders, upload restrictions, etc.) lives in profiles in the config directory.
- The seals for permanent permissions (written by the bridge) and the hook's execution history
  are also kept not inside the project but in `integrity/<project key>/` in the config
  directory.

The agent runs as the same OS user, so a user-owned install location is protected only by
deny rules. It is confirmed on a real agy that `accept-edits` does not deny writes outside the
workspace by default, so this `deny` is effectively the only barrier. For the strongest
setup, install as root, e.g. with `--prefix /opt/agy-slack-bridge`.

## Usage

```sh
# 1. Install (from the checkout, as a normal user)
python3 tools/install.py [--prefix DIR] [--config-dir DIR] [--with-gdrive] [--with-google-mcp]

#    To install under /opt as root
sudo python3 tools/install.py --prefix /opt/agy-slack-bridge [--with-gdrive]
python3 /opt/agy-slack-bridge/tools/install.py --prefix /opt/agy-slack-bridge --config-only
#    (--config-only does not touch the code; as a normal user it configures only the config directory and settings.json)

# 2. Project setup (run by a human from a terminal; uses the copy in the install location)
<prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py [<project path>] \
    [--prefix <install location>] [--bridge-config-dir <config directory>]
```

At the end, `install.py` asks whether to run `setup_agy_project.py` next (Y runs it
immediately; N prints the command to run later). `--no-setup` skips the prompt.
Re-running `install.py` replaces the code (an upgrade). Files you placed in the install
location yourself are deleted. Existing files in the config directory are not overwritten.
Installed files are 0444 (this prevents accidents; it is not a defense). The checkout itself
cannot be used as `--prefix`.

`setup_agy_project.py` is an interactive menu. First it shows the project list (plus new project, Slack tokens and quit);
choosing a project shows that project's menu (set up everything, rules and hook, Slack channel, Google, state).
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
   a write `deny` for the safety rules link (`.agents/rules/agent-safety-rules.md`) (other
   rules in `.agents/rules/` and `AGENTS.md` remain editable). `allow` is not written here.
   (The machine-wide `deny` that protects the install location and config directory, and the
   hook registration in the global `hooks.json`, are done by `install.py`.)
   Also create the hook's state directory (`<config directory>/integrity/…`).
   Remove the per-project `.agents/hooks.json` hook placed by an earlier setup (it would run
   twice alongside the global hook).
4. Place a symbolic link to the safety rules in the target's `.agents/rules/` (`AGENTS.md` is
   not touched; the agent may edit it freely). Remove the links directly under `.agents/` and
   the `AGENTS.md` include lines created by earlier setups. Append `scratch/` to `.gitignore`
   (only if nothing about scratch is written there).
5. Slack channel mapping (`channels` in `config.yaml`; only the channel ID is required, then it asks whether to set the optional items): display name, icon,
   model (chosen from the `agy models` list, fetched in the background at start and shared with the bridge's `/agy-model` via `<config dir>/models-cache.json`, 1 hour), effort, config files to watch, permission button statistics. Optional items can be skipped. Only the relevant entry is rewritten; other comments and items are preserved
   (the original file is kept as `config.yaml.bak`).
6. The Slack tokens in `env`, if not yet set.
7. (Optional, after the required setup) Ask whether to use Google Drive, Docs, Sheets and Slides (the MCP server google-mcp; installed with `install.py --with-google-mcp`; only for "set up everything"); if so, use the profile name derived from the agy project ID (never colliding; if other projects have profiles, choose between a new profile and sharing that project's service account) and create the profile (`<google-mcp config directory>/profiles/NAME.json`) from a service-account JSON key (imported into `keys/NAME.sa.json`, 0600) or from a command that prints the key.
   - Register the MCP server `google` (`google-mcp --profile NAME --workspace <project>`; agy does not start MCP servers in the project directory, so `--workspace` carries the absolute path) in the project's `.agents/mcp_config.json` (other servers are kept). The agent cannot write this file (per-project deny).
   - Add the read tools (`drive_list` `drive_search` `drive_meta` `drive_read` `drive_download` `drive_export_pdf` `drive_comments_list` `docs_read` `sheets_info` `sheets_read` `slides_read`) only to that project's own `permissionGrants.allow` as `mcp(google/tool)`. Write tools are not added; they require approval every time.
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
and by safety rule 9.

## About the scope of permissions

The bridge itself does not create any permission that applies across all projects (see
`docs/permissions.en.md`). This script follows the same policy: what it writes to
`settings.json` is only `deny` and `trustedWorkspaces` (specified by absolute path, and safe
to share regardless of project). `allow` is written only to the target project's own
`permissionGrants`.

MCP permissions have the form `mcp(google/tool)` and are granted per tool (only read tools are permanently allowed; write tools require approval every time). The profile (`--profile`) is fixed in the project's `.agents/mcp_config.json` registration, which the agent cannot rewrite (per-project deny), so it cannot choose another project's service account. google-mcp's install directory and config directory (keys, profiles) are machine-wide denies written by `install.py`. The range of access is only what is shared with the service account.

### Google Calendar and Mail

`tools/google_calendar.py` (`list` `search` `create` `update` `delete`) and `tools/google_mail.py` (`search` `read` `attachment` `draft-reply` `draft-new`; no send or delete). They need `--with-gdrive` at install time (the Google packages, and `pypdf` for PDF attachments). Each account is a profile `<config dir>/google/NAME.json` (format: [google-profile.en.md](google-profile.en.md)) holding the token and policy, chosen with `--profile NAME`. Item `10` of `setup_agy_project.py` creates the profile, the permissions, the skills (`.agents/skills/google-calendar`, `google-mail`) and the pointer rule (`.agents/rules/skills-first.md`). What is allowed, and the limits: "Google Calendar and Mail" in [docs/permissions.en.md](../docs/permissions.en.md).

### Prerequisites for using google-mcp

- Install with `--with-google-mcp` to put google-mcp into its own venv (default `~/.local/share/google-mcp`; the repository is private, so git authentication is needed; `--google-mcp-src` also accepts a local directory).
- A command that retrieves credentials (`aws`, `op`, etc.), if used, must be runnable by the user running the bridge.
- Share the target folders and files with the service account's email address (Viewer, Commenter or Editor).
- There are no tools for deleting or changing sharing settings. Files cannot be created or copied in My Drive (only inside shared drives).

## About the hook

`install.py` registers a single hook in agy's **global `~/.gemini/config/hooks.json`** (its
`command` is the absolute path of the hook in the install location with `--config-dir`
appended; other hooks in the same file are preserved). The per-project `.agents/hooks.json`
is not used. `~/.gemini/config/` is a deny target, so the agent cannot modify it.

The hook protects scripts **inside the project** that were permanently allowed with
`/agy-permissions add` (it denies them if they differ from the sealed hash, and requires a git
commit). Both the seal (`permanent.json`) and the execution history of other scripts
(`hashes.json`) are kept in `integrity/<project key>/` in the config directory. The key is a
hash of the project root's real path, and `setup_agy_project.py` makes only the projects for
which it created this directory targets of the hook (in projects where it has not been
created, the hook does nothing. Because it is global, it also fires for the user's own
interactive agy use, but it just passes through without doing anything). Tools in the install
location are outside the project, so they are not subject to sealing.

If `script-integrity` is left in a per-project `.agents/hooks.json`, the hook runs twice, the
execution history is updated first, and detection stops working. `setup_agy_project.py`
removes it if it finds one placed by an earlier setup.

## When adding shared files

Everything placed in `tools/` is synced wholesale by `install.py`. For anything you want to
link into a project's `.agents/` and have `AGENTS.md` load, add it to `AGENTS_MD_INCLUDES` in
`setup_agy_project.py` and to the linking logic.
