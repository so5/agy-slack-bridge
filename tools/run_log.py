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
NOT_CHECKED = "どこまで進んだか、確認できませんでした。「続きをやる」を選ぶと、済んでいる分を確かめてから進めます。"
QUESTION = "中断した作業をどうしますか？（このスレッドへの返信でも指示できます）"
REPORT_HEAD = "**終わったこと"


def report_part(text: str) -> "str | None":
    """確認の返答のうち、指示した形の報告の部分(前置きは落とす)。形になっていなければ None。"""
    at = text.find(REPORT_HEAD)
    return text[at:].strip() if at >= 0 else None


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


def check_prompt(ops: "list[tuple[str, str]]") -> str:
    return ("ブリッジの停止・再起動で、直前の実行が中断しました。これは状況の確認だけを行うターンです。\n"
            f"中断した実行で行った操作（ブリッジの記録。{_LEGEND}）:\n{_listed(ops)}\n\n"
            "中断した作業がどこまで進んだかを確かめて、次の形だけで報告してください。前置き、途中経過、この形以外の文は"
            "書かないでください。各項目は1行です。\n"
            "**終わったこと:** …\n"
            "**終わっていないこと:** …\n"
            "**ご注意:** …（利用者の判断が要るときだけ。無ければ、この行は書かない）\n\n"
            "読むのは IT の専門家ではありません。コマンド名、スクリプト名、終了コード、内部の仕組みは書かず、"
            "依頼された作業の言葉で書いてください。確かめられたことだけを書いてください。\n"
            "中断した作業の再実行や、続きの作業はしないでください。このターンではプロジェクトは読み取り専用で、"
            "許可していない操作の要求は自動で拒否します（拒否されるとターンが終わります）。")


def rerun_prompt(ops: "list[tuple[str, str]]") -> str:
    return ("ブリッジの停止・再起動で中断した作業を、やり直してください。先に、済んでいる操作とその結果を確かめ、"
            "完了した書き込み（ファイル、外部サービスへの送信など）は繰り返さないでください。"
            "繰り返してよいか判断できないものは、実行する前に聞いてください。\n"
            f"中断した実行で行った操作（ブリッジの記録。{_LEGEND}）:\n{_listed(ops)}")
