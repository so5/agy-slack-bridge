"""実行の前後で、ファイルが新しく作られた・中身が変わったかを調べる。

ブリッジは、返答にリンクされたファイルのうち、その実行で作られた・変わったものだけを自動で
Slack に添付する(聞かれただけの既存ファイルの中身は出さない)。そのための、実行を始める前の控え。
「変わった」と言える根拠が無いもの(控えきれなかったもの)は、変わっていない扱いにする。
"""
import hashlib
import os
import stat
from pathlib import Path

# 中を見ないディレクトリ。ここのファイルは控えないので、自動では添付しない。
SKIPPED_DIRS = (".git", "node_modules", ".venv", "venv", "__pycache__")
MAX_FILES = 5000
MAX_HASH_BYTES = 500 * 1024 * 1024      # 1 回の控えで、新たに読む量の上限

_LARGE = "large"                        # 添付の上限より大きい(中身は控えない)
_CACHE: dict = {}                       # path -> (stat の要点, ハッシュ)


def digest(path: Path, max_bytes: int) -> "str | None":
    """通常のファイルの中身のハッシュ。読めない、大きすぎるときは None。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            data = f.read(max_bytes + 1)
    except OSError:
        return None
    return None if len(data) > max_bytes else hashlib.sha256(data).hexdigest()


class Snapshot:
    def __init__(self, roots: "list[Path]", suffixes: "set[str]", max_bytes: int):
        self.roots = [Path(os.path.realpath(r)) for r in roots]
        self.suffixes, self.max_bytes = suffixes, max_bytes
        self.files: dict = {}           # path -> ハッシュ(分からなければ None)
        self.complete = True
        read = 0
        for root in self.roots:
            for folder, dirs, names in os.walk(root):       # ディレクトリのリンクはたどらない
                dirs[:] = [d for d in dirs if d not in SKIPPED_DIRS]
                for name in names:
                    if os.path.splitext(name)[1].lower() not in suffixes:
                        continue
                    path = os.path.join(folder, name)
                    try:
                        info = os.lstat(path)
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    if len(self.files) >= MAX_FILES:
                        self.complete = False
                        return
                    key = (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino)
                    cached = _CACHE.get(path)
                    if cached and cached[0] == key:
                        self.files[path] = cached[1]
                        continue
                    found = None
                    if info.st_size > max_bytes:
                        found = _LARGE
                    elif read + info.st_size > MAX_HASH_BYTES:
                        self.complete = False
                    else:
                        read += info.st_size
                        found = digest(Path(path), max_bytes)
                    if found:
                        _CACHE[path] = (key, found)
                    self.files[path] = found

    def changed(self, path: Path) -> bool:
        """`path`(実体のパス)が、控えの後に作られた、または中身が変わったと言えるか。"""
        now = digest(path, self.max_bytes)
        if now is None:
            return False
        if str(path) in self.files:
            before = self.files[str(path)]
            return before is not None and before != now
        root = next((r for r in self.roots if r in path.parents), None)
        if root is None or not self.complete or set(path.relative_to(root).parts[:-1]) & set(SKIPPED_DIRS):
            return False
        # 新しい名前でも、もとからある中身(コピーや名前の変更)なら、作られたものとは扱わない
        return now not in self.files.values()
