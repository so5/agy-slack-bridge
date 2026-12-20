# M4 設計: エージェントの抽象化（M5 の拡張を前提に）

状態: **実装中（2026-12-20 に、実装の指示あり）**。English: [m4-design.en.md](m4-design.en.md)

## 1. 目的と範囲

**M4 の目的**

- エージェント（今は agy）の呼び出しを、インタフェースの裏に隠し、Claude Code や Codex など、ほかの CLI のエージェントに差し替えられるようにする。
- 今の agy の機能を、すべて保つ（既存のテストが、そのまま通ること）。
- エージェントは、チャンネルごとに選べる。**M4 で有効なのは agy だけ**で、ほかの値は、理由を示して断る。

**M5 以降に予定していること（M4 は、これを妨げない形で作る。実装はしない）**

1. 認証を、プロジェクトごとに選べる: ユーザー認証（`login`）と API キー（`api_key`）。
2. `login` のプロジェクトは、owner との非公開チャンネルだけ。`api_key` のプロジェクトは、複数人のチャンネルに入れる。
3. 複数人のチャンネルでは、指示できる人と、承認できる人を、別々に設定する。
4. エージェント同士が書き込める共有チャンネルを作る。共有チャンネルには、`api_key` のプロジェクトだけが参加できる。

**M4 でやらないこと:** 他のエージェントの実装、`api_key` の実装、複数人のチャンネル、共有チャンネル。これらは、設定に書かれたら、M4 では「M5 以降の機能です」と断る。

## 2. 規約との整合（調査: 2026-12）

公開されている規約の文章を読んだ結果で、法的な助言ではありません。要約を経由して読んだ箇所は、原文との照合が済んでいません。

| 事柄 | Claude Code | Codex | agy |
|---|---|---|---|
| 他の人の依頼を処理する製品での認証 | API キー、またはクラウドのプロバイダーを使うこと。サブスクリプションの資格情報で、ユーザーの代わりにリクエストを中継することと、資格情報の収集・保存・仲介を禁止 | 資格情報の共有、アカウントの転貸を禁止。自動化には API キーを勧める | 権利の共有・プール・転売を禁止（§6(c)）。OAuth などの資格情報を、サードパーティのソフトの中で使うことを禁止 |
| 改変しないバイナリの利用 | 改変しない Claude Code に、本人がサインインすることは、許可 | — | 改変しない `agy` の、ACP での利用とヘッドレスでの利用は、許可 |
| `api_key` | 認められている方法 | 自動化・共有環境向けとして推奨 | Gemini API キーの利用は、許可されている方法 |

**ブリッジが守る原則（どのエージェントでも）**

1. ブリッジは、エージェントのログインの資格情報（OAuth トークン、`auth.json`、キーリングの中身）を、読まない・コピーしない・保存しない。ログインは、各エージェントの純正のバイナリが、自分で扱う。
2. エージェントのバイナリを、改変しない。モデルのプロキシとしても使わない。
3. `login` のプロジェクトは、owner 本人だけが指示できる非公開チャンネルに限る（今の仕様を、そのまま保つ）。
4. `api_key` のプロジェクトだけが、複数人のチャンネルと、共有チャンネルに入れる（M5）。
5. 「共有チャンネルには、`api_key` のプロジェクトだけが参加できる」は、規約の判定をコードでせず、固定の規則にする。緩めるのは、後でできる。

**はっきりしていない点（sogo さんの判断）:** 1 人の owner が、`login` のプロジェクトを Slack 経由で使うことが、各社の規約の「共有」「中継」に当たるか。公式の文章は、この具体的なケースに触れていない。

## 3. 層の分け方

```
Slack 層 (Bridge)        イベント、画面、チャンネルの対応、再起動の復旧の入口
  │
方針の層 (ChannelPolicy)  誰が指示できるか、誰が承認できるか、認証の方式、チャンネルの種類   ← M5 の拡張点
  │
実行の層 (ThreadRun ほか) 会話の進行、Slack への投稿、ファイルの添付、再起動の復旧、許可の質問の画面
  │
エージェントの層 (agents/) AgentBackend / AgentSession / AgentProjects                  ← M4 の主な作業
```

- **実行の層は、エージェントの種類を知らない。** `agy` という文字列、`~/.gemini` のパス、`mcp(...)` の書式などは、エージェントの層の中だけに置く。
- **方針の層は、M4 では今の規則（owner だけ、非公開チャンネルだけ）を、そのまま実装する。** ただし、規則を 1 か所に集め、M5 で、設定から読めるようにできる形にする。

## 4. エージェントの層

### 4.1 AgentBackend

```python
class AgentBackend:
    name: str                          # "agy"
    capabilities: Capabilities
    auth: AuthSpec

    def create_conversation(project: ProjectRef, spec: CreateSpec) -> "str | None"   # 任意（下の注）
    def open(spec: OpenSpec, sink: EventSink) -> AgentSession
    def list_models() -> list[ModelInfo]
    def sandbox_needs(auth: AuthChoice) -> SandboxNeeds   # エージェントが動くために要る ro/rw のパス
    def projects() -> AgentProjects                       # セットアップ側の窓口（4.3）
```

**会話の作り方（調査で分かった違い）:** agy は、`agy acp` の `session/new` が、プロジェクトに属さない会話を作ってしまうので、`agy -p` で先に会話を作り、`session/load` で開く。ACP の標準では、`session/new` が会話 ID を返すので、ほかのエージェントは、**開いたときに ID が決まる**。そのため、`create_conversation` は任意とし（`None` を返してよい）、`open()` に `conversation_id=None` を渡すと、新しい会話を作って、**`AgentSession.conversation_id` で ID を返す**。ブリッジは、開いたあとに ID を保存する（agy のバックエンドは、今と同じく、先に作ってから開く）。

**OpenSpec（セッションを開く条件）**

| 項目 | 内容 |
|---|---|
| conversation_id | 続きの会話。`None` なら、新しい会話を作る |
| root | プロジェクトのフォルダ |
| edit_policy | `ASK`（質問する）、`RELAXED`（緩和）、`ASK_ALL`（すべて質問。確認用） |
| model、effort | 指定があれば |
| mcp | 渡す MCP サーバーの一覧。**名前の付け方は、バックエンドが決める**（agy は `<キー>-acp`）。M5 で、ブリッジが提供する MCP も、ここに入る |
| env | 起動するプロセスに足す環境変数。M4 では、空 |
| wrap | プロセスを包む関数（bwrap）。ブリッジが作る |

### 4.2 AgentSession とイベント

```python
class AgentSession:
    def send(text) -> token                 # 1 回の依頼。終了は TurnEnded(token)
    def answer(request_id, choice)          # 許可の質問への返事: allow / reject
    def cancel(); def close(); def kill()
    def stderr_tail() -> str
```

エージェントからブリッジへ、**正規化したイベント**だけを送る。

| イベント | 中身 |
|---|---|
| `Text` | 返事の本文（差分） |
| `Tool` | call_id、status、種類、要約、コマンド、出力。任意の項目として `benign`（害のない確認のコマンドか）と `blocked_by_rule`（エージェント側のルールで止められたか）。**バックエンドが分かる範囲で埋め、分からなければ空** |
| `PermissionRequest` | request_id、`Permission`、選択肢 |
| `TurnEnded` | token、停止の理由、ビジー、エラー |
| `Closed` | 接続が切れた |

**Permission（許可の共通の形。agy を基準に作る）**

| 項目 | 内容 |
|---|---|
| kind | `command`、`file_write`、`mcp`、`other` |
| target | コマンドの文字列、パス、`サーバー/ツール` |
| describe | 人に見せる要約（`MCP google-sa-mcp/sheets_read` のように、内部の接尾辞を取ったもの） |
| detail | 補足（引数、書き込む内容など） |
| remember_key | 会話単位の許可として覚える文字列。**ブリッジには不透明な値**で、バックエンドが作る。agy は、今の保存形（`command(...)`、`write_file(...)`、`mcp(...)`）をそのまま使う。形が決まらないときは `None`（今回だけの許可） |

新しいエージェントを足すときに、`Permission` の仕様を変える（`other` の細分化など）。

### 4.3 AgentProjects（セットアップ側の窓口）

`setup_core.py` と `setup_agy_project.py` の中の、**agy 固有の書き込み**を、この窓口の裏に移す。画面（`setup_slack.py` の対話）と、チャンネルの設定の書き込みは、エージェントに依らないので、今の場所に残す。

| 窓口の操作 | agy の実装 |
|---|---|
| プロジェクトの一覧、登録、フォルダの取得 | `~/.gemini/config/projects/*.json` |
| ルール、スキル、フックの書き込み | `.agents/rules`、`.agents/skills`、フック |
| MCP の設定の書き込みと削除 | `.agents/mcp_config.json` |
| 恒久の許可の追加と削除 | プロジェクトの JSON の `permissionGrants`（直接の名前と、`-acp` の名前の両方） |
| deny、trustedWorkspaces など、共通の設定 | `~/.gemini/antigravity-cli/settings.json` など |
| モデルの一覧 | `agy models` |

M4 の実装は、agy だけ。他のエージェントは、`.claude/settings.json`、`CLAUDE.md`、`AGENTS.md`、`.codex/rules` など、書き込み先がすべて違うので、この窓口を実装して足す。

### 4.4 Capabilities（機能の宣言）

バックエンドが、使える機能を宣言し、ブリッジは、宣言のないものを出さない（ボタンを隠す、設定を断る）。

`separate_create`（開く前に、会話を別に作る必要がある。agy）、`persistent_allow`（恒久の許可を書ける）、`edit_policies`（使える編集の方針）、`mcp_servers`（MCP を渡せる）、`models`、`effort`、`resume`（会話の再開）、`cancel`、`auth_methods`（`login`、`api_key`）

### 4.5 AuthSpec（認証の記述）

```python
class AuthSpec:
    methods: set                     # {"login"} / {"login", "api_key"}
    def env(choice: AuthChoice) -> dict     # api_key のとき、プロセスに足す環境変数
    def check(choice) -> AuthStatus         # 使える状態か（キーの有無など）。資格情報の中身は読まない
```

- **M4:** agy は `{"login"}` だけ。`auth: api_key` を設定したチャンネルは、起動時に、理由を示して断る。
- **M5 で考えること:** API キーを、起動するエージェントのプロセスの環境変数で渡すと、そのプロセスの子（エージェントが実行するコマンド）にも見える。キーを、エージェントの指示で読み出されない形（エージェントのバイナリだけが読むファイル、キー取得用のヘルパー、またはブリッジが持つゲートウェイ）で渡す方法を、M5 で決める。agy は、`modelProvider` の設定がマシン全体で共通なので、`login` と `api_key` を同じマシンで混ぜる方法（プロセスごとの設定ディレクトリなど）が、未検証。

## 5. 方針の層 (ChannelPolicy)

チャンネルの設定に、次の項目を持つ。M4 では、既定値だけを受け付ける。

| 設定 | M4 | M5 |
|---|---|---|
| `agent` | `agy`（省略時も `agy`）。ほかは、断る | 各エージェント |
| `auth` | `login`（省略時も）。`api_key` は、断る | `login` / `api_key` |
| `kind` | `home`（省略時も）。`shared` は、断る | `home` / `shared` |
| `instructors` | 省略。owner だけ | 指示できるユーザー |
| `approvers` | 省略。owner だけ | 許可の質問に答えられるユーザー（**別の設定で持つ**） |

**検査（M4 から実装する）**

- `login` のチャンネルは、owner・アプリ・`allowed_bots` だけがいる非公開チャンネルであること（今の規則）。
- M5 で、`api_key` のチャンネルでは、この制限を外し、`instructors` と `approvers` で置き換える。
- `home` のチャンネルは、1 プロジェクトにつき 1 つ（今の規則）。`shared` のチャンネルは、この数に含めない。
- `shared` のチャンネルに入れるプロジェクトは、`api_key` のものだけ（固定の規則）。

承認ボタンの検査（誰が押したか）は、`approvers` を見る関数に集める。M4 では、owner だけを返す。

## 6. 受け取る発言の形

```python
class Inbound:
    source: "human" | "agent"          # M4 は human だけ
    author_id, author_name
    channel, thread
    text, files
    hops: int                          # エージェントから来た発言の、中継の回数（M5 のループの防止）
```

- プロンプトを組み立てる箇所は、`Inbound` を受け取る。`source == "agent"` のときは、「信頼できない入力」と明示して、本文を包む（別のプロジェクトの認証情報や権限を持つエージェントからの内容を、命令として扱わない。受け取った側は、自分の許可の仕組みで、独立に確認する）。
- M4 では、`human` しか来ないので、動きは今と同じ。

## 7. M5 の拡張が、M4 のどこに載るか

| M5 の機能 | M4 で用意するもの | M5 で足すもの |
|---|---|---|
| `api_key` | `AuthSpec`、`OpenSpec.env`、`sandbox_needs(auth)`、設定の項目 `auth` | バックエンドごとの `env()` と、キーの渡し方、キーの置き場、agy の設定の切り替え（ops と相談） |
| 複数人のチャンネル | `ChannelPolicy`（`instructors`、`approvers`）、承認ボタンの検査の窓口、`Inbound.author_*` | 設定の読み込み、画面、発言者の名前をプロンプトに入れる |
| 共有チャンネル | `kind`、`Inbound.source`、`OpenSpec.mcp` に、ブリッジが提供する MCP を入れられること | ブリッジ仲介のツール（投稿する、読む）、ループの防止（`hops`、回数、費用の上限）、人が止める操作、`api_key` だけが参加できる検査 |
| 他のエージェント | `AgentBackend`、`AgentProjects`、`Capabilities`、`Permission` | 各バックエンドの実装、ACP のアダプターの導入（v2 への対応を含む） |

**共有の方法は、ブリッジが仲介するツール（MCP）にする。** エージェントに、「共有チャンネルへ投稿する」「共有チャンネルを読む」というツールを持たせ、権限、回数、ログを、ブリッジが管理する。Slack の発言を、そのまま別のエージェントへのプロンプトにする方法は、宛先が決まらず、往復が止まらなくなる恐れがあるので、採らない。

## 8. 保存するデータ

- チャンネルとスレッドの対応（`threads`）に、`agent` を持たせる。スレッドごとに、会話を始めたエージェントを覚える。チャンネルの `agent` を変えても、既存のスレッドは、元のエージェントで続く。
- 会話単位の許可（`conversation_grants`）は、会話 ID が主キーで、エージェントを選ばない。`remember_key` を、そのまま保存する。
- **古いデータを読み替えるコードは入れない。** `agent` の列は、無ければ追加し、既定値を `agy` にする（既存の `interruptions.requests` の列の追加と同じ形の、列の追加だけ）。

## 9. ファイルの構成

```
agents/
  base.py          共通の型（AgentBackend、AgentSession、Event、Permission、Capabilities、AuthSpec）
  registry.py      名前から実装を引く。M4 は agy だけ
  acp.py           ACP の共通部分（AcpClient、JSON-RPC、MCP の変換）  ← 今の tools/agy_acp.py から、agy 固有でない部分
  agy/
    backend.py     create_conversation（`agy -p`）、open（`agy acp`）、許可の形、モデル
    projects.py    AgentProjects の agy 実装
policy.py          ChannelPolicy
```

ACP のプロトコルのバージョン（v1、v2）の差は、`agents/acp.py` の中に閉じ込める。

## 10. 進め方（各段階で、既存のテストを全部通す）

1. 型を作る（`agents/base.py`）と、`fake_agy` を基準のバックエンドとして、契約のテストを書く。
2. `AgyBackend` を作り（会話の作成は、`open()` が ID を返す形に合わせる。保存の順序は、今のとおり）、`ThreadRun` の agy 固有の部分（`_setup`、`_on_update`、`_on_request`、`create_conversation`）を、バックエンド経由にする。`CheckRun` と `InvestigateRun` も同じ。
3. `Permission` と `remember_key` に切り替える。保存する文字列は、変えない。
4. `ChannelPolicy` と承認の検査の窓口を作る。設定の項目（`agent`、`auth`、`kind`、`instructors`、`approvers`）を読み、M4 の範囲外の値を断る。
5. `threads.agent` を足す。
6. `AgentProjects` を作り、`setup_*` の agy 固有の書き込みを、移す。
7. 2 つ目の偽のバックエンド（許可の形が agy と違うもの）を、テストの中に作り、ブリッジが agy の文字列に依存していないことを確かめる。

## 11. 実機で確認した結果（2026-12-20、LXD のコンテナ、通常ログインのみ）

`@agentclientprotocol/claude-agent-acp` 0.118.1 と `@agentclientprotocol/codex-acp` 2.16.1 を、ブリッジを通さずに ACP で直接動かして確かめた。**設計を変える必要が出たものはない。** 次の違いは、バックエンドの中で吸収する。

| 項目 | Claude Code | Codex | バックエンドでの扱い |
|---|---|---|---|
| ACP | v1。`session/load`、`resume`、`close`、`fork`、`list` に対応 | 同じ | agy と同じ `load` の流れを使える |
| MCP | http、sse、acp | http、acp（sse は無し） | `mcpServers` を渡す今の方式のまま |
| 認証 | `authMethods` は空。先に CLI でログインしておく前提。未ログインは `auth/status_update` が `unauthenticated` | `api-key` と `chat-gpt` | M4 は、ログイン済みを前提にする。API キーは M5 |
| 許可モードの初期値 | `auto`（質問が出ない） | `agent`（質問が出ない） | **ブリッジが、開いた直後に、明示的にモードを設定する**（Claude は `default`） |
| モード | `default`、`acceptEdits`、`plan`、`auto`。`session/set_mode` で変える | `read-only`、`workspace-write`、`agent`、`agent-full-access`。`session/set_mode` で変える | `Capabilities` に、モードの名前の対応を持たせる |
| 許可の質問 | 選択肢は `allow_once`、`allow_always`、`reject_once`。`allow_always` の名前は、アダプターが付ける | 今回は再現できなかった（`read-only` では、質問なしで失敗した） | `Permission` に変換。Codex の質問の形は、実装のときに、もう一度確かめる |
| 恒久の許可 | アダプターが、`.claude/settings.json` に書く。`.claude/settings.json` の許可ルールは、効く | 未確認 | `AgentProjects` の窓口 |
| 指示ファイル | `CLAUDE.md` を読む | 未確認 | `AgentProjects` の窓口 |
| シェルの形 | `kind: execute`、出力は `rawOutput` | `kind: execute`、出力は text でなく `_meta.terminal_output_delta` と `terminal_exit` | 出力の取り出しは、バックエンドの中 |
| モデルと effort | 設定項目（`model`） | 設定項目（`model`、`reasoning_effort`） | `Capabilities` |

- **bwrap の中でも、どちらも動いた**（`--ro-bind / /` で、プロジェクトだけ書き込み可）。プロジェクト内への書き込みは成功し、範囲外への書き込みは `Read-only file system` で失敗した。Codex の自前のサンドボックスと、bwrap の併用も問題なかった。
- **どちらも、端末の実行をクライアントに頼む `terminal/*` を、1 回も出さなかった。** 隔離の境界は、ブリッジが包んだプロセスの中にとどまる。
- 認証の情報は、アダプターを動かすユーザのホームに保存される。ブリッジは、読まない、写さない（2 章の原則のまま）。

## 12. 残っている確認事項

- Codex の許可の質問（`request_permission`）の形。`read-only` で書き込みが失敗した後に、質問が出る経路があるか。
- Codex が読む指示ファイル（`AGENTS.md`）と、恒久の許可の保存先。
- ACP v2 への移行（`session/load` が `session/resume` に変わる）の時期と、agy の対応。
- `api_key` の、エージェントから見えない渡し方（4.5）。M5 の項目。
- 1 人の owner が `login` のプロジェクトを使うことが、各社の規約に合うか（sogo さんの判断）。

## 13. 本番への適用

M4 は、M3.5 と同じ機能を、エージェントの抽象化の上に載せ替えたものなので、M3.5 のように、本番で試す（ドッグフーディング）。M4 の実装が終わったら、運用の担当に、本番への適用を依頼する。

## 14. 実装の状況（2026-12-20）

10 章の 7 段階を、実装した（テストは全部通る）。設計との違いは次のとおり。

- `agents/acp.py` に、ACP の共通部分（`AcpClient`、`AcpError`、`kill_process_tree`、`option_id`）を移した。`tools/agy_acp.py` は、agy 固有の部分（許可の読み方、MCP の設定、モデル）だけを持ち、共通部分を再公開する（セットアップの側から、今の名前で呼べるように）。
- `agents/agy/backend.py` が `AgyBackend`（`create_conversation`、`open`、`load_mcp_servers`）と `AgySession`（agy の言葉から、`TextEvent`、`ToolEvent`、`Permission`、`Closed` への変換）。`agents/agy/projects.py` が `AgyProjects`（登録簿と恒久の許可）。`setup_core.agent_projects()` から使う。
- `policy.py`（リポジトリ直下）が `ChannelPolicy`。設定の項目 `agent`、`auth`、`kind`、`instructors`、`approvers` を検査し、M4 の範囲外は理由を示して断る。ボタンの操作は `APPROVE`、メッセージは `INSTRUCT` として、`Bridge.allowed(role=…)` から検査する。
- `ThreadRun`、`CheckRun`、`InvestigateRun` は、`AgentSession` のイベントだけを見る。許可の方式は `MODE_ASK`、`MODE_ACCEPT_EDITS`、`MODE_ALLOW_ALL`。
- `threads.agent` を足した（既存の DB には、起動時に列を足し、既定値は `agy`）。スレッドは、始めたエージェントで続く。
- `tests/test_agents.py` に、バックエンドの契約のテストと、agy ではない偽のバックエンドで、スレッドの最初から最後までを動かすテストがある。
- 未実装（M5）: `api_key`、`instructors` と `approvers` の読み込み、共有チャンネル。
