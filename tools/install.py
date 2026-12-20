#!/usr/bin/env python3
"""
ブリッジ・ツール・フックを、固定のインストール先にインストールする(要・人間が実行)
================================================================================
エージェントが書き換えられる場所(各 agy プロジェクトの中、git のチェックアウト)に
権限モデルの要を置かないための、インストール手順です。インストール先は、
agy の deny ルールで読み書きを禁じる対象になります。

ふだんは、リリースの install.sh(1 コマンド)から実行されます(docs/install.md)。
使い方(アーカイブを展開した場所か、リポジトリのチェックアウトから):
    python3 tools/install.py [--prefix DIR] [--config-dir DIR] [--with-gdrive] [--with-google-sa-mcp [--google-sa-mcp-src SRC]]

  --prefix DIR       インストール先(既定: ~/.local/share/agy-slack-bridge)。
                     root で /opt 以下に入れる場合など、別の場所も指定できる。
  --config-dir DIR   設定ディレクトリ(既定: ~/.config/agy-slack-bridge)。
                     config.yaml / env のひな形を作る(既にあれば上書きしない)。
  --with-gdrive      tools/google_calendar.py・google_mail.py 用の Google 系パッケージも venv に入れる。
  --with-google-sa-mcp  google-sa-mcp(Drive/Docs/Sheets/Slides の MCP サーバー、別リポジトリ)を、専用の venv
                     (既定: ~/.local/share/google-sa-mcp、環境変数 GOOGLE_SA_MCP_HOME で変更)に入れる。
                     この場所と、google-sa-mcp の設定ディレクトリ(~/.config/google-sa-mcp、
                     GOOGLE_SA_MCP_CONFIG_DIR で変更)も、エージェントに読み書きさせない deny の対象になる
                     (この指定が無くても、deny は足す)。
  --google-sa-mcp-src SRC  google-sa-mcp の入手元(pip に渡す。ローカルのディレクトリか git の URL)。
                     既定: git+https://github.com/so5/google-sa-mcp.git。
  --gitleaks-version X.Y.Z
                     機密情報のコミット検査に使う gitleaks を、この版にする(~/.local/bin/gitleaks を置き換える)。
                     指定が無ければ、すでにある gitleaks は版に関わらず触らず、無いときだけ、端末で確かめて
                     固定の版(tools/gitleaks_release.json)を入れる。ダウンロードはチェックサムを確かめる。
  --no-gitleaks      gitleaks を確認も導入もしない。
  --no-deps          必須の OS の依存(bubblewrap、git、Python の venv)を確認も導入もしない。
  --install-deps     足りない依存を、聞かずに入れる(管理者権限を使う)。指定が無ければ、端末で確かめて
                     から入れる。導入には Cinc Client を使う(tools/deps.py、tools/chef/)。
  --no-venv          venv の作成とパッケージのインストールを行わない。
  --no-config        設定ディレクトリを作らない。
  --config-only      インストール先には触れず、設定ディレクトリと settings.json だけ
                     設定する(root で --prefix /opt/... に入れた後、通常ユーザーで実行する)。
  --no-settings      ~/.gemini/antigravity-cli/settings.json、~/.gemini/config/hooks.json、
                     ~/.gemini/config/rules/ を書き換えない。
  --no-setup         端末の質問(ツールの導入の準備、レシピの更新、Slack のトークン)をしない。claim のコードも
                     表示しない。レシピの更新が要るときは、そのためのコマンドを警告で表示する。
  --enable-tool-install
                     Slack の /agy-setup から、定義にあるツールを入れられるようにする: レシピと定義を root の
                     場所に置き、専用コマンドを置いて、それだけをパスワード無しの sudo で許す。
  --update-recipes   root の場所のレシピ・ツールの定義・専用コマンドがこの版より古ければ、聞かずに更新する
                     (sudo を使う)。
  --replace-recipes  root の場所のほうが新しくても、この版のものに置き換える(sudo を使う)。

レシピ、ツールの定義、専用コマンドは、root が持つ場所(/opt/agy-slack-bridge-chef と
/usr/local/sbin/agy-tool-install)だけに置き、インストール先には写しません。このマシンの全インストールで
共有します。中身が変わったときだけ、理由を示して sudo を使います。

settings.json には、インストール先と設定ディレクトリを agy のエージェントに読み書き
させない deny ルール(と、agy 自身の設定を読ませない deny)を追加します。許可(allow)は
書きません。共通ルール(安全規則とツールの使い方)は、~/.gemini/config/rules/ にインストール先への
リンクとして置きます(ブリッジ経由でない agy にも読まれます。同じ名前の別のものがあれば、変えません)。以前の版が hooks.json に登録した script-integrity フックは、廃止したので
外します(他のフックは残す)。これはプロジェクトに依らない machine-wide の設定なので、ここで行います
(root で実行したときは、root のホームの settings.json を書いてしまうので行いません。
通常ユーザーでの --config-only で行います)。

端末のときは、Slack のトークン(まだなら)を聞きます。最後に、起動の仕方と、owner と管理チャンネルを
Slack から登録するためのコード(`/agy-setup claim <コード>`)を表示します。

インストール先のレイアウトはリポジトリと同じです:
    <prefix>/bridge.py, policy.py, requirements*.txt, config.example.yaml, env.example
    <prefix>/release.json        (入れた版)
    <prefix>/tools/              (setup_agy_project.py, google_sa_mcp_setup.py ...。chef/ は写さない)
    <prefix>/agents/             (エージェントの層。docs/m4-design.md)
    <prefix>/.venv/
    <prefix>/systemd/agy-slack-bridge.service   (このインストール先を指す unit)

冪等です。再実行するとコードを入れ替えます(アップグレード)。設定ディレクトリの
既存ファイルは決して上書きしません。インストールしたファイルは読み取り専用(0444)で
置きます(同じユーザーなら chmod できるので、事故防止であって防御ではありません。
防御は deny ルールと、root 所有のインストール先です)。
"""
import argparse
import getpass
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_settings  # noqa: E402
import bridge_config  # noqa: E402
import claim  # noqa: E402
import commit_check  # noqa: E402
import deps  # noqa: E402
import version  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PREFIX = Path("~/.local/share/agy-slack-bridge").expanduser()
DEFAULT_CONFIG_DIR = Path("~/.config/agy-slack-bridge").expanduser()

# リポジトリ直下から、そのままコピーするファイル。
ROOT_FILES = ["bridge.py", "policy.py", "requirements.txt", "requirements-gdrive.txt",
              "config.example.yaml", "env.example", "slack-app-manifest.yaml", "LICENSE"]
# ディレクトリごと同期するもの(インストール先に残った古いファイルは消す)。
SYNC_DIRS = ["tools", "agents"]
IGNORED_NAMES = {"__pycache__", ".pytest_cache"}
ROOT_ONLY = {"chef"}                     # tools/ の直下で、root の場所にだけ置くもの(以前の版の写しは消える)
INSTALL_COMMAND_ENV = "AGY_INSTALL_COMMAND"      # install.sh が、もう一度実行する方法を入れる

SYSTEMD_UNIT = """\
# Logs go to the journal:
#   journalctl --user -u agy-slack-bridge.service
[Unit]
Description=Slack <-> Antigravity CLI (agy) bridge
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={prefix}
EnvironmentFile={config_dir}/env
Environment=AGY_BRIDGE_CONFIG={config_dir}/config.yaml
Environment=AGY_BRIDGE_STATE_DB={config_dir}/state.sqlite3
{agy_line}ExecStart={prefix}/.venv/bin/python {prefix}/bridge.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""


def install_file(src: Path, dest: Path) -> bool:
    """src を dest へ 0444 でコピーする。内容が同じなら何もしない。変えたら True。"""
    if dest.exists() and dest.read_bytes() == src.read_bytes():
        os.chmod(dest, 0o444)
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() or dest.is_symlink():
        dest.unlink()  # 0444 のファイルは、置き場のディレクトリが書ければ消せる
    shutil.copyfile(src, dest)
    os.chmod(dest, 0o444)
    return True


def sync_tree(src: Path, dest: Path, skip: "set[str]" = frozenset()) -> list[str]:
    """src の木を dest に写す。dest にしか無いファイルは消す。変えたパスの一覧を返す。"""
    changed = []
    wanted = set()
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        if any(part in IGNORED_NAMES for part in rel.parts) or rel.parts[0] in skip or path.suffix == ".pyc":
            continue
        if path.is_dir():
            (dest / rel).mkdir(parents=True, exist_ok=True)
        else:
            wanted.add(rel)
            if install_file(path, dest / rel):
                changed.append(str(rel))
    if dest.is_dir():
        for path in sorted(dest.rglob("*"), reverse=True):
            rel = path.relative_to(dest)
            if path.is_dir():
                if not any(path.iterdir()):
                    path.rmdir()
            elif rel not in wanted:
                path.unlink()
                changed.append(f"{rel} (削除)")
    return changed


def install_code(prefix: Path) -> None:
    if prefix.resolve() == REPO_ROOT:
        sys.exit("エラー: インストール先がこのチェックアウト自身です。別の --prefix を指定してください。")
    prefix.mkdir(parents=True, exist_ok=True)
    for name in ROOT_FILES:
        if (REPO_ROOT / name).exists() and install_file(REPO_ROOT / name, prefix / name):
            print(f"  [更新] {name}")
    for d in SYNC_DIRS:
        for rel in sync_tree(REPO_ROOT / d, prefix / d, ROOT_ONLY):
            print(f"  [更新] {d}/{rel}")
    write_release(prefix)


def write_release(prefix: Path) -> None:
    """入れた版を、インストール先に書く。"""
    number = version.current(REPO_ROOT)
    path = prefix / version.RELEASE_NAME
    if version.read_release(path) != number:
        if path.exists():
            path.unlink()
        path.write_text(json.dumps({"version": number}) + "\n", encoding="utf-8")
        os.chmod(path, 0o444)
    print(f"  [版] {number}")


def install_venv(prefix: Path, with_gdrive: bool) -> None:
    venv = prefix / ".venv"
    if not (venv / "bin" / "python").exists():
        print("  [作成] .venv")
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    reqs = ["-r", str(prefix / "requirements.txt")]
    if with_gdrive:
        reqs += ["-r", str(prefix / "requirements-gdrive.txt")]
    subprocess.run([str(venv / "bin" / "pip"), "install", "-q", *reqs], check=True)
    print("  [OK] パッケージ" + (" (gdrive 含む)" if with_gdrive else ""))


GOOGLE_SA_MCP_SRC_DEFAULT = "git+https://github.com/so5/google-sa-mcp.git"


def install_google_sa_mcp(mcp_home: Path, src: str, run=subprocess.run) -> None:
    """google-sa-mcp を、専用の venv(<mcp_home>/.venv)に入れる(再実行でアップグレード)。
    起動するのは <mcp_home>/.venv/bin/google-sa-mcp。"""
    venv = mcp_home / ".venv"
    if not (venv / "bin" / "python").exists():
        print(f"  [作成] {venv}")
        mcp_home.mkdir(parents=True, exist_ok=True)
        run([sys.executable, "-m", "venv", str(venv)], check=True)
    run([str(venv / "bin" / "pip"), "install", "-q", "--upgrade", src], check=True)
    print(f"  [OK] google-sa-mcp（{venv / 'bin' / 'google-sa-mcp'}）")


def agy_environment_line() -> str:
    """systemd --user の PATH は最小限(~/.local/bin を含まない)なので、agy の絶対パスを
    AGY_BIN として unit に書く。見つからなければ書かずに警告する。"""
    found = shutil.which("agy")
    if found:
        return f"Environment=AGY_BIN={Path(found).resolve()}\n"
    print("  [警告] agy が PATH に見つかりません。unit に AGY_BIN を書けませんでした。"
          "agy の絶対パスを env ファイルの AGY_BIN に設定してください（systemd の PATH は最小限です）。")
    return ""


def write_systemd_unit(prefix: Path, config_dir: Path) -> None:
    unit = prefix / "systemd" / "agy-slack-bridge.service"
    text = SYSTEMD_UNIT.format(prefix=prefix, config_dir=config_dir, agy_line=agy_environment_line())
    unit.parent.mkdir(parents=True, exist_ok=True)
    if unit.exists():
        unit.unlink()
    unit.write_text(text, encoding="utf-8")
    os.chmod(unit, 0o444)
    print(f"  [生成] {unit}")


def create_config(prefix: Path, config_dir: Path) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(config_dir, 0o700)
    for sample, name, mode in (("config.example.yaml", "config.yaml", 0o600),
                               ("env.example", "env", 0o600)):
        dest = config_dir / name
        if dest.exists():
            print(f"  [OK] {dest} は既にある（変更しない）")
            continue
        shutil.copyfile(prefix / sample, dest)
        os.chmod(dest, mode)
        print(f"  [作成] {dest}")


def check_bwrap(run=subprocess.run, which=shutil.which) -> bool:
    """ブリッジは agy を必ず bwrap の中で動かす。使えるかを確かめて、使えなければ警告する。"""
    bwrap = which("bwrap")
    if not bwrap:
        problem = "bwrap が見つかりません（bubblewrap パッケージを入れてください）"
    else:
        try:
            run([bwrap, "--version"], check=True, capture_output=True, timeout=30)
            run([bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "true"],
                check=True, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", None)
            problem = "bwrap を起動できません: " + (detail.decode(errors="replace").strip() if detail else str(exc))
        else:
            print(f"  [OK] bwrap（{bwrap}）")
            return True
    print(f"  [警告] {problem}。このままでは、ブリッジは agy を実行しません。")
    return False


def apply_settings(prefix: Path, config_dir: Path) -> None:
    agy_settings.update_settings(agy_settings.machine_wide_deny_rules(prefix, config_dir, Path.home()))
    agy_settings.remove_global_hook()
    agy_settings.place_global_rules(prefix)


def setup_command(prefix: Path, config_dir: Path) -> list[str]:
    python = prefix / ".venv" / "bin" / "python"
    return [str(python if python.exists() else sys.executable),
            str(prefix / "tools" / "setup_agy_project.py"),
            "--prefix", str(prefix), "--bridge-config-dir", str(config_dir)]


def _run_setup(cmd: list[str], runner) -> None:
    # Ctrl-C は端末が前面のプロセス全員に送る。親がここで落ちると、実行中のセットアップも
    # 道連れに止まり、終了の確認ダイアログも出せない。親は受けて何もしない(子は exec で
    # 既定の動作に戻る。SIG_IGN だと子にも引き継がれてしまうので、関数を指定する)。
    old = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        runner(cmd)
    finally:
        signal.signal(signal.SIGINT, old)


def run_initial_setup(prefix: Path, config_dir: Path, runner=subprocess.run) -> None:
    """インストールに要る設定のうち、端末で入れるもの(Slack のトークン)の、まだのものを聞く。"""
    print("\n=== Slack のトークン ===")
    _run_setup([*setup_command(prefix, config_dir), "--initial"], runner)


def install_command(args: "list[str]") -> str:
    """このインストーラを、`args` を足してもう一度実行するコマンド。"""
    base = os.environ.get(INSTALL_COMMAND_ENV) or f"python3 {shlex.quote(str(REPO_ROOT / 'tools' / 'install.py'))}"
    return " ".join([base, *(shlex.quote(a) for a in args)])


def _yes(input_fn, question: str, default: bool) -> bool:
    try:
        answer = input_fn(question).strip().lower()
    except (KeyboardInterrupt, EOFError):
        return False
    return answer in (("", "y", "yes") if default else ("y", "yes"))


def update_recipes(input_fn, update: bool, replace: bool, keep_args: "list[str]", as_root: bool = False) -> None:
    """root の場所のレシピ・ツールの定義・専用コマンドが古ければ、更新する。中身を読んで比べて、
    変わっていなければ管理者権限を使わない。更新しないときは、必ずそのためのコマンドを表示する。"""
    state = deps.root_state()
    if state.status == "absent" or (state.status == "current" and not replace):
        return
    print("=== レシピとツールの定義(root の場所) ===")
    what = "、".join(state.changed) or "全部"
    have = state.installed or "版の記録なし"
    if state.status == "newer" and not replace:
        print(f"  [OK] このマシンには、この版({state.offered})より新しいもの({have})があるので、置き換えません。\n"
              f"  この版のものにする場合:\n     {install_command([*keep_args, '--replace-recipes'])}")
        return
    print(f"  変わったもの: {what}（このマシン: {have} → この版: {state.offered}）")
    print(f"  これは root が持つ {deps.CHEF_ROOT} などにあり、このマシンの全インストールで共有します。\n"
          "  更新には管理者権限（sudo）を使います。")
    agreed = update or replace or as_root or (input_fn is not None and _yes(input_fn, "更新しますか? [Y/n]: ", True))
    if agreed:
        try:
            deps.deploy(deps.sudo_prefix())
            print("  [OK] 更新しました")
            return
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"  [警告] 更新できませんでした: {exc}")
    print("  [警告] 古いままです。ツールの追加や直しは反映されません。更新するには:\n"
          f"     {install_command([*keep_args, '--update-recipes'])}")


def offer_tool_install(requested: bool, replace: bool, input_fn, keep_args: "list[str]") -> None:
    """Slack の `/agy-setup` から、定義にあるツールを入れられるようにする(管理者権限を使うので、
    指定されたときか、端末で同意したときだけ)。準備してあれば、何もしない。"""
    if not requested and (input_fn is None or deps.WRAPPER_PATH.exists()):
        return
    if deps.WRAPPER_PATH.exists() and not replace and deps.tool_install_enabled() \
            and deps.root_state().status in ("current", "newer"):
        print("=== ツールの導入の準備 ===\n  [OK] 準備してあります")
        return
    if not requested and not _yes(
            input_fn, "Slack の /agy-setup から、定義にあるツールを入れられるようにしますか?\n"
            "  （管理者権限（sudo）で準備し、専用コマンド 1 つだけを、このユーザーにパスワード無しの sudo で許します） [y/N]: ",
            False):
        return
    print("=== ツールの導入の準備 ===")
    try:
        deps.enable_tool_install(getpass.getuser(), replace=replace)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"  [警告] 準備できませんでした: {exc}\n  もう一度試すには:\n"
              f"     {install_command([*keep_args, '--enable-tool-install'])}")
        return
    print(f"  [OK] {deps.WRAPPER_PATH} を使えるようにしました")


def handle_root_area(args, as_root: bool, input_fn, keep_args: "list[str]") -> None:
    """root の場所のもの(レシピ、ツールの定義、専用コマンド)の更新と、ツールの導入の準備。"""
    if not deps.has_source():                       # インストール先から実行した(--config-only)
        if args.enable_tool_install or args.update_recipes or args.replace_recipes:
            print("  [警告] ここにはレシピがありません。リリースのインストーラ(install.sh)か、チェックアウトから"
                  "実行してください。")
        return
    update_recipes(input_fn, args.update_recipes, args.replace_recipes, ["--no-setup", *keep_args], as_root)
    if not as_root:
        offer_tool_install(args.enable_tool_install, args.replace_recipes, input_fn, keep_args)


ADMIN_CHANNEL_HOWTO = "（自分とボットだけの非公開チャンネル。まだ無ければ作り、そこで /invite してボットを招待します）"


def next_steps(prefix: Path, config_dir: Path, show_code: bool) -> None:
    """インストールの後にすること。"""
    unit = prefix / "systemd" / "agy-slack-bridge.service"
    print("\n=== 次にすること ===")
    print("1. 起動します（設定を変えた再インストールの後は、restart）:\n"
          f"     mkdir -p ~/.config/systemd/user && cp {unit} ~/.config/systemd/user/\n"
          "     systemctl --user daemon-reload && systemctl --user enable --now agy-slack-bridge.service\n"
          "     loginctl enable-linger \"$USER\"")
    text = ""
    try:
        text = (config_dir / "config.yaml").read_text(encoding="utf-8")
    except OSError:
        pass
    command = (re.search(r"^setup_command\s*:\s*[\"']?(/[a-z0-9_-]+)", text, re.M) or [None, "/agy-setup"])[1]
    if not re.search(r"^owner\s*:\s*[\"']?[UW][A-Z0-9]", text, re.M):
        where = f"2. Slack の管理チャンネル{ADMIN_CHANNEL_HOWTO}で、"
        if show_code and text:
            print(f"{where}次を実行します（{claim.TTL_SEC // 60} 分有効）:\n\n"
                  f"     {command} claim {claim.create(config_dir)}\n")
        else:
            print(f"{where}claim します。コードは次で発行します:\n     "
                  + " ".join(setup_command(prefix, config_dir)) + " --claim-code")
    elif not re.search(r"^admin_channel\s*:", text, re.M):
        print(f"2. 管理チャンネルにするチャンネル{ADMIN_CHANNEL_HOWTO}で、{command} を実行します。")
    else:
        print(f"2. 設定は、管理チャンネルの {command} で行います。")
    print("端末で設定する場合:\n     " + " ".join(setup_command(prefix, config_dir)))


def main(argv: "list[str] | None" = None, input_fn=input, runner=subprocess.run) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prefix", type=Path, default=DEFAULT_PREFIX)
    ap.add_argument("--config-dir", type=Path, default=None)
    ap.add_argument("--with-gdrive", action="store_true")
    ap.add_argument("--with-google-sa-mcp", action="store_true")
    ap.add_argument("--google-sa-mcp-src", default=GOOGLE_SA_MCP_SRC_DEFAULT)
    ap.add_argument("--gitleaks-version")
    ap.add_argument("--no-gitleaks", action="store_true")
    ap.add_argument("--no-deps", action="store_true")
    ap.add_argument("--install-deps", action="store_true")
    ap.add_argument("--no-venv", action="store_true")
    ap.add_argument("--no-config", action="store_true")
    ap.add_argument("--config-only", action="store_true")
    ap.add_argument("--no-settings", action="store_true")
    ap.add_argument("--no-setup", action="store_true")
    ap.add_argument("--enable-tool-install", action="store_true")
    ap.add_argument("--update-recipes", action="store_true")
    ap.add_argument("--replace-recipes", action="store_true")
    args = ap.parse_args(argv)

    prefix = args.prefix.expanduser().resolve()
    recorded = bridge_config.recorded_config_dir(prefix)     # 指定が無ければ、このインストール先の前回のもの
    config_dir = (args.config_dir or recorded or DEFAULT_CONFIG_DIR).expanduser().resolve()
    as_root = hasattr(os, "geteuid") and os.geteuid() == 0
    skip_config = args.no_config
    if as_root and args.config_dir is None and not args.config_only:
        print("  [注意] root で実行しているため、設定ディレクトリは作りません"
              "（通常ユーザーで `install.py --config-only` を実行してください）。")
        skip_config = True

    if not args.config_only and not args.no_deps:
        print("=== 必須の依存 ===")
        interactive = input_fn is not input or sys.stdin.isatty()
        left = deps.ensure(input_fn if interactive else None, args.install_deps)
        if "Python の venv" in left and not args.no_venv:
            sys.exit("エラー: Python の venv が無いと、インストールを続けられません。")

    if not args.config_only:
        print(f"=== インストール: {prefix} ===")
        install_code(prefix)
        if not args.no_venv:
            install_venv(prefix, args.with_gdrive)
        write_systemd_unit(prefix, config_dir)
        print("=== 隔離（bwrap） ===")
        check_bwrap()
        if args.with_google_sa_mcp:
            print("=== google-sa-mcp ===")
            install_google_sa_mcp(agy_settings.google_sa_mcp_dirs()[0], args.google_sa_mcp_src, runner)
    elif not (prefix / "config.example.yaml").exists():
        sys.exit(f"エラー: {prefix} にインストールされていません。先に install.py を実行してください。")

    if not args.no_gitleaks and not as_root:
        print("=== gitleaks（機密情報のコミット検査） ===")
        interactive = input_fn is not input or sys.stdin.isatty()
        commit_check.ensure_gitleaks(args.gitleaks_version, input_fn if interactive else None)

    if not skip_config:
        print(f"=== 設定ディレクトリ: {config_dir} ===")
        create_config(prefix, config_dir)
        try:
            bridge_config.record_config_dir(prefix, config_dir)
        except OSError:                          # root が持つインストール先に、通常ユーザーで --config-only
            if config_dir != DEFAULT_CONFIG_DIR.resolve():
                print(f"  [警告] {prefix} に設定ディレクトリを記録できません。インストール先の道具には、"
                      f"--bridge-config-dir {config_dir} を付けてください")

    if as_root and not args.config_only:
        print("  [注意] root で実行しているため、settings.json は書き換えません。")
    elif not args.no_settings:
        print("=== agy の settings.json・hooks.json・共通ルール ===")
        apply_settings(prefix, config_dir)

    interactive = input_fn is not input or sys.stdin.isatty()
    ask = input_fn if interactive and not args.no_setup else None
    keep_args = []                               # もう一度実行するコマンドに引き継ぐ指定
    if prefix != DEFAULT_PREFIX.resolve():
        keep_args += ["--prefix", str(prefix)]
    if config_dir != DEFAULT_CONFIG_DIR.resolve():
        keep_args += ["--config-dir", str(config_dir)]
    if args.with_gdrive:
        keep_args.append("--with-gdrive")
    if args.with_google_sa_mcp:
        keep_args.append("--with-google-sa-mcp")
    handle_root_area(args, as_root, ask, keep_args)
    if as_root and not args.config_only:
        print(f"\n次に、通常ユーザーで `python3 {prefix}/tools/install.py --prefix {prefix} --config-only` を実行してください。")
        return
    if ask is not None and not skip_config:
        run_initial_setup(prefix, config_dir, runner)
    next_steps(prefix, config_dir, show_code=ask is not None)


if __name__ == "__main__":
    main()
