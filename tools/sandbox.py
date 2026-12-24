"""agy を bubblewrap(bwrap)の中で動かすための、起動引数の組み立て。

隔離を切るスイッチは無い。bwrap が無い・起動できないときは SandboxError になり、ブリッジは
agy を実行しない。目的は事故と暴走への備えで、悪意への対策ではない(同じ Unix ユーザーで、
渡した認証情報は読める)。

既定の見え方: ファイルシステム全体は読み取り専用。ホーム、/tmp、/run/user/<uid> は空の tmpfs。
ホームのうち戻すのは、~/.local/bin(読み取り専用。コミット検査の gitleaks もここ)、git の設定ファイル(GIT_CONFIG_FILES。読み取り専用)、ブリッジの
インストール先、agy 本体、~/.gemini(読み取り専用)と
~/.gemini/antigravity-cli(書き込み可。ただし settings.json と builtin/ は読み取り専用、bin/ は tmpfs)。
プロジェクトのディレクトリは書き込み可。ただし PROJECT_RO の場所と .agents/(AGENTS_RW を除く)は
読み取り専用。

保護するファイルより上の(プロジェクトより下の)ディレクトリは、すべてそれ自体をマウントポイントに
する。そうしないと、親ディレクトリを rename して、同じ名前で作り直せば差し替えられる。
"""
import logging
import os
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("agy-slack-bridge")

# プロジェクトの中で、あれば読み取り専用にする場所(glob)。
PROJECT_RO = ("scripts", "aws-lambda", ".venv", ".git/hooks", ".git/config",
              ".agents/skills/*/run.py", ".agents/skills/*/scripts")
# .agents/ は読み取り専用。ただし、エージェントが自分で更新してよいものは書き込み可。
AGENTS_RW = ("rules", "skills", "local-tools.md")
# 読み取り専用で見せる git の設定(ホームからの相対パス)。~/.config/git はディレクトリごとは見せない
# (平文の認証情報 credentials が置かれることがある)。
GIT_CONFIG_FILES = (".gitconfig", ".config/git/config", ".config/git/ignore")
# agy に渡さない環境変数(ブリッジの Slack トークン)。
UNSET_ENV = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN")
CONFIG_KEYS = ("ro", "rw", "project_ro", "run_user_dir_rw")
PREFLIGHT_TIMEOUT_SEC = 30


class SandboxError(RuntimeError):
    """隔離を用意できない。agy は実行しない。"""


def config_problem(cfg) -> "str | None":
    """config.yaml の `sandbox:` の書き方の誤り。無ければ None。"""
    if cfg is None:
        return None
    if not isinstance(cfg, dict):
        return "sandbox はキーと値の組で書いてください"
    for key in cfg:
        if key not in CONFIG_KEYS:
            return f"sandbox に未知のキーがあります: {key!r}（使えるのは {', '.join(CONFIG_KEYS)}）"
    for key in ("ro", "rw", "project_ro"):
        value = cfg.get(key) or []
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            return f"sandbox.{key} は文字列のリストで書いてください"
    for pattern in cfg.get("project_ro") or []:
        if os.path.isabs(pattern) or pattern.startswith("~") or ".." in Path(pattern).parts \
                or not Path(pattern).parts:
            return f"sandbox.project_ro は、プロジェクトからの相対パス（glob）で書いてください: {pattern!r}"
    for key in ("ro", "rw"):
        for value in cfg.get(key) or []:
            if not os.path.isabs(os.path.expanduser(value)):
                return f"sandbox.{key} は絶対パス（または ~ で始まるパス）で書いてください: {value!r}"
    return None


def _within(path: Path, base: Path) -> bool:
    return path == base or base in path.parents


def _overlaps(a: Path, b: Path) -> bool:
    return _within(a, b) or _within(b, a)


def visible(path: "Path | str", home: "Path | None" = None) -> bool:
    """ホームの下にあるもののうち、設定を足さなくても隔離の中から見えるのは ~/.local/bin だけ。
    ホームの外は見える(リンクは、たどった先で確かめる)。"""
    home = Path(os.path.realpath(home or Path.home()))
    real = Path(os.path.realpath(path))
    return not _within(real, home) or _within(real, home / ".local" / "bin")


def search_path(env_path: "str | None" = None, home: "Path | None" = None) -> str:
    """隔離の中の PATH: ブリッジの PATH に、~/.local/bin を足したもの(後ろに。システムのものが先)。"""
    value = env_path if env_path is not None else os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    local = str((home or Path.home()) / ".local" / "bin")
    parts = [p for p in value.split(os.pathsep) if p]
    return os.pathsep.join(parts if local in parts else [*parts, local])


def hidden_from(path: "Path | str", cfg: "dict | None", home: "Path | None" = None) -> bool:
    """`path`(あれば)が、この `sandbox` 設定のもとで、隔離の中から見えないか。設定の ro / rw に含まれていれば見える。"""
    if not os.path.exists(path) or visible(path, home):
        return False
    real = Path(os.path.realpath(path))
    for key in ("ro", "rw"):
        for value in (cfg or {}).get(key) or []:
            if isinstance(value, str) and _within(real, Path(os.path.realpath(os.path.expanduser(value)))):
                return False
    return True


def _forms(path: Path) -> "set[Path]":
    return {Path(os.path.abspath(path)), Path(os.path.realpath(path))}


class _Mounts:
    """dest -> (読み取り専用か, 無ければ飛ばすか)。深さの順に出すので、親が先にマウントされる。"""

    def __init__(self):
        self.items: dict = {}

    def add(self, dest: Path, ro: bool, optional: bool = False) -> None:
        old = self.items.get(dest)
        if old is not None:                      # 同じ場所の指定が重なったら、厳しい方
            ro, optional = ro or old[0], optional and old[1]
        self.items[dest] = (ro, optional)

    def mode_above(self, dest: Path) -> bool:
        for parent in dest.parents:
            if parent in self.items:
                return self.items[parent][0]
        return True                              # 何も無ければ、土台の読み取り専用


def _protected_paths(root: Path, patterns) -> "list[Path]":
    found = []
    for pattern in patterns:
        for match in sorted(root.glob(pattern)):
            if match.is_symlink():
                target = Path(os.path.realpath(match))
                log.warning("sandbox: %s is a symlink; its target is protected, but the link itself "
                            "cannot be pinned", match)
                if _within(target, root) and target != root and target.exists():
                    found.append(target)
                continue
            real = Path(os.path.realpath(match))
            if _within(real, root) and real != root:
                found.append(real)
    return found


def _prepare_project(root: Path) -> None:
    """まだ無い場所は、エージェントに作らせないために、先に作っておく(.agents/ の設定ファイルと
    git のフック)。"""
    agents = root / ".agents"
    if agents.is_symlink() or (agents.exists() and not agents.is_dir()):
        raise SandboxError(f"{agents} がディレクトリではありません（シンボリックリンクなど）。保護できないため実行しません")
    agents.mkdir(exist_ok=True)
    git = root / ".git"
    if git.is_dir() and not git.is_symlink():
        (git / "hooks").mkdir(exist_ok=True)


def build(root: "Path | None", cfg: "dict | None", *, home: Path, uid: int, prefix: Path,
          config_dir: Path, state_db: Path, agy_bin: "str | None", bwrap: str,
          read_only: bool = False) -> "list[str]":
    """`<戻り値> + ["--", agy, ...]` で実行する、bwrap の引数(プログラム名を含む)。
    `read_only`: プロジェクトも、`sandbox.rw` で足した場所も書き込めない(中断後の状況確認)。"""
    cfg = cfg or {}
    problem = config_problem(cfg)
    if problem:
        raise SandboxError(problem)
    home = Path(os.path.realpath(home))
    prefix = Path(os.path.realpath(prefix))
    config_dir = Path(os.path.realpath(config_dir))
    gemini = home / ".gemini"
    cli = gemini / "antigravity-cli"
    secrets = _forms(config_dir / "env") | _forms(state_db)
    if not (cli / "settings.json").is_file():
        # 無いまま書き込み可のディレクトリを渡すと、エージェントが作れてしまう
        raise SandboxError(f"{cli / 'settings.json'} がありません。tools/install.py を実行してください")

    mounts = _Mounts()
    # ~/.local/bin(コミット検査の gitleaks など)は、書き換えも、差し替えもさせない。無ければ作って
    # 読み取り専用にする(無いと、隔離の中で作れてしまう)。
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    mounts.add(local_bin, True)
    tools = _forms(local_bin)
    gitleaks = local_bin / "gitleaks"
    if gitleaks.is_symlink() and gitleaks.exists():
        target = Path(os.path.realpath(gitleaks))
        tools.add(target)
        if _within(target, home) and not _within(target, local_bin):
            mounts.add(target, True)
    for name in GIT_CONFIG_FILES:
        mounts.add(home / name, True, optional=True)
    mounts.add(prefix, True)
    if agy_bin:
        real = Path(os.path.realpath(agy_bin))
        if real.is_file() and not _within(real, prefix) and not _within(real, home / ".local" / "bin"):
            mounts.add(real, True)
    mounts.add(gemini, True)
    mounts.add(cli, False)
    mounts.add(cli / "settings.json", True)
    mounts.add(cli / "builtin", True, optional=True)

    for key, ro in (("ro", True), ("rw", False)):
        for value in cfg.get(key) or []:
            path = Path(os.path.abspath(os.path.expanduser(value)))
            for form in _forms(path):
                if any(_within(secret, form) for secret in secrets):
                    raise SandboxError(f"sandbox.{key} の {value} は、ブリッジのトークンや状態を見せてしまうため使えません")
                if not ro and (_overlaps(form, prefix) or _within(gemini, form)
                               or _within(form, gemini / "config") or form == cli / "settings.json"):
                    raise SandboxError(f"sandbox.rw の {value} は、ブリッジや agy の設定を書き換えられるため使えません")
                if not ro and any(_overlaps(form, tool) for tool in tools):
                    raise SandboxError(f"sandbox.rw の {value} は、~/.local/bin の実行ファイルを書き換えられるため使えません")
            mounts.add(path, ro or read_only)

    chdir = Path("/tmp")
    if root is not None:
        root = Path(os.path.realpath(root))
        for guarded in (config_dir, prefix, gemini, *sorted(tools)):
            if _overlaps(root, guarded):
                raise SandboxError(f"プロジェクトのディレクトリ {root} が {guarded} と重なっているため実行しません")
        if _within(home, root):
            raise SandboxError(f"プロジェクトのディレクトリ {root} がホーム全体を含むため実行しません")
        _prepare_project(root)
        chdir = root
        mounts.add(root, read_only)
        agents = root / ".agents"
        mounts.add(agents, True)
        for name in AGENTS_RW:
            path = agents / name
            if path.exists() and not path.is_symlink():
                mounts.add(path, read_only)
        protected = _protected_paths(root, (*PROJECT_RO, *(cfg.get("project_ro") or [])))
        for path in protected:
            mounts.add(path, True)
        # 祖先をマウントポイントにする(浅い順に。モードは、すぐ上のマウントに合わせる)
        ancestors = {a for p in protected for a in p.parents if root in a.parents}
        for path in sorted(ancestors, key=lambda p: len(p.parts)):
            if path not in mounts.items:
                mounts.add(path, mounts.mode_above(path))
        if read_only:                            # sandbox.rw の指定が、プロジェクトの中を指していても
            for dest, (_, optional) in list(mounts.items.items()):
                if _within(dest, root):
                    mounts.items[dest] = (True, optional)

    # 読み取り専用の実行ファイルより上(ホームより下)のディレクトリは、それ自体をマウントポイントにする。
    # そうしないと、隔離の中で親を rename して、同じ名前で作り直せる。
    pinned = set()
    for tool in tools:
        if _within(tool, home):
            pinned |= {a for a in tool.parents if home in a.parents and a not in mounts.items
                       and not any(p in mounts.items for p in a.parents)}

    argv = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    run_user = Path(f"/run/user/{uid}")
    if run_user.is_dir():
        argv += ["--tmpfs", str(run_user)]       # 書き込み可(`op` が使う)
    argv += ["--tmpfs", str(home)]
    for dest in sorted({*mounts.items, *pinned}, key=lambda p: (len(p.parts), str(p))):
        if dest in pinned:
            argv += ["--tmpfs", str(dest)]
            continue
        ro, optional = mounts.items[dest]
        argv += [("--ro-bind" if ro else "--bind") + ("-try" if optional else ""), str(dest), str(dest)]
        if dest == cli:
            # agy は bin/ に自分の補助プログラムを書く。ホスト側は変えさせない。
            argv += ["--tmpfs", str(cli / "bin")]
            mounts_webm = cli / "bin" / "webm_encoder"
            argv += ["--ro-bind-try", str(mounts_webm), str(mounts_webm)]
    for name in UNSET_ENV:
        argv += ["--unsetenv", name]
    argv += ["--setenv", "PATH", search_path(home=home)]
    argv += ["--unshare-pid", "--die-with-parent", "--chdir", str(chdir)]
    return argv


def wrap(cmd: "list[str]", root: "Path | None", cfg: "dict | None", *, prefix: Path, config_dir: Path,
         state_db: Path, home: "Path | None" = None, read_only: bool = False) -> "list[str]":
    """`cmd` を bwrap で包んだ引数。先に同じ隔離で `true` を実行して、起動できることを確かめる。"""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SandboxError("bwrap が見つかりません（bubblewrap をインストールしてください）")
    argv = build(root, cfg, home=home or Path.home(), uid=os.getuid(), prefix=prefix, config_dir=config_dir,
                 state_db=state_db, agy_bin=shutil.which(cmd[0]), bwrap=bwrap, read_only=read_only)
    try:
        probe = subprocess.run([*argv, "--", "true"], capture_output=True, text=True,
                               timeout=PREFLIGHT_TIMEOUT_SEC)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxError(f"bwrap を起動できません: {exc}")
    if probe.returncode != 0:
        raise SandboxError(f"bwrap を起動できません: {(probe.stderr or '').strip()[-800:]}")
    log.info("sandbox: %s", " ".join(argv))
    return [*argv, "--", *cmd]
