"""機密情報のコミット検査: gitleaks の導入(install.py)と、git フックの配置(setup_agy_project.py)。

gitleaks の版とチェックサムは gitleaks_release.json。版を変えるときは、このファイルを直して install.py を
再実行するか、`install.py --gitleaks-version X.Y.Z`。利用者が自分で入れた・更新した gitleaks は、そのまま使う。
置き場所の ~/.local/bin は、隔離(bwrap)の中では読み取り専用(sandbox.py)。"""
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import urllib.request
from pathlib import Path

import safe_files
from report import report

HERE = Path(__file__).resolve().parent
RELEASE_FILE = HERE / "gitleaks_release.json"
HOOK_SOURCE = HERE / "git-hooks" / "secret_check.py"
CONFIG_SOURCE = HERE / "git-hooks" / "gitleaks.toml"
HOOK_MARK = "agy-slack-bridge: secret check"
PLACEHOLDER = "GITLEAKS_PATHS = ()  # @GITLEAKS_PATHS@"
BASE_URL = "https://github.com/gitleaks/gitleaks/releases/download/v{v}/"
ARCHES = {"x86_64": "linux_x64", "amd64": "linux_x64", "aarch64": "linux_arm64", "arm64": "linux_arm64"}
MIN_GIT = (2, 31)                # reference-transaction と diff-tree --diff-merges


class GitleaksError(RuntimeError):
    pass


def binary_path(home: "Path | None" = None) -> Path:
    return (home or Path.home()) / ".local" / "bin" / "gitleaks"


def candidates(home: "Path | None" = None) -> "tuple[str, ...]":
    """フックが使う gitleaks(この順で、最初にあるもの)。"""
    return (str(binary_path(home)), "/usr/local/bin/gitleaks", "/usr/bin/gitleaks")


def find(home: "Path | None" = None) -> "str | None":
    return next((p for p in candidates(home) if os.path.isfile(p)), None)


def version_of(path: str) -> str:
    try:
        done = subprocess.run([path, "version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return "不明"
    return done.stdout.strip() or "不明"


# --- 導入 ----------------------------------------------------------------------

def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "gitleaks-installer"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def pinned() -> dict:
    return json.loads(RELEASE_FILE.read_text(encoding="utf-8"))


def expected_sha256(version: str, arch: str, get=fetch) -> str:
    """固定した版なら、同梱の値。ほかの版は、そのリリースの checksums.txt の値。"""
    release = pinned()
    if version == release["version"]:
        return release["sha256"][arch]
    name = f"gitleaks_{version}_{arch}.tar.gz"
    for line in get(BASE_URL.format(v=version) + f"gitleaks_{version}_checksums.txt").decode().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == name:
            return parts[0]
    raise GitleaksError(f"{version} の checksums.txt に {name} がありません")


def download(version: str, dest: Path, get=fetch, machine: "str | None" = None) -> None:
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise GitleaksError(f"版は X.Y.Z の形で指定してください: {version!r}")
    machine = machine or platform.machine()
    arch = ARCHES.get(machine.lower())
    if arch is None:
        raise GitleaksError(f"このマシン（{machine}）向けの配布物は扱えません。手で {dest} に入れてください")
    want = expected_sha256(version, arch, get)
    data = get(BASE_URL.format(v=version) + f"gitleaks_{version}_{arch}.tar.gz")
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise GitleaksError(f"チェックサムが一致しません（期待 {want}、実際 {got}）。導入しません")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        member = next((m for m in archive.getmembers() if m.name == "gitleaks" and m.isfile()), None)
        if member is None:
            raise GitleaksError("配布物に gitleaks がありません")
        body = archive.extractfile(member).read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(body)
    tmp.chmod(0o755)
    tmp.replace(dest)


def ensure_gitleaks(version: "str | None" = None, ask=None, get=fetch, home: "Path | None" = None) -> bool:
    """install.py から。version の指定があれば、その版を入れる(置き換える)。無ければ、すでにある gitleaks は
    版に関わらず触らず、無いときだけ、ask(質問する関数)で確かめて、固定の版を入れる。使えるなら True。"""
    found = find(home)
    if version is None:
        if found:
            report(f"  [OK] gitleaks {version_of(found)}（{found}。変更しません）")
            return True
        version = pinned()["version"]
        if ask is None or ask(f"gitleaks {version} をダウンロードして {binary_path(home)} に入れますか? [Y/n]: "
                              ).strip().lower() not in ("", "y", "yes"):
            report(f"  [警告] gitleaks がありません。コミット検査のあるプロジェクトでは、コミットがすべて止まります。"
                  f"導入するには `install.py --gitleaks-version {version}`、または手で入れてください。")
            return False
    try:
        download(version, binary_path(home), get)
    except (GitleaksError, OSError, tarfile.TarError) as exc:
        report(f"  [警告] gitleaks を導入できませんでした: {exc}")
        return False
    report(f"  [導入] gitleaks {version}（{binary_path(home)}）")
    return True


# --- フックの配置 ---------------------------------------------------------------

def hook_text(home: "Path | None" = None) -> str:
    text = HOOK_SOURCE.read_text(encoding="utf-8")
    assert PLACEHOLDER in text
    return text.replace(PLACEHOLDER, f"GITLEAKS_PATHS = {candidates(home)!r}")


def _is_ours(path: Path) -> bool:
    try:
        return path.is_file() and HOOK_MARK in path.read_text(encoding="utf-8", errors="replace")[:200]
    except OSError:
        return False


def _git_version() -> "tuple[int, int]":
    out = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
    match = re.search(r"(\d+)\.(\d+)", out)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def blocker(target_dir: Path) -> "str | None":
    """フックを置けない理由。置けるなら None。"""
    git = target_dir / ".git"
    if git.is_symlink() or not git.is_dir():
        return ".git がディレクトリではありません（worktree など）"
    hooks = git / "hooks"
    if hooks.is_symlink():
        return ".git/hooks がシンボリックリンクです"
    configured = subprocess.run(["git", "-C", str(target_dir), "config", "--get", "core.hooksPath"],
                                capture_output=True, text=True)
    if configured.returncode == 0:
        return f"core.hooksPath が設定されています（{configured.stdout.strip()}）"
    pre, reftx = hooks / "pre-commit", hooks / "reference-transaction"
    if (pre.exists() or pre.is_symlink()) and not _is_ours(pre):
        return "別の pre-commit フックがあります"
    if (reftx.exists() or reftx.is_symlink()) and not (reftx.is_symlink() and os.readlink(reftx) == "pre-commit"):
        return "別の reference-transaction フックがあります"
    return None


def installed(target_dir: Path) -> bool:
    hooks = target_dir / ".git" / "hooks"
    return _is_ours(hooks / "pre-commit") and os.access(hooks / "pre-commit", os.X_OK) \
        and (hooks / "gitleaks.toml").is_file()


def place_hooks(target_dir: Path, home: "Path | None" = None) -> bool:
    """コミット検査のフックを置く(自分のものは最新にする)。gitleaks.toml と secret-allow は、あれば触らない。"""
    reason = blocker(target_dir)
    if reason:
        report(f"  [警告] コミット検査のフックを置きません: {reason}。このプロジェクトでは、機密情報のコミットは検査されません。")
        return False
    hooks = target_dir / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    # プロジェクトの中なので、リンクをたどらずに書く(safe_files)
    pre, reftx, config = hooks / "pre-commit", hooks / "reference-transaction", hooks / "gitleaks.toml"
    text = hook_text(home)
    if pre.is_file() and pre.read_text(encoding="utf-8") == text and os.access(pre, os.X_OK):
        report("  [OK] コミット検査のフックは、すでに最新です")
    else:
        safe_files.write(target_dir, ".git/hooks/pre-commit", text, mode=0o755)
        report("  [配置] コミット検査のフック（.git/hooks/pre-commit）を置きました")
    if not config.exists():
        safe_files.write(target_dir, ".git/hooks/gitleaks.toml", CONFIG_SOURCE.read_bytes(), mode=0o644)
        report("  [配置] .git/hooks/gitleaks.toml（誤検知の例外は、人がここに書き足す）")
    if _git_version() < MIN_GIT:
        report(f"  [警告] git が {MIN_GIT[0]}.{MIN_GIT[1]} より古いので、reference-transaction フックは置きません"
              "（`rebase --continue` や `--no-verify` のコミットは検査されません）。")
        if reftx.is_symlink():
            reftx.unlink()
    elif not reftx.is_symlink():
        reftx.symlink_to("pre-commit")
        report("  [配置] .git/hooks/reference-transaction（pre-commit が動かない経路の検査）")
    if find(home) is None:
        report("  [警告] gitleaks がありません。入れるまで、このプロジェクトのコミットはすべて止まります（install.py を実行してください）。")
    return True
