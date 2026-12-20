"""エージェントの層の、共通の型。Slack のことも、特定のエージェントのことも知らない。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

# 許可の方式（エージェントの名前でなく、ブリッジの言葉）
MODE_ASK = "ask"                    # 編集も含めて、確認の多い方式（調べ直しの実行など）
MODE_ACCEPT_EDITS = "accept_edits"  # 普段の方式: ファイルの編集は確認せず、ほかは確認する
MODE_ALLOW_ALL = "allow_all"        # 確認しない（境界は、サンドボックス）

ALLOW, REJECT, CANCEL = "allow", "reject", "cancel"


class AgentError(RuntimeError):
    """エージェントが返したエラー、応答が無い、プロセスが落ちた、のいずれか。"""


class ModelUnavailable(AgentError):
    """指定のモデル（と effort）が、エージェントで使えない。"""


@dataclass(frozen=True)
class Capabilities:
    """バックエンドが何をできるか。ブリッジは、これを見て、画面や設定の項目を出す。"""
    separate_create: bool = False       # 会話を、開く前に作る必要がある（agy）。False なら open() が作る
    modes: tuple = (MODE_ASK, MODE_ACCEPT_EDITS, MODE_ALLOW_ALL)
    model_choice: bool = True
    effort_choice: bool = True
    mcp: bool = True
    permanent_grants: bool = True       # プロジェクトの設定に、恒久の許可を書ける


@dataclass(frozen=True)
class AuthSpec:
    """認証の記述。M4 は、ログイン済みのエージェントを使う（`login`）。API キーは M5。"""
    kinds: tuple = ("login",)


@dataclass
class OpenSpec:
    """エージェントの会話を開くための指定。"""
    project_id: str
    root: Path
    conversation_id: Optional[str]      # None なら、バックエンドが作る（Capabilities.separate_create が False のとき）
    mode: str
    model: Optional[str] = None
    effort: Optional[str] = None
    mcp_servers: list = field(default_factory=list)     # ACP の mcpServers の形
    wrap: Callable[[list], list] = lambda argv: argv    # 起動するコマンドを、サンドボックスで包む


# --- 正規化したイベント --------------------------------------------------------

@dataclass
class TextEvent:
    text: str


@dataclass
class ToolEvent:
    """ツールの呼び出しの、始まり、終わり、失敗。"""
    call_id: Optional[str]
    state: str                          # "started" | "completed" | "failed"
    describe: str = ""                  # 人に見せる要約（名前が分からないときは空）
    command: Optional[str] = None       # シェルのコマンド（同じコマンドが後で通ったかの照合用）
    output: object = None               # 終わったときの出力（そのまま）
    reason: str = ""                    # 失敗の理由
    benign: bool = False                # 失敗でも、何かが壊れたのではないもの（無いファイルを探した、など）
    blocked: bool = False               # 拒否ルールで禁止されている


@dataclass
class Permission:
    """エージェントが求めている許可。"""
    token: object                       # answer() に渡す。中身は、バックエンドだけが知る
    describe: str                       # 人に見せる要約
    detail: str = ""                    # 補足の中身（コマンドの全文など）
    remember_key: Optional[str] = None  # 会話単位の許可として覚えられる形（決まらなければ None）
    call_id: Optional[str] = None
    can_allow: bool = True
    can_reject: bool = True
    session_matches: bool = True        # このセッションへの要求か


@dataclass
class Closed:
    """エージェントのプロセスが終わった。"""


@dataclass
class PromptResult:
    stop_reason: Optional[str] = None
    error: Optional[str] = None
    busy: bool = False                  # 許可の回答を待っている最中で、まだ次の発言を渡せない


class AgentSession(ABC):
    """開いた会話 1 つ。`listener(event)` に、TextEvent / ToolEvent / Permission / Closed が、
    読み取りスレッドから届く。"""

    conversation_id: str

    @abstractmethod
    def send(self, text: str, done: Callable[[PromptResult], None]) -> None: ...

    @abstractmethod
    def answer(self, permission: Permission, decision: str) -> None:
        """decision は ALLOW / REJECT / CANCEL。"""

    @abstractmethod
    def cancel(self) -> None: ...

    @abstractmethod
    def set_mode(self, mode: str) -> None: ...

    @abstractmethod
    def kill(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def stderr_tail(self) -> str: ...


class AgentBackend(ABC):
    name: str
    capabilities: Capabilities
    auth: AuthSpec = AuthSpec()

    @abstractmethod
    def create_conversation(self, spec: OpenSpec) -> str:
        """会話を、開く前に作る（`separate_create` のバックエンド）。AgentError。"""

    @abstractmethod
    def open(self, spec: OpenSpec, listener: Callable) -> AgentSession: ...

    @abstractmethod
    def load_mcp_servers(self, root: Path) -> "tuple[list, list[str]]":
        """プロジェクトの MCP の設定を、渡す形にする。(渡す値, 使えなかったものの説明)"""

    @abstractmethod
    def conversation_dir(self, conversation_id: str) -> Optional[Path]:
        """その会話の作業用の置き場（図の画像や、生成物が置かれる）。無ければ None。"""


class AgentProjects(ABC):
    """セットアップ側の窓口: エージェントの、プロジェクトの登録簿と、プロジェクトごとの設定（恒久の許可など）。
    画面（Slack の対話）と、チャンネルの設定の書き込みは、エージェントに依らないので、ここには入れない。"""

    @abstractmethod
    def list_projects(self) -> list:
        """登録済みのプロジェクト（名前順）。{"id", "name", "folder"（無いこともある）, "json"}。"""

    @abstractmethod
    def find_project(self, folder: Path) -> Optional[Path]:
        """そのフォルダのプロジェクトの設定（`list_projects()` の "json"）。なければ None。"""

    @abstractmethod
    def folder_of(self, data: dict) -> Optional[Path]: ...

    @abstractmethod
    def register_project(self, folder: Path, report: Callable[[str], None]) -> None:
        """そのフォルダを、プロジェクトとして登録する。結果は、`find_project` で確かめる。"""

    @abstractmethod
    def allowed(self, project: Path) -> list:
        """恒久の許可（`remember_key` の形）の、今の一覧。"""

    @abstractmethod
    def add_allow(self, project: Path, entries: list, remove: list = ()) -> "tuple[list, list]":
        """恒久の許可を足し、`remove` を外す。(足したもの, 外したもの)。"""
