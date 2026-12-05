"""エージェントが書き換えられるディレクトリ(プロジェクト)に、隔離の外から安全に触るための部品。

setup と /agy-setup は隔離の外で動くので、エージェントが置いたシンボリックリンクをたどると、
プロジェクトの外(ブリッジの設定など)を読み書きしてしまう。ここでは、プロジェクトの直下から
1 段ずつ、リンクをたどらずに開く。確かめた後で差し替えられても、たどらない。
"""
import contextlib
import contextvars
import errno
import os
import secrets
import stat
from pathlib import Path


class Unsafe(Exception):
    """プロジェクトの中のシンボリックリンクなどで、安全に扱えない。"""


_JOURNAL: contextvars.ContextVar = contextvars.ContextVar("safe_files_journal", default=None)


@contextlib.contextmanager
def journal():
    """この中(呼んだスレッドだけ)の write / remove を記録する。{root: {相対パス: 変更}}。変更は
    {"before": 最初に書く直前の状態, "after": 最後に書いた状態, "tainted": 間に他の書き換えがあった}。
    状態は (git のモード, 中身)。無ければ None。"""
    changes: dict = {}
    token = _JOURNAL.set(changes)
    try:
        yield changes
    finally:
        _JOURNAL.reset(token)


def _state(dir_fd: int, name: str) -> "tuple[str, bytes] | None":
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return "120000", os.fsencode(os.readlink(name, dir_fd=dir_fd))
    if not stat.S_ISREG(info.st_mode):
        return "?", b""
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd), "rb") as f:
        return ("100755" if info.st_mode & 0o100 else "100644"), f.read()


def _note(root: Path, rel, before, after) -> None:
    changes = _JOURNAL.get()
    if changes is None:
        return
    entry = changes.setdefault(Path(root), {}).get(Path(rel).as_posix())
    if entry is None:
        changes[Path(root)][Path(rel).as_posix()] = {"before": before, "after": after, "tainted": False}
    else:
        entry["tainted"] = entry["tainted"] or entry["after"] != before
        entry["after"] = after


def _parts(rel) -> "tuple[str, ...]":
    parts = Path(rel).parts
    if not parts or Path(rel).is_absolute() or ".." in parts:
        raise Unsafe(f"プロジェクトからの相対パスではありません: {rel}")
    return parts


def _parent(root: Path, rel, create: bool) -> "tuple[int | None, str]":
    """(親ディレクトリの fd, 名前)。親が無く create でなければ fd は None。"""
    parts = _parts(rel)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    os.close(fd)
                    return None, parts[-1]
                os.mkdir(part, dir_fd=fd)
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise Unsafe(f"{root / Path(*parts[:-1])} の途中に、シンボリックリンクかファイルがあります。"
                                 "プロジェクトの外に書かないように、中止しました。手で確認してください。") from None
                raise
            os.close(fd)
            fd = nxt
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd, parts[-1]


def read(root: Path, rel) -> "bytes | None":
    """中身。無ければ None。シンボリックリンクや通常でないファイルは Unsafe。"""
    fd, name = _parent(root, rel, create=False)
    if fd is None:
        return None
    try:
        try:
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise Unsafe(f"{root / rel} はシンボリックリンクです") from None
            raise
        with os.fdopen(handle, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise Unsafe(f"{root / rel} は通常のファイルではありません")
            return f.read()
    finally:
        os.close(fd)


def write(root: Path, rel, data: "str | bytes", mode: "int | None" = None) -> None:
    """置き換えて書く(親ディレクトリは作る)。置き場所がシンボリックリンクなら、リンクそのものを置き換える。"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    fd, name = _parent(root, rel, create=True)
    try:
        try:
            old = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            old = None
        if old is not None and stat.S_ISDIR(old.st_mode):
            raise Unsafe(f"{root / rel} はディレクトリです")
        before = _state(fd, name) if _JOURNAL.get() is not None else None
        tmp = f".{name}.{secrets.token_hex(6)}.tmp"
        handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=fd)
        try:
            with os.fdopen(handle, "wb") as f:
                if mode is None and old is not None and stat.S_ISREG(old.st_mode):
                    mode = stat.S_IMODE(old.st_mode)
                if mode is not None:
                    os.fchmod(f.fileno(), mode)
                f.write(data)
                executable = os.fstat(f.fileno()).st_mode & 0o100
            os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
            _note(root, rel, before, ("100755" if executable else "100644", data))
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=fd)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(fd)


def remove(root: Path, rel) -> None:
    """ファイル(またはリンクそのもの)を消す。無ければ何もしない。"""
    fd, name = _parent(root, rel, create=False)
    if fd is None:
        return
    try:
        before = _state(fd, name) if _JOURNAL.get() is not None else None
        os.unlink(name, dir_fd=fd)
        _note(root, rel, before, None)
    except FileNotFoundError:
        pass
    finally:
        os.close(fd)
