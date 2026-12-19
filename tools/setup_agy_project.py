#!/usr/bin/env python3
"""
agy プロジェクトのセットアップ(新規作成・修復とも、このコマンド1本。要・人間が実行)
================================================================================
Slack ブリッジ経由で動かす agy プロジェクトに要る設定一式を、対話形式で揃える。
エージェントが実行するものではない(settings.json と許可リストを書き換えるため)。

事前に tools/install.py でインストールしておくこと。このスクリプトは、インストール先
(<prefix>/tools/setup_agy_project.py)から実行する。インストール先と設定ディレクトリは
エージェントに読み書きさせない(下記3の deny ルール)ので、安全規則は
プロジェクトにコピーせず、インストール先のものを直接使う。

冪等です。何度実行しても安全で、現在の設定が既定値として表示されるので、設定の変更・修復も
このコマンドをもう一度実行するだけでよい。質問は Enter で現在値のまま、`-` で値を消す。

使い方:
    <prefix>/.venv/bin/python <prefix>/tools/setup_agy_project.py [対象のパス] [オプション]

  プロジェクトの一覧のメニューが開く。プロジェクトを選ぶか新規作成すると、そのプロジェクトの
  メニュー(全部設定 / ルール / Slack チャンネル / Google / 状態)が出る。Slack の
  トークンは一覧のメニューから設定する(全体で共通)。--all を付けると、メニューを出さず、全部の
  段階を順に実行して終わる。

  対象のパスを省略すると、agy に登録済みのプロジェクトの一覧から選ぶか、新しい
  ディレクトリのパスを入力する。既存のプロジェクトを選ぶと、そのディレクトリを使う
  (ディレクトリの無いプロジェクトは、チャンネルの対応づけだけ行う)。

    --initial              インストール時に要る設定(Slack のトークン・owner・プロジェクトの親ディレクトリ)の
                           まだのものだけを聞く(install.py が呼ぶ)。
    --prefix DIR           インストール先(既定: このスクリプトの2つ上)。
    --bridge-config-dir DIR
                           ブリッジの設定ディレクトリ(既定: インストール先に記録されたもの。無ければ
                           ~/.config/agy-slack-bridge)。

このコマンドが行うこと:
  1. 対象ディレクトリの用意(無ければ作成。git 管理は必須なので、git リポジトリでなければ
     git init する)。
  2. agy へのプロジェクト登録(未登録なら `agy --new-project -p hi` を対象ディレクトリで実行。
     プロジェクト名は、そのディレクトリ名になる)。
  3. ~/.gemini/antigravity-cli/settings.json の trustedWorkspaces に対象ディレクトリを追加し、
     .agents/mcp_config.json・.agents/hooks.json(MCP サーバーとフックの設定)への書き込みを禁じる
     deny を足す。
     (許可(allow)は、ここには決して書かない。インストール先・設定ディレクトリを守る
     machine-wide の deny は、install.py が行う。)
     以前のセットアップが置いたプロジェクトごとの .agents/hooks.json の script-integrity フックは外す。
  4. 共通ルール(安全規則とツールの使い方)が ~/.gemini/config/rules/ に無ければ、インストール先への
     リンクを置く(プロジェクトの外を指すリンクを .agents/rules/ に置いても、agy は読まない)。以前の
     セットアップが .agents/rules/ に張ったリンクは外す。あれば <設定ディレクトリ>/shared/ の
     local-tools.md を .agents/rules/ にコピーする。AGENTS.md は触らない(エージェントが編集してよい)。
     以前のセットアップが作った .agents/ 直下のリンクと AGENTS.md の読み込み行は取り除く。
     .gitignore に scratch/ と inbox/(Slack の添付の保存先)の除外を追記(それぞれ、何も書かれていない場合のみ)。
     作ったファイル(.agents/、.gitignore)は、このスクリプトが git init したリポジトリならコミットし、
     既存のリポジトリなら、コミットしていないことを警告してコマンドを示す。
     機密情報のコミット検査の git フック(.git/hooks/ の pre-commit と reference-transaction、gitleaks.toml)も置く。
     別のフックや core.hooksPath があるプロジェクトには置かず、警告する。
  5. Slack チャンネルとの対応づけ(config.yaml の channels。必須はチャンネル ID だけで、
     その後に任意の項目(表示名、アイコン、モデル、effort)を
     設定するかを聞く)。
  6. 未設定なら Slack のトークン(env)。
  7. Google Drive・ドキュメント・スプレッドシート・スライド(任意。必須の設定が終わってから。MCP サーバー
     google-sa-mcp。install.py --with-google-sa-mcp で入れる)を使う場合: プロファイル名を決め、プロファイル
     (<google-sa-mcp の設定ディレクトリ>/profiles/NAME.json)を、サービスアカウントの鍵(取り込む)か、鍵を出力する
     コマンドから作る。プロジェクトの .agents/mcp_config.json に、サーバー google
     (`google-sa-mcp --profile NAME --workspace <プロジェクト>`)を登録し、読み取りのツールの許可
     (`mcp(google-sa-mcp/ツール)`)を、そのプロジェクト自身の permissionGrants にだけ追加する(書き込みのツールは
     毎回の承認)。スキル(.agents/skills/google-drive)を生成する。アクセスの範囲は、サービスアカウントに
     共有したものだけ(絞り込みの設定は無い)。旧 Drive CLI(gdrive_cli.py。廃止)の許可・スキルがあれば消し、
     旧プロファイルのサービスアカウントの鍵を引き継ぐ。

  8. 認証情報（op のトークンなど。任意。プロジェクトのメニューの 9）を使う場合: プロファイル
     (<設定ディレクトリ>/credentials/NAME.json。環境変数の名前と値。0600。エージェントからは読めない)
     を作り、使い方(tools/cred_run.py を前置きにする書き方)を .agents/rules/credentials.md に生成する。
     値は画面に出さずに入力する。プロファイルは複数のプロジェクトで共有できる。
  9. Google カレンダー・メール(任意。プロジェクトのメニューの 10)を使う場合: アカウントごとのプロファイル
     (<設定ディレクトリ>/google/NAME.json、tools/google-profile.md。トークンと方針。0600)を作り、読み取り系の許可
     (書き込み系は、方針が恒久許可のときだけ)を、そのプロジェクトの permissionGrants に入れ、スキル
     (.agents/skills/google-calendar, google-mail)と、案内のルール(.agents/rules/skills-first.md)を生成する。
     トークンは、既存の token.json を取り込む(OAuth の取得はしない)。

処理の本体は setup_core.py にあり、このスクリプトは端末の質問とメニュー(と、秘密の値の入力)を受け持つ。

config.yaml の変更は、再起動なしで反映されます(トークンを変えた場合は再起動)。
"""
import argparse
import contextlib
import functools
import getpass
import glob
import json
import os
import re
import shlex
import shutil
import sys
import threading
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import access  # noqa: E402
import agy_models  # noqa: E402
import bridge_config  # noqa: E402
import claim  # noqa: E402
import cred_profiles  # noqa: E402
import google_sa_mcp_setup  # noqa: E402
import google_common  # noqa: E402
import google_policy  # noqa: E402
import setup_core  # noqa: E402
from setup_core import (  # noqa: E402
    DEFAULT_BRIDGE_CONFIG_DIR, DEFAULT_PROJECTS_ROOT, EFFORTS, SAFETY_RULES, SetupError, _CHANNEL_ID_RE, _EMOJI_RE, _PROFILE_NAME_RE,
    _write_channel, cred_profile_names, current_cred_profile, current_google_profiles, current_owner,
    default_profile_name, google_profile_path, legacy_credentials, legacy_gdrive_profile, list_agy_projects,
    profile_users, revert_note, setup_problems, write_google_skill,
)


# プロファイルの雛形(環境変数名。値は聞く)。None は、名前を聞く。
CRED_PRESETS = [("1", "1Password CLI（op）", ["OP_SERVICE_ACCOUNT_TOKEN"], "op"),
                ("2", "AWS（aws コマンドなど）", ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"], "aws"),
                ("3", "その他（環境変数の名前を自分で指定する）", None, "cred")]


# --- 対話 ---------------------------------------------------------------------

def complete_path(text: str) -> list[str]:
    """タブ補完用: ~ を展開して一致するパスを返す(ディレクトリには / を付ける)。"""
    found = glob.glob(os.path.expanduser(text) + "*")
    return sorted(f + "/" if os.path.isdir(f) else f for f in found)


class path_completion:
    """入力の間だけ、readline のタブ補完をパス補完にする(readline が無ければ何もしない)。"""

    def __init__(self, enabled: bool):
        self.enabled = enabled and sys.stdin.isatty()

    def __enter__(self):
        if not self.enabled:
            return self
        try:
            import readline
        except ImportError:
            self.enabled = False
            return self
        self._rl, self._old = readline, (readline.get_completer(), readline.get_completer_delims())
        matches: list[str] = []

        def completer(text, state):
            nonlocal matches
            if state == 0:
                matches = complete_path(text)
            return matches[state] if state < len(matches) else None

        readline.set_completer(completer)
        readline.set_completer_delims(" \t\n")
        return self

    def __exit__(self, *exc):
        if self.enabled:
            self._rl.set_completer(self._old[0])
            self._rl.set_completer_delims(self._old[1])


class QuitSetup(Exception):
    """メニューの q、yes/no の q、Ctrl-C / Ctrl-D。どの階層からでもセットアップを終える。"""


class Prompter:
    """質問は Enter で既定値(現在値)、`-` で値を消す(None を返す)。"""

    def __init__(self, input_fn=input, secret_fn=getpass.getpass, out=print):
        self._input, self._secret, self.out = input_fn, secret_fn, out

    def _read(self, fn, prompt):
        """入力を読む。Ctrl-C / Ctrl-D は、終了するかを聞く（n なら同じ質問に戻る）。
        確認の最中にもう一度押したら、そのまま終了する。"""
        while True:
            try:
                return fn(prompt)
            except (KeyboardInterrupt, EOFError):
                print()
                try:
                    answer = self._input("  セットアップを終了しますか? [y/N]: ").strip().lower()
                except (KeyboardInterrupt, EOFError):
                    raise QuitSetup from None
                if answer in ("y", "yes", "q"):
                    raise QuitSetup

    def text(self, label, default=None, validate=None, paths=False):
        hint = f" [{default}]" if default not in (None, "") else "（空欄でスキップ）"
        while True:
            with path_completion(paths):
                raw = self._read(self._input, f"  {label}{hint}: ").strip()
            if raw == "":
                return default if default != "" else None
            if raw == "-":
                return None
            err = validate(raw) if validate else None
            if not err:
                return raw
            self.out(f"    {err}")

    def yes_no(self, label, default=True):
        while True:
            raw = self._read(self._input, f"  {label} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
            if raw == "":
                return default
            if raw in ("y", "yes"):
                return True
            if raw in ("n", "no"):
                return False
            if raw in ("q", "quit"):
                raise QuitSetup

    def secret(self, label):
        return self._read(self._secret, f"  {label}（空欄でスキップ）: ").strip()


# --- 共通の小物 ------------------------------------------------------------------


# --- agy プロジェクト ------------------------------------------------------------


def confirm_existing_dir(ask: "Prompter", path: Path) -> bool:
    """入力されたパスが既にあるとき、ルール・設定の書き込み（上書き）を確認する。"""
    return not path.exists() or ask.yes_no(f"{path} は既に存在します。上書きしますか?", default=False)


def choose_target(ask: "Prompter") -> "tuple[Path | None, dict | None]":
    """(ディレクトリ, 既存プロジェクト)。既存を選ぶか、ディレクトリのパスを直接入力する。"""
    projects = list_agy_projects()
    if projects:
        print("  agy に登録済みのプロジェクト:")
        for i, pr in enumerate(projects, 1):
            where = pr["folder"] or "(ディレクトリ無し)"
            print(f"    {i}) {pr['name']}  {where}  [{pr['id']}]")
        print("    0) 新しく作る")
    while True:
        raw = ask.text("番号（0=新規）またはパス" if projects else "ディレクトリのパス", paths=True)
        if not raw:
            sys.exit("エラー: 対象が必要です。")
        if raw.isdigit() and projects:
            n = int(raw)
            if 1 <= n <= len(projects):
                pr = projects[n - 1]
                return (pr["folder"].resolve() if pr["folder"] else None), pr
            if n == 0:
                raw = ask.text("ディレクトリのパス", paths=True)
                if not raw:
                    sys.exit("エラー: 対象が必要です。")
            else:
                print("    一覧にある番号を入力してください")
                continue
        path = Path(raw).expanduser().resolve()
        if not confirm_existing_dir(ask, path):
            sys.exit("中止しました。")
        return path, None


# --- Google カレンダー・メール(tools/google_calendar.py, google_mail.py) ------------------------------

OAUTH_DOC_URLS = ("https://developers.google.com/workspace/guides/create-credentials#oauth-client-id",
                  "https://developers.google.com/identity/protocols/oauth2")


def _validate_google_commands(v):
    if v.strip() == "all":
        return None
    names = _csv(v)
    bad = [n for n in names if n not in google_policy.ALL_COMMANDS]
    if bad or not names:
        return f"未知のコマンド: {', '.join(bad)}（{', '.join(google_policy.ALL_COMMANDS)}、または all）"
    if not any(n in google_policy.READ_COMMANDS for n in names):
        return "読み取り系のコマンドを、1 つ以上含めてください"
    return None


def _validate_token_file(v):
    try:
        google_policy.read_token_file(Path(v).expanduser())
    except ValueError as e:
        return str(e)
    return None


def ask_google_policy(ask: Prompter, old: dict) -> dict:
    new = dict(old)
    cmds = ask.text("有効にするコマンド（カンマ区切り、または all）", default=", ".join(old["commands"]),
                    validate=_validate_google_commands)
    new["commands"] = google_policy.ALL_COMMANDS[:] if (cmds or "").strip() == "all" else _csv(cmds)
    if any(c in google_policy.WRITE_COMMANDS for c in new["commands"]):
        key = choose(ask, "書き込み系（予定の作成・更新・削除、メールの下書き）の扱い",
                     [("1", "毎回、Slack の許可ボタンで確認する（安全。既定）"),
                      ("2", "恒久許可にする（確認なしで実行できる。実行した全件を、エージェントがユーザーに報告する。"
                            "実行は記録にも残る）")],
                     "1" if old["write_mode"] == "confirm" else "2", prompt="選択")
        new["write_mode"] = "confirm" if key == "1" else "allow"
    flt = ask.text("メールの検索条件（任意。例: (to:a@example.com OR from:example.com)。空欄で、条件なし）",
                   default=old["mail_filter"] or None)
    new["mail_filter"] = flt or ""
    return new


def ask_google_token(ask: Prompter, config_dir: Path, profile: str) -> "dict | None":
    """新しいプロファイルのトークン: 既存のトークンファイルを取り込む、または、別のプロファイルのトークンを共有する。"""
    others = []
    gdir = config_dir / "google"
    if gdir.is_dir():
        for f in sorted(gdir.glob("*.json")):
            if f.stem == profile or not _PROFILE_NAME_RE.match(f.stem):
                continue
            try:
                if (google_policy.read_profile(f) or {}).get("token"):
                    others.append(f.stem)
            except (ValueError, OSError):
                pass
    options = [("1", "既存のトークンのファイル（token.json）を取り込む")]
    names = {}
    for i, name in enumerate(others, 2):
        options.append((str(i), f"別のプロファイルのトークンを使う（{name}。同じアカウントで、検索条件などを変えたいとき）"))
        names[str(i)] = name
    key = choose(ask, f"プロファイル {profile} のトークン", options + [("n", "作らない")], "1")
    if key == "n":
        return None
    if key in names:
        return google_policy.new_profile(token_from=names[key])
    print("  トークンのファイルは、OAuth で取得した、リフレッシュトークンの入った JSON です。取得の方法は、次のドキュメントを見てください:")
    for url in OAUTH_DOC_URLS:
        print(f"    {url}")
    path = ask.text("トークンのファイルのパス", validate=_validate_token_file, paths=True)
    if not path:
        return None
    src = Path(path).expanduser()
    data = google_policy.new_profile(token=google_policy.read_token_file(src))
    print(f"  [OK] {src} から、トークンを読み取りました")
    return data | {"_source": str(src)}


def configure_google_profile(ask: Prompter, config_dir: Path, profile: str, gate: bool = True) -> "dict | None":
    """プロファイル(<設定ディレクトリ>/google/NAME.json)の作成と方針の設定。方針(dict)を返す。扱えなかったときは None。"""
    path = google_profile_path(config_dir, profile)
    try:
        data = google_policy.read_profile(path)
    except (ValueError, OSError) as e:
        print(f"  [警告] {path} を読めません（{e}）。設定はスキップします（直してから再実行してください）。")
        return None
    created = data is None
    source = None
    if created:
        data = ask_google_token(ask, config_dir, profile)
        if data is None:
            return None
        source = data.pop("_source", None)
    else:
        try:
            google_common.parse_profile(data)
        except google_common.ProfileError as e:
            print(f"  [警告] {path} が不正です（{e}）。設定はスキップします。")
            return None
    old = google_policy.policy_from_data(data)
    print("    現在の方針:" if not created else "    方針（既定値）:")
    for line in google_policy.describe(old):
        print(f"      {line}")
    new = old
    if (not gate and not created) or ask.yes_no("方針を変更しますか?", default=created):
        new = ask_google_policy(ask, old)
        for line in google_policy.diff(old, new):
            print(f"      変更: {line}")
        looser = google_policy.loosening(old, new)
        if looser:
            print("    [注意] 権限が広がる変更が含まれます:")
            for line in looser:
                print(f"      - {line}")
            if not ask.yes_no("緩める変更を適用しますか?", default=False):
                print("    [取消] 方針の変更を取り消しました")
                new = old
    if created or new != old:
        google_policy.write_profile(path, google_policy.apply_policy(data, new))
        print(f"  [書込] プロファイルを {path} に保存しました（{'トークンを含みます。' if created and 'token' in data else ''}自分だけが読めます）")
    else:
        print("  [OK] 方針は変更していません")
    if source and ask.yes_no(f"取り込み元のトークンのファイル {source} を削除しますか?（トークンが 2 か所に残らないようにします）", default=False):
        try:
            Path(source).unlink()
            print(f"  [削除] {source} を削除しました")
        except OSError as e:
            print(f"  [警告] {source} を削除できませんでした: {e}")
    return {**new, "name": profile, "commands": set(new["commands"])}


# --- 認証情報(環境変数のプロファイル。tools/cred_run.py) ---------------------------------


def _validate_env_names(v):
    names = _csv(v)
    if not names:
        return "環境変数の名前を入力してください"
    for n in names:
        problem = cred_profiles.env_name_problem(n)
        if problem:
            return problem
    return None


def configure_cred_profile(ask: "Prompter", config_dir: Path, name: str) -> "list[str] | None":
    """プロファイル(<設定ディレクトリ>/credentials/NAME.json)を作る・入れ直す。使う環境変数の名前を返す
    (何も設定しなかったら None)。値は画面に出さず、ファイルは自分だけが読み書きできる(600)。"""
    path = Path(cred_profiles.profile_path(name, str(config_dir)))
    env: dict = {}
    if path.exists():
        try:
            env = cred_profiles.read_profile(str(path))
        except cred_profiles.ProfileError as e:
            print(f"  [警告] {e}")
        if env:
            print(f"  [OK] プロファイル {name} は設定済み（環境変数: {', '.join(env)}。値は表示しません）")
            if not ask.yes_no(f"値を入れ直しますか?（このファイルは git の外にあるので、元に戻せません: {path}）", default=False):
                return list(env)
    key = choose(ask, "認証情報の種類（環境変数の名前の雛形）", [(k, label) for k, label, _, _ in CRED_PRESETS], "1")
    preset = next(p for p in CRED_PRESETS if p[0] == key)
    names = preset[2] or _csv(ask.text("環境変数の名前（カンマ区切り）", validate=_validate_env_names))
    if not names:
        return None
    for n in names:
        value = ask.secret(f"{n} の値（表示されません。空欄なら{'今のまま' if n in env else '設定しない'}）")
        if not value:
            continue
        if len(value) < cred_profiles.MIN_SECRET_LEN:
            print(f"  [注意] {n} は {cred_profiles.MIN_SECRET_LEN} 文字未満なので、出力に含まれても伏せ字になりません")
        env[n] = value
    env = {k: v for k, v in env.items() if k in names or k in env}
    if not env:
        print("  [スキップ] 値が入力されなかったので、プロファイルは作りません")
        return None
    cred_profiles.write_profile(str(path), env)
    print(f"  [書込] プロファイルを {path} に保存しました（自分だけが読み書きできる設定）")
    return list(env)


# --- 入力の検証・補助 -------------------------------------------------------------------

def _csv(value: "str | None") -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def _validate_credential_command(v):
    try:
        return None if shlex.split(v) else "コマンドを入力してください"
    except ValueError as e:
        return f"引用符が閉じていません: {e}"


# --- Google MCP(Drive / Docs / Sheets / Slides)--------------------------------------


def ask_new_credentials(ask: "Prompter", profile: str) -> "dict | None":
    """サービスアカウントの鍵(ファイルを取り込む)か、鍵を出力するコマンドを聞いて、プロファイルの credentials を返す。"""
    key_file = ask.text("サービスアカウントの JSON 鍵のパス（空欄で、鍵を取り出すコマンドを指定）",
                        validate=_validate_sa_key_file, paths=True)
    if key_file:
        original = Path(key_file).expanduser()
        key = json.loads(original.read_text(encoding="utf-8"))
        dest = google_sa_mcp_setup.store_key(profile, key)
        print(f"  [保存] 鍵ファイルを {dest} に保存しました（自分だけが読み書きできる設定）")
        if ask.yes_no(f"元の鍵ファイル（{original}）を削除しますか?（保存済みです。削除すると元に戻せません）", default=False):
            original.unlink()
            print(f"  [削除] {original} を削除しました")
        return {"file": str(dest)}
    command = ask.text("鍵（サービスアカウントの JSON）を標準出力に出すコマンド", validate=_validate_credential_command)
    if not command:
        print("  [スキップ] 鍵のパスもコマンドも未入力です")
        return None
    head = shlex.split(command)[0]
    if not (shutil.which(head) or Path(head).expanduser().is_file()):
        if not ask.yes_no(f"`{head}` というコマンドが見つかりません。このまま使いますか?", default=False):
            print("  [スキップ] コマンドを確認してから、もう一度実行してください")
            return None
    return {"command": shlex.split(command)}


def _validate_sa_key_file(v):
    try:
        key = json.loads(Path(v).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return f"読めません: {e}"
    return google_sa_mcp_setup.validate_sa_key(key)


# --- ブリッジの設定(config.yaml / env) ----------------------------------------------

def _validate_channel_id(v):
    return None if _CHANNEL_ID_RE.match(v) else "Slack のチャンネル ID（C… または G…）を入力してください"


def _validate_emoji(v):
    return None if _EMOJI_RE.match(v) else ("絵文字の英語の名前（例 robot_face または :robot_face:）を入力してください。"
                                            "半角の小文字・数字・_ - + だけです。日本語の名前（:試験管: など）は表示されません")


def _validate_url(v):
    return None if v.startswith("https://") else "https:// で始まる URL を入力してください"


def _validate_effort(v):
    return None if v in EFFORTS else f"{' / '.join(EFFORTS)} のどれか"


def _validate_rel_paths(v):
    for p in (s.strip() for s in v.split(",")):
        if not p or p.startswith("/") or ".." in Path(p).parts:
            return "プロジェクトからの相対パスをカンマ区切りで（絶対パスと .. は不可）"
    return None


def _set_or_pop(entry: dict, key: str, value) -> None:
    if value in (None, ""):
        entry.pop(key, None)
    else:
        entry[key] = value


def configure_channel(ask: Prompter, config_path: Path, project_id: str, project_name: str,
                      options: "str | bool | None" = None, inited: bool = False) -> None:
    """`inited`: このセットアップが `git init` したプロジェクト(設定のファイルを自動でコミットする)。
    options: None = 任意の項目を設定するか聞く（y なら全グループ）/ False = 任意の項目は聞かない /
    CHANNEL_GROUPS のキー = そのグループだけを、対応づけ済みのチャンネルに設定する。"""
    if not config_path.exists():
        print(f"  [スキップ] 設定ファイル {config_path} がないので、設定できません。先に install.py を実行してください")
        return
    text = config_path.read_text(encoding="utf-8")
    channels = bridge_config.read_channels(text)
    mine = [cid for cid, e in channels.items() if (e or {}).get("project") == project_id]
    if mine:
        print(f"  このプロジェクトに割り当て済みのチャンネル: {', '.join(mine)}")
    if isinstance(options, str) and not mine:
        print("  [スキップ] このプロジェクトに対応づけたチャンネルがありません（先に「Slack チャンネルとの対応づけ」を設定してください）")
        return
    if isinstance(options, str) and len(mine) == 1:
        channel_id = mine[0]
    else:
        channel_id = ask.text("チャンネル ID", default=mine[0] if len(mine) == 1 else None,
                              validate=_validate_channel_id)
    if not channel_id:
        print("  [スキップ] チャンネル ID が未入力")
        return
    entry = dict(channels.get(channel_id) or {})
    if entry.get("project") not in (None, project_id):
        if not ask.yes_no(f"{channel_id} は別のプロジェクト（{entry['project']}）に割り当て済みです。置き換えますか?",
                          default=False):
            return
    entry["project"] = project_id
    if inited:
        entry.setdefault("auto_commit", True)
    if isinstance(options, str):
        CHANNEL_GROUPS[options][0](ask, entry, config_path.parent)
    elif options is None and ask.yes_no(
            "任意の項目（表示名・アイコン・モデル・effort）も設定しますか?", default=False):
        for ask_group, _ in CHANNEL_GROUPS.values():
            ask_group(ask, entry, config_path.parent)
    try:
        _write_channel(config_path, text, channel_id, entry)
    except setup_core.SetupError as exc:
        print(f"  [スキップ] {exc}")


MODELS_TTL_SEC = 3600
_models_prefetch: "threading.Thread | None" = None


def prefetch_agy_models(config_dir: Path) -> None:
    """起動時に裏で `agy models` を呼び、共有キャッシュを温める。"""
    global _models_prefetch
    _models_prefetch = threading.Thread(target=fetch_agy_models, args=(config_dir,), daemon=True)
    _models_prefetch.start()


def fetch_agy_models(config_dir: Path) -> "list[tuple[str, str]]":
    """モデルの一覧(id, 表示名)。共有キャッシュが新しければ agy を呼ばない。取得できなければ空。"""
    return agy_models.get_models(config_dir, os.environ.get("AGY_BIN", "agy"), MODELS_TTL_SEC)


def ask_model(ask: Prompter, current: "str | None", config_dir: Path) -> "str | None":
    """agy のモデル一覧(effort を除いたもの)から選ばせる。None は「指定しない」。一覧を取れないときは ID を直接入力。"""
    if _models_prefetch is not None and _models_prefetch.is_alive():
        print("  agy のモデル一覧を取得しています...")
        _models_prefetch.join()
    models = fetch_agy_models(config_dir)
    if not models:
        print("  [警告] モデル一覧を取得できませんでした。ID を直接入力してください")
        return ask.text("モデル ID", default=current)
    known = agy_models.families(models)
    ids = list(known)
    options = [(str(i), f"{mid}  {known[mid]['label']}") for i, mid in enumerate(ids, 1)]
    if current and current not in ids:
        options.append(("c", f"現在の設定のまま（{current}）"))
    options.append(("-", "指定しない（agy の既定）"))
    default = str(ids.index(current) + 1) if current in ids else ("c" if current else "-")
    key = choose(ask, "モデル", options, default, prompt="モデル")
    if key in (None, "-"):                      # Prompter は「-」を None（消去）として返す
        return None
    return current if key == "c" else ids[int(key) - 1]


def _ask_appearance(ask: Prompter, entry: dict, config_dir: Path) -> None:
    _set_or_pop(entry, "display_name", ask.text("表示名", default=entry.get("display_name")))
    emoji = ask.text("アイコン絵文字", default=entry.get("icon_emoji"), validate=_validate_emoji)
    if emoji:
        emoji = f":{emoji.strip(':')}:"
    _set_or_pop(entry, "icon_emoji", emoji)
    if emoji:
        entry.pop("icon_url", None)
    else:
        _set_or_pop(entry, "icon_url", ask.text("アイコン画像 URL", default=entry.get("icon_url"),
                                                validate=_validate_url))


def ask_effort(ask: Prompter, family: dict, current: "str | None") -> "str | None":
    """そのモデルにある effort から選ばせる。無いモデルは聞かない。"""
    if not family["efforts"]:
        return None
    options = [(e, e) for e in family["efforts"]] + ([("-", "指定しない")] if family["plain"] else [])
    default = current if current in family["efforts"] else (agy_models.default_effort(family) or "-")
    key = choose(ask, "effort", options, default, prompt="effort")
    return None if key in (None, "-") else key


def _ask_model_effort(ask: Prompter, entry: dict, config_dir: Path) -> None:
    known = agy_models.families(fetch_agy_models(config_dir))
    current, effort = agy_models.normalize(entry.get("model"), entry.get("effort"), known)
    model = ask_model(ask, current, config_dir)
    _set_or_pop(entry, "model", model)
    if model is None:                              # agy の既定のモデル: effort も指定しない
        entry.pop("effort", None)
    elif model in known:
        _set_or_pop(entry, "effort", ask_effort(ask, known[model], effort))
    else:                                          # 一覧に無い(直接入力した)モデル
        _set_or_pop(entry, "effort", ask.text(f"effort（{' / '.join(EFFORTS)}）", default=effort,
                                              validate=_validate_effort))


# 任意項目のグループ: メニューの項目 4〜5。(質問する関数, 設定済みと見なすキー)
CHANNEL_GROUPS = {
    "appearance": (_ask_appearance, ("display_name", "icon_emoji", "icon_url")),
    "model": (_ask_model_effort, ("model", "effort")),
}


def configure_tokens(ask: Prompter, env_path: Path) -> None:
    if not env_path.exists():
        return
    text = env_path.read_text(encoding="utf-8")
    changed = False
    keys = (("SLACK_BOT_TOKEN", "xoxb-"), ("SLACK_APP_TOKEN", "xapp-"))
    is_set = {k: bool((cur := bridge_config.get_env_value(text, k)) and cur != f"{h}...") for k, h in keys}
    replace = False
    if any(is_set.values()):
        done = [k for k, _ in keys if is_set[k]]
        print(f"  [OK] {', '.join(done)} は、すでに設定されています")
        replace = ask.yes_no(f"設定済みのトークンを入れ直しますか?（{revert_note(env_path)}）", default=False)
    for key, prefix_hint in keys:
        if is_set[key] and not replace:
            continue
        value = ask.secret(f"{key}（{prefix_hint}…）" + ("。空欄なら今のまま" if is_set[key] else ""))
        if value:
            text = bridge_config.set_env_value(text, key, value)
            changed = True
    if changed:
        env_path.write_text(text, encoding="utf-8")
        os.chmod(env_path, 0o600)
        print(f"  [更新] トークンを {env_path} に保存しました")


def configure_owner(ask: Prompter, config_path: Path) -> None:
    """ブリッジが指示を受け付ける、ただ1人の Slack ユーザー。設定されていないと、ブリッジは起動しない。"""
    if not config_path.exists():
        return
    current = current_owner(config_path)
    print("  ブリッジは、owner（指示できる人）だけがいる非公開チャンネルでだけ反応します。")
    value = ask.text("owner の Slack ユーザー ID（プロフィール → ︙ → 「メンバー ID をコピー」）", default=current,
                     validate=lambda v: None if not v or access.USER_ID_RE.match(v) else "U… の形のユーザー ID を1つ入力してください")
    if not value or value == current:
        if not current:
            print("  [警告] owner が未設定です。このままでは、ブリッジは起動しません")
        return
    setup_core.set_owner(config_path, value)




def configure_projects_root(ask: Prompter, config_path: Path, prefix: Path) -> None:
    """Slack から作るプロジェクトは、このディレクトリの下にだけ作る。"""
    if not config_path.exists():
        return
    current = setup_core.current_projects_root(config_path)
    print("  Slack から新しいプロジェクトを作るときは、次のディレクトリの下にだけ作ります（端末からは、どこにでも作れます）。")
    value = ask.text("プロジェクトの親ディレクトリ（無ければ作ります）", default=str(current or DEFAULT_PROJECTS_ROOT),
                     validate=lambda v: setup_core.projects_root_problem(v, prefix, config_path.parent), paths=True)
    if not value:
        print("  [警告] 親ディレクトリが未設定です。Slack からは、新しいプロジェクトを作れません")
        return
    if current and Path(value).expanduser() == current:
        return
    problem = setup_core.projects_root_problem(value, prefix, config_path.parent)   # 既定値は validate を通らない
    if problem:
        print(f"  [警告] {value} は使えません: {problem}")
        return
    setup_core.set_projects_root(config_path, value, prefix)


# --- 中断時のメッセージ -------------------------------------------------------------

_OPS: dict = {"stack": [], "done": []}


@contextlib.contextmanager
def operation(name: str, atomic: bool = True, redo: str = ""):
    """進行中の操作を覚える。Ctrl-C / q で中断されたとき、どの操作の途中かをメッセージに出す。
    atomic=True: 最後に1回だけ書く操作（途中で止まれば何も反映されない）。
    atomic=False: 途中まで書くことがある操作（再実行で補える）。"""
    _OPS["stack"].append((name, atomic, redo))
    try:
        yield
    except (KeyboardInterrupt, EOFError, QuitSetup):
        raise                                  # 中断。スタックはメッセージのために残す
    except BaseException:
        _OPS["stack"].pop()
        raise
    _OPS["stack"].pop()
    _OPS["done"].append(name)


def operation_method(name: str, atomic: bool = True, redo: str = ""):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            with operation(name, atomic, redo):
                return fn(*a, **kw)
        return wrapper
    return deco


def interrupt_message() -> str:
    """中断メッセージ。どの操作の途中だったか、この実行で何が完了したかを含む。使うと状態を消す。"""
    stack, done = _OPS["stack"], _OPS["done"]
    lines = ["", "中断しました。"]
    if stack:
        name, atomic, redo = stack[-1]
        again = f"再実行するときは、{redo}を最初からやり直してください。" if redo else "最初からやり直してください。"
        lines.append(f"「{name}」は保存されていません。{again}" if atomic else
                     f"「{name}」は途中で止まりました。ここまでの変更は保存されています。"
                     + (f"{redo}をもう一度実行してください。" if redo else "もう一度実行してください。")
                     + "保存済みの内容は、そのまま使われます。")
    lines.append(("この実行で完了した操作: " + "、".join(done)) if done else "この実行で保存した設定はありません。")
    stack.clear()
    done.clear()
    return "\n".join(lines)


# --- main -----------------------------------------------------------------------

class Session:
    """セットアップの状態(対象プロジェクトなど)と、段階ごとの処理。メニューの各項目と
    `--all`(順に全部)が、同じ処理を使う。"""

    def __init__(self, ask: Prompter, prefix: Path, config_dir: Path):
        self.ask, self.prefix, self.config_dir = ask, prefix, config_dir
        self.target_dir: "Path | None" = None
        self.existing: "dict | None" = None
        self.project_json: "Path | None" = None
        self.project_id = self.project_name = None
        self.selected = False
        self.git_inited = False

    # --- 対象のプロジェクト ---
    @property
    def current(self) -> "setup_core.Project":
        return setup_core.Project(self.target_dir, self.project_json, self.project_id, self.project_name,
                                  self.git_inited)

    def open_project(self, target_dir: "Path | None", existing: "dict | None" = None) -> None:
        """対象を決める(setup_core.open_project)。"""
        self.git_inited = False
        project = setup_core.open_project(self.prefix, self.config_dir, target_dir, existing)
        self.target_dir, self.existing, self.selected = target_dir, existing, True
        self.project_json, self.project_id, self.project_name = project.json, project.id, project.name
        self.git_inited = project.git_inited

    @operation_method("ルールの配置", atomic=False, redo="プロジェクトのメニューの 2)")
    def setup_files(self) -> None:
        """ルール・agy の設定(deny / trustedWorkspaces)をプロジェクトに配置・更新する。"""
        setup_core.place_files(self.ask, self.current, self.prefix, self.config_dir)

    def project(self, target_arg: "str | None" = None) -> None:
        """対象を選んで(または指定されて)決め、ファイルを配置する(`--all` 用)。"""
        if target_arg:
            self.open_project(Path(target_arg).expanduser().resolve())
        else:
            self.open_project(*choose_target(self.ask))
        self.setup_files()

    def ready(self) -> bool:
        if not self.selected or self.project_json is None:
            print("  agy に登録されたプロジェクトが必要です。")
            return False
        return True

    # --- Google MCP ---
    @operation_method("Google（Drive・ドキュメント・スプレッドシート・スライド）の設定", redo="プロジェクトのメニューの 7)")
    def drive(self, gate: bool = False) -> None:
        if not self.ready():
            return
        ask = self.ask
        print("-- Google（google-sa-mcp）--")
        current = google_sa_mcp_setup.current_profile(self.target_dir)
        legacy = legacy_gdrive_profile(self.project_json)
        if gate and not ask.yes_no("Google Drive・ドキュメント・スプレッドシート・スライド（google-sa-mcp）を使いますか?",
                                   default=current is not None or legacy is not None):
            return
        if self.target_dir is None:
            print("  [スキップ] ディレクトリが無いので、MCP の登録（.agents/mcp_config.json）は行えません。")
            return
        if re.search(r"\s", str(self.target_dir)):
            print("  [スキップ] プロジェクトのパスに空白があると、許可エントリを安全に作れません。")
            return
        if current and not gate:
            self.drive_menu()
            return
        self.configure_profile(current or self.pick_profile(legacy), legacy)

    @operation_method("Google の登録", redo="プロジェクトのメニューの 7) → 1)")
    def configure_profile(self, profile: str, legacy: "str | None" = None) -> None:
        """プロファイルの用意(無ければ作る。旧 Drive CLI のものがあれば引き継ぐ)と、このプロジェクトへの登録・許可。"""
        ask = self.ask
        print(f"  プロファイル: {profile}（{google_sa_mcp_setup.profile_path(profile)}）")
        others = profile_users(profile, self.project_id)
        if others:
            print(f"  [注意] このプロファイルは {', '.join(others)} と共有です（同じサービスアカウントです）。")
        try:
            existing = google_sa_mcp_setup.read_profile(profile)
        except ValueError as e:
            print(f"  [警告] {e}。直してから再実行してください。")
            return
        if existing is None:
            creds = legacy_credentials(self.config_dir, legacy, profile) if legacy else None
            if creds is None:
                creds = ask_new_credentials(ask, profile)
            if creds is None:
                return
            print(f"  [書込] プロファイルを {google_sa_mcp_setup.write_profile(profile, creds)} に保存しました")
        setup_core.attach_drive(ask, self.current, profile)

    def drive_menu(self) -> None:
        """設定済みの Google の更新メニュー。"""
        ask = self.ask
        while True:
            current = google_sa_mcp_setup.current_profile(self.target_dir)
            if not current:
                return
            others = profile_users(current, self.project_id)
            shared = f"  共有: {', '.join(others)}" if others else ""
            key = choose(ask, f"Google（google-sa-mcp）— プロファイル {current}{shared}",
                         [("1", "登録・許可・スキルを最新にする"),
                          ("2", "認証情報（サービスアカウントの鍵）を入れ直す"),
                          ("3", "別のプロファイルに切り替える／専用に作り直す"),
                          ("4", "このプロジェクトの Google 設定を外す"),
                          ("b", "戻る")], "b")
            if key == "b":
                return
            if key == "1":
                self.configure_profile(current)
            elif key == "2":
                self.reset_credentials(current, others)
            elif key == "3":
                self.switch_profile(current)
            elif key == "4":
                self.detach_drive(current)
                return

    @operation_method("Google の認証情報の入れ直し", redo="プロジェクトのメニューの 7) → 2)")
    def reset_credentials(self, profile: str, others: "list[str]") -> None:
        ask = self.ask
        if others and not ask.yes_no(f"このプロファイルは {', '.join(others)} と共有です。入れ直すと、どちらにも反映されます。続けますか?",
                                    default=False):
            return
        creds = ask_new_credentials(ask, profile)
        if creds is None:
            return
        path = google_sa_mcp_setup.write_profile(profile, creds)
        print(f"  [書込] プロファイルを {path} に保存しました")
        if "file" not in creds and google_sa_mcp_setup.key_path(profile).exists():
            google_sa_mcp_setup.key_path(profile).unlink()
            print(f"  [削除] 使わなくなった鍵ファイル {google_sa_mcp_setup.key_path(profile)} を削除しました")
        write_google_skill(ask, self.target_dir, profile)

    @operation_method("Google のプロファイルの切り替え", atomic=False, redo="プロジェクトのメニューの 7) → 3)")
    def switch_profile(self, current: str) -> None:
        ask = self.ask
        own = default_profile_name(self.project_id)
        options, names = [], {}
        if current != own:
            exists = google_sa_mcp_setup.profile_path(own).exists()
            options.append(("n", f"このプロジェクト専用のプロファイル（{own}）を{'使う' if exists else '新しく作る'}"))
            names["n"] = own
        for i, name in enumerate([p for p in google_sa_mcp_setup.list_profiles() if p not in (current, own)], 1):
            users = profile_users(name, self.project_id)
            who = f"「{'」「'.join(users)}」プロジェクト" if users else f"プロファイル {name}"
            options.append((str(i), f"{who}と同じサービスアカウントを使う（{name}）"))
            names[str(i)] = name
        if not options:
            print("  切り替え先がありません（専用のプロファイルを使用中で、他のプロファイルもありません）。")
            return
        options.append(("b", "戻る"))
        key = choose(ask, "切り替え先", options, "b")
        if key == "b":
            return
        self.configure_profile(names[key])
        self.offer_delete_if_unused(current)

    @operation_method("Google 設定の取り外し", atomic=False, redo="プロジェクトのメニューの 7) → 4)")
    def detach_drive(self, current: str) -> None:
        setup_core.detach_drive(self.current)
        self.offer_delete_if_unused(current)

    def offer_delete_if_unused(self, profile: str) -> None:
        if profile_users(profile, self.project_id) or google_sa_mcp_setup.current_profile(self.target_dir) == profile:
            return
        if google_sa_mcp_setup.profile_path(profile).exists() and self.ask.yes_no(
                f"プロファイル {profile} はどのプロジェクトからも使われていません。鍵ごと削除しますか?", default=False):
            for f in google_sa_mcp_setup.delete_profile(profile):
                print(f"  [削除] {f} を削除しました")

    def pick_profile(self, legacy: "str | None" = None) -> str:
        """新しいプロファイルを作るか、他のプロジェクトのプロファイル(同じサービスアカウント)を使うかを選ぶ。"""
        new = default_profile_name(self.project_id)
        existing = [p for p in google_sa_mcp_setup.list_profiles() if p != new]
        if not existing:
            return new
        label = f"新しいプロファイルを作る（{new}）"
        if legacy:
            label += "（旧 Drive CLI の設定があれば引き継ぐ）"
        options = [("n", label)]
        names = {}
        for i, name in enumerate(existing, 1):
            users = profile_users(name, self.project_id)
            who = f"「{'」「'.join(users)}」プロジェクト" if users else f"プロファイル {name}"
            options.append((str(i), f"{who}と同じサービスアカウントを使う（{name}）"))
            names[str(i)] = name
        key = choose(self.ask, "Google（google-sa-mcp）のプロファイル", options, "n")
        return names.get(key, new)

    # --- Google カレンダー・メール ---
    @operation_method("Google カレンダー・メールの設定", redo="プロジェクトのメニューの 10)")
    def google(self, gate: bool = False) -> None:
        if not self.ready():
            return
        ask, prefix = self.ask, self.prefix
        print("-- Google カレンダー・メール --")
        current = current_google_profiles(self.project_json, prefix)
        if gate and not ask.yes_no("Google カレンダー・メールを使いますか?", default=bool(current)):
            return
        if re.search(r"\s", str(prefix)):
            print("  [スキップ] インストール先のパスに空白があると許可エントリを安全に作れません。")
            return
        if current and not gate:
            self.google_menu()
            return
        if not current:
            self.add_google_profile()

    def google_menu(self) -> None:
        ask, prefix = self.ask, self.prefix
        while True:
            current = current_google_profiles(self.project_json, prefix)
            if not current:
                return
            key = choose(ask, f"Google カレンダー・メール — プロファイル {', '.join(current)}",
                         [("1", "アカウント（プロファイル）を追加する"),
                          ("2", "プロファイルの方針を変更する"),
                          ("3", "プロファイルを、このプロジェクトから外す"),
                          ("b", "戻る")], "b")
            if key == "b":
                return
            if key == "1":
                self.add_google_profile()
                continue
            name = current[0]
            if len(current) > 1:
                options = [(str(i), n) for i, n in enumerate(current, 1)]
                picked = choose(ask, "どのプロファイルですか?", options + [("b", "戻る")], "b")
                if picked == "b":
                    continue
                name = current[int(picked) - 1]
            if key == "2":
                self.configure_google(name, gate=False)
            else:
                self.detach_google(name)

    @operation_method("Google プロファイルの追加", redo="プロジェクトのメニューの 10) → 1)")
    def add_google_profile(self) -> None:
        ask = self.ask
        name = ask.text("プロファイル名（アカウントの呼び名。例: personal / work）",
                        validate=lambda v: None if _PROFILE_NAME_RE.match(v) else "英数字と _ - だけ使えます")
        if not name:
            return
        self.configure_google(name, gate=True)

    @operation_method("Google プロファイルの方針", redo="プロジェクトのメニューの 10) → 2)")
    def configure_google(self, profile: str, gate: bool = True) -> None:
        ask, prefix, config_dir = self.ask, self.prefix, self.config_dir
        print(f"  プロファイル: {profile}（{google_profile_path(config_dir, profile)}）")
        policy = configure_google_profile(ask, config_dir, profile, gate)
        if policy is not None:
            setup_core.attach_google(ask, self.current, prefix, config_dir, policy)

    @operation_method("Google プロファイルの取り外し", atomic=False, redo="プロジェクトのメニューの 10) → 3)")
    def detach_google(self, profile: str) -> None:
        users = setup_core.detach_google(self.ask, self.current, self.prefix, self.config_dir, profile)
        path = google_profile_path(self.config_dir, profile)
        if not users and path.exists() and self.ask.yes_no(
                f"プロファイル {profile} はどのプロジェクトからも使われていません。トークンごと削除しますか?", default=False):
            path.unlink()
            print(f"  [削除] {path} を削除しました")

    # --- 認証情報 ---
    @operation_method("認証情報の設定", redo="プロジェクトのメニューの 9)")
    def credentials(self, gate: bool = False) -> None:
        if self.target_dir is None:
            print("  [スキップ] ディレクトリが無いので、認証情報の使い方（ルールファイル）を置けません")
            return
        ask, prefix, config_dir = self.ask, self.prefix, self.config_dir
        print("-- 認証情報（op など） --")
        current = current_cred_profile(self.target_dir)
        if gate and not ask.yes_no("認証情報（op など）を使いますか?", default=current is not None):
            return
        if re.search(r"\s", str(prefix)):
            print("  [スキップ] インストール先のパスに空白があると、コマンドを安全に書けません。")
            return
        if current:
            key = choose(ask, f"認証情報 — プロファイル {current}",
                         [("1", "値を入れ直す"), ("2", "別のプロファイルに切り替える"),
                          ("3", "このプロジェクトの認証情報の設定を外す"), ("b", "戻る")], "b")
            if key == "b":
                return
            if key == "3":
                setup_core.detach_credentials(ask, self.current)
                return
            name = current if key == "1" else self.pick_cred_profile()
        else:
            name = self.pick_cred_profile()
        if name is None:
            return
        names = configure_cred_profile(ask, config_dir, name)
        if names is None:
            return
        setup_core.attach_credentials(ask, self.current, prefix, name, names)

    def pick_cred_profile(self) -> "str | None":
        existing = cred_profile_names(self.config_dir)
        options = [("n", "新しいプロファイルを作る")] + [(str(i), f"既存のプロファイル {n} を使う")
                                                   for i, n in enumerate(existing, 1)]
        key = choose(self.ask, "認証情報のプロファイル", options, "n") if existing else "n"
        if key != "n":
            return existing[int(key) - 1]
        return self.ask.text("プロファイル名（英数字・_・-。複数のプロジェクトで共有できます）", default="op",
                             validate=lambda v: None if _PROFILE_NAME_RE.match(v) else "英数字・_・- だけです")

    # --- Slack ---
    def channel(self, options: "str | bool | None" = None) -> None:
        if self.project_id == "default-cli-project":
            print("  [スキップ] default-cli-project は agy の Web UI 専用のため、チャンネルに対応づけられません")
            return
        if not self.ready():
            return
        print("-- Slack チャンネル --" if not isinstance(options, str) else "-- チャンネルの任意設定 --")
        names = {"appearance": ("チャンネルの見た目", "4)"), "model": ("チャンネルのモデル", "5)")}
        name, key = names.get(options, ("Slack チャンネルの設定", "3)"))
        with operation(name, redo=f"プロジェクトのメニューの {key}"):
            configure_channel(self.ask, self.config_dir / "config.yaml", self.project_id, self.project_name, options,
                              inited=self.git_inited)

    @operation_method("インストール時の設定", redo="プロジェクトの一覧の t)")
    def tokens(self) -> None:
        print("-- Slack トークン・owner・プロジェクトの親ディレクトリ --")
        configure_tokens(self.ask, self.config_dir / "env")
        configure_owner(self.ask, self.config_dir / "config.yaml")
        configure_projects_root(self.ask, self.config_dir / "config.yaml", self.prefix)

    @operation_method("インストール時の設定", redo="プロジェクトの一覧の t)")
    def initial(self) -> None:
        """インストール時に端末で要る設定(Slack のトークン)の、まだのものだけを聞く(`--initial`。
        install.py が呼ぶ)。owner と管理チャンネルは、Slack から `claim` で登録する。"""
        if all(setup_core.token_states(self.config_dir / "env").values()):
            print("  [OK] Slack のトークンは、設定されています")
            return
        print("-- Slack のトークン --")
        configure_tokens(self.ask, self.config_dir / "env")

    # --- 状態 ---
    def mapped_channels(self, project_id: str) -> list[str]:
        return setup_core.mapped_channels(self.config_dir, project_id)

    def missing_tokens(self) -> "list[str]":
        return setup_core.missing_initial(self.config_dir)

    def channel_entries(self, project_id: str) -> "list[dict]":
        return setup_core.channel_entries(self.config_dir, project_id)

    def item_states(self) -> "dict[str, str]":
        """プロジェクトのメニューに出す、項目ごとの状態（設定済み / 未設定）。"""
        folder = self.target_dir
        ok_files = bool(folder) and not setup_problems(self.prefix, self.config_dir, folder)
        has_channel = bool(self.project_id and self.channel_entries(self.project_id))
        has_drive = bool(google_sa_mcp_setup.current_profile(folder))
        mark = lambda ok: "設定済み" if ok else "未設定"
        entries = self.channel_entries(self.project_id) if self.project_id else []
        group = lambda name: mark(any(e.get(k) for e in entries for k in CHANNEL_GROUPS[name][1]))
        return {"2": mark(ok_files), "3": mark(has_channel), "4": group("appearance"), "5": group("model"),
                "7": mark(has_drive),
                "9": mark(bool(current_cred_profile(folder))),
                "10": mark(bool(self.project_json is not None and current_google_profiles(self.project_json, self.prefix)))}

    def project_status(self, pr: dict) -> dict:
        return setup_core.project_status(self.prefix, self.config_dir, pr)

    def status(self) -> None:
        print("-- 現在の状態 --")
        if not self.selected:
            print("  プロジェクト: 未選択")
        else:
            print(f"  プロジェクト: {self.project_name or '未登録'}  {self.target_dir or '(ディレクトリ無し)'}")
        if self.project_json is not None:
            profile = google_sa_mcp_setup.current_profile(self.target_dir)
            print(f"  Google（google-sa-mcp）: {'プロファイル ' + profile if profile else '使わない'}")
            gp = current_google_profiles(self.project_json, self.prefix)
            print(f"  Google カレンダー・メール: {'プロファイル ' + ', '.join(gp) if gp else '使わない'}")
            cred = current_cred_profile(self.target_dir)
            print(f"  認証情報: {'プロファイル ' + cred if cred else '使わない'}")
            mine = self.mapped_channels(self.project_id)
            print(f"  Slack チャンネル: {', '.join(mine) if mine else '未設定'}")
        env = self.config_dir / "env"
        if env.exists():
            text = env.read_text(encoding="utf-8")
            for key, hint in (("SLACK_BOT_TOKEN", "xoxb-"), ("SLACK_APP_TOKEN", "xapp-")):
                value = bridge_config.get_env_value(text, key)
                print(f"  {key}: {'設定済み' if value and value != hint + '...' else '未設定'}")
        root = setup_core.current_projects_root(self.config_dir / "config.yaml")
        print(f"  プロジェクトの親ディレクトリ: {root or '未設定'}")

    def run_all(self, target_arg: "str | None" = None) -> None:
        self.project(target_arg)
        if self.project_json is not None:
            self.channel()
        self.tokens()
        if self.project_json is not None:
            self.drive(gate=True)
            self.google(gate=True)
            self.credentials(gate=True)
        print("\n完了。config.yaml の変更は再起動なしで反映されます（トークンを変えた場合は再起動してください）。")


# --- メニュー ------------------------------------------------------------------------

def choose(ask: Prompter, title: str, options: "list[tuple[str, str]]", default: str,
           prompt: str = "選択") -> str:
    """番号・キーを選ぶメニュー。Enter で default。"""
    has_q = any(k == "q" for k, _ in options)
    if not has_q:
        options = options + [("q", "終了")]
    print(f"\n{title}")
    for key, label in options:
        print(f"    {key}) {label}")
    keys = [k for k, _ in options]
    key = ask.text(prompt, default=default,
                   validate=lambda v: None if v in keys else "表示されている番号かキーを入力してください")
    if key == "q" and not has_q:
        raise QuitSetup               # この階層の項目ではなく、どの階層でも効く「終了」
    return key


def project_menu(session: Session) -> bool:
    """プロジェクトのメニュー。True を返したときは、セットアップ全体を終了する。"""
    ask = session.ask
    while True:
        st = session.item_states()
        options = [("1", "順に全部設定する（初めて・更新）"),
                   ("2", f"ルールを配置・更新する  [{st['2']}]"),
                   ("3", f"Slack チャンネルとの対応づけを設定する  [{st['3']}]"),
                   ("4", f"チャンネルの見た目を設定する（表示名・アイコン）  [{st['4']}]"),
                   ("5", f"チャンネルのモデルを設定する（モデル・effort）  [{st['5']}]"),
                   ("7", f"Google（Drive・ドキュメント・スプレッドシート・スライド）を設定する  [{st['7']}]"),
                   ("8", "現在の状態を表示する"),
                   ("9", f"認証情報（op など）を設定する  [{st['9']}]"),
                   ("10", f"Google カレンダー・メールを設定する  [{st['10']}]"),
                   ("b", "プロジェクトの一覧に戻る"),
                   ("q", "終了")]
        key = choose(ask, f"プロジェクト: {session.project_name or '未登録'}  {session.target_dir or ''}", options, "b")
        try:
            if key == "b":
                return False
            if key == "q":
                return True
            if key == "1":
                session.setup_files()
                if session.project_json is not None:
                    session.channel()
                    session.drive(gate=True)
                    session.google(gate=True)
                    session.credentials(gate=True)
            elif key == "2":
                session.setup_files()
            elif key == "3":
                session.channel(options=False)
            elif key in ("4", "5"):
                session.channel(options=("appearance", "model")[int(key) - 4])
            elif key == "7":
                session.drive()
            elif key == "8":
                session.status()
            elif key == "9":
                session.credentials()
            elif key == "10":
                session.google()
        except SetupError as e:           # 続けられない操作があっても、メニューは閉じない
            print(e)
        except SystemExit as e:           # 段階の中の sys.exit(メッセージ) も同じ
            if e.code not in (None, 0):
                print(e.code)


def main_menu(session: Session) -> None:
    ask = session.ask
    while True:
        projects = list_agy_projects()
        options = []
        for i, pr in enumerate(projects, 1):
            marks = session.mapped_channels(pr["id"])
            st = session.project_status(pr)
            label = (f"{pr['name']}  {pr['folder'] or '(ディレクトリ無し)'}  [{st['label']}]"
                     + (f"  Slack: {', '.join(marks)}" if marks else ""))
            if st["missing"]:
                label += f"\n         未設定（必須）: {', '.join(st['missing'])}"
            if st["optional"]:
                label += f"\n         未設定（任意）: {', '.join(st['optional'])}"
            for w in st["warnings"]:
                label += f"\n         ⚠ {w}"
            options.append((str(i), label))
        missing_tokens = session.missing_tokens()
        tok = f"未設定（必須）: {', '.join(missing_tokens)}" if missing_tokens else "設定済み"
        options += [("n", "新しいプロジェクトを作る"),
                    ("t", f"Slack app の設定とプロジェクトの親ディレクトリ（全体で共通）  [{tok}]"), ("q", "終了")]
        key = choose(ask, "agy-slack-bridge セットアップ — 設定するプロジェクトを選んでください",
                     options, "q")
        try:
            if key == "q":
                print("config.yaml の変更は再起動なしで反映されます（トークンを変えた場合は再起動してください）。")
                return
            if key == "t":
                session.tokens()
            elif key == "n":
                raw = ask.text("新しいプロジェクトのディレクトリのパス", paths=True)
                path = Path(raw).expanduser().resolve() if raw else None
                if path and confirm_existing_dir(ask, path):
                    session.open_project(path)
                    if project_menu(session):
                        key = "q"
            else:
                pr = projects[int(key) - 1]
                session.open_project(pr["folder"].resolve() if pr["folder"] else None, pr)
                if project_menu(session):
                    key = "q"
            if key == "q":
                print("config.yaml の変更は再起動なしで反映されます（トークンを変えた場合は再起動してください）。")
                return
        except SetupError as e:
            print(e)
        except SystemExit as e:
            if e.code not in (None, 0):
                print(e.code)
        except (KeyboardInterrupt, EOFError, QuitSetup):
            print(interrupt_message())
            return


def main(argv: "list[str] | None" = None, ask: "Prompter | None" = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", nargs="?", help="セットアップするプロジェクトのディレクトリ"
                    "（省略すると、登録済みのプロジェクトから選ぶか、パスを入力する）")
    ap.add_argument("--prefix", type=Path, default=HERE.parent)
    ap.add_argument("--bridge-config-dir", type=Path,
                    help="省略すると、インストール先に記録された設定ディレクトリ")
    ap.add_argument("--all", action="store_true", help="メニューを出さず、全部の段階を順に実行して終わる")
    ap.add_argument("--initial", action="store_true",
                    help="インストール時に要る設定（Slack のトークン）が、まだなら聞いて終わる")
    ap.add_argument("--claim-code", action="store_true",
                    help="owner と管理チャンネルを Slack から登録するためのコードを発行して終わる")
    args = ap.parse_args(argv)
    if args.bridge_config_dir is None:
        args.bridge_config_dir = bridge_config.default_config_dir(args.prefix.expanduser())
    print(f"設定ディレクトリ: {args.bridge_config_dir.expanduser()}")

    if args.claim_code:
        config_dir = args.bridge_config_dir.expanduser().resolve()
        if setup_core.current_owner(config_dir / "config.yaml"):
            sys.exit("owner は設定されています。登録し直すには、config.yaml の owner と admin_channel を消してください。")
        print(f"次のコードを、管理チャンネルで `/agy-setup claim <コード>` と入力してください（{claim.TTL_SEC // 60} 分有効）:\n\n"
              f"    {claim.create(config_dir)}\n")
        return

    if ask is None:
        if not sys.stdin.isatty():
            sys.exit("エラー: 対話形式のコマンドです。端末から実行してください。")
        ask = Prompter()

    prefix = args.prefix.expanduser().resolve()
    config_dir = args.bridge_config_dir.expanduser().resolve()
    if not (prefix / "bridge.py").exists() or not (prefix / "tools" / SAFETY_RULES).exists():
        sys.exit(f"エラー: {prefix} にインストールされていません。先に tools/install.py を実行してください。")

    if type(ask) is Prompter and not args.initial:   # 対話の実行だけ(テストの差し替えでは agy を呼ばない)
        prefetch_agy_models(config_dir)
    session = Session(ask, prefix, config_dir)
    _OPS["stack"].clear()
    _OPS["done"].clear()
    try:
        if args.initial:
            session.initial()
        elif args.all or type(ask) is not Prompter:   # 自動実行(テストの Prompter の差し替えを含む)は一本道
            session.run_all(args.target)
        elif args.target:
            print("終了: メニューと y/n の質問では q、どの質問でも Ctrl-C（確認が出ます）")
            session.open_project(Path(args.target).expanduser().resolve())
            project_menu(session)
        else:
            print("終了: メニューと y/n の質問では q、どの質問でも Ctrl-C（確認が出ます）")
            main_menu(session)
    except SetupError as e:
        sys.exit(str(e))
    except (KeyboardInterrupt, EOFError, QuitSetup):
        print(interrupt_message())


if __name__ == "__main__":
    main()
