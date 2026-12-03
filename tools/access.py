"""利用者の制限: ブリッジは、owner だけがいる非公開チャンネルでだけ反応する。

指示を受けるたび、ボタンが押されるたび、指示の無い投稿(再起動の通知)の前に確かめる。結果は覚えない。
確かめられないときは、反応しない。反応しない理由はログにだけ残す(チャンネルには何も投稿しない)。
"""
import re

USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,}$")
MEMBERS_PAGE = 200
MEMBERS_MAX_PAGES = 50


def config_problem(cfg: dict) -> "str | None":
    """config.yaml の `owner` / `allowed_bots` の誤り。無ければ None。"""
    owner = cfg.get("owner")
    if not owner:
        return "owner（指示できる人の Slack ユーザー ID。例: U0123ABCD）を設定してください"
    if not isinstance(owner, str) or not USER_ID_RE.match(owner):
        return f"owner は Slack のユーザー ID を1つだけ書いてください: {owner!r}"
    bots = cfg.get("allowed_bots") or []
    if not isinstance(bots, list) or not all(isinstance(b, str) and USER_ID_RE.match(b) for b in bots):
        return "allowed_bots は、bot のユーザー ID（U で始まる）のリストで書いてください"
    return None


def refusal(client, channel_id: str, actor: "str | None", *, owner: str, self_id: str,
            allowed_bots=(), require_actor: bool = True) -> "str | None":
    """反応してはいけない理由。反応してよければ None。`require_actor=False` は、指示した人のいない投稿。"""
    if require_actor and actor != owner:
        return f"owner ではない利用者の操作です: {actor!r}"
    try:
        channel = client.conversations_info(channel=channel_id)["channel"]
        if not channel.get("is_private") or channel.get("is_im") or channel.get("is_mpim"):
            return "非公開チャンネルではありません"
        members, cursor = set(), None
        for _ in range(MEMBERS_MAX_PAGES):
            page = client.conversations_members(channel=channel_id, limit=MEMBERS_PAGE,
                                                **({"cursor": cursor} if cursor else {}))
            members.update(page["members"])
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        else:
            return "参加者が多すぎて、全員を確認できません"
    except Exception as exc:
        return f"参加者を確認できません: {exc}"
    if owner not in members:
        return "owner が参加していません"
    others = sorted(members - {owner, self_id} - set(allowed_bots or ()))
    if others:
        return f"owner 以外の参加者がいます: {', '.join(others[:5])}{' ほか' if len(others) > 5 else ''}"
    return None
