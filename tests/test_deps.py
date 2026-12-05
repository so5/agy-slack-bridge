"""tools/deps.py. Nothing is installed or downloaded here: every command goes to a fake."""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

import agy_tool_install as wrapper
import deps
import version

_ensure, _missing = deps.ensure, deps.missing          # conftest replaces them for everyone else
_deploy, _enable, _enabled = deps.deploy, deps.enable_tool_install, deps.tool_install_enabled

UBUNTU = deps.Platform("ubuntu", "26.04", "x86_64")
DATA = b"a cinc package"
RELEASE = {"version": "19.4.46", "packages": {
    "ubuntu-26.04-x86_64": {"url": "https://example.invalid/cinc.deb", "sha256": hashlib.sha256(DATA).hexdigest()},
    "rocky-10-x86_64": {"url": "https://example.invalid/cinc.rpm", "sha256": hashlib.sha256(DATA).hexdigest()}}}


class Commands(list):
    def __call__(self, cmd, **kwargs):
        self.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture(autouse=True)
def _fake_root(monkeypatch):
    """Here deploy runs for real, against the test's own root area and fake commands."""
    monkeypatch.setattr(deps, "deploy", _deploy)


class FakeRoot(Commands):
    """Carries out the file commands (without sudo and ownership) inside the test's root area."""

    def __call__(self, cmd, **kwargs):
        super().__call__(cmd, **kwargs)
        args = cmd[1:] if cmd[0] == "sudo" else list(cmd)
        if args[0] == "install" and "-d" in args:
            Path(args[-1]).mkdir(parents=True, exist_ok=True)
        elif args[0] == "rm":
            shutil.rmtree(args[-1], ignore_errors=True)
        elif args[0] == "cp" and args[1] == "-R":
            shutil.copytree(args[2], args[3])
        elif args[0] in ("cp", "install"):
            if Path(args[-1]).parent.is_dir():
                shutil.copyfile(args[-2], args[-1])
        return subprocess.CompletedProcess(cmd, 0, "19.4.46", "")


@pytest.fixture
def source(tmp_path):
    made = tmp_path / "source"
    shutil.copytree(deps.HERE / "chef", made)
    return made


def deploy(source, number):
    _deploy(["sudo"], FakeRoot(), source, number)


def ensure(wanted, input_fn=lambda _: "", target=UBUNTU, **kwargs):
    run, left = Commands(), iter([wanted, []])
    kwargs.setdefault("download", lambda url: DATA)
    result = _ensure(input_fn, target=target, run=run, check=lambda t: next(left), release=RELEASE, euid=1000, **kwargs)
    return run, result


def test_nothing_missing_runs_nothing():
    run, left = ensure([], download=lambda url: pytest.fail("download"))
    assert run == [] and left == []


@pytest.mark.parametrize("target,installer", [(UBUNTU, "apt-get"), (deps.Platform("rocky", "10.3", "x86_64"), "dnf")])
def test_what_is_missing_is_installed_through_recipes_owned_by_root(target, installer):
    run, left = ensure(["bubblewrap"], target=target)
    assert left == [] and all(c[0] == "sudo" for c in run if "--version" not in c)
    lines = [" ".join(c[1:]) for c in run]
    assert any(line.startswith(f"{installer} install -y {deps.CHEF_ROOT}/cinc") for line in lines)
    verify = next(i for i, line in enumerate(lines) if line.startswith("sha256sum --check"))
    assert verify < next(i for i, line in enumerate(lines) if line.startswith(installer))
    chown = next(i for i, line in enumerate(lines) if line.startswith("chown -R root:root"))
    assert lines[-1] == (f"/opt/cinc/bin/cinc-client --config {deps.CHEF_ROOT}/client.rb "
                         "--override-runlist recipe[agy_base]") and chown < len(lines) - 1


def test_a_package_that_does_not_match_its_checksum_is_not_installed():
    run = Commands()
    with pytest.raises(ValueError):
        deps.install_cinc(UBUNTU, RELEASE, ["sudo"], run, lambda url: b"something else")
    assert run == []


@pytest.mark.parametrize("input_fn,yes,installs", [(None, False, False), (lambda _: "n", False, False),
                                                   (None, True, True), (lambda _: "y", False, True)])
def test_it_asks_before_using_root(input_fn, yes, installs):
    run, _ = ensure(["git"], input_fn=input_fn, assume_yes=yes)
    assert bool(run) is installs


def test_an_unknown_system_is_only_told_what_is_missing(capsys):
    run, left = ensure(["git"], target=deps.Platform("arch", "", "x86_64"))
    assert run == [] and left == ["git"] and "手で入れて" in capsys.readouterr().out


def test_platform_and_missing(tmp_path):
    release = tmp_path / "os-release"
    release.write_text('ID="rocky"\nVERSION_ID="10.3"\n')
    assert deps.detect(release, "x86_64").key == "rocky-10-x86_64"
    nothing = lambda name: None
    assert _missing(UBUNTU, nothing, lambda: False, tmp_path / "no") == [
        "bubblewrap", "git", "Python の venv", "AppArmor の bwrap 用プロファイル"]
    assert _missing(deps.Platform("rocky", "10.3", "x86_64"), lambda n: "/usr/bin/" + n, lambda: True) == []


def test_the_pinned_packages_are_well_formed():
    release = deps.load_release()
    assert set(release["packages"]) == {"ubuntu-26.04-x86_64", "rocky-10-x86_64"}
    for package in release["packages"].values():
        assert package["url"].startswith("https://packages.cinc.sh/") and release["version"] in package["url"]
        assert len(package["sha256"]) == 64 and int(package["sha256"], 16)


def test_versions_order_releases_after_local_builds():
    order = [None, "3.5.0.dev0", "3.5.0.dev9", "3.5.0.dev300", "3.5.1", "3.5.12", "3.6.0.dev1", "3.6.13"]
    assert sorted(reversed(order), key=version.key) == order
    assert version.key("v3.5.1; rm -rf /") == version.key(None)


def test_the_root_area_is_compared_by_reading_and_replaced_only_by_newer(source):
    assert deps.root_state(source, "3.5.1").status == "absent"
    deploy(source, "3.5.2")
    assert deps.root_state(source, "3.5.1").status == "current"             # same contents: nothing to do
    assert deps.root_state(source, "3.5.9").status == "current"
    (source / "tool_catalog.json").write_text('{"tools": {}}')
    older, newer = deps.root_state(source, "3.5.1"), deps.root_state(source, "3.5.3")
    assert older.status == "newer" and newer.status == "stale" and newer.changed == ("ツールの定義",)
    deps.WRAPPER_PATH.write_text("an older wrapper")
    assert "専用コマンド" in deps.root_state(source, "3.5.3").changed
    deploy(source, "3.5.3")
    assert deps.root_state(source, "3.5.3").status == "current"
    assert version.read_release(deps.CHEF_ROOT / "release.json") == "3.5.3"
    assert deps.WRAPPER_PATH.read_bytes() == (source / deps.WRAPPER_NAME).read_bytes()
    assert not (deps.CHEF_ROOT / deps.WRAPPER_NAME).exists()


def test_a_root_area_without_a_version_is_the_oldest(source):
    deploy(source, "3.5.1")
    (deps.CHEF_ROOT / "release.json").unlink()
    (deps.CHEF_ROOT / "client.rb").write_text("old")
    assert deps.root_state(source, "3.5.0.dev0").status == "stale"


def test_dependency_recipes_do_not_replace_a_newer_root_area(source, monkeypatch):
    deploy(source, "3.5.9")
    (source / "client.rb").write_text("older")
    monkeypatch.setattr(deps.version, "current", lambda *a: "3.5.1")
    monkeypatch.setattr(deps, "deploy", lambda *a, **k: pytest.fail("replaced"))
    run = Commands()
    deps.run_recipes(["sudo"], run, source)
    assert len(run) == 1 and run[0][1] == str(deps.CINC)


def test_enabling_the_tool_installer_allows_only_the_wrapper(source, monkeypatch):
    written = {}

    class Root(FakeRoot):
        def __call__(self, cmd, **kw):
            if cmd[1:3] == ["visudo", "-cf"]:
                written["sudoers"] = open(cmd[3]).read()
            return super().__call__(cmd, **kw)
    monkeypatch.setattr(deps, "cinc_installed", lambda *a, **k: True)
    run = Root()
    release = {"version": "19.4.46", "packages": {"ubuntu-26.04-x86_64": {}}}
    kwargs = dict(run=run, target=UBUNTU, release=release, euid=1000, source=source)
    for bad in ("root", "a b", "x ALL=(ALL) ALL"):
        with pytest.raises(ValueError):
            _enable(bad, **kwargs)
    assert run == []
    _enable("someone", **kwargs)
    assert written["sudoers"] == f"someone ALL=(root) NOPASSWD: {deps.WRAPPER_PATH}\n"
    assert deps.WRAPPER_PATH.exists() and deps.root_state(source).status == "current"


def test_enabling_keeps_newer_recipes_unless_told_to_replace_them(source, monkeypatch):
    deploy(source, "3.9.1")
    deps.WRAPPER_PATH.write_text("newer wrapper")
    (source / "client.rb").write_text("older")
    monkeypatch.setattr(deps, "cinc_installed", lambda *a, **k: True)
    release = {"version": "19.4.46", "packages": {"ubuntu-26.04-x86_64": {}}}
    kwargs = dict(run=FakeRoot(), target=UBUNTU, release=release, euid=1000, source=source)
    _enable("someone", **kwargs)
    assert (deps.CHEF_ROOT / "client.rb").read_text() != "older" and deps.WRAPPER_PATH.read_text() == "newer wrapper"
    _enable("someone", replace=True, **kwargs)
    assert (deps.CHEF_ROOT / "client.rb").read_text() == "older"


def test_whether_the_installer_is_allowed_is_asked_without_running_it():
    run = Commands()
    assert _enabled(run) is False and run == []
    deps.WRAPPER_PATH.write_text("x")
    assert _enabled(run) is True and run == [["sudo", "-n", "-l", str(deps.WRAPPER_PATH)]]


@pytest.mark.parametrize("args", [[], ["a", "b"], ["--help"], ["../x"], ["unknown"], ["only-rocky"], ["bad-recipe"]])
def test_the_root_wrapper_takes_nothing_but_a_known_tool_name(tmp_path, args):
    (tmp_path / "tool_catalog.json").write_text(json.dumps({"tools": {
        "ok": {"recipe": "agy_tools::ok", "platforms": ["ubuntu"]},
        "only-rocky": {"recipe": "agy_tools::x", "platforms": ["rocky"]},
        "bad-recipe": {"recipe": "agy_tools::x],recipe[evil", "platforms": ["ubuntu"]}}}))
    with pytest.raises(ValueError):
        wrapper.command_for(args, str(tmp_path), "ubuntu")
    assert wrapper.command_for(["ok"], str(tmp_path), "ubuntu")[-1] == "recipe[agy_tools::ok]"
