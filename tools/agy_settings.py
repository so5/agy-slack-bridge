"""agy の machine-wide な settings.json(~/.gemini/antigravity-cli/settings.json)の
扱い。install.py(インストール先・設定ディレクトリを守る deny)と
setup_agy_project.py(プロジェクトごとの trustedWorkspaces など)が共有する。

ここで書くのは deny と trustedWorkspaces だけ。許可(allow)は決して書かない
(ブリッジの方針: プロジェクトをまたいで使える許可を作らない)。"""
import json
import os
from pathlib import Path

GLOBAL_SETTINGS_PATH = Path("~/.gemini/antigravity-cli/settings.json").expanduser()
# 全プロジェクトに効く agy の hooks.json。ここにフックを一つ置く(プロジェクトごとの
# .agents/hooks.json は使わない)。フック自身は、設定ディレクトリに状態ディレクトリがある
# プロジェクトにしか働かない(setup_agy_project.py が作る)。
GLOBAL_HOOKS_PATH = Path("~/.gemini/config/hooks.json").expanduser()
HOOK_NAME = "script-integrity"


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


def google_mcp_dirs(home: "Path | None" = None) -> "tuple[Path, Path]":
    """(google-mcp のインストール先, google-mcp の設定ディレクトリ)。インストール先は install.py の
    --with-google-mcp が作る場所(既定)、設定ディレクトリは google-mcp の既定の場所
    (GOOGLE_MCP_CONFIG_DIR で変えている場合は、その場所)。どちらも、エージェントから守る対象。"""
    home = home or Path.home()
    return (Path(os.environ.get("GOOGLE_MCP_HOME") or home / ".local" / "share" / "google-mcp"),
            Path(os.environ.get("GOOGLE_MCP_CONFIG_DIR") or home / ".config" / "google-mcp"))


def machine_wide_deny_rules(prefix: Path, config_dir: Path, home: Path) -> list[str]:
    """プロジェクトを問わず、常にエージェントに禁じる内容(ブリッジ/google-mcp/agy 自身の内部)。
    settings.json の既存エントリと同じ展開済みの絶対パスで持つ(でないと別文字列として
    重複登録されてしまう)。"""
    mcp_home, mcp_config = google_mcp_dirs(home)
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


def install_global_hook(prefix: Path, config_dir: Path, path: "Path | None" = None) -> bool:
    """インストール先のフックを、グローバルの hooks.json に登録する(他のフックは残す)。
    書いたら True。path 省略時は GLOBAL_HOOKS_PATH。"""
    path = path or GLOBAL_HOOKS_PATH
    template = json.loads((prefix / "tools" / "hooks.json").read_text(encoding="utf-8"))
    entry = template[HOOK_NAME]
    hook = prefix / "tools" / "hooks" / "script_integrity.py"
    for group in entry.get("PreToolUse", []):
        for h in group.get("hooks", []):
            h["command"] = f"python3 {hook} --config-dir {config_dir}"
    data = load_json(path)
    if data.get(HOOK_NAME) == entry:
        print("  [OK] スクリプト検査フックは、すでに agy に登録されています")
        return False
    data[HOOK_NAME] = entry
    save_json(path, data)
    print(f"  [書込] スクリプト実行の検査フック（{HOOK_NAME}）を agy に登録しました（{path.name}）")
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
        print(f"  [追加] {describe_deny(e)}をエージェントに禁止する設定を作成しました")
    for e in added_ws:
        print(f"  [追加] {e} を agy が信頼する作業ディレクトリとして登録しました")
    if not added_deny and not added_ws:
        print("  [OK] agy の設定（settings.json）は、すでに最新です")
    return added_deny + added_ws
