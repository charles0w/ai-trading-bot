"""Analysts' forecasts are written down once, and again only when something changed."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import save_estimates as m  # noqa: E402


def entry(symbol="AAPL", day="2027-01-28", eps=2.67123, sales=138.4567e9, **k):
    return {"symbol": symbol, "date": day, "hour": "amc", "year": 2027, "quarter": 1, "epsEstimate": eps,
            "revenueEstimate": sales, "epsActual": None, "revenueActual": None, **k}


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    asked = []

    def go(day, *calendar):
        monkeypatch.setattr(m, "market_day", lambda: date.fromisoformat(day))
        monkeypatch.setattr(m, "FinnhubProvider", lambda: SimpleNamespace(earnings_calendar=lambda a, b: asked.append((a, b)) or list(calendar)))
        m.main()
        return [json.loads(x) for x in m.FILE.read_text().splitlines()]
    go.asked = asked
    return go


def test_only_changes_are_written(run):
    rows = run("2027-01-04", entry(), entry("KO", sales=11e9))
    assert [(r["seen"], r["symbol"], r["eps"], r["sales"]) for r in rows] == [("2027-01-04", "AAPL", 2.671, 138.5e9), ("2027-01-04", "KO", 2.671, 11e9)]
    assert len(run("2027-01-05", entry(eps=2.67125), entry("KO", sales=11e9))) == 2             # the fifth digit is noise
    rows = run("2027-01-06", entry(eps=2.70), entry("KO", day="2027-02-11", sales=11e9))         # a forecast rises, a report moves
    assert [(r["seen"], r["symbol"], r["eps"], r["date"]) for r in rows[2:]] == [("2027-01-06", "AAPL", 2.7, "2027-01-28"), ("2027-01-06", "KO", 2.671, "2027-02-11")]
    rows = run("2027-01-29", entry(eps=2.70, epsActual=2.84, revenueActual=143e9))
    assert (rows[-1]["eps_actual"], rows[-1]["eps"], len(rows)) == (2.84, 2.7, 5)
    assert len(run("2027-01-29", entry(eps=2.70, epsActual=2.84, revenueActual=143e9))) == 5     # run twice: nothing new
    assert run.asked[0] == (date(2026, 12, 30), date(2027, 2, 18))


def test_small_companies_and_odd_entries_are_left_out_unless_already_followed(run):
    rows = run("2027-01-04", entry("TINY", sales=40e6), entry("NONE", sales=None), entry("BRK.B"), entry("7203.T"), entry(day=None), entry(None))
    assert [r["symbol"] for r in rows] == ["BRK.B"]
    assert run("2027-01-05", entry("BRK.B", sales=100e6))[-1]["sales"] == 100e6


def test_an_empty_calendar_is_reported(run):
    with pytest.raises(SystemExit):
        run("2027-01-04")


@pytest.mark.skipif(os.name == "nt", reason="needs bash")
@pytest.mark.parametrize("private,works,ran,warned", [("true", 1, True, False), ("true", 0, True, True), ("false", 1, False, False), ("", 1, False, False)])
def test_forecasts_are_saved_only_in_a_private_repo(tmp_path, private, works, ran, warned):
    yaml = pytest.importorskip("yaml")
    steps = yaml.safe_load((ROOT / ".github/workflows/daily-run.yml").read_text())["jobs"]["daily"]["steps"]
    script = next(s["run"] for s in steps if s.get("name") == "Write down analysts' forecasts")
    fakes = f'gh() {{ echo "{private}"; }}; python() {{ touch ran; [ {works} = 1 ]; }}\n'
    r = subprocess.run(["bash", "-e", "-c", fakes + script], cwd=tmp_path, env={**os.environ, "GITHUB_REPOSITORY": "a/b"}, capture_output=True, text=True)
    assert (r.returncode, (tmp_path / "ran").exists(), "::warning" in r.stdout) == (0, ran, warned)


def test_the_daily_job_saves_the_file_and_survives_a_failure():
    yaml = pytest.importorskip("yaml")
    steps = yaml.safe_load((ROOT / ".github/workflows/daily-run.yml").read_text())["jobs"]["daily"]["steps"]
    names = [s.get("name", "") for s in steps]
    i, save = names.index("Write down analysts' forecasts"), next(i for i, n in enumerate(names) if n.startswith("Commit prediction log"))
    assert names.index("Run the brain (predictions only; paper-trade.yml places the orders)") < i < save
    assert steps[i]["if"] == "${{ !cancelled() }}" and "::warning" in steps[i]["run"] and steps[i]["timeout-minutes"] <= 8
    assert "data/estimates.jsonl" in steps[save]["run"]
