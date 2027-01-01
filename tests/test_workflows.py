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


def test_the_suite_runs_on_pull_requests_without_secrets_or_write_access():
    w = yaml.safe_load(FILES["tests.yml"])
    on = w[True]                                                                # YAML reads the word "on" as true
    assert "pull_request" in on and on["push"]["branches"] == ["main"]
    assert on["push"]["paths-ignore"] == ["data/*.jsonl", "evals/**", "**.md"]   # data/model.json is not in it: that is code
    assert w["permissions"] == {"contents": "read"} and "secrets." not in FILES["tests.yml"]
    assert "-r requirements.txt" in step("tests.yml", "Install")["run"]          # all of it, so no test is skipped
    assert "pytest" in step("tests.yml", "Run the tests")["run"]
