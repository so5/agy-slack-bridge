"""版の番号。リリースは `<VERSION>.<通し番号>`、手元のチェックアウトは `<VERSION>.0.dev<コミット数>` で、
同じ系列のどのリリースよりも古い。root の場所のレシピを置き換えるかどうかは、この新旧で決める。"""
import json
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_NAME = "release.json"
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:\.dev(\d+))?")


def key(text: "str | None") -> tuple:
    """比べるための値。読めない版は、いちばん古いものとする。"""
    found = _VERSION_RE.fullmatch(text or "")
    if not found:
        return (0, 0, 0, 0, 0)
    major, minor, patch, dev = found.groups()
    return (int(major), int(minor), int(patch), int(dev is None), int(dev or 0))


def read_release(path: Path) -> "str | None":
    try:
        value = json.loads(path.read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return value if isinstance(value, str) and _VERSION_RE.fullmatch(value) else None


def local_version(root: Path, run=subprocess.run) -> str:
    base = (root / "VERSION").read_text(encoding="utf-8").strip()
    count = "0"
    if (root / ".git").exists():
        try:
            done = run(["git", "-C", str(root), "rev-list", "--count", "HEAD"], capture_output=True, text=True,
                       timeout=30)
            if done.returncode == 0 and done.stdout.strip().isdigit():
                count = done.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return f"{base}.0.dev{count}"


def current(root: "Path | None" = None) -> str:
    """このインストール元(リリースのアーカイブか、チェックアウト)の版。"""
    root = root or REPO_ROOT
    return read_release(root / RELEASE_NAME) or local_version(root)
