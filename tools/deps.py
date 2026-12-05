"""ブリッジに必須の OS の依存(bubblewrap、git、Python の venv)の確認と導入(install.py が使う)。

足りないものがあるときだけ、版と SHA-256 を固定した Cinc Client(tools/cinc_release.json)を入れて、
レシピを実行する。レシピは root で動くので、root が持つ場所(CHEF_ROOT)に置いたものだけを実行し、
一般ユーザやエージェントが書き換えられる場所のものは実行しない。OS ごとの違いはレシピに閉じる。
入っているものの版は上げない。gitleaks と Python のパッケージは、ここでは扱わない。

レシピ、ツールの定義、専用コマンドの管理は root の場所だけで行う。インストール先(ユーザー側)には置かず、
インストール元(リリースのアーカイブか、チェックアウト)の tools/chef/ から、root の場所に置く。ここは
マシンの全インストールで共有するので、新しい版は置き換え、古い版は指定が無ければ置き換えない。
"""
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import version

HERE = Path(__file__).resolve().parent
RELEASE_PATH = HERE / "cinc_release.json"
CHEF_SOURCE = HERE / "chef"
CHEF_ROOT = Path("/opt/agy-slack-bridge-chef")
CINC = Path("/opt/cinc/bin/cinc-client")
APPARMOR_PROFILE = Path("/etc/apparmor.d/bwrap-userns-restrict")
OS_RELEASE = Path("/etc/os-release")
ARCHES = {"x86_64": "x86_64", "amd64": "x86_64"}
MAX_PACKAGE_BYTES = 500 * 1024 * 1024
RUN_LIST = "recipe[agy_base]"


@dataclass(frozen=True)
class Platform:
    id: str
    version: str
    arch: str

    @property
    def key(self) -> str:
        # RHEL 系は、メジャー番号の中では同じパッケージを使う
        version = self.version.split(".")[0] if self.id == "rocky" else self.version
        return f"{self.id}-{version}-{self.arch}"

    @property
    def debian(self) -> bool:
        return self.id in ("ubuntu", "debian")


def detect(os_release: "Path | None" = None, machine: "str | None" = None) -> Platform:
    values = {}
    try:
        for line in (os_release or OS_RELEASE).read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip().strip("\"'")
    except OSError:
        pass
    machine = machine or platform.machine()
    return Platform(values.get("ID", "unknown"), values.get("VERSION_ID", ""), ARCHES.get(machine, machine))


def _has_venv() -> bool:
    # Ubuntu は、python3-venv が無いと ensurepip が無く、venv に pip が入らない
    return all(importlib.util.find_spec(name) is not None for name in ("venv", "ensurepip"))


def missing(target: Platform, which=shutil.which, has_venv=_has_venv, profile: "Path | None" = None) -> "list[str]":
    found = []
    if not which("bwrap"):
        found.append("bubblewrap")
    if not which("git"):
        found.append("git")
    if not has_venv():
        found.append("Python の venv")
    if target.id == "ubuntu" and not (profile or APPARMOR_PROFILE).exists():
        found.append("AppArmor の bwrap 用プロファイル")
    return found


def load_release(path: "Path | None" = None) -> dict:
    return json.loads((path or RELEASE_PATH).read_text(encoding="utf-8"))


def fetch(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError(f"https ではありません: {url}")
    with urllib.request.urlopen(url, timeout=300) as response:
        data = response.read(MAX_PACKAGE_BYTES + 1)
    if len(data) > MAX_PACKAGE_BYTES:
        raise ValueError("パッケージが大きすぎます")
    return data


def cinc_installed(version: str, run=subprocess.run, cinc: "Path | None" = None) -> bool:
    cinc = cinc or CINC
    if not cinc.exists():
        return False
    done = run([str(cinc), "--version"], capture_output=True, text=True)
    return done.returncode == 0 and version in done.stdout


def install_cinc(target: Platform, release: dict, sudo: "list[str]", run=subprocess.run, download=fetch) -> None:
    package = release["packages"][target.key]
    print(f"  [取得] Cinc Client {release['version']}（{package['url']}）")
    data = download(package["url"])
    if hashlib.sha256(data).hexdigest() != package["sha256"]:
        raise ValueError("Cinc のパッケージのチェックサムが一致しません。入れません")
    name = package["url"].rsplit("/", 1)[1]
    placed = CHEF_ROOT / name
    run([*sudo, "install", "-d", "-m", "0755", str(CHEF_ROOT)], check=True)
    with tempfile.TemporaryDirectory(prefix="agy-cinc-") as tmp:
        (Path(tmp) / name).write_bytes(data)
        run([*sudo, "install", "-m", "0644", str(Path(tmp) / name), str(placed)], check=True)
    # 手元のファイルは、確かめた後でも書き換えられる。root の場所に置いたものを、もう一度確かめる
    run([*sudo, "sha256sum", "--check", "--status", "-"], input=f"{package['sha256']}  {placed}\n", text=True,
        check=True)
    installer = ["apt-get", "install", "-y"] if target.debian else ["dnf", "install", "-y"]
    run([*sudo, *installer, str(placed)], check=True)
    run([*sudo, "rm", "-f", str(placed)], check=True)


# --- root の場所(レシピ、ツールの定義、専用コマンド) ----------------------------------------

CATALOG_NAME = "tool_catalog.json"
WRAPPER_NAME = "agy_tool_install.py"
WRAPPER_PATH = Path("/usr/local/sbin/agy-tool-install")
SUDOERS_PATH = Path("/etc/sudoers.d/agy-slack-bridge")
_USER_RE = re.compile(r"[a-z_][a-z0-9_.-]*\$?")


def sudo_prefix(euid: "int | None" = None) -> "list[str]":
    return [] if (os.geteuid() if euid is None else euid) == 0 else ["sudo"]


def has_source(source: "Path | None" = None) -> bool:
    """レシピの元があるか(インストール先から実行したときは無い)。"""
    return ((source or CHEF_SOURCE) / "cookbooks").is_dir()


def _tree(root: Path) -> "dict[str, bytes]":
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts}


def _same(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


@dataclass(frozen=True)
class RootState:
    """root の場所と、インストール元の比較。status は absent / current / stale / newer。"""
    status: str
    changed: "tuple[str, ...]" = ()
    installed: "str | None" = None
    offered: str = ""


def root_state(source: "Path | None" = None, offered: "str | None" = None) -> RootState:
    """読むだけで比べる(管理者権限は使わない)。"""
    source, offered = source or CHEF_SOURCE, offered or version.current()
    if not (CHEF_ROOT / "cookbooks").is_dir():
        return RootState("absent", offered=offered)
    installed = version.read_release(CHEF_ROOT / version.RELEASE_NAME)
    changed = []
    try:
        if _tree(source / "cookbooks") != _tree(CHEF_ROOT / "cookbooks") \
                or not _same(source / "client.rb", CHEF_ROOT / "client.rb"):
            changed.append("レシピ")
    except OSError:
        changed.append("レシピ")
    if not _same(source / CATALOG_NAME, CHEF_ROOT / CATALOG_NAME):
        changed.append("ツールの定義")
    if WRAPPER_PATH.exists() and not _same(source / WRAPPER_NAME, WRAPPER_PATH):
        changed.append("専用コマンド")
    if not changed:
        return RootState("current", installed=installed, offered=offered)
    status = "newer" if version.key(installed) > version.key(offered) else "stale"
    return RootState(status, tuple(changed), installed, offered)


def _install_wrapper(sudo: "list[str]", run, source: Path) -> None:
    run([*sudo, "install", "-m", "0755", "-o", "root", "-g", "root", str(source / WRAPPER_NAME),
         str(WRAPPER_PATH)], check=True)


def deploy(sudo: "list[str]", run=subprocess.run, source: "Path | None" = None,
           offered: "str | None" = None) -> None:
    """レシピ、設定、ツールの定義を root の場所に置く。専用コマンドを置いてあれば、それも新しくする。"""
    source, offered = source or CHEF_SOURCE, offered or version.current()
    run([*sudo, "install", "-d", "-m", "0755", str(CHEF_ROOT)], check=True)
    run([*sudo, "rm", "-rf", str(CHEF_ROOT / "cookbooks")], check=True)
    run([*sudo, "cp", "-R", str(source / "cookbooks"), str(CHEF_ROOT / "cookbooks")], check=True)
    for name in ("client.rb", CATALOG_NAME):
        run([*sudo, "cp", "--remove-destination", str(source / name), str(CHEF_ROOT / name)], check=True)
    with tempfile.TemporaryDirectory(prefix="agy-release-") as tmp:
        path = Path(tmp) / version.RELEASE_NAME
        path.write_text(json.dumps({"version": offered}) + "\n", encoding="utf-8")
        run([*sudo, "cp", "--remove-destination", str(path), str(CHEF_ROOT / version.RELEASE_NAME)], check=True)
    run([*sudo, "chown", "-R", "root:root", str(CHEF_ROOT)], check=True)
    run([*sudo, "chmod", "-R", "u=rwX,go=rX", str(CHEF_ROOT)], check=True)
    if WRAPPER_PATH.exists():
        _install_wrapper(sudo, run, source)


def run_recipes(sudo: "list[str]", run=subprocess.run, source: "Path | None" = None) -> None:
    """必須の依存のレシピを、root の場所のもので実行する。そこが無いか古ければ、先に置く。"""
    if root_state(source).status in ("absent", "stale"):
        deploy(sudo, run, source)
    run([*sudo, str(CINC), "--config", str(CHEF_ROOT / "client.rb"), "--override-runlist", RUN_LIST], check=True)


# --- /agy-setup からのツールの導入 ---------------------------------------------------------

def tool_install_enabled(run=subprocess.run) -> bool:
    """このユーザーが、専用コマンドをパスワード無しで実行できるか(一覧を見るだけで、何も実行しない)。"""
    if not WRAPPER_PATH.exists():
        return False
    done = run(["sudo", "-n", "-l", str(WRAPPER_PATH)], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return done.returncode == 0


def enable_tool_install(user: str, *, replace: bool = False, run=subprocess.run, download=fetch,
                        target: "Platform | None" = None, release: "dict | None" = None,
                        euid: "int | None" = None, source: "Path | None" = None) -> None:
    """/agy-setup から、定義にあるツールだけを入れられるようにする: レシピと定義を root の場所に置き、
    専用コマンドを置いて、そのコマンドだけを `user` にパスワード無しの sudo で許す。root の場所のほうが
    新しければ、`replace` でない限り、そのレシピと定義を使う。"""
    target, release = target or detect(), release or load_release()
    source = source or CHEF_SOURCE
    if not _USER_RE.fullmatch(user) or user == "root":
        raise ValueError(f"ブリッジを動かすユーザーの名前が使えません: {user!r}")
    if target.key not in release["packages"]:
        raise ValueError(f"この OS（{target.key}）では使えません")
    sudo = sudo_prefix(euid)
    if not cinc_installed(release["version"], run):
        install_cinc(target, release, sudo, run, download)
    state = root_state(source)
    if replace or state.status in ("absent", "stale"):
        deploy(sudo, run, source)
    if not WRAPPER_PATH.exists() or replace or state.status != "newer":
        _install_wrapper(sudo, run, source)
    with tempfile.TemporaryDirectory(prefix="agy-tools-") as tmp:
        sudoers = Path(tmp) / "sudoers"
        sudoers.write_text(f"{user} ALL=(root) NOPASSWD: {WRAPPER_PATH}\n", encoding="utf-8")
        run([*sudo, "visudo", "-cf", str(sudoers)], check=True)
        run([*sudo, "install", "-m", "0440", "-o", "root", "-g", "root", str(sudoers), str(SUDOERS_PATH)],
            check=True)


def ensure(input_fn=None, assume_yes: bool = False, *, target: "Platform | None" = None, run=subprocess.run,
           download=fetch, check=missing, release: "dict | None" = None, euid: "int | None" = None) -> "list[str]":
    """足りない依存を、確かめてから入れる。まだ足りないものを返す(空なら揃っている)。
    `input_fn`: 端末で聞く関数(端末でなければ None)。`assume_yes`: 聞かずに入れる。"""
    target = target or detect()
    wanted = check(target)
    if not wanted:
        print("  [OK] 必須の依存（bubblewrap、git、Python の venv）は入っています")
        return []
    print(f"  足りないもの: {'、'.join(wanted)}")
    release = release or load_release()
    if target.key not in release["packages"]:
        print(f"  [警告] この OS（{target.key}）では自動で入れません。手で入れてから、もう一度実行してください。")
        return wanted
    sudo = sudo_prefix(euid)
    print(f"  Cinc Client {release['version']}（無ければ入れます）で入れます。管理者権限を使います"
          f"{'（sudo のパスワードを聞かれることがあります）' if sudo else ''}。")
    if not assume_yes:
        if input_fn is None:
            print("  [警告] 端末ではないので、入れません。端末で install.py を実行するか、--install-deps を指定してください。")
            return wanted
        try:
            answer = input_fn("入れますか? [Y/n]: ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            answer = "n"
        if answer not in ("", "y", "yes"):
            print("  [スキップ] 入れませんでした")
            return wanted
    try:
        if not cinc_installed(release["version"], run):
            install_cinc(target, release, sudo, run, download)
        run_recipes(sudo, run)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"  [警告] 依存を入れられませんでした: {exc}")
    left = check(target)
    print(f"  [警告] まだ足りません: {'、'.join(left)}" if left else "  [OK] 必須の依存を入れました")
    return left
