"""owner と管理チャンネルを、Slack から一度だけ登録するためのコード。

owner が未設定のブリッジは、`/agy-setup claim <コード>` にだけ反応する。コードは端末で発行し
(install.py の最後、または `setup_agy_project.py --claim-code`)、マシンを触れる人だけが読める。
保存するのはハッシュだけ。期限が過ぎるか、MAX_TRIES 回間違えると無効になる。
"""
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

FILE_NAME = "claim.json"
TTL_SEC = 60 * 60
MAX_TRIES = 5
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"       # 読み間違えやすい字(I, O, 0, 1)は使わない
LENGTH = 12


def _normal(code: str) -> str:
    return "".join(c for c in code.upper() if c.isalnum())


def _digest(code: str) -> str:
    return hashlib.sha256(_normal(code).encode()).hexdigest()


def _save(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def create(config_dir: Path, ttl: int = TTL_SEC, now: "float | None" = None) -> str:
    """新しいコードを発行する(前のコードは使えなくなる)。"""
    code = "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))
    _save(config_dir / FILE_NAME, {"sha256": _digest(code), "expires": (now or time.time()) + ttl, "tries": 0})
    return "-".join(code[i:i + 4] for i in range(0, LENGTH, 4))


def verify(config_dir: Path, code: str, now: "float | None" = None) -> "str | None":
    """正しければコードを使い切って None。そうでなければ理由。"""
    path = config_dir / FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        expected, expires, tries = str(data["sha256"]), float(data["expires"]), int(data["tries"])
    except (OSError, ValueError, KeyError, TypeError):
        return "使えるコードがありません。端末でコードを発行してください"
    if (now or time.time()) > expires:
        path.unlink(missing_ok=True)
        return "コードの期限が切れています。端末で発行し直してください"
    if hmac.compare_digest(expected, _digest(code)):
        path.unlink(missing_ok=True)
        return None
    if tries + 1 >= MAX_TRIES:
        path.unlink(missing_ok=True)
        return "コードが違います。回数の上限なので、このコードは無効にしました。端末で発行し直してください"
    _save(path, {"sha256": expected, "expires": expires, "tries": tries + 1})
    return "コードが違います"
