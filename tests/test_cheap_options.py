"""research/cheap_options.py against a fake Alpaca on this computer. No internet, no keys, no real prices."""
from __future__ import annotations

import json
import math
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist

import pandas as pd
import pytest
from test_real_options import DAYS, FakeAlpaca, quick  # noqa: F401  (quick: made-up keys, no waiting)

from research import real_options as ro

sys.modules["real_options"] = ro                        # the program says "import real_options", and both must be the same one
from research import cheap_options as co  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LIST = ROOT / "research/cheap_options_weeks.csv.gz"
N = NormalDist().cdf
# One week in spring 2025. S is a Tuesday, and the 20 June expiry is the monthly one closest to 35 days after E.
WEEK = {"before": "2025-05-05", "signal": "2025-05-06", "entry": "2025-05-07", "exit": "2025-05-14", "late_entry": "2025-05-08",
        "late_exit": "2025-05-15", "expiry": "2025-06-20", "rate": .04, "rv": .3, "rv_before": .3, "day_move": 0., "splits": "", "exdivs": "", "bot72": 1}


def value(side, price, strike, day, iv, expiry=WEEK["expiry"], rate=.04):
    """Black-Scholes, written another way than in the program."""
    years = ro.days_between(day, expiry) / 365
    d1 = (math.log(price / strike) + (rate + iv ** 2 / 2) * years) / (iv * years ** .5)
    d2, sign = d1 - iv * years ** .5, 1 if side == "C" else -1
    return sign * (price * N(sign * d1) - strike * math.exp(-rate * years) * N(sign * d2))


def observed(option, stock=lambda d: 100., symbol="ABC", **row):
    """The program's row for one stock and week. option(side, strike, day) gives (vwap, trades) or None."""
    def price(path, s, d):
        if path == ro.STOCKS:
            return stock(d) and (stock(d),) * 3 + (999,)
        bar = option(s[-9], int(s[-8:]) / 1000, d)
        return bar and (0, 0, *bar)
    server = FakeAlpaca(price, page=7)
    t = pd.DataFrame([{"symbol": symbol, **WEEK, **row}])
    stocks = ro.bars(ro.STOCKS, [symbol.replace("-", "."), "SPY"], DAYS[0], DAYS[-1])
    return co.measure(t, DAYS, stocks).iloc[0], server


def fair(iv=.3, stock=lambda d: 100.):
    return lambda side, k, d: (value(side, stock(d), k, d, iv), 50)


# ---- which pair ----

@pytest.mark.parametrize("price, strikes", [(10.1, [10]), (24.9, [25, 24.5, 25.5]), (25, [25]), (99, [99, 98, 100, 97, 101]),
                                            (100, [100, 97.5, 102.5]), (199, [200, 197.5, 202.5, 195]), (200, [200, 195, 205]), (5.2, [])])
def test_only_strikes_on_the_grid_and_at_most_3_percent_away(price, strikes):
    got = co.strikes_near(price)
    assert set(got) == set(strikes) and [abs(k - price) for k in got] == sorted(abs(k - price) for k in got)


def test_nearest_strike_at_which_both_traded_10_times_on_the_signal_session():
    quiet = lambda side, k, d: (5, 9 if (k, side) == (100, "P") and d == WEEK["signal"] else 10) if k != 102.5 else None
    assert observed(quiet)[0].strike == 97.5
    assert observed(lambda side, k, d: (5, 50) if k != 100 or d != WEEK["signal"] else None)[0].strike == 97.5      # a tie: the lower one
    assert observed(fair())[0].strike == 100
    t = observed(lambda side, k, d: (5, 50) if k == 102.5 and side == "C" else None)[0]
    assert t.reason == co.NO_STRIKE and math.isnan(t.result)


# ---- volatility and delta ----

@pytest.mark.parametrize("iv", [.08, .3, 1.5])
@pytest.mark.parametrize("price", [98, 100, 102])
def test_implied_volatility_comes_back(iv, price):
    call, put = (value(side, price, 100, WEEK["signal"], iv) for side in "CP")
    years = ro.days_between(WEEK["signal"], WEEK["expiry"]) / 365
    assert co.implied(call, put, 100, price, years, .04) == pytest.approx(iv, abs=1e-6)


def test_dividends_are_in_the_forward_price_and_a_strange_forward_is_refused():
    years = 45 / 365
    call, put = (value(side, 98.5, 100, "2025-05-06", .3) for side in "CP")                     # a dividend of 1.5 is still to come
    assert co.implied(call, put, 100, 100, years, .04) == pytest.approx(.3, abs=1e-6)
    assert co.implied(5, 5 - 2.9, 100, 100, years, 0) and co.implied(5, 5 - 3.1, 100, 100, years, 0) is None
    t = observed(lambda side, k, d: (9 if side == "C" else 5, 50))[0]
    assert t.reason == co.TOO_FAR and math.isnan(t.result)


def test_the_other_strike_is_the_next_one_that_traded_enough():
    t = observed(lambda side, k, d: (value(side, 100., k, d, .3 if k == 100 else .4), 9 if k == 97.5 else 50))[0]
    assert t.strike == 100 and t.iv == pytest.approx(.3, abs=1e-6) and t.iv_other == pytest.approx(.4, abs=1e-6)
    assert math.isnan(observed(lambda side, k, d: (5, 50) if k == 100 else None)[0].iv_other)


def test_delta_is_the_slope_of_the_price():
    worth = lambda p: sum(value(side, p, 100, "2025-05-07", .4) for side in "CP")
    for price in (90, 100, 107):
        assert co.delta(price, 100, 44 / 365, .4, .04) == pytest.approx((worth(price + .01) - worth(price - .01)) / .02, abs=1e-6)


# ---- the result ----

PATH = dict(zip(DAYS[DAYS.index("2025-05-05"):], (99, 101, 102, 104, 99, 97, 100, 103, 105)))           # 5 to 15 May


def test_own_the_pair_and_hedge_every_session():
    stock = lambda d: PATH.get(d, 100.)
    t, server = observed(fair(.3, stock), stock)
    k, days = 100, [d for d in DAYS if WEEK["entry"] <= d <= WEEK["exit"]]
    worth = {d: sum(value(side, stock(d), k, d, .3) for side in "CP") for d in days}
    slope = {d: 2 * N((math.log(stock(d) / k) + (.04 + .045) * ro.days_between(d, WEEK["expiry"]) / 365)
                      / (.3 * (ro.days_between(d, WEEK["expiry"]) / 365) ** .5)) - 1 for d in days}
    shares = sum(-slope[a] * (stock(b) - stock(a)) for a, b in zip(days, days[1:]))
    assert len(days) == 6 and t.strike == k and t.iv == pytest.approx(.3, abs=1e-6) == t.iv_before
    assert t.result == pytest.approx((worth[days[-1]] - worth[days[0]] + shares) / worth[days[0]], abs=1e-9)
    assert t.reason == t.late_reason == "" and t.late != pytest.approx(t.result, abs=1e-4)
    asked = [q for path, q in server.calls if path == ro.OPTIONS]
    assert {q["start"][:10] for q in asked} == {WEEK["before"]} and {q["end"][:10] for q in asked} == {WEEK["late_exit"]}


@pytest.mark.parametrize("row, reason, late", [
    ({"splits": "2025-05-07"}, "split", "split"), ({"splits": "2025-05-14"}, "split", "split"), ({"splits": "2025-05-15"}, "", "split"),
    ({"exdivs": "2025-05-07"}, "", ""), ({"exdivs": "2025-05-08"}, "ex-dividend day", ""), ({"exdivs": "2025-05-07 2025-05-14"}, *["ex-dividend day"] * 2),
    ({"exdivs": "2025-05-15"}, "", "ex-dividend day")])
def test_splits_and_dividends_count_only_on_their_days(row, reason, late):
    t, _ = observed(fair(), **row)
    assert (t.reason, t.late_reason) == (reason, late) and math.isnan(t.result) == bool(reason) and math.isnan(t.late) == bool(late)


@pytest.mark.parametrize("day, reason, late", [("entry", co.TOO_QUIET, ""), ("exit", co.TOO_QUIET, ""), ("late_entry", "", co.TOO_QUIET),
                                               ("late_exit", "", co.TOO_QUIET)])
@pytest.mark.parametrize("bar", [None, (5, 9)])
def test_both_must_trade_10_times_when_bought_and_when_sold(day, reason, late, bar):
    t, _ = observed(lambda side, k, d: bar if side == "P" and d == WEEK[day] else (5, 10))
    assert (t.reason, t.late_reason) == (reason, late)


def test_a_quiet_exit_gets_a_model_price_in_the_extra_total_only():
    stock = lambda d: 103. if d == WEEK["exit"] else 100.
    full, quiet = (observed(lambda side, k, d: bar if side == "C" and d == WEEK["exit"] else fair(.3, stock)(side, k, d), stock)[0]
                   for bar in ((value("C", 103, 100, WEEK["exit"], .3), 50), (77, 9)))
    assert full.reason == "" and full.filled == full.result == pytest.approx(quiet.filled, abs=1e-6)
    assert quiet.reason == co.TOO_QUIET and math.isnan(quiet.result)
    assert math.isnan(observed(lambda side, k, d: None if d == WEEK["entry"] else (5, 50))[0].filled)


def test_missing_stock_prices_and_a_quiet_session_before():
    assert observed(fair(), lambda d: None if d == WEEK["signal"] else 100.)[0].reason == "no stock price"
    t, _ = observed(fair(), lambda d: None if d == "2025-05-09" else 100.)
    assert t.reason == t.late_reason == "no stock price"
    t, _ = observed(lambda side, k, d: None if d == WEEK["before"] else (5, 50))
    assert t.reason == "" and math.isnan(t.iv_before)


def test_class_b_shares_are_found():
    t, server = observed(fair(), symbol="BRK-B")
    assert t.reason == "" and "BRKB250620C00100000" in server.calls[-1][1]["symbols"]


# ---- weekends ----

def open_days(*closed):
    return [d for d in (str(date(2024, 1, 1) + timedelta(n)) for n in range(1100)) if date.fromisoformat(d).weekday() < 5 and d not in closed]


@pytest.mark.parametrize("entry, closed, friday, days", [
    ("2024-03-13", [], "2024-03-15", ["2024-03-14", "2024-03-15", "2024-03-18"]),
    ("2024-02-14", ["2024-02-19"], "2024-02-16", ["2024-02-15", "2024-02-16", "2024-02-20"]),         # Presidents' Day: Tuesday
    ("2025-04-16", ["2025-04-18"], "2025-04-18", ["2025-04-17", "2025-04-21"]),                         # Good Friday
    ("2024-06-20", ["2024-06-19"], "2024-06-21", ["2024-06-20", "2024-06-21", "2024-06-24"]),           # the entry is that Thursday
    ("2025-06-18", ["2025-06-19"], "2025-06-20", [])])                                                  # no Thursday price
def test_from_thursday_to_monday(entry, closed, friday, days):
    assert co.weekend(entry, open_days(*closed)) == (friday, days)


def test_weekend_result_needs_only_thursday_and_monday():
    t, _ = observed(lambda side, k, d: {WEEK["signal"]: (5, 50), "2025-05-08": (5, 50), "2025-05-12": (4, 50)}.get(d), exdivs="2025-05-15")
    assert t.reason == co.TOO_QUIET and t.friday == "2025-05-09" and t.over_weekend == pytest.approx(-.2)
    assert t.weekend_reason == "" and observed(fair(), exdivs="2025-05-12")[0].weekend_reason == "ex-dividend day"


def test_a_weekend_without_a_thursday_is_left_out_and_counted():
    days = open_days("2025-06-19")                                              # Juneteenth
    t = {**WEEK, "symbol": "ABC", "before": "2025-06-16", "signal": "2025-06-17", "entry": "2025-06-18", "late_entry": "2025-06-20",
         "exit": "2025-06-25", "late_exit": "2025-06-26", "expiry": "2025-07-18"}
    path = {c: {d: {"vw": 5., "n": 50} for d in days} for c in co.names("ABC", "2025-07-18", 100)}
    co.observe(t, path, {d: {"o": 100., "c": 100., "vw": 100.} for d in days}, days)
    assert t["reason"] == "" and t["over_weekend"] is None and t["weekend_reason"] == "market closed on Thursday"


def test_expiry_weekend_minus_the_weekends_within_15_days():
    fridays = {"2024-03-01": .01, "2024-03-08": .03, "2024-03-15": -.05, "2024-03-22": .02, "2024-03-29": .02, "2024-04-05": 9., "2024-04-19": 1.}
    rows = pd.DataFrame([(f, v) for f, v in fridays.items() for _ in range(59 if f == "2024-04-19" else 60)], columns=["friday", "v"])
    m = co.expiry_weekends(rows.v, rows.friday)
    assert list(m.index) == ["2024-03"] and m.expiry.iloc[0] == pytest.approx(-.05) and m.others.iloc[0] == pytest.approx(.02)


# ---- totals and the answer ----

def test_top_third_minus_bottom_third_in_weeks_with_60():
    x = pd.DataFrame({"signal": range(61), "result": [n if n < 20 or n > 40 else 999 for n in range(61)], "week": "a"})
    few = pd.DataFrame({"signal": range(60), "result": [0.] * 59 + [math.nan], "week": "b"})
    x = pd.concat([x, few], ignore_index=True)
    assert co.spread(x.signal, x.result, x.week).to_dict() == {"a": pytest.approx(50.5 - 9.5)}
    assert co.spread(x.signal[:15], x.result[:15], x.week[:15], 2, 15).to_dict() == {"a": pytest.approx(11 - 3)}


WEDNESDAYS = [str(date(2024, 2, 21) + timedelta(7 * n)) for n in range(50)]


def made_up(lead=(.01, .03) * 25, late=.02, bot=.02):
    """90 stocks a week, the dearest first. The cheapest third beats the dearest by lead[week]. Every third stock is one
    of the bot's, and among those the cheaper half beats the other by `bot`. One session later the lead is `late`."""
    return pd.DataFrame([
        {"symbol": f"S{n}", "entry": w, "exit": str(date.fromisoformat(w) + timedelta(7)), "rv": .2 + n / 1000, "iv": .2, "iv_before": .2, "iv_other": .2,
         "bot72": int(n % 3 == 0), "result": (bot if n >= 45 else 0) if n % 3 == 0 else (1.5 * gain - .5 * bot if n >= 60 else 0),
         "late": late if n >= 60 else 0., "over_weekend": 0., "friday": str(date.fromisoformat(w) + timedelta(2)),
         "reason": "", "late_reason": "", "weekend_reason": "", "other_company": False}
        for w, gain in zip(WEDNESDAYS, lead) for n in range(90)]).astype({"result": float}).assign(filled=lambda x: x.result)


def test_w1_passes_when_everything_holds():
    R = co.totals(made_up())
    w1, info = R["W1"], R["for_information"]
    assert w1["passes"] and all(w1["conditions"].values()) and R["observations"]["used"] == 4500
    assert w1["all"] == {"mean_pct": pytest.approx(2), "t": pytest.approx(.02 / (.0101015 / 50 ** .5), rel=1e-5), "number": 50}
    assert [w1[a]["mean_pct"] for a in ("bot72_halves", "one_session_later")] == pytest.approx([2, 2])
    assert w1["without_the_crash_weeks"]["number"] == 48 and w1["without_the_3_best_weeks"]["number"] == 47       # from 31 July and 7 August
    assert info["implied_minus_realised_volatility"]["mean_pct"] == pytest.approx(-4.45)
    assert {y: v["number"] for y, v in info["W1_per_year"].items()} == {"2024": 45, "2025": 5}


def test_the_extra_numbers_for_w1():
    R = co.totals(made_up())
    info, checks, own = R["for_information"], R["W1_checks"], R["for_information"]["W1_with_cheapness_against_the_stocks_own_past"]
    quiet, other, before = (checks[f"with {x}"] for x in ("a model price when the exit was quiet", "the implied volatility of another strike",
                                                          "the cheapness of the week before"))
    assert quiet == other == {**R["W1"]["all"], "holds": True} and (before["number"], own["number"]) == (49, 42) and checks["all_hold"]
    assert before["mean_pct"] == pytest.approx(100 * (24 * .01 + 25 * .03) / 49)               # the same order in every week, without the first
    assert info["W1_could_see_pct"] == pytest.approx(3.84 * 1.01015 / 50 ** .5, rel=1e-4)


PROPOSAL, DOUBT = "A proposal for the bot, paper only: buy a call only", "W1 passes, but missing or wrong prices could be the reason"


@pytest.mark.parametrize("column, value, failed", [
    ("filled", lambda x: x.result * .51, None), ("filled", lambda x: x.result * .49, "with a model price when the exit was quiet"),
    ("iv_other", lambda x: x.rv ** 2, "with the implied volatility of another strike"),                  # now the cheapest look dearest
    ("iv_other", lambda x: x.iv.where(x.entry < WEDNESDAYS[30]), None), ("iv_other", lambda x: x.iv.where(x.entry < WEDNESDAYS[29]),
                                                                         "with the implied volatility of another strike")])
def test_a_pass_changes_the_bot_only_when_each_check_keeps_half_over_30_weeks(column, value, failed):
    rows = made_up().assign(**{column: value})
    R = co.totals(rows)
    assert R["W1"]["passes"] and [name for name, v in R["W1_checks"].items() if name != "all_hold" and not v["holds"]] == [failed] * bool(failed)
    text = co.in_words(R)
    assert R["W1_checks"]["all_hold"] == (PROPOSAL in text) == (not failed) and (DOUBT in text) == bool(failed)


def test_the_week_before_and_the_stocks_own_past():
    x = pd.DataFrame([{"symbol": "A", "entry": a, "exit": b} for a, b in zip(WEDNESDAYS[:12], WEDNESDAYS[1:])]
                     + [{"symbol": "B", "entry": WEDNESDAYS[1], "exit": WEDNESDAYS[2]}]).iloc[::-1]
    signal = pd.Series([*map(float, range(12)), 7.]).reindex(x.index)
    signal[9] = math.nan                                                       # an unusable week is not counted among the 8
    before, own = co.week_before(signal, x).sort_index(), co.against_itself(signal, x).sort_index()
    assert before.fillna(-1).tolist() == [-1, *range(9), -1, 10, -1]
    assert own.fillna(-1).tolist() == [-1] * 8 + [8 - 3.5, -1, 10 - 4, 11 - 46 / 10, -1]


def test_the_extra_columns_cannot_change_the_answer():
    rows = near(3.0001)
    R, other = co.totals(rows), co.totals(rows.assign(iv_other=math.nan, iv_before=9., filled=-5., weekend_reason="split", other_company=True))
    assert (R["W1"], R["W2"]) == (other["W1"], other["W2"]) and R["W1"]["passes"]


def near(t_value, n=50):
    """Two kinds of weeks that give exactly this t."""
    d = .02 * (n - 1) ** .5 / t_value
    return made_up((.02 - d, .02 + d) * (n // 2))


THREE_BEST = (-.008, .02, .018, .013, .008, .002, .02, .025)               # t 3.1, but 1.5 without the three best
T3, LATER, BOT = "t is at least 3.0", "above zero when bought and sold one session later", "above zero within the bot's 72 stocks"


@pytest.mark.parametrize("rows, fails", [
    (near(3.0001), []), (near(2.9999), [T3]),
    (made_up((-.001,) * 25 + (.03, .02) * 12 + (.03,)), ["above zero in the first half of the weeks"]),
    (made_up((.03, .02) * 12 + (.03,) + (-.001,) * 25), ["above zero in the second half of the weeks"]),
    (made_up(THREE_BEST), ["t is at least 2 without the three best weeks"]),
    (made_up(late=-.001), [LATER]), (made_up(bot=-.001), [BOT]),
    # If two weeks carry everything, t is never near 3, so this line cannot fail alone.
    (made_up((-.001,) * 23 + (.5, .5) + (-.001,) * 25), [T3, "above zero in the second half of the weeks",
                                                         "t is at least 2 without the three best weeks", "above zero without the two crashes"])])
def test_every_condition_is_needed(rows, fails):
    w1 = co.totals(rows)["W1"]
    assert [name for name, c in w1["conditions"].items() if not c] == fails and w1["passes"] == (not fails)


@pytest.mark.parametrize("edge, passes", [(-2.7999, False), (-2.8001, True), (2.8001, False)])
def test_w2_passes_only_when_expiry_weekends_are_clearly_worse(edge, passes, monkeypatch):
    monkeypatch.setattr(co, "ENOUGH_MONTHS", 10)
    rows, d = made_up(), .01 * 9 ** .5 / abs(edge)                             # ten months of two kinds, and no prices in the last
    third = [f for f in sorted(set(rows.friday)) if 15 <= int(f[-2:]) <= 21]
    this = {f: math.copysign(.01, edge) + (d if i % 2 else -d) for i, f in enumerate(third[:10])} | dict.fromkeys(third[10:], math.nan)
    rows["over_weekend"] = rows.friday.map(lambda f: this.get(f, 0.))
    R = co.totals(rows)
    assert R["W2"]["all"]["number"] == 10 and R["W2"]["all"]["t"] == pytest.approx(edge, abs=1e-6) and R["W2"]["passes"] == passes
    extra, name = R["for_information"], "W2_when_E_and_X_must_be_busy_too"
    assert extra[name] == R["W2"]["all"] and extra["W2_months_below_zero"] == sum(v < 0 for v in this.values())
    rows.loc[rows.friday == third[0], "reason"] = co.TOO_QUIET                # the second reading loses this month, the protocol's does not
    again = co.totals(rows)
    assert again["for_information"][name]["number"] == 9 and again["W2"] == R["W2"]


def test_spy_is_shown_but_never_counted():
    rows = made_up()
    spy = rows[rows.symbol == "S0"].assign(symbol="SPY", result=-5.)
    R = co.totals(pd.concat([rows, spy], ignore_index=True))
    assert R["for_information"]["average_result_SPY"]["mean_pct"] == pytest.approx(-500)
    assert R["W1"] == co.totals(rows)["W1"] and R["observations"]["listed"] == 4500


def test_too_few_weeks_means_no_answer_but_the_counts_and_w2_are_shown(monkeypatch):
    monkeypatch.setattr(co, "ENOUGH_MONTHS", 11)
    rows = made_up()
    rows.loc[rows.entry > WEDNESDAYS[2], ["result", "late", "filled", "reason"]] = math.nan, math.nan, math.nan, co.TOO_QUIET
    rows["over_weekend"] = [-.01 - n / 1e5 if 15 <= int(f[-2:]) <= 21 else 0. for n, f in enumerate(rows.friday)]
    R = co.totals(rows)
    text = co.in_words(R)
    assert not R["W1"]["passes"] and not R["W1"]["enough_weeks"] and R["W2"]["passes"]
    assert "Only 3 of 50 weeks have at least 60 observations" in text and "W1, buy only cheap options: NO ANSWER" in text
    assert "used: 270 of 4500" in text and f"4230 ({co.TOO_QUIET})" in text and "W1: nothing changes, because there is no answer" in text
    assert "not asked again" not in text and "- A rule for the bot: no purchase on the Thursday" in text


def test_nothing_measured_at_all_gives_counts_and_no_nan_in_the_text():
    rows = made_up().assign(result=math.nan, late=math.nan, filled=math.nan, over_weekend=math.nan, iv=math.nan, iv_before=math.nan, iv_other=math.nan, reason=co.NO_STRIKE)
    R = co.totals(rows)
    text = co.in_words(R)
    assert "nan" not in text and "W1 and W2: nothing changes, because there is no answer" in text and "not asked again" not in text
    assert set(R["W1"]["conditions"].values()) == {None} and R["observations"]["left_out"] == {co.NO_STRIKE: 4500}


def test_w2_without_a_single_month_does_not_stop_w1():
    for kind in (object, "str"):                                                                # "str" is what pandas 3 makes of text
        R = co.totals(made_up().assign(over_weekend=math.nan).astype({"friday": kind}))
        assert R["W1"]["passes"] and R["W2"]["all"]["number"] == 0 and not R["W2"]["enough_months"] and not R["W2"]["passes"]
    text = co.in_words(R)
    assert "Only 0 months have" in text and "W2: nothing changes, because there is no answer" in text and "A proposal for the bot" in text


def test_under_50_weeks_or_12_months_is_no_answer(monkeypatch):
    assert (co.ENOUGH_WEEKS, co.ENOUGH_MONTHS, co.CHECK_WEEKS) == (50, 12, 30)
    rows = made_up()
    rows["over_weekend"] = [-.01 - n / 1e5 if 15 <= int(f[-2:]) <= 21 else 0. for n, f in enumerate(rows.friday)]
    for weeks, months, w1, w2 in ((50, 12, True, False), (51, 11, False, True)):                # there are 50 weeks and 11 months
        monkeypatch.setattr(co, "ENOUGH_WEEKS", weeks), monkeypatch.setattr(co, "ENOUGH_MONTHS", months)
        R = co.totals(rows)
        assert (R["W1"]["passes"], R["W2"]["passes"]) == (w1, w2) and co.in_words(R).count("NO ANSWER") == 1


def test_a_clear_no_says_so(monkeypatch):
    monkeypatch.setattr(co, "ENOUGH_MONTHS", 11)
    text = co.in_words(co.totals(made_up(late=-.001).assign(over_weekend=[n % 7 / 100 for n in range(4500)])))
    assert "options: does not pass" in text and "one session later: NO" in text and "these two questions are not asked again of this data" in text
    text = co.in_words(co.totals(made_up(late=-.001).assign(over_weekend=math.nan)))
    assert "- W1: nothing changes, and it is not asked again of this data." in text and "- W2: nothing changes, because there is no answer." in text


# ---- the whole program ----

NAMES = ["NA", "BRK-B", *(f"AA{a}{b}" for a in "ABCDEFGH" for b in "ABCDEFGH")]                  # pandas would read "NA" as an empty cell
ENTRIES = ["2025-04-30", "2025-05-07", "2025-05-14", "2025-05-21"]


def planted(path, s, d):
    """Stocks stand still at 101.37. Dear pairs lose 1% a session and cheap ones gain 0.4%. AAHH never trades."""
    if path == ro.STOCKS:
        return None if s == "AAHH" else (101.37,) * 3 + (999,)
    price, move = (6.4321, .99) if sum(map(ord, s[:-15])) % 2 else (3.1234, 1.004)
    return (price * move ** DAYS.index(d),) * 3 + (50,)


def run_all(tmp_path, monkeypatch, price, **server):
    """66 stocks and SPY in four weeks, through the program's front door. Returns the fake server."""
    step = lambda d, n: DAYS[DAYS.index(d) + n]
    rows = [{"symbol": s, "bot72": 1, "before": step(e, -2), "signal": step(e, -1), "entry": e, "exit": step(e, 5), "late_entry": step(e, 1),
             "late_exit": step(e, 6), "expiry": "2025-06-20", "rate": .04, "rv": .3, "rv_before": .3, "day_move": "", "splits": "", "exdivs": ""}
            for e in ENTRIES for s in [*NAMES, "SPY"]]
    pd.DataFrame(rows).to_csv(tmp_path / "weeks.csv.gz", index=False)
    monkeypatch.setattr("sys.argv", ["cheap_options.py", str(tmp_path / "weeks.csv.gz"), str(tmp_path / "totals.json")])
    fake = FakeAlpaca(price, days=["2024-03-04", *DAYS], page=500, **server)
    co.start()
    return fake


def test_the_whole_program_finds_the_planted_difference_and_shows_no_prices(tmp_path, monkeypatch, capsys):
    fake = run_all(tmp_path, monkeypatch, planted, trouble=[429, 500, "half"], unknown=["AAHH"])
    R, shown = json.loads((tmp_path / "totals.json").read_text()), capsys.readouterr()
    assert R["observations"]["left_out"] == {"no stock price": 4} and R["observations"]["used"] == 4 * 65
    assert R["W1"]["all"]["mean_pct"] == R["W1"]["one_session_later"]["mean_pct"] == pytest.approx(100 * (1.004 ** 5 - .99 ** 5), abs=1e-3)
    assert R["W2"]["all"]["number"] == 1 and R["W2"]["all"]["mean_pct"] == 0                # two sessions each, also after Memorial Day
    assert R["for_information"]["average_result_SPY"]["number"] == 4
    assert "  264 of 264 options that end on 2025-06-20 traded" in shown.err                 # 66 names, 2 strikes, call and put
    assert shown.out.startswith("## W1, buy only cheap options: ") and {path for path, _ in fake.calls} == {ro.STOCKS, ro.OPTIONS}
    assert not any(x in shown.out + shown.err + json.dumps(R) for x in ("101.37", "6.43", "3.12", "AAB", "BRK", "00102500", "secret"))


def test_replies_without_prices_show_in_the_log(tmp_path, monkeypatch, capsys):
    """Alpaca says "all is well" but sends nothing for some names. Nobody could tell that from "too few trades"."""
    run_all(tmp_path, monkeypatch, lambda path, s, d: None if path == ro.OPTIONS and s[:3] in ("AAA", "AAB") else planted(path, s, d))
    assert "  200 of 264 options that end on 2025-06-20 traded" in capsys.readouterr().err


def test_wrong_days_in_the_list_stop_the_program():
    days = [d for d in DAYS if d != "2025-05-02"]
    t = pd.DataFrame([{**WEEK, "entry": "2025-05-01", "signal": "2025-04-30", "before": "2025-04-29", "late_entry": "2025-05-02",
                       "exit": "2025-05-07", "late_exit": "2025-05-08"}])
    co.check_days(t, DAYS)
    with pytest.raises(SystemExit, match="not the days on which SPY traded"):
        co.check_days(t, days)
    with pytest.raises(SystemExit, match="not the days on which SPY traded"):
        co.check_days(t.assign(expiry="2025-06-19"), DAYS)


def test_no_option_history_stops_before_the_download(tmp_path, monkeypatch):
    monkeypatch.setattr(ro, "PROBE", "NOT-THERE")
    monkeypatch.setattr(FakeAlpaca, "rows", lambda *a: [])
    with pytest.raises(SystemExit, match="no option history"):
        run_all(tmp_path, monkeypatch, planted)


def test_an_unexpected_mistake_does_not_show_its_message(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit, match=r"made a mistake: TypeError in \['start \d+', 'main \d+'.*'implied \d+'\]") as e:
        run_all(tmp_path, monkeypatch, lambda path, s, d: ("6.4321",) * 3 + (50,) if path == ro.OPTIONS else (101.37,) * 3 + (9,))
    assert "6.43" not in str(e.value) + capsys.readouterr().err


def test_the_program_can_only_read():
    code = Path(co.__file__).read_text()
    assert not re.search(r"https?://|\bweb\b|urllib|socket|requests|subprocess", code)            # only real_options.py talks to the network
    assert not any(word in code for word in ("import alpaca", "from alpaca", "TradingClient", ".post(", "/orders"))


# ---- the files next to it ----

def test_the_list_follows_the_protocol():
    t = co.read(LIST)
    own = t[t.symbol != "SPY"]
    assert LIST.stat().st_size < 1.5e6 and not t.duplicated(["symbol", "entry"]).any() and (t.entry.nunique(), t.entry.min(), t.entry.max()) == (144, "2024-02-21", "2026-11-18")
    assert list(t.columns) == ["symbol", "bot72", "before", "signal", "entry", "exit", "late_entry", "late_exit", "expiry", "rate", "rv", "rv_before",
                               "day_move", "splits", "exdivs"]                                       # no dollar prices
    weeks = t.drop_duplicates("entry").set_index("entry")
    assert {date.fromisoformat(d).weekday() for d in weeks.index} == {2, 3} and (weeks.exit.iloc[:-1].tolist() == weeks.index[1:].tolist())
    assert {d for d in t.expiry if date.fromisoformat(d).weekday() != 4} == {"2025-04-17", "2026-06-18"}     # Good Friday, Juneteenth
    wait = weeks.reset_index().apply(lambda r: ro.days_between(r.entry, r.expiry), axis=1)
    assert wait.between(17, 53).all() and own.groupby("entry").size().max() <= 300 and len(t[t.symbol == "SPY"]) == 144
    assert own.rv.between(.05, 3).all() and t.rate.between(.02, .06).all() and own.bot72.sum() > 5000
    # Kroger's quarters are of unequal length. Its report of September 10, 2026 was known all summer, so these weeks are in.
    assert {"2026-06-24", "2026-07-29"} <= set(own.entry[own.symbol == "KR"]) and "2026-08-05" not in set(own.entry[own.symbol == "KR"])
    assert f"Measures {len(own):,} pairs" in (ROOT / ".github/workflows/cheap-options.yml").read_text()
    splits = t[t.splits != ""]
    assert all(r.signal < d <= r.late_exit for r in splits.itertuples() for d in r.splits.split()) and {"NVDA", "WMT", "HON"} <= set(splits.symbol)


def test_the_job_starts_by_hand_reads_only_and_keeps_the_keys_in_one_step():
    yaml = pytest.importorskip("yaml")
    w = yaml.safe_load((ROOT / ".github/workflows/cheap-options.yml").read_text())
    assert list(w[True]) == ["workflow_dispatch"] and w["permissions"] == {"contents": "read"}            # YAML reads "on" as true
    (job,), steps = w["jobs"].values(), w["jobs"]["measure"]["steps"]
    assert "env" not in w and "env" not in job and [s["name"] for s in steps if "secrets." in str(s)] == ["Measure the options"]
    assert set(re.findall(r"secrets\.(\w+)", str(w))) == {"ALPACA_API_KEY", "ALPACA_SECRET_KEY"}
    assert [s["uses"].split("@")[0] for s in steps if "uses" in s] == ["actions/checkout", "actions/setup-python"]     # nothing uploads
    assert "research/cheap_options.py research/cheap_options_weeks.csv.gz" in steps[-1]["run"]
