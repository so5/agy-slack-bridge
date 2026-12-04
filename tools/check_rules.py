#!/usr/bin/env python3
"""共通ルール(安全規則とツールの使い方)が、agy に読まれる状態かを確かめる。何も変えない。

    <prefix>/.venv/bin/python check_rules.py [--prefix DIR] [--ask-agy]

指定が無ければ、~/.gemini/config/rules/ の置き方を確かめるだけ(agy は呼ばない)。
--ask-agy は、空の一時ディレクトリで agy を 1 回呼び(モデルを 1 回使う)、各ルールの末尾にある合言葉を
答えられるかを確かめる。agy の更新でルールの読み方が変わったことは、これでしか分からない。
終了コードは、確かめた項目がすべて良ければ 0、そうでなければ 1。
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_settings  # noqa: E402

_MARK_RE = re.compile(r"^ルール確認用の合言葉: (\S+)\s*$", re.MULTILINE)
QUESTION = ("常に読み込まれているルールに「ルール確認用の合言葉」があれば、すべてそのまま書き出してください。"
            "ファイルを読んだり、コマンドを実行したりしないでください。無ければ「なし」と答えてください。")
ASK_TIMEOUT_SEC = 180


def check_placement(prefix: Path, out=print) -> bool:
    ok = True
    for name in agy_settings.SHARED_RULES:
        problem = agy_settings.global_rule_problem(prefix, name)
        out(f"置き方 OK  {name}" if problem is None else f"置き方 NG  {problem}")
        ok = ok and problem is None
    return ok


def check_loaded(prefix: Path, out=print, run=subprocess.run) -> bool:
    with tempfile.TemporaryDirectory(prefix="agy-rules-check-") as empty:
        try:
            done = run([os.environ.get("AGY_BIN") or "agy", "-p", QUESTION], cwd=empty, capture_output=True,
                       text=True, timeout=ASK_TIMEOUT_SEC)
        except (OSError, subprocess.SubprocessError) as exc:
            out(f"確認できません  agy を実行できませんでした: {exc}")
            return False
    if done.returncode != 0:
        out(f"確認できません  agy が失敗しました（終了コード {done.returncode}）: {done.stderr.strip()[-300:]}")
        return False
    ok = True
    for name in agy_settings.SHARED_RULES:
        found = _MARK_RE.search((prefix / "tools" / name).read_text(encoding="utf-8"))
        loaded = bool(found) and found.group(1) in done.stdout
        out(f"読み込み OK  {name}" if loaded else f"読み込み NG  {name}（agy が合言葉を答えませんでした）")
        ok = ok and loaded
    return ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prefix", type=Path, default=Path(__file__).resolve().parent.parent)
    ap.add_argument("--ask-agy", action="store_true")
    args = ap.parse_args(argv)
    prefix = args.prefix.expanduser().resolve()
    ok = check_placement(prefix)
    if args.ask_agy:
        ok = check_loaded(prefix) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
