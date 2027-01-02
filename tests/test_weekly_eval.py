from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import weekly_eval as we  # noqa: E402


@pytest.fixture(autouse=True)
def not_the_real_data(monkeypatch, tmp_path):
    """The bot saves new rows every day. What it saved must not decide whether a test passes."""
    for name in ("PRED", "SNAPS", "TRADES", "DIPS", "BONDS"):
        monkeypatch.setattr(we, name, tmp_path / f"no_{name}.jsonl")


def _row(days_ago, direction="up", entry=100.0, exit_=101.0, comp="ml"):
    ret = (exit_ / entry - 1) * 100 * (1 if direction == "up" else -1)
    return {"date": (date.today() - timedelta(days=days_ago)).isoformat(), "symbol": "X",
            "direction": direction, "status": "graded", "entry_ref": entry, "exit_ref": exit_,
            "correct": ret > 0, "return_pct": ret, "conviction": 0.55, "meta": {"component": comp}}


def test_stall_is_flagged_without_an_llm():
    doc = we.render(we.scorecard([_row(105)]), "_(narrative skipped)_")
    assert "PIPELINE STALLED: no new prediction for 105 days" in doc


def test_fresh_ledger_is_not_flagged():
    assert "STALLED" not in we.render(we.scorecard([_row(3)]), "ok")


def test_always_up_baseline_exposes_a_model_that_only_says_up():
    rows = [_row(3), _row(3), _row(3, exit_=99.0)]
    ml = we.scorecard(rows)["by_component"]["ml"]
    assert ml["hit_rate"] == ml["always_up_hit_rate"] == 0.667


def test_hit_rate_is_not_rounded_twice():
    """130 of 230 is 56.52%. Rounded to 0.565 and then to whole percents it was printed as 56%."""
    doc = we.render(we.scorecard([_row(3)] * 130 + [_row(3, exit_=99.0)] * 100), "ok")
    assert "| ml | 230 | 56.5% | 56.5% |" in doc


def test_down_calls_do_not_inflate_the_baseline():
    ml = we.scorecard([_row(3, direction="down", exit_=99.0)])["by_component"]["ml"]
    assert ml["hit_rate"] == 1.0 and ml["always_up_hit_rate"] == 0.0


def test_empty_ledger_renders():
    assert "STALLED" not in we.render(we.scorecard([]), "NO DATA")


def test_no_ai_mode_never_contacts_anthropic(monkeypatch):
    # The dead key is still in the repo's secrets, so "no key" cannot be what switches it off.
    monkeypatch.delenv("ATB_ANALYST", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dead-key")
    monkeypatch.setitem(sys.modules, "anthropic", None)      # any import attempt would fail
    assert we.narrative({}).startswith("_(AI summary is off.") and "One season cannot tell" in we.narrative({})


def test_paper_trades_are_reported_with_a_small_sample_warning(monkeypatch, tmp_path):
    f = tmp_path / "t.jsonl"
    monkeypatch.setattr(we, "TRADES", f)
    assert we.paper_section() == "No paper trades yet."
    f.write_text("".join(json.dumps({"status": "closed", "pnl_usd": p, "entry_price": 5.0, "qty": 1, "direction": "up",
                                     "symbol": "X", "signal_date": "2027-01-25"}) + "\n" for p in (250, -150)))
    out = we.paper_section()
    assert "| 2 | 1 | $+100 | +10.0% | 2 / 0 | 0 ($+0) |" in out and "too few to judge" in out
    assert "## Paper trades" in we.render(we.scorecard([_row(3)]), "ok")


# ---- was it the call, or the market? ----

@pytest.fixture
def snaps(monkeypatch, tmp_path):
    """Prices the daily job wrote down: {(day, symbol): price}."""
    def write(prices):
        f = tmp_path / "snaps.jsonl"
        f.write_text("".join(json.dumps({"date": d, "symbol": s, "spot": p}) + "\n" for (d, s), p in prices.items()))
        monkeypatch.setattr(we, "SNAPS", f)
    return write


def _call(stock_exit, direction="up", day="2026-08-10", symbol="X"):
    return {**_row(3, direction, exit_=stock_exit), "date": day, "graded_date": "2026-08-17", "symbol": symbol}


def test_a_model_that_only_rides_the_market_scores_zero(snaps):
    snaps({("2026-08-10", "SPY"): 700.0, ("2026-08-17", "SPY"): 714.0})
    card = we.scorecard([_call(101.0), _call(103.0)])
    ml = card["by_component"]["ml"]
    assert (ml["hit_rate"], ml["mean_return_pct"], ml["minus_spy_pct"], ml["minus_spy_rows"]) == (1.0, 2.0, 0.0, 2)
    assert "| ml | 2 | 100.0% | 100.0% | +2.00% | +0.00% (2) |" in we.render(card, "ok")


@pytest.mark.parametrize("stock_exit,spy_exit,beyond", [(98.0, 686.0, 0.0), (98.0, 714.0, 4.0), (102.0, 714.0, 0.0)])
def test_a_down_call_is_compared_with_the_same_bet_on_spy(snaps, stock_exit, spy_exit, beyond):
    snaps({("2026-08-10", "SPY"): 700.0, ("2026-08-17", "SPY"): spy_exit})
    assert we.scorecard([_call(stock_exit, "down")])["by_component"]["ml"]["minus_spy_pct"] == beyond


def test_rows_without_a_spy_price_still_count_everywhere_else(snaps):
    snaps({("2026-08-10", "SPY"): 700.0, ("2026-08-17", "SPY"): 700.0})
    old = {k: v for k, v in _call(110.0, day="2026-07-01").items() if k != "symbol"} | {"ticker": "X", "meta": None}
    card = we.scorecard([_call(103.0), _call(109.0, day="2026-08-11"), old])
    ml, legacy = card["by_component"]["ml"], card["by_component"]["legacy"]
    assert (ml["graded"], ml["mean_return_pct"], ml["minus_spy_pct"], ml["minus_spy_rows"]) == (2, 6.0, 3.0, 1)
    assert (legacy["graded"], legacy["minus_spy_pct"]) == (1, None) and "| +10.00% | — |" in we.render(card, "ok")


def test_a_day_the_job_ran_twice_is_left_out(snaps):
    # 2026-07-30 for real: calls made at 06:00 UTC, prices written down ten hours later, MSFT 14% away.
    spy = {(d, "SPY"): 700.0 for d in ("2026-07-30", "2026-08-10", "2026-08-17")}
    snaps({**spy, ("2026-07-30", "MSFT"): 86.0, ("2026-08-10", "MSFT"): 100.3})
    rows = [_call(150.0, day="2026-07-30", symbol="MSFT"), _call(150.0, day="2026-07-30"), _call(103.0, symbol="MSFT")]
    ml = we.scorecard(rows)["by_component"]["ml"]
    assert (ml["minus_spy_pct"], ml["minus_spy_rows"]) == (3.0, 1)


def _trade(stock, spy, direction="up", pnl=50.0, **k):
    return {"status": "closed", "pnl_usd": pnl, "pnl_pct": pnl and pnl / 5, "entry_price": 5.0, "qty": 1, "direction": direction,
            "symbol": "X", "signal_date": "2027-01-25",
            "spot_at_entry": 200.0, "spot_at_exit": 200.0 + 2 * stock, "spy_at_entry": 700.0, "spy_at_exit": 700.0 + 7 * spy, **k}


def _paper(monkeypatch, tmp_path, trades):
    f = tmp_path / "t.jsonl"
    f.write_text("".join(json.dumps(t) + "\n" for t in trades))
    monkeypatch.setattr(we, "TRADES", f)
    return we.paper_section()


def test_trades_are_shown_again_in_shares_minus_spy(monkeypatch, tmp_path):
    out = _paper(monkeypatch, tmp_path, [_trade(4, 1), _trade(-2, 2, "down", pnl=-100.0)])
    assert "| 2 | -5.0% | +3.0% | -0.5% | +3.5% | 2 |" in out                   # +4 and +2 in shares, +1 and -2 on SPY
    assert "### The same trades in shares" in out and "Fewer than 30 trades: too few to judge" in out and "left out" not in out


def test_trades_that_cannot_be_compared_are_counted_not_guessed(monkeypatch, tmp_path):
    recovered = {k: v for k, v in _trade(50, 1).items() if k != "spot_at_entry"}
    vanished = _trade(-50, 1, pnl=None)                                         # a split, not a crash
    out = _paper(monkeypatch, tmp_path, [_trade(4, 1), recovered, _trade(50, 1, spy_at_exit=None), vanished])
    assert "| 1 | +10.0% | +4.0% | +1.0% | +3.0% | 1 |" in out and "2 closed trade(s) left out" in out
    assert "1 closed trade(s) left out" in _paper(monkeypatch, tmp_path, [recovered, vanished])


@pytest.mark.parametrize("edge,verdict", [(0.5, "luck alone could explain it"), (3, "better than SPY"), (-3, "worse than SPY")])
def test_with_enough_trades_the_report_says_if_it_could_be_luck(monkeypatch, tmp_path, edge, verdict):
    out = _paper(monkeypatch, tmp_path, [_trade(1 + edge + (5 if i % 2 else -5), 1) for i in range(30)])
    assert verdict in out and "Give or take at least 1.9%" in out and "too few" not in out


def test_a_report_scored_on_five_days_counts_once():
    nov = [{**_row(0, exit_=110.0 - i), "date": f"2026-11-0{2 + i}"} for i in range(5)]
    card = we.scorecard(nov + [{**_row(0, exit_=90.0), "date": "2027-02-02"}, {**_row(0), "date": "2026-11-03", "symbol": "Y"}])
    ml, once = card["by_component"]["ml"], card["by_component"]["ml, once per report"]
    assert ml["graded"] == 7 and (once["graded"], once["correct"]) == (3, 2)    # X twice, a quarter apart, and Y
    assert once["mean_return_pct"] == 0.33                                      # +10 (the first day), -10, +1
    assert "| ml, once per report | 3 | 66.7% |" in we.render(card, "ok")


@pytest.mark.parametrize("stock_exit,verdict", [(101.0, "so luck alone could explain it"), (105.0, "wait until a second season")])
def test_the_once_per_report_line_says_if_it_could_be_luck(snaps, stock_exit, verdict):
    snaps({("2026-08-10", "SPY"): 700.0, ("2026-08-17", "SPY"): 700.0})
    rows = [_call(stock_exit + (5 if i % 2 else -5), symbol=f"S{i}") for i in range(30)]
    assert verdict in we.render(we.scorecard(rows), "ok")
    assert 'once per report" is' not in we.render(we.scorecard(rows[:29]), "ok")       # too few to judge


def test_strong_calls_that_were_never_bought_are_named(monkeypatch, tmp_path):
    def c(symbol, days_ago=7, p=0.6, comp="ml"): return {**_row(days_ago, comp=comp), "symbol": symbol, "conviction": p}
    f = tmp_path / "p.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in [
        c("BOUGHT"), c("AGAIN"), c("REFUSED"), c("REFUSED", 8), c("NOFILL"), c("WEAK", p=0.54), c("FRESH", 0), c("OLD", 40), c("AI", comp="llm")]))
    monkeypatch.setattr(we, "PRED", f)
    soon, last_report = ((date.today() - timedelta(days=d)).isoformat() for d in (8, 75))
    monkeypatch.delenv("ATB_ANALYST", raising=False)
    out = _paper(monkeypatch, tmp_path, [_trade(1, 1, symbol="BOUGHT", signal_date=soon), _trade(1, 1, symbol="NOFILL", signal_date=soon, status="not_filled"),
                                         _trade(1, 1, symbol="AGAIN", signal_date=last_report)])
    assert "Strong calls in the last 30 days: 4 stocks, 1 bought. Not bought: AGAIN, NOFILL, REFUSED." in out
    assert "4 stocks, 0 bought" in _paper(monkeypatch, tmp_path, [])            # no trade at all: that is when it matters most
    monkeypatch.setenv("ATB_ANALYST", "anthropic")                              # then most of these may not trade, and nothing logs why
    assert "Strong calls" not in _paper(monkeypatch, tmp_path, [])


def test_strong_and_weak_calls_are_shown_apart_once_per_report():
    rows = [{**_row(5), "symbol": s, "conviction": c} for s, c in (("A", 0.55), ("A", 0.60), ("B", 0.54), ("C", None))]
    groups = we.scorecard(rows)["by_component"]
    assert [groups[f"ml, {x}"]["graded"] for x in ("strong calls (may be bought)", "weak calls (never bought)")] == [1, 2]


def test_the_report_needs_no_installed_packages():
    # The weekly job installs only "anthropic". -S hides everything that pip installed.
    code = f"import sys; sys.path.insert(0, {str(we.REPO / 'scripts')!r}); import weekly_eval as w; w.scorecard(w.load_predictions())"
    subprocess.run([sys.executable, "-S", "-c", code], check=True)


def test_calls_that_never_get_graded_are_named_in_the_report():
    rows = [{**_row(n), "status": "open"} for n in (3, 9, 10, 60)]
    assert "| Open | 4 (2 overdue: no closing price at Yahoo, or a stock split) |" in we.render(we.scorecard(rows), "ok")
    assert "| Open | 2 |" in we.render(we.scorecard(rows[:2]), "ok")
