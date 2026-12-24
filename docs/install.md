# インストールと運用

## 前提

- Linux マシン（`systemd` のユーザーサービスが使えるもの）。下の「対応する OS」を見てください。
- `curl`、`tar`、`sha256sum`、Python 3.10 以上。`git`、`bubblewrap`、Python の `venv` は、足りなければ `install.py` が入れます（対応する OS のみ）。
- `agy`（Antigravity CLI）がインストール済みで、**ブリッジを動かすユーザーでログイン済み**であること。
- Slack ワークスペースと、作成した Slack アプリのトークン 2 つ（[slack-app.md](slack-app.md)）。
- `bubblewrap`（`bwrap`）。ブリッジは agy を必ず bwrap の中で実行し、使えなければ実行しません。非特権のユーザー名前空間を制限している環境では、bwrap が起動できることを確認してください（`install.py` が確かめます）。
- 任意: Mermaid 図の画像化に `playwright` と Chromium（[usage.md](usage.md) の「Mermaid diagrams」）。

## 対応する OS

**Ubuntu 系を推奨します。** いまのサポートの範囲は次のとおりです（x86_64）。

| OS | 状態 | 依存の自動導入 |
|---|---|---|
| Ubuntu 26.04 | **推奨。** 実機で運用して確認している | する |
| Rocky Linux 10 | テストはする（LXD コンテナで、インストールとテストが通ることを確認）。**SELinux が有効な状態と、実物の `agy` での動作は未確認** | する |
| ほかの Ubuntu 系、ほかの Linux | 確認していない | しない（足りないものを表示するので、手で入れる） |
| Arch、Gentoo、Alpine、macOS | 対応の予定はない | しない |

## 必須の依存の導入

`install.py` は、`bubblewrap`、`git`、Python の `venv`（Ubuntu では `bwrap` 用の AppArmor プロファイルも）を確かめ、
**足りないときだけ**、端末で確かめてから入れます（入っているものの版は上げません）。

- 導入には [Cinc Client](https://cinc.sh/)（Chef の community 版。ライセンスキー不要）をローカルモードで使います。
  版と SHA-256 は `tools/cinc_release.json` に固定していて、ダウンロードしたパッケージは照合してから入れます。
  レシピはリポジトリの `tools/chef/` にあります。
- この部分だけ管理者権限（`sudo`）を使います。`install.py` 全体は、一般ユーザで実行してください。
- レシピは root で動くので、root が持つ `/opt/agy-slack-bridge-chef` に置いてから、そこのものを実行します。
- 端末でない場合は入れません。聞かずに入れるには `--install-deps`、確認も導入もしないなら `--no-deps`。
- `agy` は入れません。公式の手順で入れて、ブリッジを動かすユーザーでログインしてください。

## このマシンで書き換える場所

インストール先（`<prefix>`）と設定ディレクトリのほかに、次の場所を書き換えます。**ここはインストール先ごとには
分かれません。** 同じマシンに 2 つ目（試験用など）を入れると、共有します。

**管理者権限（`sudo`）を使う場所**（足りない依存を入れるときと、ツールの導入を準備・実行するときだけ）

| 場所 | 内容 | いつ |
|---|---|---|
| OS のパッケージ | `bubblewrap`、`git`、Python の `venv` など。Cinc Client（パッケージ `cinc`、`/opt/cinc`） | 依存が足りないとき、ツールの導入を準備したとき |
| `/opt/agy-slack-bridge-chef` | レシピ、ツールの定義、その版（下の「root の場所のレシピ」） | 同上と、中身が変わった版を入れるとき |
| `/usr/local/sbin/agy-tool-install` | ツールを入れる専用コマンド | `--enable-tool-install` |
| `/etc/sudoers.d/agy-slack-bridge` | そのコマンドだけを、ブリッジのユーザーにパスワード無しで許す | `--enable-tool-install` |
| `/opt/agy-tools`、OS のパッケージ | 入れたツール | `/agy-setup` でツールを入れたとき |

### root の場所のレシピ

レシピ、ツールの定義、専用コマンドは、root が持つ場所だけに置きます（インストール先には写しません）。
**このマシンの全インストールで共有します。** 試験用のインストールで更新すると、本番のブリッジが使うツールの一覧も変わります。

- インストーラは、中身を読んで比べ、**変わったときだけ**、理由を示して `sudo` で更新します。
- 断った場合、端末でない場合、`--no-setup` の場合は、古いままにして、更新するコマンドを警告で表示します。
  聞かずに更新するには `--update-recipes`。
- このマシンのほうが新しい版なら、置き換えません。置き換えるには `--replace-recipes`。
- ブリッジは、定義の知らない項目を無視します（新しい版の定義を、古いブリッジが読めるように）。

**agy の設定（`~/.gemini`。このマシンの agy で共有）**

| 場所 | 書き換え方 | いつ |
|---|---|---|
| `antigravity-cli/settings.json` | `deny` と `trustedWorkspaces` に**足すだけ**。既にある項目は変えない・消さない。`allow` は書かない | インストール、プロジェクトのセットアップ |
| `config/hooks.json` | 以前の版が登録した script-integrity フックだけを外す | インストール |
| `config/rules/` | 共通ルールのリンクを置く。同じ名前の別のものは変えない | インストール、セットアップ |
| `config/projects/<ID>.json` | 新しいプロジェクトは agy が作る。既にあるファイルは、**そのプロジェクトを対象に操作したとき**だけ変える（Google などの許可の追加と削除） | セットアップ |

カレンダー・メールの「書き込みの許可」を変えると、そのプロファイルを、このインストール先から使っている全プロジェクトの
許可が変わります（確認画面に一覧が出ます）。`--no-settings` を付けたインストールは、`~/.gemini` を書き換えません
（プロジェクトのセットアップは書き換えます）。

## 流れ

順に、**1. Slack アプリの作成 → 2. インストール → 3. 起動 → 4. Slack での登録と設定**を行います。端末でのプロジェクトの
セットアップ（5）は、認証情報などを登録するときと、Slack を使わない場合だけです。

## 1. Slack アプリの作成

[slack-app.md](slack-app.md) の手順で、次を行います。

1. 同梱のマニフェストからアプリを作り、App トークン（`xapp-…`）と Bot トークン（`xoxb-…`）を控える。
2. **管理チャンネル**にする非公開チャンネル（自分とボットだけ）を作り、そこで `/invite` してボットを招待する。

## 2. インストール

**ブリッジを動かすユーザーで**、次の 1 行を実行します。

```sh
curl -fsSL https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh | sh
```

指定を渡すときは `sh -s --` の後に書きます。

```sh
curl -fsSL https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh | sh -s -- --with-gdrive --with-google-sa-mcp
```

中身を読んでから実行したい場合:

```sh
curl -fsSLO https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh
less install.sh
sh install.sh --with-gdrive
```

- `install.sh` は、そのリリースのアーカイブを取得し、`install.sh` に書かれた SHA-256 と照合してから、
  中の `tools/install.py` を実行します。取得するのは公開したリリースだけで、開発中の `master` ではありません。
- 質問には、パイプで実行しても端末から答えられます。
- ブリッジ本体、`tools/`（安全規則、セットアップスクリプト）、venv を**固定のインストール先**に入れます。
  権限モデルが頼る部品を、エージェントが書き換えられない場所に置くためです（理由は [tools/README.md](../tools/README.md)）。
- 入れた版は `<prefix>/release.json` に、使う設定ディレクトリは `<prefix>/install.json` にあります。インストール先の
  道具（`setup_agy_project.py`、`check_channels.py`）と、`--config-dir` を省いた再インストールは、ここに記録された
  設定ディレクトリを使います（試験用に別の場所へ入れた道具が、本番の設定を触らないように）。

`install.sh` だけの指定:

| 指定 | 意味 |
|---|---|
| `--release vX.Y.Z` | その版のリリースを入れる |
| `--branch NAME` | ブランチの今の内容を入れる（試験用。チェックサムは確かめない） |
| `--archive FILE` | 手元で作ったアーカイブを入れる（試験用。`python3 tools/build_release.py` が `install.sh` と一緒に作る） |

チェックアウトから `python3 tools/install.py` を実行しても同じです（開発用）。以下で `install.py --…` と書く指定は、
`install.sh` にそのまま渡せます。

| オプション | 意味 |
|---|---|
| `--prefix DIR` | インストール先（既定 `~/.local/share/agy-slack-bridge`） |
| `--config-dir DIR` | 設定ディレクトリ（既定 `~/.config/agy-slack-bridge`） |
| `--with-gdrive` | Google カレンダー・メールの CLI 用の Google 系パッケージ（PDF 添付用の `pypdf` を含む）も入れる |
| `--with-google-sa-mcp` | Google Drive・ドキュメント・スプレッドシート・スライドの MCP サーバー（google-sa-mcp。別リポジトリ）を、専用の venv（既定 `~/.local/share/google-sa-mcp`）に入れる。`--google-sa-mcp-src SRC` で入手元（git の URL、またはローカルのディレクトリ。既定は `git+https://github.com/so5/google-sa-mcp.git`）を指定する。このインストール先と、google-sa-mcp の設定ディレクトリ（既定 `~/.config/google-sa-mcp`）は、エージェントに読み書きさせない deny の対象になる（このオプションを付けなくても、deny は足す） |
| `--gitleaks-version X.Y.Z` | 機密情報のコミット検査に使う gitleaks を、この版にする（`~/.local/bin/gitleaks` を置き換える） |
| `--no-gitleaks` | gitleaks を確認も導入もしない |
| `--install-deps` / `--no-deps` | 足りない必須の依存を聞かずに入れる / 確認も導入もしない |
| `--enable-tool-install` | `/agy-setup` からツールを入れられるようにする（[usage.md](usage.md) の「ツールの導入」。`sudo` を使う） |
| `--update-recipes` / `--replace-recipes` | root の場所のレシピを聞かずに更新する / このマシンのほうが新しくても置き換える（上の「root の場所のレシピ」） |
| `--no-setup` | 端末の質問（ツールの導入の準備、レシピの更新、Slack のトークン）をせず、claim のコードも出さない |
| `--no-settings` | agy の `settings.json`・`hooks.json`・共通ルール（`~/.gemini/config/rules/`）を書き換えない |
| `--config-only` | コードには触れず、設定ディレクトリと agy の設定だけ行う |
| `--no-venv`, `--no-config` | venv / 設定ディレクトリを作らない |

行うこと:

- インストール先にコードを 0444（読み取り専用）で置き、`<prefix>/.venv` を作る。
- 設定ディレクトリ（0700）に `config.yaml` と `env` のひな形を作る。**既存のファイルは上書きしない。**
- 共通ルール（安全規則とツールの使い方）を `~/.gemini/config/rules/` にリンクで置きます。**このマシンの agy 全体で読まれます**（[usage.md](usage.md) の「共通ルールの置き場」）。
- agy の `~/.gemini/antigravity-cli/settings.json` に、インストール先と設定ディレクトリを
  エージェントに読み書きさせない `deny` を足す。以前の版が `~/.gemini/config/hooks.json` に登録した
  script-integrity フックは、廃止したので外す（他のフックは残す）。`allow` は書かない。
- `bwrap` が起動できるかを確かめる（できなければ警告。そのままでは、ブリッジは agy を実行しない）。
- gitleaks が無ければ、端末で確かめてから、固定の版をダウンロードして `~/.local/bin/gitleaks` に入れる（チェックサムを照合する。端末でなければ入れず、警告する）。すでにあれば、版に関わらず触らない（[usage.md](usage.md) の「機密情報のコミット検査」）。
- 起動用の systemd ユニット（`<prefix>/systemd/agy-slack-bridge.service`）を生成する。
  `agy` の絶対パスを `AGY_BIN` として書く（見つからなければ警告）。
- 端末では、ツールの導入の準備をするかを聞き（既定は No）、Slack のトークン 2 つのうち、まだのものを聞く。
- 最後に、起動の仕方と、owner と管理チャンネルを Slack から登録するためのコード（`/agy-setup claim <コード>`。60 分有効）を
  表示する。端末でなければコードは出さない（`setup_agy_project.py --claim-code` で発行する）。

### root で `/opt` などに入れる場合（最も堅い）

エージェントはあなたと同じ OS ユーザーで動くので、ユーザー所有のインストール先は deny ルールで
守っているだけです。root 所有にすると、より強く守れます。

```sh
curl -fsSLO https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh
sudo sh install.sh --prefix /opt/agy-slack-bridge --with-gdrive
python3 /opt/agy-slack-bridge/tools/install.py --prefix /opt/agy-slack-bridge --config-only
```

ツールの導入も準備する場合は、通常ユーザーで `sh install.sh --prefix /opt/agy-slack-bridge --config-only --enable-tool-install`。

2 行目は通常ユーザーで実行します（root のホームではなく、あなたのホームの設定を作るため）。

## 3. 起動

```sh
mkdir -p ~/.config/systemd/user
cp <prefix>/systemd/agy-slack-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-slack-bridge.service
loginctl enable-linger "$USER"   # ログアウト後も動かす / 起動時に自動で始める場合
```

端末で試すだけなら:

```sh
set -a; . ~/.config/agy-slack-bridge/env; set +a
AGY_BRIDGE_CONFIG=~/.config/agy-slack-bridge/config.yaml \
AGY_BRIDGE_STATE_DB=~/.config/agy-slack-bridge/state.sqlite3 \
  <prefix>/.venv/bin/python <prefix>/bridge.py
```

systemd で動かすときの注意:

- `systemd --user` の `PATH` は最小限で、`~/.local/bin` を含みません。`agy` は絶対パスの
  `AGY_BIN` で渡します（生成ユニットには入っています。自作ユニットなら env ファイルに書く）。
  起動時に `agy` が実行できないと、ブリッジは明確なメッセージを出して終了します。
- ログはファイルではなくジャーナルに出ます: `journalctl --user -u agy-slack-bridge.service -f`
- 資格情報コマンド（`aws`、`op` など）が `PATH` の外にあるなら、絶対パスで書くか、ユニットに
  `Environment=PATH=...` を足します。

## 4. Slack での登録と設定

1. 管理チャンネルで、インストールの最後に表示された `/agy-setup claim <コード>` を実行します。実行した人が
   **owner**（指示できるただ一人）に、そのチャンネルが管理チャンネルになります。コードが切れた場合は
   `<prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py --claim-code` で発行し直します。
2. 管理チャンネルで `/agy-setup` を実行して、プロジェクトを用意します（新しいプロジェクト、または既にある agy の
   プロジェクトの対応づけ。どちらもチャンネルの作成までできます。[usage.md](usage.md) の「Slack からの設定」）。

## 5. 端末でのプロジェクトのセットアップ（認証情報の登録、Slack を使わない場合）

**ふだんは、上の 4 のとおり Slack から行います。** 認証情報や Google の鍵・トークンの登録と、Slack を使わない場合は、
端末で次のように行います。

```sh
<prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py [<プロジェクトのパス>]
```

対話式で、人間が端末から実行します（エージェントに実行させるものではありません）。
プロジェクトの一覧のメニューが開くので、設定するプロジェクトを選ぶか、新規作成します。プロジェクトのメニューで
「順に全部設定する」を選ぶと、以下を順に聞かれます（インストール時に必須の設定は、一覧のメニューの `t`）。
主な内容:

1. 対象の指定（agy に登録済みのプロジェクトから選ぶか、新しいディレクトリのパスを入力）。
   ディレクトリが git リポジトリでなければ `git init` します（git 管理は必須です）。`git init` したリポジトリには、セットアップが作ったファイル（`.agents/`、`.gitignore`）をコミットします。既存のリポジトリには勝手にコミットせず、コミットしていないファイルがあれば、コミットしてよいかを聞きます（既定は Yes。これらのファイルだけをコミットします。No なら、あとでコミットするコマンドを表示します）。`.gitignore` には、`scratch/` と `inbox/`（Slack の添付の保存先）の除外を足します（`.gitignore` が無ければ作ります。すでに記載があれば触りません）。
2. 未登録なら `agy --new-project` で登録（モデルを 1 回呼びます）。
3. 共通ルールと trustedWorkspaces。共通ルールが `~/.gemini/config/rules/` に無ければ置き、以前のセットアップがプロジェクトの `.agents/rules/` に張ったリンク（agy は読みません）は外します。あわせて、プロジェクトの `.agents/mcp_config.json` と `.agents/hooks.json`（MCP サーバーとフックの設定）への書き込みを禁じる deny を足します（ファイルがまだ無くても。エージェントが書けると、次のセッションで承認なしに任意のコマンドが起動するため）。既存のプロジェクトは、セットアップをもう一度実行すると反映されます。
   機密情報のコミット検査の git フックも置きます（別のフックや `core.hooksPath` があるプロジェクトには置かず、警告します）。
4. Slack チャンネルとの対応づけ（必須はチャンネル ID だけ。表示名・アイコン・モデルなどの任意項目は、続けるかを聞かれます）。
5. インストール時に必須の設定（Slack のトークン、owner、プロジェクトの親ディレクトリ。`--all` のとき）。
6. （任意）Google Drive・ドキュメント・スプレッドシート・スライド（google-sa-mcp）を使うなら、プロファイル（サービスアカウントの鍵）の作成と、
   プロジェクトへの MCP の登録・許可。旧 Drive CLI（`gdrive_cli.py`。廃止）からの移行もここで行います。必須の設定が終わってから聞かれます。
   このプロジェクトのチャンネルが config.yaml にあれば、その `sandbox`（`ro` / `rw`）に、MCP が動くための場所（インストール先、設定ディレクトリ、鍵を `aws` で取るプロファイルなら `~/.aws`、`actions.log` の書き込み）も足します（すでにあれば足しません。チャンネルが無いときは、足す内容を表示します）。

何度実行しても安全で、現在の値が既定値として表示されます（Enter で維持、`-` で削除）。設定の変更や修復も
同じコマンドです（`--all` を付けると、メニューを出さず全部を順に実行して終わります）。詳細は [tools/README.md](../tools/README.md)。

## 6. 動作確認

1. ボットを招待したチャンネルで、`@agy こんにちは` のように**メンションして**メッセージを送る。
   新しいメッセージにはメンションが必要です。
2. スレッドに返信が付けば成功です。スレッド内の続きの返信にメンションは要りません。
3. agy が許可を求めるボタンを出したら、[usage.md](usage.md) の「Tool permissions」のとおりに答えます。
   最初のうちはよく表示されます。

## 7. 日々の運用

- `config.yaml` の変更は再起動なしで反映されます。`env` と `setup_command` を変えたら、ブリッジを再起動します:
  `systemctl --user restart agy-slack-bridge.service`
- プロジェクトを増やす: 管理チャンネルの `/agy-setup`（または `setup_agy_project.py` をもう一度実行する）。
- 許可ボタンは Slack で使えます。モデルや恒久許可の変更は、`config.yaml` とプロジェクトの許可ファイルを編集します（[usage.md](usage.md)）。

## 8. アップグレード

```sh
curl -fsSL https://github.com/so5/agy-slack-bridge/releases/latest/download/install.sh | sh -s -- --no-setup [インストール時と同じ指定]      # root 版は上の「root で /opt などに入れる場合」
systemctl --user restart agy-slack-bridge.service
```

コードだけが入れ替わり、設定（`config.yaml`、`env`、状態 DB）はそのままです。レシピやツールの定義が変わった版では、
更新のコマンドが警告で表示されます（`--no-setup` を外すと、その場で聞きます）。

**更新するタイミングと、起こりうること**

- 更新(再起動)は、実行中の会話が無いときに行ってください。実行中だった会話は、再起動で止まり、Slack に確認のボタンが出ます。
- 版によっては、状態 DB に覚えている「この会話の間は許可」(会話単位の許可)の形が変わることがあります。その場合、
  更新の前後で効かなくなった許可は、**同じ操作をもう一度求められるだけ**です(許可が広がることはありません)。
  特に対応は要りません。気になるときは、会話が終わってから更新してください。
- 古い版のデータを読み替える処理は、アプリには残しません。版をまたぐ更新は、1 つずつの版を順に上げるのではなく、
  最新の版の手順どおりに行ってください。

### google-sa-mcp への改名（この版から）

Google の MCP サーバーの名前が、`google-mcp`（設定ファイルの中の名前は `google`）から **`google-sa-mcp`** に変わりました。
agy が、ACP 経由で渡された `google` という名前を別名（`google_<数字>`）に変えてしまい、`mcp(google/…)` の恒久許可が
効かなかったためです。名前を変えたもの: コマンド、パッケージ、インストール先（`~/.local/share/google-sa-mcp`）、設定ディレクトリ
（`~/.config/google-sa-mcp`）、環境変数（`GOOGLE_SA_MCP_HOME`、`GOOGLE_SA_MCP_CONFIG_DIR`）、`install.py` のオプション
（`--with-google-sa-mcp`、`--google-sa-mcp-src`）、設定ファイルのサーバー名と許可（`mcp(google-sa-mcp/…)`）。

更新の手順（古い名前を読み替える処理は、アプリには残しません）:

1. 設定ディレクトリを、新しい場所に移します: `mv ~/.config/google-mcp ~/.config/google-sa-mcp`（プロファイルと鍵が入っています。
   `GOOGLE_MCP_CONFIG_DIR` で場所を変えていた場合は、環境変数の名前を `GOOGLE_SA_MCP_CONFIG_DIR` に変えます）。
2. `install.py` を、`--with-google-sa-mcp` を付けて実行します（新しい場所に入ります。古い `~/.local/share/google-mcp` は、
   確認してから消します）。
3. 各プロジェクトのセットアップをもう一度実行します。`.agents/mcp_config.json` のサーバー名と、恒久許可が新しい名前になります。
   古い `google` のサーバーと、`mcp(google/…)` の許可は、手で消します。許可は `mcp(google-sa-mcp/…)` と `mcp(google-sa-mcp-acp/…)` の 2 通りが入ります（ブリッジ経由は後者）。

直すまでの間、Google の MCP は使えないか、毎回確認が出ます。プロファイルの置き場（設定ディレクトリの下の `google/`）は、
変わりません。

### 以前の版からの更新（M3.5 より前の版から）

`-p` で agy を呼んでいた版（公開中の以前の `master` を含む）からは、次の順に行います。

1. **Slack アプリ:** 新しい `slack-app-manifest.yaml` の内容を **App Manifest** に反映して、再インストールします
   （`channels:read`、`groups:read`、`commands`、`groups:write` と `/agy-setup` が加わります。以前のスラッシュコマンド、
   ショートカット、Home タブは無くなります）。Bot トークンが変わった場合は `env` を更新します。
2. **`config.yaml`:** トップレベルに `owner: U…`（指示する本人のユーザー ID）を足します。他の bot がいるチャンネルは
   `allowed_bots` も書きます。`project: default-cli-project` のチャンネルは、別のプロジェクトにします。
3. 上の「2. インストール」の 1 行を、以前と同じ指定で実行します（足りない `bubblewrap` などは、確認して入れます）。
4. **各プロジェクトのセットアップをもう一度実行します**（`setup_agy_project.py`。新しい deny、コミット検査、廃止した
   フックや読まれないルールのリンクの掃除）。
5. 再起動の前に確かめます: `<prefix>/.venv/bin/python <prefix>/tools/check_channels.py`（何も投稿しません）と
   `<prefix>/.venv/bin/python <prefix>/tools/check_rules.py --ask-agy`。
6. ブリッジを再起動し、管理チャンネルにする非公開チャンネルで `/agy-setup` を実行します。

**変わること（確認してから更新してください）**

- 反応するのは owner だけで、owner・アプリ・`allowed_bots` だけがいる**非公開チャンネル**でだけです。公開チャンネルや、
  他の人がいるチャンネルは使えなくなります。
- agy は必ず隔離（`bwrap`）の中で動きます。プロジェクトの `scripts/`、`aws-lambda/`、`.venv/` などは読み取り専用で、
  ホームの下は基本的に見えません。認証情報などが必要なら、チャンネルの `sandbox` で足します。
- スラッシュコマンド（`/agy-permissions` など）、Slack からの恒久許可、スクリプトの検査などの機能は無くなりました
  （残っている設定は無視します）。
- 共通ルールは、このマシンの agy 全体にかかります。

戻す場合は、前の版を入れ直して再起動します。以前の版で始めたスレッドの会話の引き継ぎは、確認していません。

M3.5 の途中の版（`owner` を設定済み）からは、手順 1、3、4、6 を行います。

## 9. アンインストール

1. `systemctl --user disable --now agy-slack-bridge.service` と、ユニットファイルの削除。
2. インストール先（`<prefix>`）の削除。
3. 設定ディレクトリの削除（トークンと状態 DB が含まれます。残したいなら残す）。`install.py` が依存を入れた場合は、
   `/opt/agy-slack-bridge-chef` と Cinc Client（パッケージ名 `cinc`）も、不要なら削除します。ツールの導入を準備した場合は、
   `/etc/sudoers.d/agy-slack-bridge` と `/usr/local/sbin/agy-tool-install`（入れたツールは `/opt/agy-tools` など）も削除します。
4. agy の設定から、ブリッジが足したものを削除: `settings.json` の `deny`（インストール先・設定
   ディレクトリに関するもの）と各プロジェクトの `trustedWorkspaces`。
5. `~/.gemini/config/rules/` の `agent-safety-rules.md` と `tool-usage-rules.md`（リンク。以前のセットアップのままのプロジェクトは、`.agents/rules/` の同じ名前のリンクも）と、各プロジェクトの
   `permissionGrants` にあるブリッジ由来の許可。

## トラブルシュート

| 症状 | 確認すること |
|---|---|
| ボットが返事をしない（ログに `not reacting to`） | owner の指示か。チャンネルが非公開で、owner・アプリ・`allowed_bots` 以外がいないか。スコープ `channels:read` / `groups:read`（`tools/check_channels.py` で確かめる） |
| ボットが返事をしない | ボットがチャンネルに招待されているか。新しいメッセージに**メンション**を付けたか。チャンネル ID が `config.yaml` の `channels` にあるか。サービスが動いているか（`systemctl --user status …`）。ジャーナルのエラー。トークン（`env`）と、アプリのイベント購読・Socket Mode |
| 起動直後に終了する（`agy not found`） | `AGY_BIN` に `agy` の絶対パスを設定する。`PATH` が最小限の systemd では、素の `agy` は見つからない |
| Slack に `agy invocation failed` | ジャーナルを見る。`agy` が非ゼロで終了したときは、標準出力の末尾がログに残る。`agy` にログインできているか（ブリッジを動かすユーザーで `agy -p hi`） |
| `RESOURCE_EXHAUSTED` | モデルの利用枠切れ。`config.yaml` の `model` を別系統のモデルに変えて再起動する |
| 許可を求めるボタンが出る | 正常な動作。ボタンで答える。恒久的に必要なら、プロジェクトの許可ファイルに足す |
| 「隔離(bwrap)を用意できないため agy を実行しません」 | 表示された理由を確認する。`bwrap` の有無、`sandbox` に指定したパスの存在、`~/.gemini/antigravity-cli/settings.json` の有無（`install.py` が作る） |
| スレッドに「MCP を起動できないかもしれません」と出る | MCP の実行ファイルや設定、鍵を取るための認証情報（`~/.aws` など）が、チャンネルの `sandbox` から見えていない。管理チャンネルの `/agy-setup` で Google Drive 等を設定し直すと足される。手で書くなら `sandbox.ro` に足す（`actions.log` は `rw`） |
| agy の操作が「Read-only file system」で失敗する | 隔離の読み取り専用の場所への書き込み（[usage.md](usage.md) の「隔離(bwrap)と permission_mode」） |
| コミットが「検査ができません」で止まる | gitleaks が無い。`install.py --gitleaks-version X.Y.Z`、または手で `~/.local/bin/gitleaks` に入れる（[usage.md](usage.md) の「機密情報のコミット検査」） |
| 設定を変えたのに反映されない | ジャーナルに `config.yaml was changed but cannot be used` が無いか。`env` と `setup_command` は再起動が必要 |
| `/agy-setup` が反応しない | マニフェストにコマンドと `commands`・`groups:write` があり、再インストールしたか。コマンド名が `setup_command` と同じか。owner か。ジャーナル |
| 安全規則が効いていない | `<prefix>/tools/check_rules.py`（`--ask-agy` で、agy が読んでいるかまで確かめる）。置かれていなければ `install.py` を実行する。ルールファイルには frontmatter（`trigger: always_on`）が必要で、無いとエラーなしで無視される |
| Google の MCP ツール（`drive_*` など）が使えない | `install.py --with-google-sa-mcp` で google-sa-mcp を入れたか。プロジェクトの `.agents/mcp_config.json` に `google-sa-mcp` があるか（`setup_agy_project.py` の項目 7）。書き込みのツールは、毎回の承認が要る。MCP の設定の問題は、返信の「MCP の設定の一部を使えません」とジャーナルを見る |
| `setup_agy_project.py` が「インストールされていません」 | 先に `tools/install.py` を実行する |
| `setup_agy_project.py` が「対話形式のコマンドです」 | 端末（TTY）から実行する |
