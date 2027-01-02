"""Runs start up to 22 hours late on a UTC machine. They must still be dated by the US session they can see."""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from atb.data.provider import EarningsEvent, PriceBar
from atb.eval.predictions import Prediction, PredictionLog
from atb.pipeline import run_symbol
from atb.signal.llm_analyst import NoAnalyst
from atb.signal.pead_model import PeadHeuristicModel
from conftest import FakeBroker
from trader_core.execution.risk import market_day, session_running

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


@pytest.mark.parametrize("now,day", [
    (utc(2027, 1, 28, 14, 35), date(2027, 1, 28)),      # on time, five minutes after the bell
    (utc(2027, 1, 28, 21, 0), date(2027, 1, 28)),       # the usual delay
    (utc(2027, 1, 29, 1, 50), date(2027, 1, 28)),       # UTC says Friday, New York is still on Thursday evening
    (utc(2027, 1, 29, 12, 35), date(2027, 1, 28)),      # 22 hours late: Friday has not opened
    (utc(2027, 1, 29, 14, 29), date(2027, 1, 28)),
    (utc(2027, 1, 29, 14, 30), date(2027, 1, 29)),
    (utc(2027, 1, 30, 7, 0), date(2027, 1, 29)),        # Saturday
    (utc(2027, 1, 18, 15, 0), date(2027, 1, 15)),       # a Monday holiday
    (utc(2028, 1, 17, 15, 0), date(2028, 1, 14)),       # the first holiday of 2028
    (utc(2027, 7, 1, 13, 35), date(2027, 7, 1)),        # summer time: the bell is an hour earlier in UTC
])
def test_market_day(now, day):
    assert market_day(now) == day


@pytest.mark.parametrize("now,running", [
    (utc(2027, 1, 29, 14, 19), False), (utc(2027, 1, 29, 14, 20), True), (utc(2027, 1, 29, 20, 59), True), (utc(2027, 1, 29, 21, 0), False),
    (utc(2027, 1, 30, 16, 0), False), (utc(2027, 1, 18, 16, 0), False),         # Saturday, holiday
    (utc(2027, 7, 1, 13, 25), True), (utc(2027, 7, 1, 20, 0), False)])          # summer time
def test_session_running(now, running):
    assert session_running(now) == running


@pytest.mark.parametrize("newest,price", [(date(2027, 1, 29), 101.0), (date(2027, 1, 28), None), (None, None)])
def test_grading_waits_until_yahoo_has_the_days_close(newest, price):
    import grade

    class Yahoo:
        def daily_bars(self, symbol, *, lookback_days=500):
            return [PriceBar(newest, 100, 101, 99, 101.0, 1e6)] if newest else []
    assert grade.close_of(Yahoo(), "AAPL", date(2027, 1, 29)) == price


def test_the_grading_job_itself_waits_too(tmp_path, monkeypatch, capsys):
    import grade
    monkeypatch.chdir(tmp_path)
    day = market_day()
    PredictionLog("data/predictions.jsonl").append(Prediction(
        id="x", date=(day - timedelta(days=7)).isoformat(), symbol="RUT", direction="up", horizon_days=5, entry_ref=100.0))
    for newest, status in ((day - timedelta(days=1), "open"), (day, "graded")):
        class Yahoo:
            def daily_bars(self, symbol, *, lookback_days=500):
                assert symbol == "^RUT"                     # Yahoo knows nothing under the bare name
                return [PriceBar(newest, 100, 101, 99, 101.0, 1e6)]

            def latest_price(self, symbol):
                return 101.0
        monkeypatch.setattr(grade, "YFinanceProvider", Yahoo)
        grade.main()
        assert [p.status for p in PredictionLog("data/predictions.jsonl").load()] == [status]


class _Reporter:
    """Reported Wednesday after the close. Newest bar: Wednesday, from before the market could react."""

    def __init__(self, last):
        self.bars = [PriceBar(last - timedelta(days=i), 100, 101, 99, 100, 1e6) for i in range(300, -1, -1)]

    def daily_bars(self, symbol, *, lookback_days=500):
        return self.bars

    def latest_price(self, symbol):
        return 100.004          # the quote is rounded differently from the bar, as in real life

    def recent_earnings(self, symbol, *, asof):
        return EarningsEvent(symbol=symbol, day=date(2027, 1, 27), eps_actual=2.0, eps_estimate=1.0, sue=3.0)

    def option_chain(self, symbol, *, expiry, option_type):
        return []


@pytest.mark.parametrize("now,last_bar,logged", [
    (utc(2027, 1, 28, 1, 50), date(2027, 1, 27), []),                       # Wednesday's run, after midnight UTC
    (utc(2027, 1, 28, 12, 35), date(2027, 1, 27), []),                      # before Thursday's bell
    (utc(2027, 1, 28, 14, 35), date(2027, 1, 28), ["2027-01-28-MSFT-ml"]),  # the market is reacting
    (utc(2027, 1, 29, 1, 50), date(2027, 1, 28), ["2027-01-28-MSFT-ml"]),
])
def test_no_call_before_the_market_has_reacted(tmp_path, monkeypatch, now, last_bar, logged):
    monkeypatch.setattr("atb.pipeline.market_day", lambda: market_day(now))
    log = PredictionLog(tmp_path / "p.jsonl")
    run_symbol("MSFT", provider=_Reporter(last_bar), signal=PeadHeuristicModel(), analyst=NoAnalyst(),
               broker=FakeBroker(), store=None, predlog=log)
    assert [p.id for p in log.load()] == logged


def test_every_daily_step_uses_the_same_day():
    """If one script dated a late run differently, its rows would be missing from the others' reports."""
    for name in ("scripts/run_once", "scripts/scan", "scripts/grade", "scripts/report", "scripts/vault_mirror", "atb/features", "atb/pipeline"):
        assert "market_day()" in (ROOT / f"{name}.py").read_text(), name
    for name in ("scripts/run_once", "scripts/grade", "atb/features", "atb/pipeline"):
        assert "date.today()" not in (ROOT / f"{name}.py").read_text(), name
