"""The GitHub workflows: what they install, what they save, and when they turn red."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime, time
from pathlib import Path

import pytest

from trader_core.execution.risk import PT, market_day, session_running

yaml = pytest.importorskip("yaml")
ROOT = Path(__file__).resolve().parent.parent
FILES = {p.name: p.read_text() for p in (ROOT / ".github/workflows").glob("*.yml")}


def steps(name: str) -> list[dict]:
    return next(iter(yaml.safe_load(FILES[name])["jobs"].values()))["steps"]


def step(name: str, title: str) -> dict:
    return next(s for s in steps(name) if s.get("name", "").startswith(title))


# ---- installs ----

@pytest.mark.parametrize("name", sorted(n for n, text in FILES.items() if "pip install" in text))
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


# ---- nothing is lost, and nothing fails quietly ----

def run(script: str, cwd: Path, **env) -> tuple[int, str]:
    """A step's own script, started the way GitHub starts it."""
    r = subprocess.run(["bash", "-e", "-c", script], cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True)
    return r.returncode, r.stdout


needs_bash = pytest.mark.skipif(os.name == "nt", reason="needs bash")


@pytest.mark.parametrize("name", ["daily-run.yml", "paper-trade.yml", "weekly-eval.yml"])
def test_even_an_old_run_started_again_begins_with_the_newest_data(name):
    assert steps(name)[0]["with"]["ref"] == "main"


def test_a_failed_grading_does_not_cost_us_the_days_prices():
    assert step("daily-run.yml", "Run the brain")["if"] == "${{ !cancelled() && env.TOO_LATE != '1' }}"
    assert step("daily-run.yml", "Commit prediction log")["if"] == "always()"
    assert step("daily-run.yml", "Scan")["timeout-minutes"] <= 10                # a scan that hangs must leave time for the brain
    assert step("daily-run.yml", "Report to ceos")["if"] == "${{ !cancelled() && env.TOO_LATE != '1' }}"     # nor a failed vault push the report


@needs_bash
@pytest.mark.parametrize("day,code", [(None, 0), ("2026-12-01", 1)])
def test_a_session_without_option_prices_turns_the_run_red(tmp_path, day, code):
    """The prices carry the market's date, which is not today's date on a weekend or after midnight UTC."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data/chain_snapshots.jsonl").write_text(f'{{"date": "{day or market_day()}", "symbol": "AAPL"}}\n')
    alarm = step("daily-run.yml", "Fail if no option prices")
    assert alarm["if"] == "always() && env.TOO_LATE != '1'"
    got, out = run('python() { "$PY" "$@"; }\n' + alarm["run"], tmp_path, PY=sys.executable, PYTHONPATH=str(ROOT))
    assert got == code and ("::error::" in out) == bool(code)


@needs_bash
@pytest.mark.parametrize("running,saved", [(True, True), (True, False), (False, False)])
def test_a_start_that_fell_into_the_next_session_saves_nothing(tmp_path, running, saved):
    """What a day's first run saves is final, so a run at noon would freeze a half day."""
    guard, names = step("daily-run.yml", "Stop here"), [s.get("name", "") for s in steps("daily-run.yml")]
    assert guard["if"] == "github.event_name == 'schedule'"                                # a start by hand, or by the clock, is meant
    before = market_day(datetime.combine(datetime.now(PT), time(0), PT))                   # the session before today's
    (tmp_path / "fake.py").write_text(f"import sys\nif 'session_running' in sys.argv[2]: sys.exit({int(not running)})\nexec(sys.argv[2])\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data/chain_snapshots.jsonl").write_text(f'{{"date": "{before if saved else "2026-12-01"}", "symbol": "AAPL"}}\n')
    code, out = run('python() { "$PY" fake.py "$@"; }\n' + guard["run"], tmp_path, PY=sys.executable, PYTHONPATH=str(ROOT), GITHUB_ENV=str(tmp_path / "env"))
    env = tmp_path / "env"
    assert code == 0 and (env.read_text() if env.exists() else "") == ("TOO_LATE=1\n" if running else "")
    assert ("a day is lost" in out and str(before) in out) == (running and not saved)
    assert "sys.exit(not session_running())" in guard["run"] and session_running() in (True, False)
    for title in ("Grade", "Scan", "Run the brain", "Mirror into the vault", "Report to ceos", "Fail if no option prices"):
        assert "env.TOO_LATE != '1'" in step("daily-run.yml", title)["if"]
        assert names.index(guard["name"]) < next(i for i, n in enumerate(names) if n.startswith(title))


@needs_bash
@pytest.mark.parametrize("name", ["daily-run.yml", "weekly-eval.yml"])
@pytest.mark.parametrize("push,code", [("works", 0), ("fails", 1)])
def test_a_vault_copy_that_never_arrives_turns_the_run_red(tmp_path, name, push, code):
    (tmp_path / "vault").mkdir()
    fakes = """git() { [ "$1" != diff ] && [ "$1 $PUSH" != "push fails" ]; }; python() { :; }; ssh-keyscan() { :; }\n"""
    script = step(name, "Mirror into the vault")["run"].replace("/tmp/vault", str(tmp_path / "vault"))
    got, out = run(fakes + script, tmp_path, HOME=str(tmp_path), VAULT_DEPLOY_KEY="x", PUSH=push)
    assert got == code and ("::error::" in out) == bool(code)


def test_a_vault_that_refuses_our_copy_does_not_cost_us_the_dashboard():
    assert step("daily-run.yml", "Report to ceos-enterprise")["if"].startswith("${{ !cancelled()")
