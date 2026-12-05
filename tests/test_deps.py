"""tools/deps.py. Nothing is installed or downloaded here: every command goes to a fake."""
import hashlib
import subprocess
from pathlib import Path

import pytest

import deps

_ensure, _missing = deps.ensure, deps.missing          # conftest replaces them for everyone else

UBUNTU = deps.Platform("ubuntu", "26.04", "x86_64")
DATA = b"a cinc package"
RELEASE = {"version": "19.4.46", "packages": {
    "ubuntu-26.04-x86_64": {"url": "https://example.invalid/cinc.deb", "sha256": hashlib.sha256(DATA).hexdigest()},
    "rocky-10-x86_64": {"url": "https://example.invalid/cinc.rpm", "sha256": hashlib.sha256(DATA).hexdigest()}}}


class Commands(list):
    def __call__(self, cmd, **kwargs):
        self.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")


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
    assert any(line.startswith(f"{installer} install -y /opt/agy-slack-bridge-chef/cinc") for line in lines)
    verify = next(i for i, line in enumerate(lines) if line.startswith("sha256sum --check"))
    assert verify < next(i for i, line in enumerate(lines) if line.startswith(installer))
    chown = next(i for i, line in enumerate(lines) if line.startswith("chown -R root:root"))
    assert lines[-1] == ("/opt/cinc/bin/cinc-client --config /opt/agy-slack-bridge-chef/client.rb "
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
