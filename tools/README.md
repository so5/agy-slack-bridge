# tools/ — インストールして使うツール群

Slack ブリッジ経由で動かす agy プロジェクトに共通の、安全規則・フックと、
それらをプロジェクトに設定するスクリプトです。**このリポジトリのチェックアウトから直接
使うのではなく、`install.py` で固定のインストール先に入れて使います**(理由は下記)。

| ファイル | 内容 |
|---|---|
| `install.py` | ブリッジ本体・`tools/`・venv をインストール先に入れる。設定ディレクトリのひな形も作る |
| `setup_agy_project.py` | agy プロジェクトの設定(対話式、冪等)。インストール先から実行する |
| `agy_settings.py` | agy の machine-wide な `settings.json` の読み書き(deny / trustedWorkspaces のみ)。install と setup が共有 |
| `bridge_config.py` | `config.yaml` / `env` を、コメントを残したまま書き換える部品 |
| `agent-safety-rules.md` | エージェント向けの行動規則(ブリッジ内部を調べない、拒否を迂回しない、など) |
| `hooks.json`, `hooks/script_integrity.py` | `run_command` の PreToolUse フック。恒久許可したスクリプトが、承認後にこっそり書き換えられていないかを検査する |
| `google_mcp_setup.py` | google-mcp(別リポジトリの MCP サーバー。Drive・ドキュメント・スプレッドシート・スライド)を、プロジェクトに登録するための部品(`setup_agy_project.py` が使う) |
| `cred_run.py` | 認証情報のプロファイル（`<設定ディレクトリ>/credentials/NAME.json`。環境変数の名前と値）をコマンドに渡す前置き。出力の中の値を `***` にする。`cred_profiles.py` が共通部分。README 3-5 と docs/permissions.md「認証情報」 |

## なぜインストールするのか

権限モデルを支える部品(フック、ポリシー、ブリッジ本体)が、エージェントの
書き込める場所(プロジェクトの中、git のチェックアウト)にあると、エージェントがそれらを
書き換えられてしまいます。そこで次のようにします。

- インストール先(既定 `~/.local/share/agy-slack-bridge`)と設定ディレクトリ
  (既定 `~/.config/agy-slack-bridge`)を、`install.py` が agy の
  `permissions.deny`(読み取り・書き込み)の対象にする。
- フックは、プロジェクトにコピーせず、インストール先のものを絶対パスで直接使う。
  プロジェクト内にスクリプトが無いので、プロジェクトごとの封印(seal)は要らない。
- ポリシー(カレンダー・メールの方針など)は、設定ディレクトリのプロファイルに置く。
- 恒久許可の seal(ブリッジが書く)とフックの実行履歴も、プロジェクトの中ではなく設定ディレクトリの
  `integrity/<プロジェクトのキー>/` に置く。

エージェントは同じ OS ユーザーで動くので、ユーザー所有のインストール先は deny ルールで
守るだけです。agy の `accept-edits` は、ワークスペース外への書き込みを既定では拒否しない
ことを実機で確認済みで、この `deny` が実質的に唯一の防壁です。最も堅くしたいときは、`--prefix /opt/agy-slack-bridge` のように root で
インストールします。

## 使い方

```sh
# 1. インストール(チェックアウトから。通常ユーザーで)
python3 tools/install.py [--prefix DIR] [--config-dir DIR] [--with-gdrive] [--with-google-mcp]

#    root で /opt に入れる場合
sudo python3 tools/install.py --prefix /opt/agy-slack-bridge [--with-gdrive]
python3 /opt/agy-slack-bridge/tools/install.py --prefix /opt/agy-slack-bridge --config-only
#    (--config-only はコードに触れず、通常ユーザーとして設定ディレクトリと settings.json だけ設定する)

# 2. プロジェクトの設定(端末から、人間が実行。インストール先のものを使う)
<prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py [<プロジェクトのパス>] \
    [--prefix <インストール先>] [--bridge-config-dir <設定ディレクトリ>]
```

`install.py` は最後に、続けて `setup_agy_project.py` を実行するか確認します(Y でそのまま実行、
N なら後で実行するコマンドを表示)。`--no-setup` で確認を省略できます。
`install.py` を再実行するとコードが入れ替わります(アップグレード)。インストール先に
自分で置いたファイルは消えます。設定ディレクトリの既存ファイルは上書きしません。
インストールしたファイルは 0444 です(事故防止であって防御ではありません)。チェックアウト自身を `--prefix` にはできません。

`setup_agy_project.py` は対話式のメニューです。最初にプロジェクトの一覧（と、新規作成・Slack トークン・終了）が出て、
プロジェクトを選ぶと、そのプロジェクトのメニュー（全部設定、ルールとフック、Slack チャンネル、Google、状態）が出ます。
`--all` を付けるとメニューを出さず全部を順に実行します。パスの質問はタブで補完できます。「全部設定」では、何度実行しても安全で、現在の値が既定値として表示されるので、
変更や修復も同じコマンドです(Enter: そのまま、`-`: 値を消す)。順に次を行います。

0. 対象の指定: パスを省略すると、agy に登録済みのプロジェクトの一覧から番号で選ぶか、
   新しいディレクトリのパスを入力する(既存のディレクトリを指定したときだけ上書きの確認がある。既存のプロジェクトは、そのディレクトリを使う。
   ディレクトリの無いプロジェクトは、チャンネルの対応づけだけ行う)。
1. ディレクトリの用意(無ければ作成)。git 管理は必須なので、git リポジトリでなければ `git init` する。
2. agy への登録(`agy --new-project -p hi` を、そのディレクトリで実行する。プロジェクト名は
   ディレクトリ名になる。モデルを 1 回呼ぶ)。
3. `~/.gemini/antigravity-cli/settings.json` の `trustedWorkspaces` に対象を追加し、安全規則の
   リンク(`.agents/rules/agent-safety-rules.md`)への書き込みの `deny` を足す
   (`.agents/rules/` の他のルールや `AGENTS.md` は編集できるまま)。`allow` はここには書かない。(インストール先・設定ディレクトリを守る machine-wide の
   `deny` と、グローバルの `hooks.json` へのフック登録は `install.py` が行う。)
   併せて、フックの状態ディレクトリ(`<設定ディレクトリ>/integrity/…`)を作る。
   以前のセットアップが置いたプロジェクトごとの `.agents/hooks.json` のフックは外す
   (グローバルのフックと二重に動くため)。
4. 対象の `.agents/rules/` に、安全規則へのシンボリックリンクを置く(`AGENTS.md` は触らない。
   エージェントが自由に編集してよい)。以前のセットアップが作った `.agents/` 直下のリンクと
   `AGENTS.md` の読み込み行は取り除く。`.gitignore` に `scratch/` を追記
   (scratch について何も書かれていない場合のみ)。
5. Slack チャンネルの対応づけ(`config.yaml` の `channels`。必須はチャンネル ID だけで、その後に「任意の項目を設定するか」を聞く):
   表示名、アイコン、モデル(`agy models` の一覧から選ぶ。起動時に裏で取得し、ブリッジの `/agy-model` と `<設定ディレクトリ>/models-cache.json` を共有(1時間))、effort、監視する設定ファイル、権限ボタンの統計。
   書き換えは該当エントリだけで、他のコメントや項目は残る(元のファイルは `config.yaml.bak`)。
6. 未設定なら `env` の Slack トークン。
7. (任意。必須の設定のあと)Google Drive・ドキュメント・スプレッドシート・スライド(MCP サーバー google-mcp。`install.py --with-google-mcp` で入れる)を使うか聞き
   (「順に全部」のときだけ)、使うなら、プロファイル名(agy のプロジェクト ID から自動で決まり、重ならない。他のプロジェクトのプロファイルがあれば、
   新規作成か、そのプロジェクトと同じサービスアカウントの共有かを選ぶ)で、プロファイル(`<google-mcp の設定ディレクトリ>/profiles/NAME.json`)を作る:
   サービスアカウントの JSON 鍵(`keys/NAME.sa.json`、0600 に取り込む)か、鍵を標準出力に出すコマンド。
   - プロジェクトの `.agents/mcp_config.json` に、MCP サーバー `google`(`google-mcp --profile NAME --workspace <プロジェクト>`。agy は MCP をプロジェクトの
     ディレクトリでは起動しないので、`--workspace` に絶対パスを書く)を登録する(他のサーバーは残す)。このファイルは、エージェントからは書けない(プロジェクトごとの deny)。
   - 読み取りのツール(`drive_list` `drive_search` `drive_meta` `drive_read` `drive_download` `drive_export_pdf` `drive_comments_list` `docs_read` `sheets_info` `sheets_read` `slides_read`)を、
     そのプロジェクト自身の `permissionGrants.allow` に `mcp(google/ツール)` として追加する。書き込みのツールは許可に入れず、毎回の承認。
   - アクセスの範囲は、サービスアカウントに共有したもの(閲覧者・コメント可・編集者)だけ。ブリッジに絞り込みの設定は無い。
   - エージェント向けのスキル `.agents/skills/google-drive/SKILL.md` を書く(書き込みは 1 つずつ承認を待つこと、マイドライブに新規作成できないことなど)。
     このスクリプトが作ったものでないファイルが既にあれば、置き換えるかを聞く(既定 N)。
     あわせて、常時読み込まれる短いルール `.agents/rules/skills-first.md` を作る(固定コマンドを 1 回に 1 つ、つながずに実行することと、操作の前にスキルを読むこと。
     このスクリプトが作ったスキルの一覧から作り直し、スキルが無くなれば削除する)。
   - 旧 Drive CLI(`gdrive_cli.py`。廃止)の許可・スキル・ルール(このスクリプトが作ったもの)があれば削除し、旧プロファイル(`<設定ディレクトリ>/gdrive/NAME.json`)の
     サービスアカウントの鍵を引き継ぐ(OAuth は引き継げない。許可フォルダ・有効なコマンドも引き継がない)。
   - プロファイルは 0600、置き場は 0700 で書く。
   - 設定済みのプロジェクトで項目 7 を選ぶと更新メニューが開く: 登録・許可・スキルを最新にする / 認証情報の入れ直し /
     別のプロファイルへの切り替え(専用に戻す・他のプロジェクトと共有) / このプロジェクトの Google 設定を外す。外す・切り替えで他のどのプロジェクトも
     使わなくなったプロファイルは、確認のうえ削除できる(既定は残す)。

設定を変えたあとは、ブリッジの再起動が必要な場合があります。

### マシン固有のファイル(任意)

`<設定ディレクトリ>/shared/` に次のファイルがあれば、プロジェクトの `.agents/rules/` に**コピー**します
(リンクにしないのは、設定ディレクトリをエージェントの `read_file` が `deny` で拒否していて、リンク先だと
エージェント自身が読めないため。`deny` は `allow` より優先で、一部だけ除外もできません。元を直したら、
再実行すると反映されます。コピーと違う内容になっている場合は、上書きするかを聞きます)。
マシンごと・運用者ごとの内容なので、このリポジトリには含みません。

- `local-tools.md` — このマシンで使えるツールの一覧

`.agents/rules/` のルールファイルには、先頭に frontmatter(`---` / `trigger: always_on` / `---`)が
必要です。無いと、エラーにならずに無視されます(実機で確認済み)。付けていないと
`setup_agy_project.py` が警告します。
`.agents/rules/` のルール(通常のファイル、シンボリックリンクとも)と、ファイル単位の
`write_file` の deny は、実機で動作を確認済みです。シェル(`rm` / `mv` など)による削除・移動は
deny の対象外で、通常の許可フローと、安全規則 9 で防ぎます。

## 許可の範囲について

ブリッジ自身は、どのプロジェクトにも共通で効く許可を作りません(`docs/permissions.md` 参照)。
このスクリプトも同じ方針で、`settings.json` に書くのは `deny` と `trustedWorkspaces`
(絶対パス指定で、プロジェクトを問わず共有して安全なもの)だけです。
`allow` は、対象プロジェクト自身の `permissionGrants` にしか書きません。

MCP の許可は `mcp(google/ツール名)` の形で、ツールごとに許可する(読み取りだけを恒久許可、書き込みは毎回の承認)。
プロファイル(`--profile`)は、プロジェクトの `.agents/mcp_config.json` の登録に固定され、エージェントは書き換えられない
(プロジェクトごとの deny)ので、別のプロジェクトのサービスアカウントを選べない。google-mcp のインストール先と設定ディレクトリ
(鍵・プロファイル)は、`install.py` が machine-wide の deny にする。アクセスの範囲は、サービスアカウントに共有したものだけ。

### Google カレンダー・メール

`tools/google_calendar.py`（`list` `search` `create` `update` `delete`）と `tools/google_mail.py`（`search` `read` `attachment` `draft-reply` `draft-new`。送信・削除はない）。インストール時に `--with-gdrive`（Google 系パッケージと、PDF 添付用の `pypdf`）が要ります。アカウントごとのプロファイル `<設定ディレクトリ>/google/NAME.json`（書式は [google-profile.md](google-profile.md)）にトークンと方針を置き、`--profile NAME` で選びます。`setup_agy_project.py` の項目 `10` が、プロファイル・許可・スキル（`.agents/skills/google-calendar`、`google-mail`）・案内のルール（`.agents/rules/skills-first.md`）を作ります。許可の分け方と限界は [docs/permissions.md](../docs/permissions.md) の「Google カレンダー・メール」。

### google-mcp を使うときの前提

- インストール時に `--with-google-mcp` を付けて、google-mcp を専用の venv(既定 `~/.local/share/google-mcp`)に入れる(private のリポジトリ。git の認証が要る。`--google-mcp-src` でローカルのディレクトリも指定できる)。
- 資格情報を取り出すコマンド(`aws`、`op` など)を使うときは、ブリッジを動かすユーザーで実行できること。
- サービスアカウントのメールアドレスに、対象のフォルダ・ファイルを共有しておく(閲覧者・コメント可・編集者)。
- 削除・共有設定の変更はツール自体がありません。マイドライブには、ファイルの新規作成とコピーができません(共有ドライブの中だけ)。

## フックについて

フックは、`install.py` が agy の **グローバルな `~/.gemini/config/hooks.json`** に一つだけ登録します
(`command` は、インストール先のフックの絶対パスに `--config-dir` を付けたもの。同じファイルの
他のフックは残します)。プロジェクトごとの `.agents/hooks.json` は使いません。`~/.gemini/config/`
は deny の対象なので、エージェントは書き換えられません。

フックが守るのは、`/agy-permissions add` で恒久許可した **プロジェクト内の** スクリプトです
(封印したハッシュと違えば拒否、git commit 必須)。封印(`permanent.json`)も、それ以外の
スクリプトの実行履歴(`hashes.json`)も、設定ディレクトリの
`integrity/<プロジェクトのキー>/` に置きます。キーはプロジェクトのルートの実パスのハッシュで、
`setup_agy_project.py` が、このディレクトリを作ったプロジェクトだけをフックの対象にします
(作っていないプロジェクトでは、フックは何もしません。グローバルなので、ユーザー自身の
対話的な agy の利用にも発火しますが、何もせずに素通りします)。インストール先のツールは
プロジェクトの外にあるので、封印の対象ではありません。

プロジェクトごとの `.agents/hooks.json` に `script-integrity` を残すと、フックが二重に動き、
先に実行履歴が更新されて検知が効かなくなります。`setup_agy_project.py` は、以前の
セットアップが置いたものを見つけたら外します。

## 共有ファイルを足したとき

`tools/` に置いたものは、`install.py` が丸ごと同期します。プロジェクトの `.agents/` に
リンクして `AGENTS.md` に読ませたいものは、`setup_agy_project.py` の
`AGENTS_MD_INCLUDES` と、リンクする処理に追記してください。
