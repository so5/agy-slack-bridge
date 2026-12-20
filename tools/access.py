"""利用者の制限: ブリッジは、owner だけがいる非公開チャンネルでだけ反応する。

指示を受けるたび、ボタンが押されるたび、指示の無い投稿(再起動の通知)の前に確かめる。結果は覚えない。
確かめられないときは、反応しない。反応しない理由はログにだけ残す(チャンネルには何も投稿しない)。
"""
import re

USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,}$")
MEMBERS_PAGE = 200
MEMBERS_MAX_PAGES = 50


CHANNEL_ID_RE = re.compile(r"^[CG][A-Z0-9]{2,}$")
COMMAND_RE = re.compile(r"^/[a-z0-9][a-z0-9_-]{0,30}$")
DEFAULT_COMMAND = "/agy-setup"


def config_problem(cfg: dict, require_owner: bool = True) -> "str | None":
    """config.yaml の、誰がどこから使えるかの設定(owner / allowed_bots / admin_channel / setup_command)の
    誤り。無ければ None。ブリッジは owner が無くても起動する(`claim` だけを受け付ける)。"""
    owner = cfg.get("owner")
    if not owner and require_owner:
        return "owner（指示できる人の Slack ユーザー ID。例: U0123ABCD）を設定してください"
    admin = cfg.get("admin_channel")
    if admin and (not isinstance(admin, str) or not CHANNEL_ID_RE.match(admin)):
        return f"admin_channel は Slack のチャンネル ID を1つだけ書いてください: {admin!r}"
    if admin and admin in (cfg.get("channels") or {}):
        return f"管理チャンネル（{admin}）は、channels でプロジェクトに対応づけられません"
    command = cfg.get("setup_command")
    if command and (not isinstance(command, str) or not COMMAND_RE.match(command)):
        return f"setup_command は /agy-setup のような形にしてください: {command!r}"
    if owner and (not isinstance(owner, str) or not USER_ID_RE.match(owner)):
        return f"owner は Slack のユーザー ID を1つだけ書いてください: {owner!r}"
    bots = cfg.get("allowed_bots") or []
    if not isinstance(bots, list) or not all(isinstance(b, str) and USER_ID_RE.match(b) for b in bots):
        return "allowed_bots は、bot のユーザー ID（U で始まる）のリストで書いてください"
    return None


def refusal(client, channel_id: str, actor: "str | None", *, owner: str, self_id: str,
            allowed_bots=(), require_actor: bool = True, actor_ok: "bool | None" = None) -> "str | None":
    """反応してはいけない理由。反応してよければ None。`require_actor=False` は、指示した人のいない投稿。"""
    if require_actor and not (actor == owner if actor_ok is None else actor_ok):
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


def duplicate_project(channels: dict) -> "tuple[str, list[str]] | None":
    """1 つのプロジェクトを、2 つ以上のチャンネルに対応づけていないか。あれば (プロジェクト, チャンネル一覧)。
    プロジェクトとチャンネルは 1 対 1 に決めている(宛先を指定できないので、どのエージェントが答えるかが決まらない)。"""
    seen: dict = {}
    for channel_id, entry in (channels or {}).items():
        project = (entry or {}).get("project")
        if project:
            seen.setdefault(project, []).append(channel_id)
    return next(((p, c) for p, c in seen.items() if len(c) > 1), None)


def duplicate_message(found: "tuple[str, list[str]]") -> str:
    project, channels = found
    return (f"プロジェクト {project} が、複数のチャンネルに対応づけられています（{', '.join(channels)}）。"
            "プロジェクトとチャンネルは 1 対 1 にしてください")
