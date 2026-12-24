"""google-sa-mcp(Drive / Docs / Sheets / Slides の MCP サーバー。別リポジトリ so5/google-sa-mcp)を、
agy プロジェクトに登録するための部品。setup_agy_project.py が使う。

- プロジェクトの `.agents/mcp_config.json` に、サーバー(名前 SERVER_NAME)を 1 つ登録する。
  起動は `<google-sa-mcp のインストール先>/.venv/bin/google-sa-mcp --profile NAME --workspace <プロジェクト>`。
  agy は MCP をプロジェクトのディレクトリでは起動しない(agy 自身のカレントディレクトリ)ので、
  --workspace に絶対パスを明示する。このファイルは、エージェントが書けない(project_deny_rules)。
- プロファイルと鍵は google-sa-mcp の設定ディレクトリ(既定 ~/.config/google-sa-mcp)に置く。エージェントは
  読み書きできない(install.py が deny を足す)。形式は google-sa-mcp の docs/design.md。
- 読み取りのツールだけを、プロジェクトの permissionGrants に許可として入れる(`mcp(サーバー/ツール)`)。
  書き込みのツールは、毎回の承認。
- 境界は Google ドライブの共有(サービスアカウントに共有したものだけが見える)。ブリッジは、
  コマンドや許可フォルダの絞り込みを持たない。
"""
import json
import os
import re
from pathlib import Path

import agy_acp
import agy_settings
import safe_files

SERVER_NAME = "google-sa-mcp"
MCP_CONFIG_RELPATH = Path(".agents") / "mcp_config.json"
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# 承認なしで使えるツール(読み取り。ファイルのダウンロードと PDF は、プロジェクトの scratch/gdrive/ に保存するだけ)。
READ_TOOLS = ("drive_list", "drive_search", "drive_meta", "drive_read", "drive_download", "drive_export_pdf",
              "drive_comments_list", "docs_read", "sheets_info", "sheets_read", "slides_read")
# 毎回の承認が要るツール(書き込み。許可リストに入れない)。
WRITE_TOOLS = ("drive_comment_add", "drive_comment_reply", "drive_comment_resolve", "drive_mkdir", "drive_rename",
               "drive_move", "drive_copy", "drive_upload", "drive_update", "docs_replace_text", "docs_batch_update",
               "docs_create", "sheets_write", "sheets_append", "sheets_batch_update", "sheets_create",
               "slides_replace_text", "slides_batch_update", "slides_create")


def mcp_home() -> Path:
    return agy_settings.google_sa_mcp_dirs()[0]


def mcp_config_dir() -> Path:
    return agy_settings.google_sa_mcp_dirs()[1]


def binary() -> Path:
    return mcp_home() / ".venv" / "bin" / "google-sa-mcp"


def server_names() -> tuple:
    """許可に書くサーバー名: agy を直接使うとき(設定ファイルのキー)と、ブリッジ経由(ACP で渡す名前)。"""
    return SERVER_NAME, agy_acp.acp_server_name(SERVER_NAME)


def allow_entries() -> list:
    return [f"mcp({name}/{t})" for name in server_names() for t in READ_TOOLS]


def server_entry(profile: str, workspace: Path) -> dict:
    entry = {"command": str(binary()), "args": ["--profile", profile, "--workspace", str(workspace)]}
    default_config = Path.home() / ".config" / "google-sa-mcp"
    if mcp_config_dir() != default_config:
        entry["env"] = {"GOOGLE_SA_MCP_CONFIG_DIR": str(mcp_config_dir())}
    return entry


# --- .agents/mcp_config.json ---------------------------------------------------

def read_mcp_config(target_dir: Path) -> dict:
    path = target_dir / MCP_CONFIG_RELPATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def current_profile(target_dir: "Path | None") -> "str | None":
    """このプロジェクトの google サーバーの --profile。登録が無ければ None。"""
    if target_dir is None:
        return None
    server = (read_mcp_config(target_dir).get("mcpServers") or {}).get(SERVER_NAME)
    args = (server or {}).get("args") if isinstance(server, dict) else None
    if isinstance(args, list) and "--profile" in args and args.index("--profile") + 1 < len(args):
        return str(args[args.index("--profile") + 1])
    return None


def _save_mcp_config(target_dir: Path, data: dict) -> None:
    # プロジェクトの中は、リンクをたどらずに書く(safe_files)
    safe_files.write(target_dir, MCP_CONFIG_RELPATH, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def register(target_dir: Path, profile: str) -> bool:
    """google サーバーを登録(他のサーバーは残す)。書き換えたら True。"""
    data = read_mcp_config(target_dir)
    servers = data.setdefault("mcpServers", {})
    entry = server_entry(profile, target_dir)
    if servers.get(SERVER_NAME) == entry:
        return False
    servers[SERVER_NAME] = entry
    _save_mcp_config(target_dir, data)
    return True


def unregister(target_dir: Path) -> bool:
    data = read_mcp_config(target_dir)
    servers = data.get("mcpServers") or {}
    if SERVER_NAME not in servers:
        return False
    del servers[SERVER_NAME]
    _save_mcp_config(target_dir, data)
    return True


def sandbox_needs(profile: str) -> "dict[str, list[Path]]":
    """チャンネルの隔離(sandbox)の中で動かすために要る、読み取り(ro)と書き込み(rw)の場所。隔離はホームを空に
    するので、実行ファイル(venv)、プロファイル、鍵を取るコマンドが使う認証情報(`aws` なら ~/.aws。
    プロファイルの credentials.paths があればそれも)が見えないと、MCP が起動しない。存在しない場所は入れない
    (bwrap が起動できなくなる)。書き込みは、操作の記録 actions.log だけ。"""
    config_dir = mcp_config_dir()
    ro = [mcp_home(), config_dir]
    try:
        creds = (read_profile(profile) or {}).get("credentials") or {}
    except ValueError:
        creds = {}
    if isinstance(creds, dict):
        command = creds.get("command")
        if isinstance(command, list) and command and Path(str(command[0])).name == "aws":
            ro.append(Path.home() / ".aws")
        if isinstance(creds.get("file"), str):
            ro.append(Path(creds["file"]).expanduser())
        ro += [Path(p).expanduser() for p in creds.get("paths") or [] if isinstance(p, str)]
    seen: "list[Path]" = []
    for path in ro:
        if path.exists() and not any(path == s or s in path.parents for s in seen):
            seen = [s for s in seen if path not in s.parents] + [path]
    log_file = config_dir / "actions.log"
    return {"ro": seen, "rw": [log_file] if log_file.exists() else []}


# --- プロファイルと鍵 ------------------------------------------------------------

def profile_path(name: str) -> Path:
    return mcp_config_dir() / "profiles" / f"{name}.json"


def key_path(name: str) -> Path:
    return mcp_config_dir() / "keys" / f"{name}.sa.json"


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _write_private(path: Path, text: str) -> None:
    _private_dir(path.parent)
    _private_dir(mcp_config_dir())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)


def write_profile(name: str, credentials: dict) -> Path:
    """credentials: {"file": パス} か {"command": [...], "paths": [...]}。"""
    path = profile_path(name)
    _write_private(path, json.dumps({"credentials": credentials}, indent=2) + "\n")
    return path


def store_key(name: str, key: dict) -> Path:
    """SA の鍵を <設定ディレクトリ>/keys/NAME.sa.json(0600)に置く。"""
    dest = key_path(name)
    _write_private(dest, json.dumps(key, indent=2) + "\n")
    return dest


def read_profile(name: str) -> "dict | None":
    try:
        data = json.loads(profile_path(name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ValueError(f"プロファイル {profile_path(name)} を読めません（JSON として不正？）") from None
    return data if isinstance(data, dict) else None


def validate_sa_key(key) -> "str | None":
    """問題があればその説明、無ければ None。"""
    if not isinstance(key, dict) or key.get("type") != "service_account" \
            or not key.get("client_email") or not key.get("private_key"):
        return "サービスアカウントの JSON 鍵ではありません（type / client_email / private_key が必要）"
    return None


def service_account_email(name: str) -> "str | None":
    """プロファイルの鍵(credentials.file の場合だけ)の client_email。共有先をエージェントと人に示す。"""
    try:
        prof = read_profile(name) or {}
        file = (prof.get("credentials") or {}).get("file")
        key = json.loads(Path(file).expanduser().read_text(encoding="utf-8")) if file else None
        return key.get("client_email") if isinstance(key, dict) else None
    except (OSError, ValueError, ValueError):
        return None


def list_profiles() -> list:
    d = mcp_config_dir() / "profiles"
    return sorted(p.stem for p in d.glob("*.json") if PROFILE_NAME_RE.match(p.stem)) if d.is_dir() else []


def delete_profile(name: str) -> list:
    """プロファイルと、それが置いた鍵を消す。消したパスを返す。"""
    gone = []
    for f in (profile_path(name), key_path(name)):
        if f.exists():
            f.unlink()
            gone.append(f)
    return gone


# --- エージェント向けのスキル -----------------------------------------------------

def skill_text(profile: str, skill_mark: str, skill_name: str, when: str, sa_email: "str | None") -> str:
    out = ["---", f"name: {skill_name}", f"description: {when}に使う。MCP ツール（サーバー名 {SERVER_NAME}）の使い方と、守ること。",
           "---", skill_mark, "",
           "# Google Drive・ドキュメント・スプレッドシート・スライド", "",
           f"MCP サーバー `{SERVER_NAME}` のツール（`drive_*`、`docs_*`、`sheets_*`、`slides_*`）を使う。コマンドは書かない。"
           f"（Slack のブリッジ経由では、サーバー名が `{agy_acp.acp_server_name(SERVER_NAME)}` と見えることがある。同じものである。）",
           "- **読み取りのツール**（`drive_list` `drive_search` `drive_meta` `drive_read` `drive_download` `drive_export_pdf`"
           " `drive_comments_list` `docs_read` `sheets_info` `sheets_read` `slides_read`）は、承認なしで使える。",
           "- **書き込みのツール**は、実行のたびにユーザーの承認が要る。承認が要るツールと、要らないツールを、"
           "同じターンで続けて呼ばない。書き込みは 1 つずつ実行して、承認を待ってから次へ進む。読み取りは、その後で呼ぶ。",
           "- `*_batch_update` は、Google の batchUpdate のリクエストの配列を渡す。許可していない種類"
           "（ファイル・タブ・シート・スライドの削除、画像、外部 URL を取る数式）は、拒否される。",
           "- 削除・共有の変更・メールの送信はできない。必要ならユーザーに依頼する。", "",
           "## できないこと・注意",
           "- サービスアカウントは自分の容量を持たないため、**マイドライブには、ファイルの新規作成とコピーができない**"
           "（共有ドライブの中だけ）。人に空のファイルを作って共有（編集者）してもらい、そのファイルを更新する。",
           "- ドキュメント・スプレッドシート・スライドの編集は、`docs_*` `sheets_*` `slides_*` で行う（`drive_update` は使えない）。",
           "- 提案モードでの編集はできない。代わりに `drive_comment_add` でコメントを付ける。",
           "- スプレッドシートの PDF は、全タブが 1 つの PDF になる。必要なページは、取得した PDF から切り出す。",
           "- 保存した PDF は、`read_file` では読めない（テキスト専用で、行指定を付けるとエラーになる）。シェルで"
           " `pdftotext <ファイル> -` を使う。Docs・Slides の中身が欲しいだけなら、PDF にせず `docs_read`・`slides_read` で読む。", "",
           "## 共有されていないとき",
           "404／共有されていません、になったら試行錯誤せず、共有が必要である旨をユーザーに報告する。"
           + (f"共有先のサービスアカウント: `{sa_email}`（閲覧者なら読み取りだけ、コメント可ならコメントまで、編集者なら編集まで）。"
              if sa_email else "共有先は、サービスアカウントのメールアドレス（プロファイルの鍵の client_email）。"), ""]
    return "\n".join(out)
