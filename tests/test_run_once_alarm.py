"""An LLM outage or a skipped stock must turn the workflow red, but only after the day's data is saved."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def _run(monkeypatch, tmp_path, extra, *, symbol=None, args=("--symbols", "AAPL"), calendar=None):
    import run_once
    monkeypatch.setenv("ATB_ANALYST", "anthropic")
    env = tmp_path / "gh_env"
    env.write_text("")
    monkeypatch.setenv("GITHUB_ENV", str(env))
    monkeypatch.setenv("ALPACA_API_KEY", "x")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "x")
    for name in ("FinnhubProvider", "YFinanceProvider", "AlpacaBroker", "SQLiteStore", "PredictionLog",
                 "anthropic_completion", "_load_signal"):
        monkeypatch.setattr(run_once, name, lambda *a, **k: None)
    if calendar is not None:
        monkeypatch.setattr(run_once, "FinnhubProvider", lambda **k: SimpleNamespace(earnings_calendar=lambda *a: calendar))
    monkeypatch.setattr(run_once, "market_day", lambda: date(2027, 2, 3))
    monkeypatch.setattr(run_once, "run_symbol", symbol or (lambda s, **k: SimpleNamespace(
        reason="x", decision="no_trade", intent=None, contract=None, extra=extra)))
    monkeypatch.setattr(sys, "argv", ["run_once.py", *args])
    run_once.main()
    return env.read_text()


def test_outage_sets_the_flag(monkeypatch, tmp_path, capsys):
    assert _run(monkeypatch, tmp_path, {"llm_error": "401"}) == "LLM_DOWN=1\n"
    assert "::error title=LLM analyst down::1/1" in capsys.readouterr().out


def test_healthy_run_sets_nothing(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, {}) == ""


def _symbol(s, **k):
    """AAPL crashes, MSFT gets no price, the others are fine."""
    if s == "AAPL":
        raise RuntimeError("HTTP Error 429")
    return SimpleNamespace(reason="no_spot" if s == "MSFT" else "analyst_off", decision="no_trade", intent=None, contract=None, extra={})


def test_a_skipped_stock_sets_the_flag_and_is_named(monkeypatch, tmp_path, capsys):
    assert _run(monkeypatch, tmp_path, {}, symbol=_symbol, args=("--symbols", "AAPL,MSFT,NVDA")) == "STOCKS_SKIPPED=1\n"
    assert "::error title=stocks skipped::No data today for: AAPL, MSFT." in capsys.readouterr().out


def test_an_empty_earnings_calendar_is_an_outage(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, {}, args=("--with-scan",), calendar=[]) == "STOCKS_SKIPPED=1\n"


def test_a_result_that_never_arrives_is_mentioned(monkeypatch, tmp_path, capsys):
    row = lambda s, d, eps: {"symbol": s, "date": d, "epsActual": eps}
    cal = [row("GE", "2027-01-31", None), row("PFE", "2027-02-02", None), row("ZZZZ", "2027-01-31", None),
           row("XOM", "2027-01-29", None), row("XOM", "2027-01-30", 1.5)]       # moved by a day: the old row stays empty
    assert _run(monkeypatch, tmp_path, {}, args=("--with-scan",), calendar=cal) == ""
    assert "shows no earnings: GE\n" in capsys.readouterr().out


def test_trouble_before_the_brain_does_not_cost_the_predictions():
    yaml = pytest.importorskip("yaml")
    steps = yaml.safe_load((ROOT / ".github/workflows/daily-run.yml").read_text())["jobs"]["daily"]["steps"]
    for start in ("Run the brain", "Commit prediction log"):
        assert next(s for s in steps if s.get("name", "").startswith(start))["if"] == "!cancelled()"
    assert steps[0]["with"]["ref"] == "main"            # a stale copy could not be pushed back


def test_workflow_fails_on_the_flag_after_the_commit_step():
    yaml = pytest.importorskip("yaml")
    steps = yaml.safe_load((ROOT / ".github/workflows/daily-run.yml").read_text())["jobs"]["daily"]["steps"]
    names = [s.get("name", "") for s in steps]
    alarm = next(i for i, s in enumerate(steps) if "LLM_DOWN" in str(s.get("if", "")))
    assert alarm == len(steps) - 1
    assert next(i for i, n in enumerate(names) if n.startswith("Commit prediction log")) < alarm
    assert "always()" in steps[alarm]["if"] and "STOCKS_SKIPPED" in steps[alarm]["if"]
