"""The bond test: its calendar, the sale in the closing auction, and the same seasons of bad luck as in test_dip.py."""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from functools import cache
from pathlib import Path

import pytest

from atb import bonds
from atb.bonds import START, BondTrader, month_sessions, rule
from atb.dip import DipTrader
from atb.paper import TradeLog
from test_dip import FAULTS, FRI, MON, NEW_YORK, PLAYED, SEASONS, SESSIONS, THU, TUE, WED, Down, Market, Season, play, script  # noqa: F401
from trader_core.broker.base import DailyBar, PositionSnapshot
from trader_core.execution import risk

ID = "2027-01-22"                                       # the signal, T-5. Bought on MON, sold on FRI, January 29
HOUR, NEXT = timedelta(hours=1), datetime(2027, 2, 1, 16, tzinfo=timezone.utc)                  # NEXT = Monday, February 1


def new_york(*when) -> datetime:
    return datetime(*when, tzinfo=NEW_YORK).astimezone(timezone.utc)


@pytest.fixture
def world(tmp_path):
    class World:
        ex, log, out = Market(), TradeLog(tmp_path / "bonds.jsonl"), []

        def go(self, now=MON):
            self.ex.now = now
            t = BondTrader(self.ex, self.log, now=now, say=self.out.append)         # a new machine every time
            try:
                t.run()
            finally:
                self.rows, self.errors = self.log.load(), t.errors
            return self.rows[-1] if self.rows else None

        def close(self, price=714.0, status="filled", shares=None):
            """16:00. What waits for the closing auction is over now."""
            for o in self.ex.orders.values():
                if o.status == "accepted":
                    o.status, o.filled_qty, o.avg_fill_price = status, self.rows[-1]["qty"] if shares is None else shares, price
                    o.filled_at = o.submitted_at.astimezone(NEW_YORK).replace(hour=16, minute=0) if status == "filled" else None
                    self.ex.held["TLT"].quantity -= o.filled_qty
                    if not self.ex.held["TLT"].quantity:
                        del self.ex.held["TLT"]

        def sold(self): return [(s[3].removeprefix("atb-bond-sell-"), *s[4:]) for s in self.ex.sent if s[0] == "sell"]
    w = World()
    w.ex.held["COP"] = PositionSnapshot("COP", 100, 125.0, 126.0)                   # not the bot's
    yield w
    assert w.ex.held["COP"].quantity == 100 and {s[1] for s in w.ex.sent} <= {"TLT"}


# ---- the calendar ----

@pytest.mark.parametrize("signal,bought,out,sold", [
    ("2027-01-22", "2027-01-25", "2027-01-28", "2027-01-29"),                       # the first one
    ("2027-03-23", "2027-03-24", "2027-03-30", "2027-03-31"),                       # Good Friday is in between
    ("2027-05-21", "2027-05-24", "2027-05-27", "2027-05-28"),                       # Monday the 31st is a holiday
    ("2027-11-22", "2027-11-23", "2027-11-29", "2027-11-30"),                       # Thanksgiving is in between
    ("2027-12-23", "2027-12-27", "2027-12-30", "2027-12-31"),                       # Christmas is in between, and the year ends
    ("2028-01-24", "2028-01-25", "2028-01-28", "2028-01-31"),
    ("2028-02-22", "2028-02-23", "2028-02-28", "2028-02-29"),
])
def test_the_days_of_the_rule(signal, bought, out, sold):
    signal, bought, out, sold = map(date.fromisoformat, (signal, bought, out, sold))
    turned_on, outs = rule([DailyBar(d, 1.0, 1.0) for d in SESSIONS])
    assert signal in turned_on and next(d for d in outs if d > signal) == out
    after = lambda day: SESSIONS[SESSIONS.index(day) + 1]                           # noqa: E731
    assert (after(signal), after(out), month_sessions(signal)[-1]) == (bought, sold, sold)


def test_one_signal_a_month_and_none_from_before_the_test():
    turned_on, outs = rule([DailyBar(d, 1.0, 1.0) for d in SESSIONS if d < date(2028, 5, 1)])
    assert [(d.year, d.month) for d in turned_on] == [(2027, m) for m in range(1, 13)] + [(2028, m) for m in range(1, 5)]
    assert turned_on[0] == START and min(outs) > START


@pytest.mark.parametrize("added", [[], [date(2028, 1, 17)]])                        # one holiday does not make a complete year
def test_a_month_without_known_holidays_stops_everything_and_says_what_to_do(world, monkeypatch, added):
    monkeypatch.setattr(bonds, "US_MARKET_HOLIDAYS", {d for d in risk.US_MARKET_HOLIDAYS if d.year < 2028} | set(added))
    assert world.go(new_york(2027, 12, 27, 11))["status"] == "open"                 # all of 2027 is known
    world.go(new_york(2027, 12, 31, 11))
    world.close()
    sent = len(world.ex.sent)
    world.go(new_york(2028, 1, 3, 11))
    assert world.rows[-1]["status"] == "closed" and world.errors == []              # the newest price is still from December
    for now in (new_york(2028, 1, 4, 11), new_york(2028, 1, 25, 11)):
        world.go(now)
        assert world.errors == ["TLT bond test: ValueError: cannot tell the last session of January 2028: the market holidays of 2028 "
                                "are missing. Add them in trader_core/execution/risk.py"]
    assert len(world.ex.sent) == sent


# ---- a full life ----

def test_buys_five_sessions_before_the_end_and_sells_at_the_last_close(world):
    assert world.go(MON - timedelta(days=3)) is None and world.ex.sent == []        # Friday, T-5: decided at its close
    row = world.go(MON)
    bars = {str(b.day): b for b in world.ex.daily_bars("TLT", MON - timedelta(days=9))}
    assert (row["status"], row["entry_price"], row["qty"]) == ("open", 700.0, int(10_000 / bars[ID].close))
    assert world.ex.sent == [("buy", "TLT", row["qty"], f"atb-bond-buy-{ID}")]
    for now in (MON + HOUR, TUE, WED, THU):
        assert world.go(now)["status"] == "open"
    for now in (FRI, FRI + HOUR, new_york(2027, 1, 29, 15, 44), new_york(2027, 1, 29, 15, 59)):
        assert world.go(now)["status"] == "exiting" and world.errors == []          # it waits, which is no reason for an alarm
    assert world.out[-1] == f"  waiting for the sale of {row['qty']} x TLT"
    assert world.ex.sent[1:] == [("sell", "TLT", row["qty"], f"atb-bond-sell-{ID}-1", "at the close")]
    world.close(714.0)
    row = world.go(NEXT)
    bars = {str(b.day): b for b in world.ex.daily_bars("TLT", MON - timedelta(days=9))}
    assert (row["status"], row["exit_price"], row["result_pct"]) == ("closed", 714.0, 2.0)
    assert (row["entry_at"][:10], row["exit_at"][:10]) == ("2027-01-25", "2027-01-29")
    assert (row["rule_entry"], row["rule_exit"]) == (bars["2027-01-25"].open, bars["2027-01-29"].close)
    assert row["rule_pct"] == round(100 * (row["rule_exit"] / row["rule_entry"] - 1), 3)
    assert world.go(NEXT + HOUR) == row and len(world.ex.sent) == 2 and world.errors == []


@pytest.mark.parametrize("bought,held,sold,later", [
    (new_york(2027, 5, 24, 11), new_york(2027, 5, 27, 11), new_york(2027, 5, 28, 11), new_york(2027, 6, 1, 11)),        # a holiday ends May
    (new_york(2027, 12, 27, 11), new_york(2027, 12, 30, 11), new_york(2027, 12, 31, 11), new_york(2028, 1, 3, 11)),     # and the year ends
])
def test_a_month_that_ends_early_and_a_year_that_ends(world, bought, held, sold, later):
    for now, status in ((bought, "open"), (held, "open"), (sold, "exiting")):
        assert world.go(now)["status"] == status and world.errors == []
    world.close()
    row = world.go(later)
    assert row["status"] == "closed" and row["rule_pct"] and world.sold() == [(row["signal_date"] + "-1", "at the close")]
    assert {r["status"] for r in world.rows[:-1]} == {"missed"}                     # the months before, when nothing ran


# ---- too late ----

def test_a_missed_purchase_is_counted_once_and_not_joined_late(world):
    for now in (TUE, TUE + HOUR, FRI, NEXT):
        row = world.go(now)
        assert (row["status"], len(world.rows), world.ex.sent, world.errors) == ("missed", 1, [], [])
    assert row["rule_pct"] > 0                                                      # what it would have made


@pytest.mark.parametrize("now", [NEXT, NEXT + timedelta(days=10), new_york(2027, 2, 1, 9, 31), new_york(2027, 2, 26, 11)])
def test_a_missed_sale_is_made_up_for_at_once(world, now):
    """No pass ran on January 29. The last case is also the last session of February: the sale is late, so it waits for nothing."""
    world.go(MON)
    row = world.go(now)
    assert next(r for r in world.rows if r["signal_date"] == ID)["status"] == "closed" and world.sold() == [(f"{ID}-1",)]
    assert row["rule_exit"] or row["status"] == "missed"


def test_last_months_shares_are_sold_before_new_ones_are_bought(world):
    world.go(MON)
    world.go(new_york(2027, 2, 22, 11))
    assert [(r["signal_date"], r["status"]) for r in world.rows] == [(ID, "closed"), ("2027-02-19", "open")]
    assert [s[0] for s in world.ex.sent] == ["buy", "sell", "buy"]


@pytest.mark.parametrize("at,closing", [(time(9, 31), True), (time(15, 44, 59), True), (time(15, 45), False), (time(15, 59), False)])
def test_from_a_quarter_to_four_it_sells_at_once(world, at, closing):
    """Alpaca takes no orders for the close in the last ten minutes."""
    world.go(MON)
    row = world.go(datetime.combine(date(2027, 1, 29), at, NEW_YORK).astimezone(timezone.utc))
    assert row["status"] == ("exiting" if closing else "closed")
    assert world.sold() == [(f"{ID}-1", "at the close") if closing else (f"{ID}-1",)]


def test_a_quarter_to_four_is_new_york_time_in_summer_too(world):
    world.go(new_york(2027, 7, 26, 11))
    world.go(datetime(2027, 7, 30, 19, 46, tzinfo=timezone.utc))                    # 15:46 in New York. In winter it would be 14:46
    assert world.sold() == [("2027-07-23-1",)]


# ---- a closing order that comes to nothing ----

@pytest.mark.parametrize("later", [FRI + HOUR, NEXT])
def test_a_refused_closing_order_is_followed_by_an_ordinary_one(world, later):
    """A refusal leaves nothing at the broker, so our own file has to remember it."""
    world.go(MON)
    world.ex.fate_at_close = "refused"
    assert world.go(FRI)["status"] == "open" and world.errors == ["TLT bond test: ValueError: refused, and nothing is kept of it"]
    assert world.go(later)["status"] == "closed" and world.errors == []
    assert world.sold() == [(f"{ID}-1", "at the close"), (f"{ID}-1",)]              # the same number: the first one was never an order


@pytest.mark.parametrize("fate", ["rejected", "canceled"])
def test_a_canceled_closing_order_is_followed_by_an_ordinary_one(world, fate):
    world.go(MON)
    world.ex.fate_at_close = fate
    assert world.go(FRI)["status"] == "open" and f"(last order: {fate}), will retry" in world.errors[0]
    assert world.go(FRI + HOUR)["status"] == "closed" and world.errors == []
    assert world.sold() == [(f"{ID}-1", "at the close"), (f"{ID}-2",)]


@pytest.mark.parametrize("status", ["canceled", "expired"])
def test_a_closing_order_that_is_canceled_while_it_waits_or_that_nobody_fills(world, status):
    world.go(MON)
    world.go(FRI)
    world.close(None, status, 0)
    row = world.go(FRI + HOUR if status == "canceled" else NEXT)
    assert row["status"] == "closed" and f"last order: {status}" in world.errors[0] and world.sold()[1:] == [(f"{ID}-2",)]


def test_what_the_auction_left_over_is_sold_in_the_next_session(world):
    qty = world.go(MON)["qty"]
    world.go(FRI)
    world.close(800.0, "expired", 4)
    row = world.go(NEXT)
    assert [s[2:] for s in world.ex.sent[1:]] == [(qty, f"atb-bond-sell-{ID}-1", "at the close"), (qty - 4, f"atb-bond-sell-{ID}-2")]
    assert row["status"] == "closed" and row["exit_price"] == round((4 * 800 + (qty - 4) * 700) / qty, 4) and "TLT" not in world.ex.held


def test_a_closing_order_still_waiting_in_the_next_session_raises_the_alarm(world):
    """Nothing more is sold until it is over. Two orders for the same shares could sell them twice."""
    world.go(MON)
    world.go(FRI)
    assert world.go(NEXT)["status"] == "exiting" and len(world.sold()) == 1
    assert "the sell order of 2027-01-29 is still not over (accepted)" in world.errors[0]
    world.close(None, "canceled", 0)
    assert world.go(NEXT + HOUR)["status"] == "closed" and world.sold()[1:] == [(f"{ID}-2",)]


@pytest.mark.parametrize("error", [ConnectionError("lost the reply"), KeyboardInterrupt()])        # the second one: the machine dies
def test_a_closing_order_we_never_heard_back_about_is_not_repeated(world, error):
    world.go(MON)
    world.ex.die_after_send = error
    try:
        world.go(FRI)
    except KeyboardInterrupt:
        pass
    assert world.rows[0]["status"] == "open"
    assert world.go(FRI + HOUR)["status"] == "exiting" and world.errors == []
    world.close()
    assert world.go(NEXT)["result_pct"] == 2.0 and len(world.sold()) == 1


@pytest.mark.parametrize("lost_on", [MON, FRI])
def test_a_lost_ledger_is_rebuilt_from_the_broker(world, lost_on):
    world.go(MON)
    world.go(FRI) if lost_on == FRI else None
    world.log.path.unlink()
    assert world.go(FRI + HOUR)["status"] == "exiting" and "recovered" in world.errors[0] and len(world.sold()) == 1
    world.close()
    assert world.go(NEXT)["result_pct"] == 2.0


def test_a_lost_buy_is_found_although_its_signal_is_gone(world, monkeypatch):
    world.go(MON)
    world.log.path.unlink()
    monkeypatch.setattr(bonds, "rule", lambda bars: ([], []))
    assert world.go(TUE)["status"] == "open" and "recovered" in world.errors[0]


def test_somebody_elses_bonds_are_left_alone_after_ours_were_sold_by_hand(world):
    qty = world.go(MON)["qty"]
    world.ex.now = TUE
    world.ex.place_share_order("TLT", "sell", qty, "hand-1")
    world.ex.place_share_order("TLT", "buy", 40, "hand-2")
    sent = len(world.ex.sent)
    world.go(FRI)
    assert len(world.ex.sent) == sent and "TLT was sold by hand" in world.errors[0] and world.errors[0].endswith("data/bond_trades.jsonl")


def test_the_pause_flag_stops_the_purchase_but_not_the_sale(world):
    world.go(MON)
    risk.PAUSE_FLAG.touch()
    world.go(FRI)
    world.close()
    world.go(new_york(2027, 2, 22, 11))
    assert world.out[-1].startswith("  not buying TLT: paused") and [s[0] for s in world.ex.sent] == ["buy", "sell"]


# ---- next to the SPY test ----

def test_both_funds_held_at_once_and_each_test_sells_its_own(world, tmp_path):
    """SPY fell on January 22 and jumps on the 27th, so the SPY test buys on the same Monday and sells on Thursday."""
    spy_log = TradeLog(tmp_path / "dips.jsonl")

    def both(now):
        world.ex.now = now
        dips = DipTrader(world.ex, spy_log, now=now, say=world.out.append)
        dips.run()
        return dips.rows[0]["status"], world.go(now)["status"], dips.errors + world.errors
    assert both(MON) == ("open", "open", []) and {"SPY", "TLT"} <= set(world.ex.held)
    assert both(THU) == ("closed", "open", []) and "SPY" not in world.ex.held
    assert both(FRI) == ("closed", "exiting", [])
    world.close()
    assert both(NEXT) == ("closed", "closed", []) and set(world.ex.held) == {"COP"}
    assert [s[1] for s in world.ex.sent] == ["SPY", "TLT", "SPY", "TLT"]
    world.ex.sent = [s for s in world.ex.sent if s[1] == "TLT"]


# ---- the hourly script ----

@pytest.fixture
def three(script):  # noqa: F811
    """The option trades, the SPY test and the bond test, one after the other."""
    script.mp.delenv("ATB_BONDS")
    script.files = {"options": script.options, "SPY": script.dips, "TLT": Path("data/bond_trades.jsonl")}
    script.status = lambda: {k: TradeLog(f).load()[0]["status"] for k, f in script.files.items() if f.exists()}
    return script


def test_the_three_run_one_after_the_other_and_each_fund_has_its_name(three, capsys):
    three.ex.held["COP"] = PositionSnapshot("COP", 100, 125.0, 126.0)
    assert three.go("--execute") is None and three.status() == dict.fromkeys(three.files, "open")
    assert [s[1][:3] for s in three.ex.sent] == ["AAP", "SPY", "TLT"]
    out = capsys.readouterr().out
    qty = TradeLog(three.files["TLT"]).load()[0]["qty"]
    assert f"{qty} x SPY (dip test), {qty} x TLT (bond test)" in out and "100 x COP (not managed by the bot)" in out
    assert "TLT bond test: 418 daily closes" in out and "the rule is in" in out
    three.go("--check")
    assert f"{qty} x TLT (bond test)" in capsys.readouterr().out


def test_the_account_list_says_how_many_of_the_bonds_are_ours(three, capsys):
    three.ex.held["TLT"] = PositionSnapshot("TLT", 40, 1.0, 1.0)
    three.go("--execute")
    qty = TradeLog(three.files["TLT"]).load()[0]["qty"]
    assert f"{qty + 40} x TLT (bond test {qty}, not managed by the bot 40)" in capsys.readouterr().out


@pytest.mark.parametrize("broken", ["options", "SPY", "TLT"])
def test_an_error_in_one_of_the_three_does_not_stop_the_others(three, capsys, broken):
    def fail(*a, **k): raise ConnectionError("down")
    real = three.ex.daily_bars
    if broken == "options":
        three.mp.setattr(three.mod.PaperTrader, "run", fail)
    else:
        three.ex.daily_bars = lambda symbol, start: fail() if symbol == broken else real(symbol, start)
    assert three.go("--execute") == 1 and three.status() == {k: "open" for k in three.files if k != broken}
    assert capsys.readouterr().out.count("::error title=paper trade::") == 1


def test_a_damaged_bond_history_is_named_and_costs_nobody_else_anything(three, capsys):
    three.files["TLT"].write_text("<<<<<<< HEAD\n")
    assert three.go("--execute") == 1 and "data/bond_trades.jsonl is damaged. Repair it" in capsys.readouterr().out
    assert [s[1][:3] for s in three.ex.sent] == ["AAP", "SPY"] and three.files["TLT"].read_text() == "<<<<<<< HEAD\n"


def test_a_dry_run_says_what_it_would_do_and_saves_nothing(three, capsys):
    assert three.go() is None and three.ex.sent == [] and three.status() == {}
    assert "x TLT\n" in capsys.readouterr().out
    three.go("--execute")
    saved, three.ex.now = three.files["TLT"].read_text(), FRI
    three.go()
    qty = json.loads(saved)["qty"]
    assert f"dry run: would sell {qty} x TLT at the close" in capsys.readouterr().out and three.files["TLT"].read_text() == saved


def test_each_switch_stops_its_own_test_only(three, capsys):
    three.mp.setenv("ATB_BONDS", "off")
    assert three.go("--execute") is None and three.status() == {"options": "open", "SPY": "open"}
    assert "bond test" not in capsys.readouterr().out
    three.files["TLT"].write_text(json.dumps({"id": f"atb-bond-buy-{ID}", "signal_date": ID, "status": "open", "qty": 14}) + "\n")
    three.ex.now = FRI
    assert three.go("--execute") is None and [s[1] for s in three.ex.sent][1:] == ["SPY", "SPY"]
    assert ("The TLT bond test has an open trade but ATB_BONDS is off, so nothing will sell it. If you sold it by hand, set its status to "
            '"closed" in data/bond_trades.jsonl') in capsys.readouterr().out
    three.mp.setenv("ATB_BONDS", "0")
    three.go("--execute")
    assert "::warning title=paper trade::ATB_BONDS is '0'. Only 'on' runs the TLT bond test, so it is off." in capsys.readouterr().out
    three.mp.setenv("ATB_DIP", "off")
    three.mp.setenv("ATB_BONDS", "on")
    three.files["TLT"].unlink()
    three.ex.now = MON
    three.go("--execute")
    assert three.ex.sent[-1][:2] == ("buy", "TLT")


def test_the_check_covers_the_bonds(three, capsys):
    three.mp.setattr(three.mod, "datetime", three.mod.dip.datetime)
    assert three.go("--check") is None and three.ex.sent == []
    assert "CHECK ok   TLT daily closes for the bond test: 418 daily closes" in capsys.readouterr().out
    three.mp.setattr(bonds, "US_MARKET_HOLIDAYS", set())
    code = three.go("--check")
    assert code == ("::error::The TLT bond test would not work yet: TLT daily closes for the bond test. The option trades are not affected.")
    assert "CHECK ok   SPY daily closes" in (out := capsys.readouterr().out) and "CHECK FAIL TLT daily closes for the bond test: ValueError: cannot tell" in out
    three.ex.daily_bars = lambda *a: []
    assert three.go("--check").startswith("::error::The SPY dip test and the TLT bond test would not work yet: SPY daily closes for the dip test, TLT")
    three.mp.setenv("ATB_BONDS", "off")
    assert three.go("--check").startswith("::error::The SPY dip test would not work yet")


def test_the_weekly_report_has_a_paragraph_on_the_bonds(monkeypatch, tmp_path):
    import weekly_eval as we
    monkeypatch.setattr(we, "BONDS", tmp_path / "b.jsonl")
    monkeypatch.setattr(we, "DIPS", tmp_path / "none.jsonl")
    assert "### TLT bond test\n\n0 trades closed, 0 missed, 0 not filled, 0 open. This is a small" in we.bond_section()
    trade = {"status": "closed", "result_pct": 1.0, "rule_pct": 1.2}
    (tmp_path / "b.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [
        trade, {**trade, "result_pct": -0.5, "rule_pct": -0.4}, {**trade, "result_pct": None}, {"status": "missed", "rule_pct": 9.0}, {"status": "exiting"}]))
    out = we.render(we.scorecard([]), "ok")
    assert ("3 trades closed, 1 missed, 0 not filled, 1 open. Average per trade: +0.25% for us, +0.40% for the rule at the official prices. "
            "1 closed trade(s) left out") in out
    assert "$250 to $380 a year at this size, and paper trading would need 8 to 18 years" in out and "### SPY dip test\n\n0 trades closed" in out


# ---- whole seasons of bad luck ----

class BondSeason(Season):
    """Also: Alpaca may refuse an order for the close, in the last ten minutes always, and it keeps nothing of it then."""
    Trader, rule = BondTrader, staticmethod(rule)

    def __init__(self, seed):
        super().__init__(seed)
        first = SESSIONS.index(START)
        self.signals, self.tried = [d for d in self.signals if d in SESSIONS[first:first + PLAYED]], set()

    def place_share_order(self, symbol, side, quantity, cid, at_close=False):
        signal = date.fromisoformat(cid.removeprefix(BondTrader.buy_id).removeprefix(BondTrader.sell_id)[:10])
        now = self.now.astimezone(NEW_YORK)
        if side == "sell" and now.date() == month_sessions(signal)[-1] and now.time() < time(15, 45):
            if not at_close and signal not in self.tried:
                self.bad("did not wait for the close", signal)
            if at_close and any(r["signal_date"] == str(signal) and "tried_close" in r for r in self.saved):
                self.bad("tried the close again", signal)
        elif at_close:
            self.bad("a closing order at the wrong time", signal)
        self.count["at the close" if at_close else f"{side} at once"] += 1
        if at_close:
            self.tried.add(signal)
            if self.rng.random() < 0.1 * self.rough or self.now >= self.closes - timedelta(minutes=10):
                self.count["refused"] += 1
                raise Down("no more orders for the close")
        return super().place_share_order(symbol, side, quantity, cid, at_close)

    def check_books(self):
        super().check_books()
        for r in self.saved:
            sells = [o for o in self.orders.values() if o.raw["side"] == "sell" and str(o.raw["signal"]) == r["signal_date"] and o.filled_qty]
            if len(sells) == 1 and sells[0].raw["at_close"] and sells[0].filled_qty == r["qty"]:
                self.count["sold at the official close"] += 1
                if r["exit_price"] != r["rule_exit"]:
                    self.bad("not the price of the rule", r)


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(bonds, "month_sessions", cache(month_sessions))


def test_the_records_match_the_truth_whatever_goes_wrong(quick):
    happened, trades = Counter(), Counter()
    for seed in range(SEASONS):
        w = play(seed, BondSeason)
        assert not w.problems, f"season {seed}"
        happened += w.count
        trades += Counter(r["status"] for r in w.saved)
    assert [x for x in [*FAULTS, "refused", "sell at once"] if not happened[x]] == []
    assert happened["sold at the official close"] > 100 and trades["closed"] > 200 and trades["missed"] > 50


# Break the bond test on purpose, as in test_dip.py. Each line: what the season must notice, and the piece to replace.
@pytest.mark.parametrize("problem,where,piece,broken", [
    ("did not wait for the close", BondTrader, "_send_sale", DipTrader._send_sale),
    ("did not wait for the close", bonds, "TOO_LATE", time(12)),
    ("a closing order at the wrong time", bonds, "TOO_LATE", time(16)),
    ("sold too early", bonds, "rule", lambda bars: (rule(bars)[0], [b.day for b in bars])),
    ("not the price of the rule", BondTrader, "sells_at", "open"),
])
def test_a_broken_bond_test_is_noticed(quick, monkeypatch, problem, where, piece, broken):
    monkeypatch.setattr(where, piece, broken)
    assert any(p.startswith(problem) for seed in range(SEASONS) for p in play(seed, BondSeason).problems)
