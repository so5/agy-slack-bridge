# Creating the Slack app

Create the Slack app the bridge uses. The bundled manifest
[`slack-app-manifest.yaml`](../slack-app-manifest.yaml) saves you from configuring scopes
and events by hand.

## Steps (with the manifest)

1. At <https://api.slack.com/apps> choose **Create New App** → **From an app manifest**,
   and pick your workspace.
2. Paste the contents (YAML) of `slack-app-manifest.yaml` and create the app.
3. **Basic Information** → **App-Level Tokens** → **Generate Token and Scopes**: create a
   token with the scope `connections:write`. The `xapp-…` value is `SLACK_APP_TOKEN`
   (a manifest cannot create this one, so it is the only manual step).
4. **Install App** → **Install to Workspace**. The **Bot User OAuth Token** (`xoxb-…`)
   shown is `SLACK_BOT_TOKEN`.
5. Create a private channel (you and the bot only) to be the management channel and invite the bot (`/invite @agy`).
   After starting the bridge, run `/agy-setup claim <code>` there.

You can enter the two tokens in the `tools/setup_agy_project.py` dialogue (the input is
not echoed; they are stored in `~/.config/agy-slack-bridge/env` with mode 0600).

> The bridge runs over **Socket Mode** (an outbound connection from your machine to Slack).
> No public URL or inbound port is needed.

## What the manifest configures

If you configure the app by hand instead, or want to review it later:

| Setting | Value | Purpose |
|---|---|---|
| Socket Mode | enabled | run with an outbound connection only |
| Bot Token Scopes | `chat:write` | post replies (required) |
| | `channels:history` / `groups:history` | receive messages in public / private channels (match the channels you bridge) |
| | `channels:read` / `groups:read` | check that the channel is private and nobody but the owner is in it (**required**; without them the bridge does not react) |
| | `files:read` | take in files attached to messages (optional) |
| | `files:write` | upload files agy generated (optional) |
| | `chat:write.customize` | per-channel display name and icon (optional) |
| Event Subscriptions (bot events) | `message.channels` / `message.groups` | receive messages (match the scopes) |
| | `channel_deleted` / `channel_archive` / `group_deleted` / `group_archive` | tell the owner by direct message that the management channel was deleted or archived (optional; the Messages tab must be open) |
| Interactivity | enabled | permission buttons etc. (no Request URL needed with Socket Mode) |
| Bot token scopes (`/agy-setup`) | `commands` / `groups:write` | the setup command; creating new private channels and inviting |
| Slash commands | `/agy-setup` | setup (same name as `setup_command` in `config.yaml`) |

Drop the scopes of features you don't use. Delete the slash commands, shortcut and Home tab left over from earlier versions (the bridge no longer answers them).

A manifest with other names or another command (a second app for trials, say) is made with
`<prefix>/.venv/bin/python <prefix>/tools/manifest.py --name … --display-name … --command /agy-setup-test`.

## Security note

The bridge takes instructions only from `owner` in `config.yaml`, and reacts only in private channels whose members
are the owner, this app and `allowed_bots` ("Who may use it" in [usage.en.md](usage.en.md)).

## Updating an app made for an earlier version

1. Open the app at <https://api.slack.com/apps> and add `channels:read` and `groups:read` to the Bot Token Scopes
   under **OAuth & Permissions** (or apply the new `slack-app-manifest.yaml` under **App Manifest**).
2. **Reinstall** it to the workspace when prompted. If the Bot token changed, update `env`.
3. Under **Event Subscriptions** → **Subscribe to bot events**, add `channel_deleted`, `channel_archive`, `group_deleted`
   and `group_archive`, and save (so the owner gets a direct message when the management channel is deleted or archived;
   Slack may show no reinstall prompt for this).
4. Under **App Home** → **Show Tabs**, turn **Messages Tab** on and leave **Allow users to send Slash commands and
   messages from the messages tab** **off** (read-only). The direct messages can then be read in the bot's Messages tab.

`slack-app-manifest.yaml` is a **template for creating a new app**. It is not applied to an app you already made. Set 3
and 4 by hand in an existing app, or copy the matching parts into the **App Manifest** editor.
