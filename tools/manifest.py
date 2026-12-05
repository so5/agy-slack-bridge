#!/usr/bin/env python3
"""Slack アプリのマニフェストを、名前とコマンド名を指定して出力する(貼り付けて使う)。

    <prefix>/.venv/bin/python <prefix>/tools/manifest.py [--name 名前] [--display-name 表示名] [--command /コマンド]

--command を変える場合は、config.yaml の `setup_command` も同じ値にする(ブリッジの再起動が要る)。
同じワークスペースに 2 つ目のアプリ(試験用など)を入れる場合は、コマンド名を変える。
"""
import argparse
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import access  # noqa: E402

TEMPLATE = Path(__file__).resolve().parent.parent / "slack-app-manifest.yaml"


def build(name: "str | None" = None, display_name: "str | None" = None, command: "str | None" = None,
          template: "Path | None" = None) -> str:
    data = yaml.safe_load((template or TEMPLATE).read_text(encoding="utf-8"))
    if name:
        data["display_information"]["name"] = name
    if display_name:
        data["features"]["bot_user"]["display_name"] = display_name
    if command:
        if not access.COMMAND_RE.match(command):
            raise ValueError(f"コマンド名は /agy-setup のような形にしてください: {command!r}")
        data["features"]["slash_commands"][0]["command"] = command
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name")
    ap.add_argument("--display-name")
    ap.add_argument("--command")
    args = ap.parse_args(argv)
    try:
        print(build(args.name, args.display_name, args.command), end="")
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.command and args.command != access.DEFAULT_COMMAND:
        print(f"config.yaml に `setup_command: {args.command}` を書いてください。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
