"""tools/build_release.py and the install.sh it makes. Nothing is published or downloaded."""
import json
import os
import subprocess
import tarfile

import pytest

import build_release
import version


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return build_release.build(tmp_path_factory.mktemp("dist"), "3.5.0.dev7")


def install(built, tmp_path, archive=None, *extra):
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    return subprocess.run(["sh", str(built[1]), *extra, "--archive", str(archive or built[0]),
                           "--prefix", str(tmp_path / "a prefix"), "--config-dir", str(tmp_path / "cfg"),
                           "--no-venv", "--no-deps", "--no-gitleaks", "--no-setup", "--no-settings"],
                          env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=90)


def test_the_archive_has_what_installing_needs_and_its_version(built):
    with tarfile.open(built[0]) as tar:
        names = {n.split("/", 1)[1] for n in tar.getnames()}
        number = json.load(tar.extractfile("agy-slack-bridge-3.5.0.dev7/release.json"))["version"]
    assert number == "3.5.0.dev7"
    assert {"bridge.py", "VERSION", "tools/install.py", "tools/chef/tool_catalog.json",
            "tools/chef/agy_tool_install.py", "tools/chef/client.rb"} <= names
    assert not any(n.startswith(("tests/", ".github/")) for n in names)


def test_install_sh_installs_the_archive_it_was_made_with(built, tmp_path):
    done = install(built, tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    prefix = tmp_path / "a prefix"
    assert (prefix / "bridge.py").is_file() and not (prefix / "tools/chef").exists()
    assert version.read_release(prefix / "release.json") == "3.5.0.dev7"


def test_install_sh_refuses_another_archive(built, tmp_path):
    other = tmp_path / "other.tar.gz"
    other.write_bytes(built[0].read_bytes() + b"x")
    done = install(built, tmp_path, other)
    assert done.returncode != 0 and "チェックサム" in done.stderr
    assert not (tmp_path / "a prefix").exists()


def test_install_sh_only_defines_until_its_last_line(built):
    lines = built[1].read_text().rstrip().splitlines()
    assert lines[-1] == 'main "$@"' and "@VERSION@" not in built[1].read_text()


@pytest.mark.parametrize("number,repo", [("3.5", "a/b"), ("3.5.1'; x", "a/b"), ("3.5.1", "a/b'; x")])
def test_odd_versions_and_repositories_are_refused(tmp_path, number, repo):
    with pytest.raises(ValueError):
        build_release.build(tmp_path, number, repo)
