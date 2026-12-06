"""`agy models` の一覧と、その共有キャッシュ。setup_agy_project.py(モデルの選択)が使う。
同じファイル(<設定ディレクトリ>/models-cache.json)を使う。どちらかが取得すれば、もう一方は agy を呼ばない。
鮮度は読む側が決める(ttl)。取得に失敗したときは、古いキャッシュを返す。"""
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

CACHE_NAME = "models-cache.json"


def parse(stdout: str) -> "list[tuple[str, str]]":
    """`id<TAB>表示名` の行を (id, 表示名) にする。"""
    models = []
    for line in stdout.splitlines():
        model_id, _, label = line.strip().partition("\t")
        if model_id:
            models.append((model_id, label.strip() or model_id))
    return models


def run_agy_models(agy_bin: str) -> "list[tuple[str, str]]":
    try:
        proc = subprocess.run([agy_bin, "models"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse(proc.stdout)


def load_cache(config_dir: Path) -> "tuple[float, list[tuple[str, str]]]":
    try:
        data = json.loads((Path(config_dir) / CACHE_NAME).read_text(encoding="utf-8"))
        return float(data["ts"]), [(m[0], m[1]) for m in data["models"]]
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return 0.0, []


def save_cache(config_dir: Path, models: "list[tuple[str, str]]") -> None:
    path = Path(config_dir) / CACHE_NAME
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")   # 同時に取得することがある
    try:
        tmp.write_text(json.dumps({"ts": time.time(), "models": models}, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)


# agy の一覧は、effort を ID の末尾に付けて並べる(…-low / …-high)。選ぶ時は、モデルと effort を分ける。
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_SUFFIX_RE = re.compile(rf"^(.+)-({'|'.join(EFFORTS)})$")


def split(model_id: str) -> "tuple[str, str | None]":
    found = _SUFFIX_RE.match(model_id)
    return (found[1], found[2]) if found else (model_id, None)


def _base_label(label: str, effort: "str | None") -> str:
    if not effort:
        return label
    words = r"x[\s-]?high|extra[\s-]high" if effort == "xhigh" else effort
    return re.sub(rf"[\s_-]*[(\[]?\s*(?:{words})\s*[)\]]?\s*$", "", label, flags=re.IGNORECASE).strip() or label


def families(models: "list[tuple[str, str]]") -> "dict[str, dict]":
    """モデル(effort を除いた ID) -> {"label": 表示名, "efforts": 選べる effort, "plain": effort 無しの ID もある}。
    一覧の順。"""
    found: dict = {}
    for model_id, label in models:
        base, effort = split(model_id)
        entry = found.setdefault(base, {"label": None, "efforts": [], "plain": False})
        if effort:
            entry["efforts"].append(effort)
        else:
            entry["plain"] = True
        if entry["label"] is None or not effort:
            text = _base_label(label, effort)
            entry["label"] = base if text == model_id else text
    for entry in found.values():
        entry["efforts"] = sorted(set(entry["efforts"]), key=EFFORTS.index)
    return found


def normalize(model: "str | None", effort: "str | None", known: dict) -> "tuple[str | None, str | None]":
    """設定の値を (モデル, effort) に分ける。ID に effort が付いた形(…-high)も受け付ける。"""
    if model and model not in known:
        base, suffix = split(model)
        if suffix and suffix in (known.get(base) or {}).get("efforts", ()):
            return base, effort or suffix
    return model, effort


def default_effort(family: dict) -> "str | None":
    """effort を指定しないと使えないモデルの初期値。指定しなくてよいモデルは None。"""
    if family["plain"] or not family["efforts"]:
        return None
    return "medium" if "medium" in family["efforts"] else family["efforts"][0]


def get_models(config_dir: Path, agy_bin: str, ttl: float) -> "list[tuple[str, str]]":
    """ttl 秒以内のキャッシュがあればそれを返す。無ければ agy に問い合わせて保存する。
    取得に失敗したら、古いキャッシュ(無ければ空)を返す。"""
    ts, cached = load_cache(config_dir)
    if cached and time.time() - ts < ttl:
        return cached
    fresh = run_agy_models(agy_bin)
    if fresh:
        save_cache(config_dir, fresh)
        return fresh
    return cached
