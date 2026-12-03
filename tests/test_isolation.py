"""The tests themselves must not reach the real HOME (see conftest.py)."""
import importlib
import os
import pwd
from pathlib import Path

import conftest

REPO = Path(__file__).resolve().parent.parent
REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)


def test_home_is_fake():
    assert Path.home() == Path(conftest.FAKE_HOME) != REAL_HOME


def test_no_module_constant_points_into_the_real_home():
    names = [p.stem for p in (REPO / "tools").glob("*.py")] + ["bridge"]
    bad = []
    for name in names:
        for key, value in vars(importlib.import_module(name)).items():
            if key.isupper() and isinstance(value, (str, Path)) and str(value).startswith(f"{REAL_HOME}/") \
                    and not Path(value).is_relative_to(REPO):
                bad.append(f"{name}.{key} = {value}")
    assert bad == []
