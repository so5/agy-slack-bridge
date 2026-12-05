"""Setup runs outside the sandbox on directories the agent can write: it must not follow what the
agent planted there."""
import pytest

import report
import safe_files
import setup_core


class No(setup_core.Confirm):
    def yes_no(self, label, default=True):
        return default


@pytest.fixture
def dirs(tmp_path):
    project, outside = tmp_path / "project", tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    (outside / "secret").write_text("keep\n")
    return project, outside


def test_a_symlink_in_the_way_is_never_followed(dirs):
    project, outside = dirs
    (project / "dir").symlink_to(outside)
    (project / "file").symlink_to(outside / "secret")
    for act in (lambda: safe_files.write(project, "dir/secret", "x"), lambda: safe_files.read(project, "file"),
                lambda: safe_files.remove(project, "dir/secret"), lambda: safe_files.write(project, "../x", "x")):
        with pytest.raises(safe_files.Unsafe):
            act()
    safe_files.write(project, "file", "mine")              # replaces the link, not what it points to
    assert not (project / "file").is_symlink() and (outside / "secret").read_text() == "keep\n"


def test_write_read_remove(dirs):
    project, _ = dirs
    safe_files.write(project, ".agents/rules/a.md", "one", mode=0o600)
    safe_files.write(project, ".agents/rules/a.md", "two")
    assert safe_files.read(project, ".agents/rules/a.md") == b"two"
    assert (project / ".agents/rules/a.md").stat().st_mode & 0o777 == 0o600
    safe_files.remove(project, ".agents/rules/a.md")
    assert safe_files.read(project, ".agents/rules/a.md") is None and safe_files.read(project, "no/such") is None


@pytest.mark.parametrize("planted", [".gitignore", ".agents", ".agents/rules", ".agents/skills"])
def test_setup_does_not_write_through_planted_links(dirs, planted):
    project, outside = dirs
    link = project / planted
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside / "secret" if planted == ".gitignore" else outside)
    with report.capture():
        try:
            setup_core.ensure_inbox_ignored(project)
            setup_core.write_cred_rules(No(), project, project.parent / "prefix", "p", ["TOKEN"])
            setup_core.write_google_skill(No(), project, "p")
        except setup_core.SetupError:
            pass
    assert sorted(p.name for p in outside.iterdir()) == ["secret"]
    assert (outside / "secret").read_text() == "keep\n"
