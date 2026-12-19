# tools/ — インストールして使うツール群

Slack ブリッジ経由で動かす agy プロジェクトに共通の、安全規則と、
それらをプロジェクトに設定するスクリプトです。**このリポジトリのチェックアウトから直接
使うのではなく、`install.py` で固定のインストール先に入れて使います**(理由は下記)。

| ファイル | 内容 |
|---|---|
| `install.py` | ブリッジ本体・`tools/`・venv をインストール先に入れる。設定ディレクトリのひな形も作る |
| `setup_agy_project.py` | agy プロジェクトの設定(対話式、冪等)。インストール先から実行する。端末の質問とメニュー(と秘密の値の入力)を受け持つ |
| `setup_core.py` | 設定の処理の本体。質問や表示をしないので、端末以外(Slack からの設定)からも呼べる |
| `report.py` | 設定の処理の結果の行の出し先(端末に表示するか、呼び出し側が集めるか) |
| `agy_settings.py` | agy の machine-wide な `settings.json` の読み書き(deny / trustedWorkspaces のみ)。install と setup が共有 |
| `bridge_config.py` | `config.yaml` / `env` を、コメントを残したまま書き換える部品 |
| `agent-safety-rules.md` | エージェント向けの行動規則(ブリッジ内部を調べる、拒否を別の方法で回避する、などは事前に許可を取る)。`tool-usage-rules.md` とともに `~/.gemini/config/rules/` にリンクされる |
| `setup_slack.py` | 管理チャンネルの `/agy-setup`(画面と処理。`bridge.py` が使う)。`claim.py` は最初の登録のコード |
| `safe_files.py` | エージェントが書き換えられるディレクトリに、シンボリックリンクをたどらずに読み書きする部品 |
| `tool_catalog.py` | AI に使わせるツールの定義を読む(root の場所のもの) |
| `chef/` | root の場所に置くもの: レシピ、ツールの定義(`tool_catalog.json`)、専用コマンド(`agy_tool_install.py`)。インストール先には写さない |
| `install.sh.in` / `build_release.py` / `version.py` | リリースの `install.sh` とアーカイブを作る(GitHub のワークフロー `.github/workflows/release.yml` と手元で共用)、版の番号。版の系列はリポジトリ直下の `VERSION` |
| `manifest.py` | Slack アプリのマニフェストを、名前とコマンド名を指定して出力する |
| `deps.py` | 必須の OS の依存の確認と導入(`install.py` が使う)。版とチェックサムは `cinc_release.json`。root の場所の比較と更新もここ |
| `check_rules.py` | 共通ルールが置かれているか、agy が読んでいるか(`--ask-agy`)を確かめる |
| `agy_acp.py` | `agy acp`(Agent Client Protocol)のクライアントと、許可の要求・MCP の設定・モデル ID の変換(`bridge.py` が使う) |
| `access.py` | 利用者の制限(owner だけがいる非公開チャンネルでだけ反応する)の判定 |
| `run_log.py` | 実行中の操作の記録の表し方と、中断後に agy へ渡す定型の指示(`bridge.py` が使う) |
| `check_channels.py` | 設定したチャンネルが、その条件を満たすかを表示する(何も投稿しない) |
| `sandbox.py` | agy を bubblewrap の中で動かすための起動引数(`bridge.py` が使う)。内容は docs/usage.md の「隔離(bwrap)と permission_mode」 |
| `commit_check.py` | 機密情報のコミット検査。gitleaks の導入(`install.py`)と、git フック(`git-hooks/`)の配置(`setup_agy_project.py`)。版とチェックサムは `gitleaks_release.json`。内容は docs/usage.md の「機密情報のコミット検査」 |
| `google_sa_mcp_setup.py` | google-sa-mcp(別リポジトリの MCP サーバー。Drive・ドキュメント・スプレッドシート・スライド)を、プロジェクトに登録するための部品(`setup_agy_project.py` が使う) |
| `cred_run.py` | 認証情報のプロファイル（`<設定ディレクトリ>/credentials/NAME.json`。環境変数の名前と値）をコマンドに渡す前置き。出力の中の値を `***` にする。`cred_profiles.py` が共通部分。README 3-5 と docs/permissions.md「認証情報」 |

## なぜインストールするのか

権限モデルを支える部品(ポリシー、ブリッジ本体)が、エージェントの
書き込める場所(プロジェクトの中、git のチェックアウト)にあると、エージェントがそれらを
書き換えられてしまいます。そこで次のようにします。

- インストール先(既定 `~/.local/share/agy-slack-bridge`)と設定ディレクトリ
  (既定 `~/.config/agy-slack-bridge`)を、`install.py` が agy の
  `permissions.deny`(読み取り・書き込み)の対象にする。
- ポリシー(カレンダー・メールの方針など)は、設定ディレクトリのプロファイルに置く。

エージェントは同じ OS ユーザーで動きます。ブリッジ経由の agy は bwrap の中で動き、インストール先は読み取り専用、設定ディレクトリは見えません。加えて
`deny` ルールを足します(対話的に使う agy には、これだけが効きます)。最も堅くしたいときは、`--prefix /opt/agy-slack-bridge` のように root で
インストールします。

## リリース

`master` が更新されると(ドキュメントだけの変更を除く)、GitHub のワークフローがテストして、`v<VERSION>.<通し番号>` の
リリース(アーカイブと `install.sh`)を公開します。`feature/` ブランチでは、作るところまでです(公開しない)。
手元で試すには、`python3 tools/build_release.py --out <ディレクトリ>` で作り、表示されたコマンドで入れます。手元で作る版
(`<VERSION>.0.dev<コミット数>`)は、どのリリースよりも古い扱いです。

## 使い方

```sh
# 1. インストール(チェックアウトから。通常ユーザーで)
python3 tools/install.py [--prefix DIR] [--config-dir DIR] [--with-gdrive] [--with-google-sa-mcp]

#    root で /opt に入れる場合
sudo python3 tools/install.py --prefix /opt/agy-slack-bridge [--with-gdrive]
python3 /opt/agy-slack-bridge/tools/install.py --prefix /opt/agy-slack-bridge --config-only
#    (--config-only はコードに触れず、通常ユーザーとして設定ディレクトリと settings.json だけ設定する)

# 2. プロジェクトの設定(端末から、人間が実行。インストール先のものを使う)
<prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py [<プロジェクトのパス>] \
    [--prefix <インストール先>] [--bridge-config-dir <設定ディレクトリ>]
```

`install.py` は、端末ではインストール時に必須の設定(Slack のトークン、owner、プロジェクトの親ディレクトリ)のまだのものを聞き、
最後に、続けて `setup_agy_project.py` を実行するか確認します(Y でそのまま実行、
N なら後で実行するコマンドを表示)。`--no-setup` で確認を省略できます。
`install.py` を再実行するとコードが入れ替わります(アップグレード)。インストール先に
自分で置いたファイルは消えます。設定ディレクトリの既存ファイルは上書きしません。
インストールしたファイルは 0444 です(事故防止であって防御ではありません)。チェックアウト自身を `--prefix` にはできません。

`setup_agy_project.py` は対話式のメニューです。最初にプロジェクトの一覧（と、新規作成・Slack トークン・終了）が出て、
プロジェクトを選ぶと、そのプロジェクトのメニュー（全部設定、ルール、Slack チャンネル、Google、状態）が出ます。
`--all` を付けるとメニューを出さず全部を順に実行します。パスの質問はタブで補完できます。「全部設定」では、何度実行しても安全で、現在の値が既定値として表示されるので、
変更や修復も同じコマンドです(Enter: そのまま、`-`: 値を消す)。順に次を行います。

0. 対象の指定: パスを省略すると、agy に登録済みのプロジェクトの一覧から番号で選ぶか、
   新しいディレクトリのパスを入力する(既存のディレクトリを指定したときだけ上書きの確認がある。既存のプロジェクトは、そのディレクトリを使う。
   ディレクトリの無いプロジェクトは、チャンネルの対応づけだけ行う)。
1. ディレクトリの用意(無ければ作成)。git 管理は必須なので、git リポジトリでなければ `git init` する。
2. agy への登録(`agy --new-project -p hi` を、そのディレクトリで実行する。プロジェクト名は
   ディレクトリ名になる。モデルを 1 回呼ぶ)。
3. `~/.gemini/antigravity-cli/settings.json` の `trustedWorkspaces` に対象を追加し、
   `.agents/mcp_config.json`・`.agents/hooks.json` への書き込みの `deny` を足す
   (`.agents/rules/` のルールや `AGENTS.md` は編集できるまま)。`allow` はここには書かない。(インストール先・
   設定ディレクトリを守る machine-wide の `deny` は `install.py` が行う。)
   以前のセットアップが置いたプロジェクトごとの `.agents/hooks.json` の script-integrity フックは外す。
4. 共通ルールが `~/.gemini/config/rules/` に無ければリンクを置き、以前のセットアップがプロジェクトの
   `.agents/rules/` に張ったリンクを外す(agy は、プロジェクトの外を指すリンクを読まない)。`AGENTS.md` は触らない。
   以前のセットアップが作った `.agents/` 直下のリンクと `AGENTS.md` の読み込み行は取り除く。
   `.gitignore` に `scratch/` を追記(scratch について何も書かれていない場合のみ)。
5. Slack チャンネルの対応づけ(`config.yaml` の `channels`。必須はチャンネル ID だけで、その後に「任意の項目を設定するか」を聞く):
   表示名、アイコン、モデル(`agy models` の一覧から選ぶ。起動時に裏で取得し、`<設定ディレクトリ>/models-cache.json` にキャッシュ(1時間))、effort。
   書き換えは該当エントリだけで、他のコメントや項目は残る(元のファイルは `config.yaml.bak`)。
6. 未設定なら `env` の Slack トークン。
7. (任意。必須の設定のあと)Google Drive・ドキュメント・スプレッドシート・スライド(MCP サーバー google-sa-mcp。`install.py --with-google-sa-mcp` で入れる)を使うか聞き
   (「順に全部」のときだけ)、使うなら、プロファイル名(agy のプロジェクト ID から自動で決まり、重ならない。他のプロジェクトのプロファイルがあれば、
   新規作成か、そのプロジェクトと同じサービスアカウントの共有かを選ぶ)で、プロファイル(`<google-sa-mcp の設定ディレクトリ>/profiles/NAME.json`)を作る:
   サービスアカウントの JSON 鍵(`keys/NAME.sa.json`、0600 に取り込む)か、鍵を標準出力に出すコマンド。
   - プロジェクトの `.agents/mcp_config.json` に、MCP サーバー `google-sa-mcp`(`google-sa-mcp --profile NAME --workspace <プロジェクト>`。agy は MCP をプロジェクトの
     ディレクトリでは起動しないので、`--workspace` に絶対パスを書く)を登録する(他のサーバーは残す)。このファイルは、エージェントからは書けない(プロジェクトごとの deny)。
   - 読み取りのツール(`drive_list` `drive_search` `drive_meta` `drive_read` `drive_download` `drive_export_pdf` `drive_comments_list` `docs_read` `sheets_info` `sheets_read` `slides_read`)を、
     そのプロジェクト自身の `permissionGrants.allow` に `mcp(google-sa-mcp/ツール)` として追加する。書き込みのツールは許可に入れず、毎回の承認。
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
deny の対象外で、通常の許可フローと、安全規則 6 で扱います。

## 許可の範囲について

ブリッジ自身は、どのプロジェクトにも共通で効く許可を作りません(`docs/permissions.md` 参照)。
このスクリプトも同じ方針で、`settings.json` に書くのは `deny` と `trustedWorkspaces`
(絶対パス指定で、プロジェクトを問わず共有して安全なもの)だけです。
`allow` は、対象プロジェクト自身の `permissionGrants` にしか書きません。

MCP の許可は `mcp(google-sa-mcp/ツール名)` の形で、ツールごとに許可する(読み取りだけを恒久許可、書き込みは毎回の承認)。 ブリッジ経由（ACP）では、agy が設定ファイルのキーと同じ名前を別名に変えるため、渡す名前に `-acp` を付けます。許可は `mcp(google-sa-mcp/ツール名)`（agy を直接使うとき）と `mcp(google-sa-mcp-acp/ツール名)`（ブリッジ経由）の両方を書きます。人に見せる表示では、`-acp` を取ります。
プロファイル(`--profile`)は、プロジェクトの `.agents/mcp_config.json` の登録に固定され、エージェントは書き換えられない
(プロジェクトごとの deny)ので、別のプロジェクトのサービスアカウントを選べない。google-sa-mcp のインストール先と設定ディレクトリ
(鍵・プロファイル)は、`install.py` が machine-wide の deny にする。アクセスの範囲は、サービスアカウントに共有したものだけ。

### Google カレンダー・メール

`tools/google_calendar.py`（`list` `search` `create` `update` `delete`）と `tools/google_mail.py`（`search` `read` `attachment` `draft-reply` `draft-new`。送信・削除はない）。インストール時に `--with-gdrive`（Google 系パッケージと、PDF 添付用の `pypdf`）が要ります。アカウントごとのプロファイル `<設定ディレクトリ>/google/NAME.json`（書式は [google-profile.md](google-profile.md)）にトークンと方針を置き、`--profile NAME` で選びます。`setup_agy_project.py` の項目 `10` が、プロファイル・許可・スキル（`.agents/skills/google-calendar`、`google-mail`）・案内のルール（`.agents/rules/skills-first.md`）を作ります。許可の分け方と限界は [docs/permissions.md](../docs/permissions.md) の「Google カレンダー・メール」。

### google-sa-mcp を使うときの前提

- インストール時に `--with-google-sa-mcp` を付けて、google-sa-mcp を専用の venv(既定 `~/.local/share/google-sa-mcp`)に入れる(`--google-sa-mcp-src` でローカルのディレクトリも指定できる)。
- 資格情報を取り出すコマンド(`aws`、`op` など)を使うときは、ブリッジを動かすユーザーで実行できること。
- サービスアカウントのメールアドレスに、対象のフォルダ・ファイルを共有しておく(閲覧者・コメント可・編集者)。
- 削除・共有設定の変更はツール自体がありません。マイドライブには、ファイルの新規作成とコピーができません(共有ドライブの中だけ)。

## 共有ファイルを足したとき

`tools/` に置いたものは、`install.py` が丸ごと同期します。全プロジェクトの agy に読ませるルールを足すときは、
`agy_settings.py` の `SHARED_RULES` に追加してください(frontmatter と、末尾の確認用の合言葉の行が要ります)。
プロジェクトの `.agents/rules/` に置くものは、リンクではなくコピーにします(agy は、プロジェクトの外を指す
リンクをルールとして読みません)。
