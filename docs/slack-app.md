# Slack アプリの作成

ブリッジが使う Slack アプリを作ります。同梱のマニフェスト
[`slack-app-manifest.yaml`](../slack-app-manifest.yaml) を使えば、スコープやイベントを
手で設定せずに済みます。

## 手順（マニフェストを使う）

1. <https://api.slack.com/apps> で **Create New App** → **From an app manifest** を選び、
   ワークスペースを選びます。
2. `slack-app-manifest.yaml` の中身（YAML）を貼り付けて、アプリを作成します。
3. **Basic Information** → **App-Level Tokens** → **Generate Token and Scopes** で、
   スコープ `connections:write` のトークンを作ります。`xapp-…` で始まるこの値が
   `SLACK_APP_TOKEN` です（マニフェストでは作れないので、ここだけ手作業です）。
4. **Install App** → **Install to Workspace**。表示される **Bot User OAuth Token**
   （`xoxb-…`）が `SLACK_BOT_TOKEN` です。
5. 管理チャンネルにする非公開チャンネル（自分とボットだけ）を作り、ボットを招待します（`/invite @agy`）。
   ブリッジを起動したら、そこで `/agy-setup claim <コード>` を実行します。

2 つのトークンは、`tools/setup_agy_project.py` の対話で入力できます（入力は画面に出ず、
`~/.config/agy-slack-bridge/env` に 0600 で保存されます）。

> ブリッジは **Socket Mode**（マシンから Slack への外向きの接続）で動きます。公開 URL や
> 受信ポートは要りません。

## マニフェストが設定するもの

マニフェストを使わずに手で設定する場合や、後から確認する場合の一覧です。

| 設定 | 値 | 用途 |
|---|---|---|
| Socket Mode | 有効 | 外向きの接続だけで動かす |
| Bot Token Scopes | `chat:write` | 返信の投稿（必須） |
| | `channels:history` / `groups:history` | 公開 / 非公開チャンネルのメッセージを受け取る（ブリッジするチャンネルの種類に合わせて） |
| | `channels:read` / `groups:read` | チャンネルが非公開で、owner 以外がいないことの確認（**必須**。無いと反応しない） |
| | `files:read` | メッセージに添付されたファイルの取り込み（任意） |
| | `files:write` | agy が作ったファイルのアップロード（任意） |
| | `chat:write.customize` | チャンネルごとの表示名・アイコン（任意） |
| Event Subscriptions（Bot Events） | `message.channels` / `message.groups` | メッセージの受信（スコープに合わせる） |
| | `channel_deleted` / `channel_archive` / `group_deleted` / `group_archive` | 管理チャンネルが削除・アーカイブされたことを、owner にダイレクトメッセージで知らせる（任意。Messages タブを開いておく） |
| Interactivity | 有効 | 許可ボタンなどの操作（Socket Mode なので Request URL は不要） |
| Bot Token Scopes（`/agy-setup`） | `commands` / `groups:write` | 設定のコマンド、新しい非公開チャンネルの作成と招待 |
| Slash Commands | `/agy-setup` | 設定（`config.yaml` の `setup_command` と同じ名前） |

任意の機能を使わないなら、対応するスコープは省いてかまいません。以前の版のアプリに残っているスラッシュコマンド、ショートカット、Home タブは、削除してください（ブリッジは応答しません）。

名前やコマンド名を変えたマニフェスト（試験用の 2 つ目のアプリなど）は、`<prefix>/.venv/bin/python <prefix>/tools/manifest.py
--name … --display-name … --command /agy-setup-test` で作れます。

## セキュリティ上の注意

ブリッジは、`config.yaml` の `owner` の指示だけを受け付け、owner・このアプリ・`allowed_bots` だけがいる
非公開チャンネルでしか反応しません（[usage.md](usage.md) の「利用者の制限」）。

## 以前の版のアプリを更新する

1. <https://api.slack.com/apps> でアプリを開き、**OAuth & Permissions** の Bot Token Scopes に `channels:read` と
   `groups:read` を足します（または **App Manifest** に、新しい `slack-app-manifest.yaml` の内容を反映します）。
2. 表示に従って、ワークスペースに**再インストール**します。Bot トークンが変わった場合は、`env` を更新します。
3. **Event Subscriptions** の **Subscribe to bot events** に、`channel_deleted`、`channel_archive`、`group_deleted`、
   `group_archive` を足して保存します（管理チャンネルが削除・アーカイブされたときに、owner に DM で知らせるためです。
   保存だけで、再インストールの案内が出ないことがあります）。
4. **App Home** の **Show Tabs** で、**Messages Tab** をオンにし、**Allow users to send Slash commands and messages
   from the messages tab** は**オフ**（読み取り専用）にします。DM の通知を、ボットの「メッセージ」タブで読めるようになります。

`slack-app-manifest.yaml` は、**アプリを新しく作るためのひな形**です。既に作ったアプリには、自動では反映されません。
上の 3、4 は、既存のアプリでは手で設定するか、**App Manifest** の編集画面に、ひな形の該当する部分を反映してください。
