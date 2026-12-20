"""チャンネルの方針（ChannelPolicy）: どのエージェントを、どの認証で使い、誰が指示でき、誰が許可に答えられるか。

M4 で受け付けるのは、既定値だけ（`agent: agy`、`auth: login`、`kind: home`、指示も承認も owner だけ）。
M5 で、`api_key` と複数人のチャンネルを足すときに、読み込みと検査をここで広げる。設計: docs/m4-design.md の 5 章。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from agents import registry

AUTH_LOGIN = "login"
KIND_HOME = "home"
INSTRUCT, APPROVE = "instruct", "approve"       # 誰が指示できるか、誰が許可の質問に答えられるか

# M4 で、まだ使えない設定の項目（M5）
_NOT_YET = ("instructors", "approvers")


@dataclass(frozen=True)
class ChannelPolicy:
    agent: str = registry.DEFAULT
    auth: str = AUTH_LOGIN
    kind: str = KIND_HOME

    @classmethod
    def from_entry(cls, entry: Optional[dict]) -> "ChannelPolicy":
        entry = entry or {}
        return cls(entry.get("agent") or registry.DEFAULT, entry.get("auth") or AUTH_LOGIN,
                   entry.get("kind") or KIND_HOME)

    @staticmethod
    def problem(entry: dict) -> Optional[str]:
        """設定の誤り、または、まだ使えない値。なければ None。"""
        agent = entry.get("agent") or registry.DEFAULT
        if agent not in registry.ENABLED:
            return f"agent は {' か '.join(registry.ENABLED)} です（今は、ほかのエージェントは使えません）: {agent!r}"
        auth = entry.get("auth") or AUTH_LOGIN
        if auth != AUTH_LOGIN:
            return f"auth は {AUTH_LOGIN} です（API キーでの認証は、まだ使えません）: {auth!r}"
        kind = entry.get("kind") or KIND_HOME
        if kind != KIND_HOME:
            return f"kind は {KIND_HOME} です（共有チャンネルは、まだ使えません）: {kind!r}"
        for key in _NOT_YET:
            if entry.get(key):
                return f"{key} は、まだ使えません（今は、指示も承認も owner だけです）"
        return None

    def may(self, role: str, actor: Optional[str], owner: str) -> bool:
        """`actor` が、`role`（INSTRUCT / APPROVE）をしてよいか。M4 は、どちらも owner だけ。"""
        return actor == owner
