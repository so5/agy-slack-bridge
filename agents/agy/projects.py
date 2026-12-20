"""AgentProjects の agy 実装: プロジェクトの登録簿は `~/.gemini/config/projects/*.json`、恒久の許可は
その JSON の `permissionGrants.permissionGrants.allow`。"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Callable, Optional

from agents.base import AgentProjects
from agy_settings import ensure_list_entries, load_json, save_json


class AgyProjects(AgentProjects):
    def __init__(self, projects_dir: Path, binary: Optional[str] = None):
        self.projects_dir = projects_dir
        self.binary = binary

    def list_projects(self) -> list:
        found = []
        for p in sorted(self.projects_dir.glob("*.json")) if self.projects_dir.is_dir() else []:
            try:
                data = load_json(p)
            except (ValueError, OSError):
                continue
            if isinstance(data, dict) and data.get("id"):
                found.append({"id": data["id"], "name": data.get("name") or data["id"],
                              "folder": self.folder_of(data), "json": p})
        return sorted(found, key=lambda x: x["name"])

    def find_project(self, folder: Path) -> Optional[Path]:
        target_uri = f"file://{folder}"
        if not self.projects_dir.is_dir():
            return None
        for p in self.projects_dir.glob("*.json"):
            try:
                data = load_json(p)
            except (ValueError, OSError):
                continue
            for res in (data.get("projectResources") or {}).get("resources", []):
                uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri")
                if uri and uri.rstrip("/") == target_uri.rstrip("/"):
                    return p
        return None

    def folder_of(self, data: dict) -> Optional[Path]:
        for res in (data.get("projectResources") or {}).get("resources", []):
            uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri")
            if uri and uri.startswith("file://"):
                return Path(uri[len("file://"):])
        return None

    def register_project(self, folder: Path, report: Callable[[str], None]) -> None:
        """`agy --new-project` はカレントディレクトリをプロジェクトとして登録する（名前はそのディレクトリ名）。
        モデルを 1 回呼ぶので、未ログインだと -p は失敗するが、登録自体は済む。"""
        agy = self.binary or os.environ.get("AGY_BIN", "agy")
        env = {k: v for k, v in os.environ.items() if not k.startswith("SLACK_")}      # ブリッジのトークンは渡さない
        try:
            subprocess.run([agy, "--new-project", "-p", "hi", "--print-timeout", "120s"], env=env,
                           stdin=subprocess.DEVNULL, cwd=folder, capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as e:
            report(f"  [警告] agy の実行に失敗しました: {e}")

    def allowed(self, project: Path) -> list:
        return list((((load_json(project).get("permissionGrants") or {}).get("permissionGrants") or {}).get("allow")) or [])

    def add_allow(self, project: Path, entries: list, remove: list = ()) -> "tuple[list, list]":
        data = load_json(project)
        grants = data.setdefault("permissionGrants", {}).setdefault("permissionGrants", {})
        added = ensure_list_entries(grants, "allow", list(entries))
        gone = [e for e in remove if e in grants.get("allow", [])]
        for e in gone:
            grants["allow"].remove(e)
        if added or gone:
            save_json(project, data)
        return added, gone
