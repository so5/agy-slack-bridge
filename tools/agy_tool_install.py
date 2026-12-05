#!/usr/bin/python3 -I
"""root が持つ場所にコピーして使う専用コマンド(/usr/local/sbin/agy-tool-install)。このコマンドだけを、
ブリッジを動かすユーザーにパスワード無しの sudo で許す。受け付けるのは、定義にあるツール名 1 つだけで、
属性・レシピの場所・環境変数は受け付けない。定義とレシピは、root が持つ場所のものを使う。
単独で動くように、他のモジュールは読み込まない。"""
import json
import os
import re
import subprocess
import sys

ROOT = "/opt/agy-slack-bridge-chef"
CINC = "/opt/cinc/bin/cinc-client"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
RECIPE_RE = re.compile(r"agy_[a-z0-9_]+::[a-z0-9_]+")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "HOME": "/root"}


def os_id(path="/etc/os-release"):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("ID="):
                return line.split("=", 1)[1].strip().strip("\"'")
    return ""


def command_for(args, root=ROOT, system=None):
    """実行するコマンド。受け付けない指定なら ValueError。"""
    if len(args) != 1 or not NAME_RE.fullmatch(args[0]):
        raise ValueError("使い方: agy-tool-install <ツール名>")
    with open(os.path.join(root, "tool_catalog.json"), encoding="utf-8") as f:
        entry = json.load(f)["tools"].get(args[0])
    if entry is None:
        raise ValueError(f"定義にないツールです: {args[0]}")
    if (system or os_id()) not in entry.get("platforms", []):
        raise ValueError(f"この OS は対象外です: {args[0]}")
    if not RECIPE_RE.fullmatch(entry.get("recipe", "")):
        raise ValueError("定義の recipe が不正です")
    return [CINC, "--config", os.path.join(root, "client.rb"), "--override-runlist", f"recipe[{entry['recipe']}]"]


def main(argv):
    try:
        cmd = command_for(argv)
    except (OSError, ValueError, KeyError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return subprocess.run(cmd, env=ENV, cwd="/").returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
