#!/usr/bin/python3 -I
"""agy-slack-bridge: secret check
機密情報のコミットを止める git フック。setup_agy_project.py が <project>/.git/hooks/pre-commit に置き、
reference-transaction からシンボリックリンクする(起動された名前で分岐する)。後者は、pre-commit が動かない
経路(`git rebase --continue`、`--no-verify` など)で作られたコミットを、ブランチや HEAD に載る前に止める。

中身の検査は gitleaks(このファイルと同じディレクトリの gitleaks.toml)。加えて、機密情報を入れる種類の
ファイル名を拒否する(例外は同じディレクトリの secret-allow。1行1パス)。
gitleaks か設定が無い・検査に失敗したときは、止める。gitleaks の版は確かめない(8.19 以降の
`gitleaks git` を使う)。

.git/hooks は隔離(bwrap)の中では読み取り専用。フックの無効化などで回避できるので、事故防止の範囲。
このファイルは setup の再実行で置き換わる。例外は gitleaks.toml の allowlists か secret-allow に書く。"""
import fnmatch
import os
import pathlib
import subprocess
import sys

HOOKS = pathlib.Path(__file__).resolve().parent
# 置くときに、絶対パスに置き換える(HOME を差し替えて、別の gitleaks を使わせないため)。
GITLEAKS_PATHS = ()  # @GITLEAKS_PATHS@
DENY_NAMES = (".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*",
              "token*.json", "*_token.json", "*.token", "credentials*.json", "client_secret*.json",
              "*session*.json", "rclone.conf")
OK_NAMES = (".env.example", ".env.sample", ".env.template")


def stop(*lines):
    print("コミットを止めました:", *lines, sep="\n  ", file=sys.stderr)
    print("このチェックは回避しないでください。理由をユーザーに報告してください(誤検知と思う場合も同じ)。",
          file=sys.stderr)
    sys.exit(1)


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def bad_names(raw_names):
    allow_file = HOOKS / "secret-allow"
    allow = set()
    if allow_file.is_file():
        allow = {line.strip() for line in allow_file.read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.startswith("#")}
    bad = set()
    for raw in filter(None, raw_names):
        path = raw.decode(errors="surrogateescape")
        base = path.rsplit("/", 1)[-1].lower()
        if path not in allow and base not in OK_NAMES and any(fnmatch.fnmatchcase(base, p) for p in DENY_NAMES):
            bad.add(f"{path}: 機密情報を入れる種類のファイル名")
    return sorted(bad)


def scan(raw_names, *gitleaks_args):
    top = pathlib.Path(git("rev-parse", "--show-toplevel").decode().strip())
    bad = bad_names(raw_names)
    if bad:
        stop(*bad)
    # プロジェクト直下の .gitleaksignore は、指定しなくても読み込まれて検出を消せる(エージェントが書ける場所)
    if os.path.lexists(top / ".gitleaksignore"):
        stop(".gitleaksignore がプロジェクトにあります(検出を無効にできるため、置けません)")
    gitleaks = next((p for p in GITLEAKS_PATHS if os.path.isfile(p)), None)
    config = HOOKS / "gitleaks.toml"
    if gitleaks is None or not config.is_file():
        stop(f"検査ができません(gitleaks({', '.join(GITLEAKS_PATHS)})か {config} がありません)")
    rc = subprocess.run([gitleaks, "git", *gitleaks_args, "--no-banner", "--log-level", "warn", "--redact",
                         "--verbose", "--ignore-gitleaks-allow", "--config", str(config),
                         "--gitleaks-ignore-path", str(HOOKS), str(top)]).returncode
    if rc != 0:
        stop(f"gitleaks が機密情報を検出したか、検査に失敗しました(終了コード {rc}。詳細は上の出力。"
             "gitleaks は 8.19 以降が必要です)")


def pre_commit():
    scan(git("diff", "--cached", "--name-only", "--no-renames", "--diff-filter=AMT", "-z").split(b"\0"),
         "--staged")


def reference_transaction(state):
    """HEAD とブランチに、どの参照からもまだ辿れないコミットが載るときだけ検査する。"""
    if state != "prepared":
        return
    tips = set()
    for line in sys.stdin.read().splitlines():
        _old, new, ref = line.split(" ", 2)
        if (ref == "HEAD" or ref.startswith("refs/heads/")) and not new.startswith("ref:") and set(new) != {"0"}:
            tips.add(new)
    if not tips:
        return
    commits = git("rev-list", *sorted(tips), "--not", "--all").decode().split()
    if not commits:
        return
    names = []
    for commit in commits:
        names += git("diff-tree", "-r", "--root", "--no-commit-id", "--name-only", "--no-renames",
                     "--diff-filter=AMT", "--diff-merges=first-parent", "-z", commit).split(b"\0")
    scan(names, "--log-opts=--no-walk --diff-merges=first-parent " + " ".join(commits))


if __name__ == "__main__":
    if os.path.basename(sys.argv[0]) == "reference-transaction":
        reference_transaction(sys.argv[1])
    else:
        pre_commit()
