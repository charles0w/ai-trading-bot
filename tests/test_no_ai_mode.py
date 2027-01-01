"""No-AI mode (ATB_ANALYST=off, the default): ML predictions flow, no key, no trades, no alarm."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from atb.eval.predictions import PredictionLog
from atb.pipeline import run_symbol
from atb.signal.llm_analyst import NoAnalyst
from atb.signal.pead_model import PeadHeuristicModel
from atb.store_sqlite import SQLiteStore
from conftest import FakeBroker
from test_pipeline import ASOF, NOW_PT, _Provider

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def test_logs_ml_only_and_cannot_trade_even_when_told_to_execute(tmp_path):
    store, log = SQLiteStore(":memory:"), PredictionLog(tmp_path / "p.jsonl")
    d = run_symbol("NVDA", provider=_Provider(), signal=PeadHeuristicModel(), analyst=NoAnalyst(),
                   broker=FakeBroker(fill_sequence=("filled",)), store=store, predlog=log,
                   asof=ASOF, now_pt=NOW_PT, execute=True)
    assert [p.meta["component"] for p in log.load()] == ["ml"]
    assert (d.decision, d.reason) == ("no_trade", "analyst_off")
    assert store.open_positions() == []


@pytest.fixture
def run_once(monkeypatch, tmp_path):
    """The real script with fake market data and broker, a dead AI key, and no anthropic package."""
    import run_once as mod
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ATB_ANALYST", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dead-key")
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "gh_env"))
    for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setattr(mod, "YFinanceProvider", lambda: None)
    monkeypatch.setattr(mod, "FinnhubProvider", lambda **k: _Provider())
    monkeypatch.setattr(mod, "AlpacaBroker", lambda *a, **k: FakeBroker())
    monkeypatch.setattr(sys, "argv", ["run_once.py", "--symbols", "NVDA,AAPL", "--execute"])
    return mod


def test_whole_run_needs_no_ai(run_once, tmp_path, capsys):
    run_once.main()
    out = capsys.readouterr().out
    rows = PredictionLog("data/predictions.jsonl").load()
    assert {(r.symbol, r.meta["component"]) for r in rows} == {("NVDA", "ml"), ("AAPL", "ml")}
    assert "AI analyst: off" in out
    assert "::error" not in out and not (tmp_path / "gh_env").exists()      # off is not an outage


def test_a_typo_in_the_setting_stops_the_run(run_once, monkeypatch):
    monkeypatch.setenv("ATB_ANALYST", "antropic")
    with pytest.raises(SystemExit):
        run_once.main()


@pytest.mark.parametrize("name,job", [("daily-run.yml", "daily"), ("weekly-eval.yml", "eval")])
def test_workflows_default_to_off(name, job):
    yaml = pytest.importorskip("yaml")
    env = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())["jobs"][job]["env"]
    assert env["ATB_ANALYST"] == "${{ vars.ATB_ANALYST || 'off' }}"
