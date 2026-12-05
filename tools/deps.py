"""ブリッジに必須の OS の依存(bubblewrap、git、Python の venv)の確認と導入(install.py が使う)。

足りないものがあるときだけ、版と SHA-256 を固定した Cinc Client(tools/cinc_release.json)を入れて、
tools/chef/ のレシピを実行する。レシピは root で動くので、root が持つ場所(CHEF_ROOT)にコピーしてから
実行し、一般ユーザやエージェントが書き換えられる場所のものは実行しない。OS ごとの違いはレシピに閉じる。
入っているものの版は上げない。gitleaks と Python のパッケージは、ここでは扱わない。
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


def deploy(sudo: "list[str]", run=subprocess.run, source: "Path | None" = None,
           local: "Path | None" = None) -> None:
    """レシピと設定を、root が持つ場所にコピーする。`local`: 利用者のレシピ(<設定ディレクトリ>/tools)。"""
    source = source or CHEF_SOURCE
    run([*sudo, "install", "-d", "-m", "0755", str(CHEF_ROOT)], check=True)
    run([*sudo, "rm", "-rf", str(CHEF_ROOT / "cookbooks")], check=True)
    run([*sudo, "cp", "-R", str(source / "cookbooks"), str(CHEF_ROOT / "cookbooks")], check=True)
    if local is not None and (local / "cookbooks").is_dir():
        for book in sorted((local / "cookbooks").iterdir()):
            if book.is_dir() and not (source / "cookbooks" / book.name).exists():      # 同梱のものは置き換えない
                run([*sudo, "cp", "-R", str(book), str(CHEF_ROOT / "cookbooks" / book.name)], check=True)
    run([*sudo, "cp", "--remove-destination", str(source / "client.rb"), str(CHEF_ROOT / "client.rb")], check=True)
    run([*sudo, "chown", "-R", "root:root", str(CHEF_ROOT)], check=True)
    run([*sudo, "chmod", "-R", "u=rwX,go=rX", str(CHEF_ROOT)], check=True)


def run_recipes(sudo: "list[str]", run=subprocess.run, source: "Path | None" = None) -> None:
    deploy(sudo, run, source)
    run([*sudo, str(CINC), "--config", str(CHEF_ROOT / "client.rb"), "--override-runlist", RUN_LIST], check=True)


# --- /agy-setup からのツールの導入 ---------------------------------------------------------

WRAPPER_PATH = Path("/usr/local/sbin/agy-tool-install")
SUDOERS_PATH = Path("/etc/sudoers.d/agy-slack-bridge")
_USER_RE = re.compile(r"[a-z_][a-z0-9_.-]*\$?")


def merged_catalog(local: "Path | None" = None, builtin: "Path | None" = None) -> dict:
    """同梱の定義と、利用者の定義(<設定ディレクトリ>/tools/catalog.json。同梱の名前は置き換えない)。"""
    tools = json.loads((builtin or HERE / "tool_catalog.json").read_text(encoding="utf-8"))["tools"]
    path = local / "catalog.json" if local else None
    if path and path.exists():
        for name, entry in json.loads(path.read_text(encoding="utf-8"))["tools"].items():
            tools.setdefault(name, entry)
    return {"tools": tools}


def enable_tool_install(user: str, config_dir: Path, *, run=subprocess.run, download=fetch,
                        target: "Platform | None" = None, release: "dict | None" = None,
                        euid: "int | None" = None) -> None:
    """/agy-setup から、定義にあるツールだけを入れられるようにする: レシピと定義を root の場所にコピーし、
    専用コマンドを置いて、そのコマンドだけを `user` にパスワード無しの sudo で許す。"""
    target, release = target or detect(), release or load_release()
    if not _USER_RE.fullmatch(user) or user == "root":
        raise ValueError(f"ブリッジを動かすユーザーの名前が使えません: {user!r}")
    if target.key not in release["packages"]:
        raise ValueError(f"この OS（{target.key}）では使えません")
    sudo = [] if (os.geteuid() if euid is None else euid) == 0 else ["sudo"]
    local = config_dir / "tools"
    catalog = merged_catalog(local)
    if not cinc_installed(release["version"], run):
        install_cinc(target, release, sudo, run, download)
    deploy(sudo, run, local=local)
    with tempfile.TemporaryDirectory(prefix="agy-tools-") as tmp:
        (Path(tmp) / "tool_catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2),
                                                     encoding="utf-8")
        (Path(tmp) / "sudoers").write_text(f"{user} ALL=(root) NOPASSWD: {WRAPPER_PATH}\n", encoding="utf-8")
        run([*sudo, "install", "-m", "0644", "-o", "root", "-g", "root", str(Path(tmp) / "tool_catalog.json"),
             str(CHEF_ROOT / "tool_catalog.json")], check=True)
        run([*sudo, "install", "-m", "0755", "-o", "root", "-g", "root", str(HERE / "agy_tool_install.py"),
             str(WRAPPER_PATH)], check=True)
        run([*sudo, "visudo", "-cf", str(Path(tmp) / "sudoers")], check=True)
        run([*sudo, "install", "-m", "0440", "-o", "root", "-g", "root", str(Path(tmp) / "sudoers"),
             str(SUDOERS_PATH)], check=True)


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
    sudo = [] if (os.geteuid() if euid is None else euid) == 0 else ["sudo"]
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
