"""The GitHub workflows: what they install, what they save, and when they turn red."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")
ROOT = Path(__file__).resolve().parent.parent
FILES = {p.name: p.read_text() for p in (ROOT / ".github/workflows").glob("*.yml")}


def steps(name: str) -> list[dict]:
    return next(iter(yaml.safe_load(FILES[name])["jobs"].values()))["steps"]


def step(name: str, title: str) -> dict:
    return next(s for s in steps(name) if s.get("name", "").startswith(title))


# ---- installs ----

@pytest.mark.parametrize("name", sorted(FILES))
def test_every_package_is_installed_at_a_fixed_version(name):
    lines = (ROOT / "requirements.txt").read_text().splitlines()
    pinned = {x.split("==")[0].lower() for x in lines if re.fullmatch(r"[\w.-]+==[\w.]+", x)}
    assert len(pinned) == len([x for x in lines if x and not x.startswith("#")])       # nothing in the list is loose
    install = step(name, "Install dependencies")["run"].replace("\\\n", " ").strip()
    assert install.count("pip install") == 1 and "--upgrade" not in install
    assert " requirements.txt" in install                                       # without it pip takes whatever is newest
    wanted = re.sub(r"pip install|--quiet|-[cr] requirements\.txt", "", install).split()
    assert {w.lower() for w in wanted} <= pinned
