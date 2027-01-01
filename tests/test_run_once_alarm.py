"""An LLM outage must turn the workflow red, but only after the day's data is saved."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def _run(monkeypatch, tmp_path, extra):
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
    monkeypatch.setattr(run_once, "run_symbol", lambda s, **k: SimpleNamespace(
        reason="x", decision="no_trade", intent=None, contract=None, extra=extra))
    monkeypatch.setattr(sys, "argv", ["run_once.py", "--symbols", "AAPL"])
    run_once.main()
    return env.read_text()


def test_outage_sets_the_flag(monkeypatch, tmp_path, capsys):
    assert _run(monkeypatch, tmp_path, {"llm_error": "401"}) == "LLM_DOWN=1\n"
    assert "::error title=LLM analyst down::1/1" in capsys.readouterr().out


def test_healthy_run_sets_nothing(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, {}) == ""


def test_workflow_fails_on_the_flag_after_the_commit_step():
    yaml = pytest.importorskip("yaml")
    steps = yaml.safe_load((ROOT / ".github/workflows/daily-run.yml").read_text())["jobs"]["daily"]["steps"]
    names = [s.get("name", "") for s in steps]
    alarm = next(i for i, s in enumerate(steps) if "LLM_DOWN" in str(s.get("if", "")))
    assert alarm == len(steps) - 1
    assert next(i for i, n in enumerate(names) if n.startswith("Commit prediction log")) < alarm
    assert "always()" in steps[alarm]["if"]
