"""名前から、バックエンドを引く。M4 で使えるのは agy だけ。"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from agents.base import AgentBackend

ENABLED = ("agy",)
DEFAULT = "agy"


def get_backend(name: str = DEFAULT, *, binary: str = "agy", brain_dir: Optional[Path] = None,
                create_timeout: int = 300) -> AgentBackend:
    if name not in ENABLED:
        raise ValueError(f"エージェント {name!r} は、まだ使えません（使えるのは {', '.join(ENABLED)}）")
    from agents.agy.backend import AgyBackend
    return AgyBackend(binary, brain_dir, create_timeout)
