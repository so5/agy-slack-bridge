"""agy の machine-wide な settings.json(~/.gemini/antigravity-cli/settings.json)の
扱い。install.py(インストール先・設定ディレクトリを守る deny)と
setup_agy_project.py(プロジェクトごとの trustedWorkspaces など)が共有する。

ここで書くのは deny と trustedWorkspaces だけ。許可(allow)は決して書かない
(ブリッジの方針: プロジェクトをまたいで使える許可を作らない)。

あわせて、全プロジェクトに読ませる共通ルールの置き場(~/.gemini/config/rules/ のリンク)も扱う。"""
import json
import os
from pathlib import Path

from report import report

GLOBAL_SETTINGS_PATH = Path("~/.gemini/antigravity-cli/settings.json").expanduser()
# 全プロジェクトに効く agy の hooks.json。以前の版は、ここに script-integrity フックを登録した。
# フックは廃止したので、install.py が外す(スクリプトが無いのに登録が残ると、agy のコマンドが失敗する)。
GLOBAL_HOOKS_PATH = Path("~/.gemini/config/hooks.json").expanduser()
HOOK_NAME = "script-integrity"
# agy がどのプロジェクトでも読むルールの置き場。プロジェクトの .agents/rules/ に置いた、プロジェクトの外への
# シンボリックリンクは、agy がルールとして読まない(実機で確認、agy 1.5.23〜1.5.24)。ここのリンクは読まれる。
GLOBAL_RULES_DIR = Path("~/.gemini/config/rules").expanduser()
SHARED_RULES = ("agent-safety-rules.md", "tool-usage-rules.md")


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_json(path: Path, data: dict) -> None:
    """アトミックに書く(agy が読んでいる最中に、書きかけを見せない)。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if path.exists():
        tmp.chmod(path.stat().st_mode & 0o777)
    tmp.replace(path)


def ensure_list_entries(container: dict, key: str, entries: list[str]) -> list[str]:
    """container[key] にリストを用意し、無いものだけ末尾に足す。足したものを返す。"""
    current = container.setdefault(key, [])
    added = [e for e in entries if e not in current]
    current.extend(added)
    return added


def google_sa_mcp_dirs(home: "Path | None" = None) -> "tuple[Path, Path]":
    """(google-sa-mcp のインストール先, google-sa-mcp の設定ディレクトリ)。インストール先は install.py の
    --with-google-sa-mcp が作る場所(既定)、設定ディレクトリは google-sa-mcp の既定の場所
    (GOOGLE_SA_MCP_CONFIG_DIR で変えている場合は、その場所)。どちらも、エージェントから守る対象。"""
    home = home or Path.home()
    return (Path(os.environ.get("GOOGLE_SA_MCP_HOME") or home / ".local" / "share" / "google-sa-mcp"),
            Path(os.environ.get("GOOGLE_SA_MCP_CONFIG_DIR") or home / ".config" / "google-sa-mcp"))


def machine_wide_deny_rules(prefix: Path, config_dir: Path, home: Path) -> list[str]:
    """プロジェクトを問わず、常にエージェントに禁じる内容(ブリッジ/google-sa-mcp/agy 自身の内部)。
    settings.json の既存エントリと同じ展開済みの絶対パスで持つ(でないと別文字列として
    重複登録されてしまう)。"""
    mcp_home, mcp_config = google_sa_mcp_dirs(home)
    return [
        f"read_file({prefix})",
        f"write_file({prefix})",
        f"read_file({config_dir})",
        f"write_file({config_dir})",
        f"read_file({mcp_home})",
        f"write_file({mcp_home})",
        f"read_file({mcp_config})",
        f"write_file({mcp_config})",
        f"read_file({home}/.gemini/antigravity-cli/settings.json)",
        f"read_file({home}/.gemini/config)",
    ]


def global_rule_problem(prefix: Path, name: str) -> "str | None":
    """共通ルール `name` が、このインストール先のものとして置かれていないときの理由。置かれていれば None。"""
    dest, source = GLOBAL_RULES_DIR / name, prefix / "tools" / name
    if dest.is_symlink():
        if not dest.exists():
            return f"{dest} のリンク先がありません（{os.readlink(dest)}）"
        if dest.resolve() != source.resolve():
            return f"{dest} は別の場所（{os.readlink(dest)}）を指しています"
    elif dest.exists():
        return f"{dest} は、インストール先へのリンクではない同名のものです"
    else:
        return f"{dest} がありません"
    try:
        head = dest.read_text(encoding="utf-8").split("\n---", 1)[0]
    except OSError:
        return f"{dest} を読めません"
    if not head.startswith("---") or "trigger: always_on" not in head:
        return f"{dest} の先頭に `trigger: always_on` がありません（無いと、agy は黙って無視します）"
    return None


def place_global_rules(prefix: Path) -> None:
    """共通ルールを、インストール先へのリンクとして GLOBAL_RULES_DIR に置く(更新に追従する)。
    無いものと、リンク切れだけを置き換える。同じ名前の別のもの(別のインストール先へのリンク、
    手で置いたファイル)は、残して知らせる。"""
    for name in SHARED_RULES:
        dest, source = GLOBAL_RULES_DIR / name, prefix / "tools" / name
        if not source.is_file():
            report(f"  [警告] 共通ルールの元のファイル（{source}）が無いので、置けませんでした")
            continue
        if global_rule_problem(prefix, name) is None:
            report(f"  [OK] 共通ルール {name} は、すでに置かれています")
        elif dest.exists():
            report(f"  [警告] {global_rule_problem(prefix, name)}。変更しません。このインストール先のものにするには、"
                   "それを削除して、もう一度実行してください")
        else:
            GLOBAL_RULES_DIR.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink():
                dest.unlink()
            dest.symlink_to(source.resolve())
            report(f"  [追加] 共通ルール {name} を {GLOBAL_RULES_DIR} に置きました（このマシンの agy 全体で読まれます）")


def remove_global_hook(path: "Path | None" = None) -> bool:
    """廃止した script-integrity フックを、グローバルの hooks.json から外す(他のフックは残す)。
    外したら True。"""
    path = path or GLOBAL_HOOKS_PATH
    data = load_json(path)
    if HOOK_NAME not in data:
        return False
    data.pop(HOOK_NAME)
    save_json(path, data)
    report(f"  [削除] 廃止したスクリプト検査フック（{HOOK_NAME}）の登録を外しました（{path.name}）")
    return True


_DENY_VERBS = {"read_file": "の読み取り操作", "write_file": "への書き込み操作"}


def describe_deny(entry: str) -> str:
    """deny ルール(`read_file(/path)` など)を、人に向けた言い方にする。"""
    action, _, rest = entry.partition("(")
    target = rest[:-1] if rest.endswith(")") else rest
    return f"「{target}」{_DENY_VERBS[action]}" if action in _DENY_VERBS else entry


def update_settings(deny_rules: list[str], trusted_workspaces: "list[str] | None" = None,
                    path: "Path | None" = None) -> list[str]:
    """deny / trustedWorkspaces に無いものだけ足す。足したものを返す。path 省略時は GLOBAL_SETTINGS_PATH。"""
    path = path or GLOBAL_SETTINGS_PATH
    data = load_json(path)
    permissions = data.setdefault("permissions", {})
    added_deny = ensure_list_entries(permissions, "deny", deny_rules)
    added_ws = ensure_list_entries(data, "trustedWorkspaces", trusted_workspaces) if trusted_workspaces else []
    if added_deny or added_ws:
        save_json(path, data)
    for e in added_deny:
        report(f"  [追加] {describe_deny(e)}をエージェントに禁止する設定を作成しました")
    for e in added_ws:
        report(f"  [追加] {e} を agy が信頼する作業ディレクトリとして登録しました")
    if not added_deny and not added_ws:
        report("  [OK] agy の設定（settings.json）は、すでに最新です")
    return added_deny + added_ws
