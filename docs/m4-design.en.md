# M4 design: abstracting the agent (with the M5 extensions in mind)

Status: **in implementation (go given 2026-12-20)**. 日本語: [m4-design.md](m4-design.md)

## 1. Goal and scope

**Goal of M4**

- Hide the call of the agent (today agy) behind an interface, so it can be replaced by another CLI agent such as Claude Code or Codex.
- Keep every feature agy has today (the existing tests must pass as they are).
- The agent can be chosen per channel. **Only agy is enabled in M4**; any other value is refused with a reason.

**Planned for M5 and later (M4 is built so as not to block them; they are not implemented)**

1. Authentication can be chosen per project: user login (`login`) or an API key (`api_key`).
2. A `login` project works only in a private channel with the owner. An `api_key` project may be in channels with several people.
3. In a channel with several people, who may instruct and who may approve are set separately.
4. A shared channel that agents can write to. Only `api_key` projects may join it.

**Not in M4:** other agents, `api_key`, multi-person channels, shared channels. If the settings ask for them, M4 refuses with "this is for M5 or later".

## 2. Consistency with the terms (survey: 2026-12)

This is what the published texts say, not legal advice. Parts read through a summarizer are not checked against the original text.

| Topic | Claude Code | Codex | agy |
|---|---|---|---|
| Authentication in a product that serves other people | Use an API key or a cloud provider. Routing requests through subscription credentials on behalf of users, and collecting, storing or intermediating credentials, is prohibited | Sharing credentials and leasing an account are prohibited; API keys are recommended for automation | Sharing, pooling or reselling entitlements is prohibited (§6(c)); using OAuth and similar credentials inside third-party software is prohibited |
| Use of the unmodified binary | A person signing in to the unmodified Claude Code themselves is permitted | — | Wrapping the unmodified `agy` through ACP, and headless use, are permitted |
| `api_key` | An accepted method | Recommended for automation and shared environments | Using a Gemini API key is a permitted route |

**Principles the bridge keeps (for every agent)**

1. The bridge does not read, copy or store the login credentials of an agent (OAuth tokens, `auth.json`, keyring contents). Login is handled by the agent's own genuine binary.
2. The bridge does not modify the agent binary, and does not use it as a model proxy.
3. A `login` project is limited to a private channel where only the owner can instruct (today's rule, kept as it is).
4. Only `api_key` projects can join multi-person channels and shared channels (M5).
5. "Only `api_key` projects may join a shared channel" is a fixed rule; the code does not judge the terms. It can be loosened later.

**Unclear (sogo's judgment):** whether one owner using a `login` project through Slack counts as "sharing" or "relaying" under each vendor's terms. The official texts do not address this exact case.

## 3. Layers

```
Slack layer (Bridge)       events, screens, channel mapping, entry of the restart recovery
  │
Policy layer (ChannelPolicy)  who may instruct, who may approve, the auth method, the kind of channel   ← M5 extension point
  │
Run layer (ThreadRun etc.) running a conversation, posting to Slack, attaching files, restart recovery, permission screens
  │
Agent layer (agents/)      AgentBackend / AgentSession / AgentProjects                                ← the main work of M4
```

- **The run layer does not know the kind of agent.** The string `agy`, paths such as `~/.gemini`, and the `mcp(...)` notation live only in the agent layer.
- **In M4 the policy layer implements today's rules (owner only, private channels only).** The rules are collected in one place so that M5 can read them from settings.

## 4. The agent layer

### 4.1 AgentBackend

```python
class AgentBackend:
    name: str                          # "agy"
    capabilities: Capabilities
    auth: AuthSpec

    def create_conversation(project: ProjectRef, spec: CreateSpec) -> "str | None"   # optional (see the note below)
    def open(spec: OpenSpec, sink: EventSink) -> AgentSession
    def list_models() -> list[ModelInfo]
    def sandbox_needs(auth: AuthChoice) -> SandboxNeeds   # the ro/rw paths the agent needs to run
    def projects() -> AgentProjects                       # the window for the setup side (4.3)
```

**How a conversation is created (a difference found in the survey):** with agy, `session/new` of `agy acp` creates a conversation that does not belong to the project, so the conversation is created first with `agy -p` and opened with `session/load`. In standard ACP, `session/new` returns the conversation ID, so other agents **get the ID when they open**. Therefore `create_conversation` is optional (it may return `None`), and `open()` with `conversation_id=None` creates a new conversation and **returns its ID in `AgentSession.conversation_id`**. The bridge stores the ID after opening (the agy backend still creates first and then opens, as today).

**OpenSpec (the conditions for opening a session)**

| Item | Meaning |
|---|---|
| conversation_id | the conversation to continue; `None` creates a new one |
| root | the project folder |
| edit_policy | `ASK`, `RELAXED`, `ASK_ALL` (ask for everything; for checks) |
| model, effort | if given |
| mcp | the MCP servers to pass. **The backend decides how to name them** (agy: `<key>-acp`). In M5 MCP servers provided by the bridge go here too |
| env | environment variables added to the started process; empty in M4 |
| wrap | the function that wraps the process (bwrap); made by the bridge |

### 4.2 AgentSession and events

```python
class AgentSession:
    def send(text) -> token                 # one request; it ends with TurnEnded(token)
    def answer(request_id, choice)          # the answer to a permission question: allow / reject
    def cancel(); def close(); def kill()
    def stderr_tail() -> str
```

Only **normalized events** go from the agent to the bridge.

| Event | Content |
|---|---|
| `Text` | the body of the reply (a delta) |
| `Tool` | call_id, status, kind, summary, command, output. Optional: `benign` (a harmless inspection command) and `blocked_by_rule` (stopped by a rule on the agent side). **The backend fills them as far as it can, and leaves them empty otherwise** |
| `PermissionRequest` | request_id, `Permission`, the choices |
| `TurnEnded` | token, stop reason, busy, error |
| `Closed` | the connection ended |

**Permission (the shared form, modelled on agy)**

| Item | Meaning |
|---|---|
| kind | `command`, `file_write`, `mcp`, `other` |
| target | the command string, the path, `server/tool` |
| describe | the summary shown to people (`MCP google-sa-mcp/sheets_read`, with the internal suffix removed) |
| detail | extra information (arguments, the content to write) |
| remember_key | the string remembered as a permission for the conversation. **Opaque to the bridge**; the backend makes it. agy keeps today's stored forms (`command(...)`, `write_file(...)`, `mcp(...)`). `None` when no form can be fixed (only allowed once) |

When a new agent is added, the `Permission` specification is changed (for example `other` is split).

### 4.3 AgentProjects (the window for the setup side)

The **agy-specific writes** in `setup_core.py` and `setup_agy_project.py` move behind this window. The dialogs (`setup_slack.py`) and writing the channel settings do not depend on the agent, so they stay where they are.

| Operation | agy implementation |
|---|---|
| list, register, get the folder of projects | `~/.gemini/config/projects/*.json` |
| write rules, skills, hooks | `.agents/rules`, `.agents/skills`, hooks |
| write and remove the MCP settings | `.agents/mcp_config.json` |
| add and remove permanent allows | `permissionGrants` in the project JSON (both the direct name and the `-acp` name) |
| common settings such as deny and trustedWorkspaces | `~/.gemini/antigravity-cli/settings.json` etc. |
| the model list | `agy models` |

M4 implements agy only. Other agents have different places to write (`.claude/settings.json`, `CLAUDE.md`, `AGENTS.md`, `.codex/rules`, ...), so each adds its own implementation of this window.

### 4.4 Capabilities

The backend declares what it can do; the bridge does not offer what is not declared (it hides buttons and refuses settings).

`separate_create` (the conversation must be created separately before opening; agy), `persistent_allow` (can write permanent allows), `edit_policies` (the usable edit policies), `mcp_servers` (can be given MCP servers), `models`, `effort`, `resume`, `cancel`, `auth_methods` (`login`, `api_key`)

### 4.5 AuthSpec

```python
class AuthSpec:
    methods: set                     # {"login"} / {"login", "api_key"}
    def env(choice: AuthChoice) -> dict     # for api_key, the environment variables added to the process
    def check(choice) -> AuthStatus         # is it usable (is a key present, ...); never reads credential contents
```

- **M4:** agy has `{"login"}` only. A channel with `auth: api_key` is refused at start, with a reason.
- **To decide in M5:** an API key given as an environment variable of the agent process is also visible to its children (the commands the agent runs). M5 decides a way to pass the key so the agent cannot read it out (a file only the agent binary reads, a key helper, or a gateway the bridge holds). For agy, the `modelProvider` setting is machine-wide, so mixing `login` and `api_key` on one machine (for example a settings directory per process) is not verified.

## 5. The policy layer (ChannelPolicy)

The channel settings get the items below. M4 accepts the default values only.

| Setting | M4 | M5 |
|---|---|---|
| `agent` | `agy` (also when omitted); others are refused | each agent |
| `auth` | `login` (also when omitted); `api_key` is refused | `login` / `api_key` |
| `kind` | `home` (also when omitted); `shared` is refused | `home` / `shared` |
| `instructors` | omitted; the owner only | users who may instruct |
| `approvers` | omitted; the owner only | users who may answer permission questions (**kept in a separate setting**) |

**Checks (implemented from M4)**

- A `login` channel must be a private channel with only the owner, the app and `allowed_bots` (today's rule).
- In M5, an `api_key` channel drops this restriction and uses `instructors` and `approvers` instead.
- A `home` channel is one per project (today's rule). `shared` channels are not counted in this.
- Only `api_key` projects may be in a `shared` channel (a fixed rule).

The check on approval buttons (who pressed) is gathered in a function that looks at `approvers`. In M4 it returns the owner only.

## 6. The shape of an incoming message

```python
class Inbound:
    source: "human" | "agent"          # M4: human only
    author_id, author_name
    channel, thread
    text, files
    hops: int                          # how many times a message from an agent was relayed (loop prevention in M5)
```

- The place that builds the prompt takes an `Inbound`. When `source == "agent"`, the body is wrapped and marked as untrusted input (content from an agent with another project's credentials and rights is not treated as a command; the receiver checks it independently with its own permission mechanism).
- M4 only receives `human`, so the behaviour is the same as today.

## 7. Where the M5 extensions sit in M4

| M5 feature | Prepared in M4 | Added in M5 |
|---|---|---|
| `api_key` | `AuthSpec`, `OpenSpec.env`, `sandbox_needs(auth)`, the setting `auth` | `env()` of each backend, how the key is passed, where it is kept, switching agy's settings (with ops) |
| multi-person channels | `ChannelPolicy` (`instructors`, `approvers`), the window for checking approval buttons, `Inbound.author_*` | reading the settings, screens, putting the speaker's name in the prompt |
| shared channels | `kind`, `Inbound.source`, `OpenSpec.mcp` can hold an MCP provided by the bridge | tools mediated by the bridge (post, read), loop prevention (`hops`, counts, cost limits), a way for people to stop it, the check that only `api_key` projects join |
| other agents | `AgentBackend`, `AgentProjects`, `Capabilities`, `Permission` | each backend, installing the ACP adapters (including the move to v2) |

**Sharing is done with tools mediated by the bridge (MCP).** The agent gets tools to "post to the shared channel" and "read the shared channel", and the bridge controls rights, counts and logs. Turning Slack messages straight into prompts for other agents is not used: the addressee is not decided, and the exchange may never stop.

## 8. Stored data

- The thread table (`threads`) gets `agent`. Each thread remembers the agent that started its conversation. Changing the channel's `agent` leaves existing threads on their original agent.
- Conversation permissions (`conversation_grants`) are keyed by the conversation ID and do not depend on the agent. `remember_key` is stored as it is.
- **No code that reads old data in a new way.** The `agent` column is added if it is missing, with the default `agy` (only adding a column, in the same way as the existing `interruptions.requests` column).

## 9. File layout

```
agents/
  base.py          shared types (AgentBackend, AgentSession, Event, Permission, Capabilities, AuthSpec)
  registry.py      finds an implementation by name; agy only in M4
  acp.py           the shared part of ACP (AcpClient, JSON-RPC, MCP conversion)  ← the non-agy-specific part of today's tools/agy_acp.py
  agy/
    backend.py     create_conversation (`agy -p`), open (`agy acp`), the permission forms, models
    projects.py    the agy implementation of AgentProjects
policy.py          ChannelPolicy
```

The differences between ACP protocol versions (v1, v2) are kept inside `agents/acp.py`.

## 10. Steps (the existing tests all pass at the end of each step)

1. Make the types (`agents/base.py`) and write contract tests with `fake_agy` as the reference backend.
2. Make `AgyBackend` (creating a conversation follows the form where `open()` returns the ID; the order of storing stays as today), and route the agy-specific parts of `ThreadRun` (`_setup`, `_on_update`, `_on_request`, `create_conversation`) through the backend. The same for `CheckRun` and `InvestigateRun`.
3. Switch to `Permission` and `remember_key`. The stored strings do not change.
4. Make `ChannelPolicy` and the window for approval checks. Read the settings (`agent`, `auth`, `kind`, `instructors`, `approvers`) and refuse values outside M4.
5. Add `threads.agent`.
6. Make `AgentProjects` and move the agy-specific writes of `setup_*` behind it.
7. Make a second fake backend in the tests (with permission forms different from agy's) and check that the bridge does not depend on agy's strings.

## 11. Results of the hands-on check (2026-12-20, LXD container, normal login only)

`@agentclientprotocol/claude-agent-acp` 0.118.1 and `@agentclientprotocol/codex-acp` 2.16.1 were run directly over ACP, without the bridge. **Nothing required a change to the design.** The following differences are absorbed inside the backends.

| Item | Claude Code | Codex | Handling in the backend |
|---|---|---|---|
| ACP | v1; supports `session/load`, `resume`, `close`, `fork`, `list` | same | the same `load` flow as agy can be used |
| MCP | http, sse, acp | http, acp (no sse) | keep passing `mcpServers` as today |
| Auth | `authMethods` is empty; log in with the CLI first. Not logged in → `auth/status_update` says `unauthenticated` | `api-key` and `chat-gpt` | M4 assumes an already logged-in agent; API keys are M5 |
| Initial permission mode | `auto` (no questions) | `agent` (no questions) | **the bridge sets the mode explicitly right after opening** (`default` for Claude) |
| Modes | `default`, `acceptEdits`, `plan`, `auto`; changed with `session/set_mode` | `read-only`, `workspace-write`, `agent`, `agent-full-access`; changed with `session/set_mode` | `Capabilities` holds the mode-name mapping |
| Permission question | options `allow_once`, `allow_always`, `reject_once`; the adapter names `allow_always` | could not be reproduced (in `read-only` the write failed without a question) | convert to `Permission`; re-check Codex's question form during implementation |
| Permanent permission | the adapter writes `.claude/settings.json`; allow rules in it take effect | not checked | window in `AgentProjects` |
| Instruction file | reads `CLAUDE.md` | not checked | window in `AgentProjects` |
| Shell shape | `kind: execute`, output in `rawOutput` | `kind: execute`, output in `_meta.terminal_output_delta` and `terminal_exit`, not text | extraction inside the backend |
| Model and effort | config option (`model`) | config options (`model`, `reasoning_effort`) | `Capabilities` |

- **Both ran inside bwrap** (`--ro-bind / /`, only the project writable). Writes inside the project worked; writes outside failed with `Read-only file system`. Codex's own sandbox together with bwrap was fine.
- **Neither issued `terminal/*`** (asking the client to run a terminal) even once. The isolation boundary stays inside the process the bridge wraps.
- Credentials are stored in the home of the user running the adapter. The bridge neither reads nor copies them (principles in chapter 2 unchanged).

## 12. Open points

- The form of Codex's `request_permission`; whether a question path exists after a write fails in `read-only`.
- The instruction file Codex reads (`AGENTS.md`) and where its permanent permissions are saved.
- When ACP v2 arrives (`session/load` becomes `session/resume`), and when agy follows.
- How to pass an `api_key` so the agent cannot see it (4.5). An M5 item.
- Whether one owner using a `login` project fits each vendor's terms (sogo's judgment).

## 13. Production

M4 carries the same features as M3.5 on top of the agent abstraction, so it is also run in production like M3.5 (dogfooding). When the M4 implementation is done, the ops side is asked to apply it.

## 14. Implementation status (2026-12-20)

The seven steps of chapter 10 are implemented (all tests pass). Differences from the design:

- `agents/acp.py` holds the generic ACP part (`AcpClient`, `AcpError`, `kill_process_tree`, `option_id`). `tools/agy_acp.py` keeps only what is agy-specific (reading permissions, MCP config, models) and re-exports the generic part (so the setup side can still call it by today's names).
- `agents/agy/backend.py` has `AgyBackend` (`create_conversation`, `open`, `load_mcp_servers`) and `AgySession` (turns agy's words into `TextEvent`, `ToolEvent`, `Permission`, `Closed`). `agents/agy/projects.py` has `AgyProjects` (the registry and permanent grants), used through `setup_core.agent_projects()`.
- `policy.py` (repo root) is `ChannelPolicy`. It checks the settings `agent`, `auth`, `kind`, `instructors`, `approvers` and refuses, with a reason, what is outside M4. Buttons are checked as `APPROVE` and messages as `INSTRUCT`, through `Bridge.allowed(role=…)`.
- `ThreadRun`, `CheckRun` and `InvestigateRun` see only `AgentSession` events. The permission modes are `MODE_ASK`, `MODE_ACCEPT_EDITS`, `MODE_ALLOW_ALL`.
- `threads.agent` was added (an existing DB gets the column at start, default `agy`). A thread goes on with the agent that started it.
- `tests/test_agents.py` has contract tests for a backend and a test that runs a whole thread on a made-up, non-agy backend.
- Not implemented (M5): `api_key`, loading `instructors` and `approvers`, shared channels.
