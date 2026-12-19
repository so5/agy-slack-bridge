# How execution permission works

Two things decide what agy can do. **The boundary is the OS sandbox (bwrap; "Isolation" in [usage.en.md](usage.en.md))**;
inside it, **agy's permissions (this page)** decide which operations may run.

## 1. Permission layers

| Layer | Location | Contents | Scope |
|---|---|---|---|
| Project grants | `permissionGrants.permissionGrants.allow` in `~/.gemini/config/projects/<id>.json` | entries such as `command(...)`, `read_url(...)` | that project (= Slack channel) only |
| Conversation grants | the bridge's state DB (`conversation_grants`) | the same kind of entries | that conversation only; agy is answered "once" each time |
| agy's own allow/deny lists | `permissions.allow` / `deny` and `trustedWorkspaces` in `~/.gemini/antigravity-cli/settings.json` | entries or absolute paths | all of agy (the bridge **does not write** here) |

**The bridge adds grants neither to `settings.json` nor to the project's permission file.** Inside the sandbox agy can rewrite neither (read-only).

### Why permissions are per project

A grant in `settings.json`'s `permissions.allow` applies to every agy project (= every Slack channel): allowing `aws logs filter-log-events` in channel A would let channel B run it too. So all grants go into the project's `permissionGrants`. A new project inherits nothing from the others.

## 2. How matching works

- `command(git diff)` matches if the leading tokens match. `git diff --stat` and `git diff HEAD~1` both pass. `git diffX` and `git status` do not.
- Appending `*` at the end does not reliably work. Do not write it.
- For compound commands (`&&`, `;`), each subcommand is matched individually. `echo hi && touch x` is rejected as a whole unless `touch` is allowed.
- deny takes precedence over allow.
- If a single line mixes allowed and denied parts, the whole line is rejected.

## 3. Permission granularity (guidelines)

- Subcommand level is the basic unit. A broad entry such as `command(aws logs)` would also let deletion-type commands through. Write only the read operations individually, as in `command(aws logs get-log-events)`.
- Do not allow the following.
  - Interpreters themselves (`python3`, `node`, `bash`, etc.).
  - Execution of arbitrary packages via package runners (`npx`, `uvx`, etc.).
  - Task-runner wildcards (`npm run *`, `make *`, etc.).
  - Write-type commands such as `gh api`, `docker exec`, `sudo`, `rm`, and `git push`.
- Read-only scripts with fixed arguments (e.g. `scripts/foo.py`) may be allowed by prefix. However, if the script lets you pass the output destination as an argument, fix the output destination first.
- `read_url(domain)` works per domain. Since it is a read-only tool, it is relatively safe to allow in bulk the known domains used by that project (e.g. `arxiv.org` for a research project).

## 4. Conversation grants and permanent grants

- agy's permission question becomes Slack buttons in the middle of the run (allow once / allow in this conversation / refuse / stop). See "Tool permissions" in [usage.en.md](usage.en.md).
- "Allow in this conversation" is remembered by the bridge; the project's permission file is not changed. Commands match exactly.
- One-time grants that an earlier version wrote into a project's `permissionGrants.allow` and had not released yet are removed once at startup.
- An operation you refused is asked about once more when requested again in the same conversation, then refused automatically (until the bridge restarts).
- There is no button for permanent grants. The operator edits the project's `permissionGrants.allow` (applies from the next turn).
- agy matches commands by prefix, so before permanently allowing a script, make sure it is **read-only inside the sandbox** (under `scripts/`, for example). A permanently allowed script in a writable place can have its content replaced.

In a `permission_mode: relaxed` channel agy asks nothing, so neither these grants nor the buttons are used ([usage.en.md](usage.en.md)).

## 5. Credentials and Google

### Credentials (`cred_run.py`)

Tokens and the like are kept not in the project's `.env` but in the config dir's `credentials/<name>.json` (0600). A channel that uses them inside the sandbox lists that directory in `sandbox.ro` (the agent's scripts can then read it too). To use them, prefix the command with `tools/cred_run.py --profile <name> -- <command>`. It runs the command with the profile's environment variables and replaces their values in stdout/stderr (as is, base64, URL-encoded, JSON-escaped) with `***`. The bridge likewise replaces every profile's values with `***` in the text it posts to Slack.

- **Permissions:** a command with the prefix is granted per command string like any other (a button). The prefix gets no special grant.
- **Refused commands:** `env`, `printenv`, `export`, `eval`, `python -c`, `sh -c`, `node -e` and so on (anything that can print the environment directly), and commands pointing at `/proc`, are refused by the prefix.
- **Limits:** the refusal covers the obvious forms; it is not a sandbox. A script that transforms a value before printing it (reversed, ...) is not masked - that is what the person's review before a grant is for. For anything you must not expose even in part, use a token scoped down at the service (read-only, ...). Values `op` resolves (what the `.env` references point to) are not the profile's values, so the prefix does not mask them (`op run` itself masks them in its output).

### Google Calendar and Mail (`google_calendar.py` / `google_mail.py`)

An account's token and policy live in `google/<profile name>.json` in the config directory (0600; `deny` for the agent). Format: [tools/google-profile.en.md](../tools/google-profile.en.md).

- **What is allowed:** read commands (Calendar `list` `search`; Mail `search` `read` `attachment`) go into the project's `permissionGrants` as fixed command strings (`--profile` fixed before the subcommand). Write commands (Calendar `create` `update` `delete`; Mail drafts) follow the profile's `write_mode`: `confirm` (default) keeps them out of the allow list, so each run needs a Slack grant button press; `allow` puts them in (a permanent grant). In that case the skill and the always-on rule say the agent must report every command it ran to the user. A report is the agent's own account, so every run is also recorded in `google/actions.log` for later checking (bodies are not recorded).
- **No sending or deleting mail.** Drafts only (the `gmail.modify` scope technically allows more; the CLI simply has no such command). A token obtained with only read-only scopes (`calendar.readonly`, `gmail.readonly`) cannot write on Google's side either.
- **Notifying guests:** `--send-updates` defaults to `none`. A command has to ask for it. In `confirm` mode the grant button shows the command.
- **Mail search condition (`mail_filter`):** always added to `search`; `read`, `attachment` and `draft-reply` only work on mail matching it (the Message-ID is searched with the condition and must return the same message). **It narrows; it is not a permission boundary.** Another profile using the same token reads the same mail without it. Keep accounts you must not expose on separate tokens.
- **Attachments:** saved only under the project's `scratch/mail/<message ID>/` (the destination cannot be chosen).
- **Limit:** the CLI writes the action log itself. The agent has no way to call Google's APIs without it, since it cannot read the token (`deny`).

## 6. MCP tools

MCP tools are allowed by per-server tool name. This is finer-grained than a `run_command` prefix permission. Google Drive, Docs, Sheets and Slides are used through the MCP server google-sa-mcp: only read tools are permanently allowed as `mcp(google-sa-mcp/tool)`, and write tools ask for approval every time. The range of access is only what is shared with the service account (Viewer, Commenter, Editor); the bridge has no narrowing setting. The per-project MCP registration (`.agents/mcp_config.json`) and google-sa-mcp's install and config directories (the keys) cannot be written by the agent (deny), so it cannot rewrite the registration to start another service account or another command. Do not allow tools that execute arbitrary code. As with other entries, permissions are per project (for example, `mcp(playwright/...)` for browser operation should be allowed only in the projects that need it). Through the bridge (ACP), agy renames a server whose name equals the key in the config file, so the bridge passes the name with `-acp` added. Both `mcp(google-sa-mcp/tool)` (agy used directly) and `mcp(google-sa-mcp-acp/tool)` (through the bridge) are written as allows. The `-acp` is hidden in what people see.

## 7. How to check

A project's grants are in `permissionGrants.permissionGrants.allow` of `~/.gemini/config/projects/<id>.json`.

## 8. When adding a new project

Right after adding it, the project's `permissionGrants.allow` is empty. Many buttons at first are normal; the operator adds the ones needed repeatedly as permanent grants.
