"""tools/commit_check.py: installing gitleaks, placing the git hooks, and what the hooks stop."""
import hashlib
import io
import os
import pwd
import secrets
import shutil
import string
import subprocess
import tarfile
from pathlib import Path

import pytest

import commit_check

# the real binary, only ever executed (never written); tests needing it are skipped without it
REAL_GITLEAKS = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "bin" / "gitleaks"


def tarball(body=b"#!/bin/sh\necho 9.9.9\n"):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("gitleaks")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def release(version, data, arch="linux_x64"):
    """A fake release server."""
    sums = f"{hashlib.sha256(data).hexdigest()}  gitleaks_{version}_{arch}.tar.gz\n".encode()
    return lambda url: sums if url.endswith("checksums.txt") else data


@pytest.fixture(autouse=True)
def x64(monkeypatch):
    monkeypatch.setattr(commit_check.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(commit_check, "candidates", lambda home=None: (str(commit_check.binary_path(home)),))


def test_pinned_version_is_checked_against_the_bundled_checksum(tmp_path, capsys):
    assert not commit_check.ensure_gitleaks(ask=lambda q: "y", get=lambda url: tarball(), home=tmp_path)
    assert "チェックサムが一致しません" in capsys.readouterr().out
    assert not commit_check.binary_path(tmp_path).exists()


def test_another_version_can_be_chosen_and_replaces_the_binary(tmp_path):
    dest = commit_check.binary_path(tmp_path)
    dest.parent.mkdir(parents=True)
    dest.write_text("old")
    assert commit_check.ensure_gitleaks("9.9.9", get=release("9.9.9", tarball()), home=tmp_path)
    assert os.access(dest, os.X_OK) and commit_check.version_of(str(dest)) == "9.9.9"


def test_an_existing_gitleaks_of_any_version_is_left_alone(tmp_path):
    dest = commit_check.binary_path(tmp_path)
    dest.parent.mkdir(parents=True)
    dest.write_text("the user's own")
    assert commit_check.ensure_gitleaks(ask=lambda q: pytest.fail("asked"), get=lambda u: pytest.fail("fetch"),
                                        home=tmp_path)
    assert dest.read_text() == "the user's own"


@pytest.mark.parametrize("ask", [None, lambda q: "n"])
def test_nothing_is_downloaded_without_a_yes(tmp_path, ask):
    assert not commit_check.ensure_gitleaks(ask=ask, get=lambda u: pytest.fail("fetch"), home=tmp_path)


def test_version_string_is_validated(tmp_path):
    assert not commit_check.ensure_gitleaks("../x", get=lambda u: pytest.fail("fetch"), home=tmp_path)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


def test_hooks_are_placed_and_updated_but_the_exceptions_are_kept(repo, tmp_path):
    assert commit_check.place_hooks(repo, tmp_path) and commit_check.installed(repo)
    hooks = repo / ".git" / "hooks"
    assert os.readlink(hooks / "reference-transaction") == "pre-commit"
    assert str(commit_check.binary_path(tmp_path)) in (hooks / "pre-commit").read_text()
    (hooks / "gitleaks.toml").write_text("# mine")
    (hooks / "pre-commit").write_text(f"#!/bin/sh\n# {commit_check.HOOK_MARK} (old)\n")
    assert commit_check.place_hooks(repo, tmp_path)
    assert (hooks / "gitleaks.toml").read_text() == "# mine"
    assert "reference_transaction" in (hooks / "pre-commit").read_text()


@pytest.mark.parametrize("name", ["pre-commit", "reference-transaction"])
def test_someone_elses_hook_is_not_overwritten(repo, tmp_path, name):
    other = repo / ".git" / "hooks" / name
    other.write_text("#!/bin/sh\nexit 0\n")
    assert not commit_check.place_hooks(repo, tmp_path)
    assert other.read_text() == "#!/bin/sh\nexit 0\n" and not (other.parent / "gitleaks.toml").exists()


def test_core_hookspath_and_worktrees_are_reported(repo, tmp_path):
    subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", ".husky"], check=True)
    assert "core.hooksPath" in commit_check.blocker(repo)
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: /x")
    assert "ディレクトリではありません" in commit_check.blocker(linked)


def git(repo, *args, **env):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env={**os.environ, "GIT_EDITOR": "true", **env})


def test_without_gitleaks_every_commit_is_stopped(repo, tmp_path):
    commit_check.place_hooks(repo, tmp_path / "nothing-here")
    (repo / "a").write_text("a")
    git(repo, "add", "a")
    done = git(repo, "commit", "-qm", "a")
    assert done.returncode != 0 and "検査ができません" in done.stderr


real = pytest.mark.skipif(not REAL_GITLEAKS.is_file(), reason="gitleaks is not installed on this machine")


def fake_secret():      # built at run time: no secret-looking literal in this repository
    return 'k = "GOCSPX-' + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(28)) + '"\n'


@pytest.fixture
def checked(repo, monkeypatch):
    """A repository with a conflicting side branch, then the real hooks."""
    def commit(text):
        (repo / "f").write_text(text)
        git(repo, "add", "f")
        assert git(repo, "commit", "-qm", text.strip()).returncode == 0
    commit("base\n")
    git(repo, "checkout", "-qb", "side")
    commit("side\n")
    git(repo, "checkout", "-q", "main")
    commit("main\n")
    monkeypatch.setattr(commit_check, "candidates", lambda home=None: (str(REAL_GITLEAKS),))
    assert commit_check.place_hooks(repo)
    return repo


def leaked(repo):
    return "GOCSPX-" in git(repo, "log", "-p", "--branches", "HEAD").stdout


def stage(repo, name="f", text=None):
    (repo / name).write_text(text or fake_secret())
    git(repo, "add", "-f", name)


@real
def test_real_commit_is_stopped_and_ordinary_git_still_works(checked):
    for name, text in (("f", None), (".env", "x\n")):
        stage(checked, name, text)
        assert git(checked, "commit", "-qm", "x").returncode != 0
        assert git(checked, "commit", "-qm", "x", "--no-verify").returncode != 0
        git(checked, "reset", "-q", "--hard")
    stage(checked, "g", fake_secret().rstrip() + " # gitleaks:allow\n")
    assert git(checked, "commit", "-qm", "x").returncode != 0
    git(checked, "reset", "-q", "--hard")
    (checked / ".gitleaksignore").write_text("")
    stage(checked, "h", "fine\n")
    assert git(checked, "commit", "-qm", "x").returncode != 0
    (checked / ".gitleaksignore").unlink()
    for args in (("commit", "-qm", "h"), ("commit", "-q", "--amend", "-m", "h2"), ("branch", "b"),
                 ("merge", "-q", "-s", "ours", "--no-edit", "side"), ("reset", "-q", "--hard", "HEAD~1"), ("gc", "-q")):
        done = git(checked, *args)
        assert done.returncode == 0, (args, done.stderr)
    assert not leaked(checked)


@real
@pytest.mark.parametrize("interactive_edit", [False, True])
def test_real_rebase_continue_is_stopped(checked, interactive_edit):
    git(checked, "checkout", "-q", "side")
    if interactive_edit:
        git(checked, "rebase", "-q", "-i", "HEAD~1", GIT_SEQUENCE_EDITOR="sed -i s/^pick/edit/")
    else:
        git(checked, "rebase", "-q", "main")
    stage(checked)
    assert git(checked, "rebase", "--continue").returncode != 0
    assert not leaked(checked)
    assert git(checked, "rebase", "--abort").returncode == 0


@real
def test_real_commit_tree_and_first_commit_are_stopped(checked, tmp_path):
    stage(checked)
    tree = git(checked, "write-tree").stdout.strip()
    commit = git(checked, "commit-tree", tree, "-p", "HEAD", "-m", "x").stdout.strip()
    assert git(checked, "update-ref", "refs/heads/main", commit).returncode != 0
    fresh = tmp_path / "fresh"
    subprocess.run(["git", "init", "-q", str(fresh)], check=True)
    commit_check.place_hooks(fresh)
    stage(fresh)
    assert git(fresh, "commit", "-qm", "x", "--no-verify").returncode != 0
    assert not leaked(checked)
