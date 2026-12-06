"""実行中に agy が行った操作の記録の表し方と、ブリッジが中断した後に agy へ渡す定型の指示。

記録は agy の `tool_call` の通知をブリッジが状態 DB に残したもので、agy を呼ばずに一覧にできる。
1つのスクリプトの中の進み具合や、実行中の出力は分からない(通知が無い)。
"""
import re

STARTED, WAITING, DONE, FAILED, DENIED = "started", "waiting", "done", "failed", "denied"
_MARKS = {DONE: "✅", FAILED: "❌", STARTED: "⏳", WAITING: "✋", DENIED: "🚫"}
_EXIT = "exit:"      # done, with an exit code other than 0 (`exit:3`). Not a failure as such: grep, diff
_LEGEND = ("✅ 完了 / ⚠️ 終了コードが 0 以外（失敗とは限らない） / ❌ 失敗 / ⏳ 完了を確認できていない / "
           "✋ 許可待ち（未実行） / 🚫 拒否")
MAX_LISTED = 30
MAX_LINE = 150


def completed_status(raw_output) -> str:
    """The status of an operation agy reports as completed: a command that exited non-zero is
    reported as completed too, with the code in its output."""
    code = raw_output.get("exit_code") if isinstance(raw_output, dict) else None
    return f"{_EXIT}{code}" if isinstance(code, int) and code != 0 else DONE


def merged_status(old: "str | None", new: str) -> str:
    """通知で届いた状態 `new` を、記録済みの `old` に重ねる。後から届く途中の通知で、結果や、
    ブリッジだけが知っていること(許可待ち・拒否)を消さない。"""
    if old is None or new == DONE or new.startswith(_EXIT):
        return new
    if new == STARTED:
        return old
    if new == FAILED and old == DENIED:
        return old
    return new


def lines(ops: "list[tuple[str, str]]") -> "list[str]":
    """ops: 古い順の (内容, 状態)。1操作1行。多いときは新しいほうを残す。"""
    out = []
    if len(ops) > MAX_LISTED:
        out.append(f"（これより前の {len(ops) - MAX_LISTED} 件は省略）")
    for describe, status in ops[-MAX_LISTED:]:
        text = " ".join(describe.split()).replace("`", "'")
        if len(text) > MAX_LINE:
            text = text[:MAX_LINE] + "…"
        if status.startswith(_EXIT):
            out.append(f"⚠️ `{text}` (終了コード {status[len(_EXIT):]})")
        else:
            out.append(f"{_MARKS.get(status, '⏳')} `{text}`")
    return out


# 利用者に見せる文は、IT の専門家でない人が読む前提で書く。操作の一覧(コマンド)は見せない(ログに残す)。
STOPPED_NOTICE = ":warning: システムの再起動で、作業が途中で止まりました。"
CHECKING_NOTICE = STOPPED_NOTICE + "どこまで進んだか確認します。"
BEFORE_START_NOTICE = ":warning: システムの再起動で、作業を始める前に止まりました。"
NOT_CHECKED = "どこまで進んだか、確認できませんでした。「続きをやる」を選ぶと、済んでいる分を確かめてから進めます。"
QUESTION = "中断した作業をどうしますか？（このスレッドへの返信でも指示できます）"
# 確認の報告は2行: 何の途中で止まったか(⏳)と、そこまでの結果(✅ か ⚠️)。
_REPORT_HEAD = "⏳"
_REPORT_MARKS = (_REPORT_HEAD, "✅", "⚠")


def report_part(text: str) -> "str | None":
    """確認の返答のうち、指示した形の報告の行(前置きなど、ほかの行は落とす)。形になっていなければ None。"""
    found = [line.strip().lstrip("-*• ") for line in text.splitlines()]
    found = [line for line in found if line.startswith(_REPORT_MARKS)]
    while found and not found[0].startswith(_REPORT_HEAD):
        found.pop(0)
    return "\n".join(found) or None


def quota_note(error: str) -> "str | None":
    """利用上限で確認できなかったときの一文。ほかの理由なら None。"""
    if "quota" not in error.lower():
        return None
    reset = re.search(r"Resets in (?:(\d+)h)?(?:(\d+)m)?", error)
    hours, minutes = (reset.group(1), reset.group(2)) if reset else (None, None)
    when = (f"{hours}時間" if hours else "") + (f"{minutes}分" if minutes else "")
    return "利用上限のため確認できませんでした" + (f"（約{when}後に回復）" if when else "") + "。"


def _listed(ops) -> str:
    return "\n".join(lines(ops)) if ops else "（記録された操作はありません）"


_FOR_READER = ("読むのは IT の専門家ではありません。コマンド名、スクリプト名、終了コード、内部の仕組みは書かず、"
               "依頼された作業の言葉で書いてください。確かめられたことだけを書いてください。")


def check_prompt(ops: "list[tuple[str, str]]") -> str:
    return ("ブリッジの停止・再起動で、直前の実行が中断しました。これは状況の確認だけを行うターンです。\n"
            f"中断した実行で行った操作（ブリッジの記録。{_LEGEND}）:\n{_listed(ops)}\n\n"
            "確かめて、次の2行だけで報告してください。前置き、途中経過、これ以外の行は書かないでください。\n"
            "1行目（何の途中で止まったか。「2つ目の処理」のような順番ではなく、何をする処理かを書く。"
            "許可を待っていた場合や、次の処理に進む前だった場合は、そう分かるように書く）:\n"
            "⏳ …の途中で止まっていました。\n"
            "2行目（そこまでの処理の結果。1行目に書いた処理は含めず、その前に終わった処理だけを扱う。次のどちらか1つ）:\n"
            "✅ そこまでの処理は、すべて問題ありません。\n"
            "⚠️ …の結果が確認できません（理由を短く。例: 正常に終了していません）。\n\n"
            "終了コードが 0 以外の操作は、それだけで問題とせず、依頼の内容と、必要ならファイルを読んで、"
            "意図どおりの結果かを判断してください。意図どおりなら ✅ に含めます。⚠️ にするのは、問題があるときと、"
            "判断できないとき（何が分からないかを書く）だけで、該当が複数あっても1行にまとめます。利用者に確認を"
            "求めるだけの書き方はしないでください。\n"
            f"{_FOR_READER}\n"
            "中断した作業の再実行や、続きの作業はしないでください。このターンではプロジェクトは読み取り専用で、"
            "許可していない操作の要求は自動で拒否します（拒否されるとターンが終わります）。")


def investigate_prompt(ops: "list[tuple[str, str]]") -> str:
    return ("中断した作業を調査してください。ブリッジの停止・再起動の後の状況確認を受けて、利用者が詳しい調査を"
            "選びました。結果が確認できていない処理と、途中で止まった処理が、実際にどうなっているかを調べて、"
            "分かったことを短く報告してください。\n"
            "中断した作業の再実行や続きの作業、ファイルや外部のデータを変える操作はしないでください。"
            "調べるのに許可が要る操作は、許可を求めて構いません。\n"
            f"{_FOR_READER}\n"
            f"中断した実行で行った操作（ブリッジの記録。{_LEGEND}）:\n{_listed(ops)}")


def _asked(requests) -> str:
    return "\n\n---\n\n".join(requests)


def rerun_prompt(ops: "list[tuple[str, str]]", requests: "list[str] | tuple" = ()) -> str:
    """requests: 中断した実行に頼まれていたこと。始める前に止まると、会話には残っていないので渡し直す。"""
    if requests and not ops:
        return ("ブリッジの停止・再起動で、次の依頼の作業を始める前に止まりました（記録された操作はありません）。"
                "依頼の作業をしてください。念のため、済んでいる分が無いかを先に確かめ、繰り返してよいか"
                f"判断できないものは、実行する前に聞いてください。\n依頼:\n{_asked(requests)}")
    asked = f"\nもとの依頼:\n{_asked(requests)}\n" if requests else ""
    return ("ブリッジの停止・再起動で中断した作業を、やり直してください。先に、済んでいる操作とその結果を確かめ、"
            "完了した書き込み（ファイル、外部サービスへの送信など）は繰り返さないでください。"
            f"繰り返してよいか判断できないものは、実行する前に聞いてください。{asked}\n"
            f"中断した実行で行った操作（ブリッジの記録。{_LEGEND}）:\n{_listed(ops)}")


def carried_prompt(requests: "list[str]", text: str) -> str:
    """始める前に止まった依頼があるスレッドに返信が来たときに、agy に渡す文。"""
    return ("（参考: 次の依頼は、システムの再起動のため、まだ実行していません。今回のメッセージに沿って扱ってください）\n"
            f"{_asked(requests)}\n\n（今回のメッセージ）\n{text}")
