#!/usr/bin/env python3
"""リリースのアーカイブと install.sh を作る(公開はしない)。GitHub のワークフローと手元の両方で使う。

    python3 tools/build_release.py [--out DIR] [--version X.Y.Z] [--repo OWNER/NAME]

入るのは git で追跡しているファイル(作業ツリーの今の内容)。版を指定しなければ、手元の版
(<VERSION>.0.dev<コミット数>。どのリリースよりも古い)になる。
"""
import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import version  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "so5/agy-slack-bridge"
EXCLUDED = ("tests/", ".github/", "requirements-dev.txt", ".gitignore")


def tracked(root: Path) -> "list[str]":
    done = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True)
    names = done.stdout.decode().split("\0")
    return sorted(n for n in names if n and not n.startswith(EXCLUDED) and (root / n).is_file())


def _member(name: str, data: bytes, executable: bool) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = len(data), 0o755 if executable else 0o644, 0
    return info


def build(out: Path, number: str, repo: str = DEFAULT_REPO, root: Path = REPO_ROOT) -> "tuple[Path, Path]":
    """(アーカイブ, install.sh)。"""
    if version.key(number) == version.key(None):
        raise ValueError(f"版の形が違います: {number}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError(f"リポジトリの形が違います: {repo}")
    out.mkdir(parents=True, exist_ok=True)
    top = f"agy-slack-bridge-{number}"
    archive = out / f"{top}.tar.gz"
    with open(archive, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as zipped, \
            tarfile.open(fileobj=zipped, mode="w") as tar:
        entries = [(n, (root / n).read_bytes(), bool((root / n).stat().st_mode & 0o100)) for n in tracked(root)
                   if n != version.RELEASE_NAME]
        entries.append((version.RELEASE_NAME, (json.dumps({"version": number}) + "\n").encode(), False))
        for name, data, executable in entries:
            tar.addfile(_member(f"{top}/{name}", data, executable), io.BytesIO(data))
    script = (root / "tools" / "install.sh.in").read_text(encoding="utf-8")
    for mark, value in (("@VERSION@", number), ("@REPO@", repo),
                        ("@SHA256@", hashlib.sha256(archive.read_bytes()).hexdigest())):
        script = script.replace(mark, value)
    installer = out / "install.sh"
    installer.write_text(script, encoding="utf-8")
    installer.chmod(0o755)
    return archive, installer


def main(argv: "list[str] | None" = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("dist"))
    ap.add_argument("--version", dest="number")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    args = ap.parse_args(argv)
    archive, installer = build(args.out.resolve(), args.number or version.local_version(REPO_ROOT), args.repo)
    print(f"{archive}\n{installer}\n\n入れるには:\n     sh {installer} --archive {archive}")


if __name__ == "__main__":
    main()
