#!/usr/bin/env python3
"""ブリッジの設定にあるチャンネルが、反応してよい状態か(非公開で、owner・アプリ・allowed_bots だけがいる)を
確かめて表示する。何も投稿せず、何も変えない。本番へ反映する前に、人が実行する。

    <prefix>/.venv/bin/python check_channels.py [--bridge-config-dir DIR] [--owner U…]

Slack アプリに、スコープ channels:read と groups:read が要る(無いと「参加者を確認できません」になる)。
終了コードは、全部のチャンネルが使えれば 0、使えないものがあれば 1。
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import access  # noqa: E402
import bridge_config  # noqa: E402



def check(client, cfg: dict, owner: "str | None" = None, out=print) -> bool:
    cfg = {**cfg, **({"owner": owner} if owner else {})}
    problem = access.config_problem(cfg)
    if problem:
        out(f"設定の誤り: {problem}")
        return False
    self_id = client.auth_test()["user_id"]
    ok = True
    channels = dict(cfg.get("channels") or {})
    if cfg.get("admin_channel"):
        channels.setdefault(cfg["admin_channel"], {"display_name": "（管理チャンネル）"})
    for channel_id, entry in channels.items():
        reason = access.refusal(client, channel_id, None, owner=cfg["owner"], self_id=self_id,
                                allowed_bots=cfg.get("allowed_bots") or [], require_actor=False)
        label = (entry or {}).get("display_name") or ""
        out(f"{'使える  ' if reason is None else '使えない'} {channel_id} {label}" + (f": {reason}" if reason else ""))
        ok = ok and reason is None
    return ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bridge-config-dir", type=Path,
                    default=bridge_config.default_config_dir(Path(__file__).resolve().parent.parent))
    ap.add_argument("--owner", help="config.yaml に owner を書く前に確かめるとき")
    args = ap.parse_args(argv)
    import yaml
    from slack_sdk import WebClient
    directory = args.bridge_config_dir.expanduser()
    print(f"設定ディレクトリ: {directory}")
    cfg = yaml.safe_load((directory / "config.yaml").read_text(encoding="utf-8")) or {}
    token = bridge_config.get_env_value((directory / "env").read_text(encoding="utf-8"), "SLACK_BOT_TOKEN")
    if not token:
        print(f"{directory / 'env'} に SLACK_BOT_TOKEN がありません")
        return 1
    return 0 if check(WebClient(token=token.strip().strip('"\'')), cfg, args.owner) else 1


if __name__ == "__main__":
    sys.exit(main())
